"""已关联长桥账户的美股首页。行情和成交均直接读取柜台。"""

import asyncio
from datetime import timedelta, timezone

from backend.services.trade.services.longbridge_broker import (
    LongbridgeBroker,
    LongbridgeError,
    us_account_symbol,
)
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.utc_datetime import to_utc_iso, utc_now

# 长桥指数前导点只在 SDK 边界使用。它区分指数和同名可交易标的。
US_INDICES = {
    ".DJI.US": ("DJI.US", "道琼斯工业平均"),
    ".IXIC.US": ("IXIC.US", "纳斯达克综合"),
    ".SPX.US": ("SPX.US", "标普 500"),
    ".NDX.US": ("NDX.US", "纳斯达克 100"),
}


def _indices(broker: LongbridgeBroker) -> list[dict]:
    quotes = {q.symbol: q for q in broker.quotes.quote(list(US_INDICES))}
    rows = []
    for wire_symbol, (symbol, name) in US_INDICES.items():
        quote = quotes.get(wire_symbol)
        price = float(quote.last_done) if quote and quote.last_done > 0 else None
        prev = float(quote.prev_close) if quote and quote.prev_close > 0 else None
        rows.append(
            {
                "symbol": StockCodeUtil.normalize(symbol),
                "name": name,
                "price": price,
                "change_pct": (price / prev - 1) * 100 if price and prev else None,
                "as_of": to_utc_iso(quote.timestamp.astimezone(timezone.utc))
                if quote
                else None,
            }
        )
    return rows


def _recent_us_fills(today, history) -> list[dict]:
    from longbridge.openapi import OrderSide

    unique = {
        (fill.order_id, fill.trade_id): fill
        for batch in (history, today)
        for fill in batch
        if fill.symbol.endswith(".US")
    }
    fills = sorted(
        unique.values(), key=lambda f: f.trade_done_at.timestamp(), reverse=True
    )
    return [
        {
            "order_id": fill.order_id,
            "trade_id": fill.trade_id,
            "symbol": us_account_symbol(fill.symbol, include_contracts=True),
            "side": "buy"
            if fill.side == OrderSide.Buy
            else "sell"
            if fill.side == OrderSide.Sell
            else None,
            "price": float(fill.price),
            "quantity": float(fill.quantity),
            "executed_at": to_utc_iso(fill.trade_done_at.astimezone(timezone.utc)),
        }
        for fill in fills[:30]
    ]


async def read_dashboard(
    broker: LongbridgeBroker, user_id: str, tenant_id: str
) -> dict:
    broker.verify_owner(user_id, tenant_id)
    errors = {}
    end = utc_now()

    async def section(key, read, default):
        try:
            return await read
        except LongbridgeError as exc:
            errors[key] = str(exc)
            return default

    async def trade_data():
        # 同一个 TradeContext 顺序读取，资金或历史成交缺权不影响其它结果。
        account = await section(
            "account",
            broker.query_account(user_id, tenant_id, include_all_us=True),
            None,
        )
        today = await section(
            "today", broker.read(lambda: broker.account_trade.today_executions()), []
        )
        history = await section(
            "history",
            broker.read(
                lambda: broker.account_trade.history_executions(
                    start_at=end - timedelta(days=30), end_at=end
                )
            ),
            [],
        )
        return account, _recent_us_fills(today, history)

    (account, executions), indices = await asyncio.gather(
        trade_data(), section("indices", broker.read(_indices, broker), [])
    )
    return {
        "account": account,
        "executions": executions,
        "indices": indices,
        "errors": errors,
        "updated_at": to_utc_iso(utc_now()),
    }
