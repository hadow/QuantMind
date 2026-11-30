"""按 QuantMind 委托 UUID 对账，只导入本系统发出的长桥委托与逐笔成交。"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta, timezone

from sqlalchemy import select

from backend.services.live_trading.services.qmt_exec_reconciler import (
    apply_execution_report,
    publish_order_event,
)
from backend.services.trade.services.broker_settings import read_broker_config
from backend.services.trade.services.longbridge_broker import (
    LongbridgeBroker,
    LongbridgeError,
)
from backend.services.trade_shared.models.order import Order, OrderStatus, TradingMode
from backend.shared.database_manager_v2 import get_session
from backend.shared.utc_datetime import utc_now

logger = logging.getLogger(__name__)
_OPEN = (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED)
_STATUS = {
    "Filled": OrderStatus.FILLED,
    "PartialFilled": OrderStatus.PARTIALLY_FILLED,
    "PartialWithdrawal": OrderStatus.CANCELLED,
    "Canceled": OrderStatus.CANCELLED,
    "Rejected": OrderStatus.REJECTED,
    "Expired": OrderStatus.EXPIRED,
}


def _report(broker, order):
    ctx = broker.trade
    reference = str(order.order_id)
    exchange_id = order.exchange_order_id
    start = order.submitted_at - timedelta(days=1)
    end = utc_now()
    if not exchange_id:
        # 本地已落单但受理回执可能丢失。查询两天交界处及重启前的委托，不重报。
        matches = ctx.today_orders(symbol=order.symbol)
        match = next((o for o in matches if o.remark == reference), None)
        if match is None:
            matches = ctx.history_orders(
                symbol=order.symbol, start_at=start, end_at=end
            )
            match = next((o for o in matches if o.remark == reference), None)
        if match is None:
            return None
        exchange_id = match.order_id
    detail = ctx.order_detail(exchange_id)
    if (
        detail.remark != reference
        or detail.symbol != order.symbol
        or str(detail.order_id) != str(exchange_id)
        or str(detail.side).split(".")[-1].lower() != order.side.value
    ):
        raise LongbridgeError("券商委托与本地记录不匹配")
    fills = {}
    if detail.executed_quantity > (order.filled_quantity or 0):
        today = ctx.today_executions(order_id=exchange_id)
        fills = {f.trade_id: f for f in today if f.order_id == exchange_id}
        if sum(f.quantity for f in fills.values()) < detail.executed_quantity:
            history = ctx.history_executions(
                symbol=order.symbol, start_at=start, end_at=end
            )
            fills.update((f.trade_id, f) for f in history if f.order_id == exchange_id)
    return detail, sorted(fills.values(), key=lambda f: f.trade_done_at)


async def reconcile_order(db, redis, broker, order) -> None:
    broker.verify_owner(order.user_id, order.tenant_id)
    report = await broker.read(_report, broker, order)
    if report is None:
        return
    detail, fills = report
    before = (
        order.exchange_order_id,
        order.status,
        order.filled_quantity,
        order.commission,
    )
    order.exchange_order_id = str(detail.order_id)
    for fill in fills:
        if not fill.trade_id or fill.price <= 0 or fill.quantity <= 0:
            raise LongbridgeError("长桥返回的成交明细缺少成交号、数量或价格")
        await apply_execution_report(
            db,
            order=order,
            status_raw="PARTIALLY_FILLED",
            filled_quantity=fill.quantity,
            filled_price=fill.price,
            exchange_order_id=order.exchange_order_id,
            exchange_trade_id=f"lb:{order.trading_mode.value}:{fill.trade_id}",
            executed_at=fill.trade_done_at.astimezone(timezone.utc),
        )
    # 委托详情与成交接口可能先后可见。等齐逐笔成交再写终态，下一轮可重试。
    if float(detail.executed_quantity) == float(order.filled_quantity or 0):
        status_name = str(detail.status).split(".")[-1]
        status = _STATUS.get(status_name, OrderStatus.SUBMITTED)
        if status in (
            OrderStatus.SUBMITTED,
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
        ):
            if order.filled_quantity >= order.quantity:
                status = OrderStatus.FILLED
            elif order.filled_quantity > 0:
                status = OrderStatus.PARTIALLY_FILLED
            else:
                status = OrderStatus.SUBMITTED
        order.status = status
        instant = (detail.updated_at or detail.submitted_at).astimezone(timezone.utc)
        if status == OrderStatus.EXPIRED:
            order.expired_at = instant
        elif status == OrderStatus.CANCELLED:
            order.cancelled_at = instant
        elif status == OrderStatus.REJECTED:
            order.remarks = str(detail.msg or "长桥拒单")[:500]
        charges = detail.charge_detail
        if charges and charges.currency == "USD":
            order.commission = float(charges.total_amount)
    after = (
        order.exchange_order_id,
        order.status,
        order.filled_quantity,
        order.commission,
    )
    if before != after:
        await db.commit()
        redis.delete_pattern(f"order:list:user:{order.user_id}:*")
        redis.delete_pattern(f"trade:list:user:{order.user_id}:*")
        publish_order_event(redis, order, order.status)


async def run_longbridge_reconciler(redis, interval: float = 5.0):
    cursor = 0
    brokers = {}
    config = None
    while True:
        try:
            async with get_session() as db:
                ids = list(
                    (
                        await db.scalars(
                            select(Order.id)
                            .where(
                                Order.broker == "longbridge",
                                Order.status.in_(_OPEN),
                                Order.id > cursor,
                            )
                            .order_by(Order.id)
                            .limit(50)
                        )
                    ).all()
                )
            if ids:
                values = read_broker_config(redis, "longbridge")
                if values != config:
                    brokers.clear()
                    config = values
                for pk in ids:
                    try:
                        async with get_session() as db:
                            order = await db.scalar(
                                select(Order)
                                .where(Order.id == pk, Order.status.in_(_OPEN))
                                .with_for_update(skip_locked=True)
                            )
                            if order is None:
                                continue
                            paper = order.trading_mode == TradingMode.SHADOW
                            if paper not in brokers:
                                brokers[paper] = LongbridgeBroker(
                                    paper=paper, values=values
                                )
                            await reconcile_order(db, redis, brokers[paper], order)
                    except Exception as exc:
                        logger.warning(
                            "长桥委托 %s 待对账 (%s)", pk, type(exc).__name__
                        )
            cursor = ids[-1] if len(ids) == 50 else 0
        except Exception as exc:
            logger.warning("长桥对账暂不可用 (%s)", type(exc).__name__)
        await asyncio.sleep(interval)
