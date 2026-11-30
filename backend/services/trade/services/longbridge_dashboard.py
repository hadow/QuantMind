"""已关联长桥账户的美股首页。行情和成交均直接读取柜台。"""

import asyncio
from datetime import timedelta, timezone
from decimal import Decimal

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


def _holding_valuation(broker: LongbridgeBroker, positions: dict) -> dict:
    """当前美股持仓的常规时段报价估值。缺任一持仓的必要数据时不汇报部分合计。"""
    equities, contracts = [], []
    active = {symbol: pos for symbol, pos in positions.items() if pos["volume"] != 0}
    for symbol in active:
        if us_account_symbol(symbol, include_contracts=False):
            equities.append(symbol)
        else:
            contracts.append(symbol)

    marks = {}
    for symbols, is_option in ((equities, False), (contracts, True)):
        for offset in range(0, len(symbols), 500):
            batch = symbols[offset : offset + 500]
            quotes = (
                broker.quotes.option_quote(batch)
                if is_option
                else broker.quotes.quote(batch)
            )
            for quote in quotes:
                symbol = us_account_symbol(quote.symbol, include_contracts=True)
                multiplier = quote.contract_multiplier if is_option else Decimal(1)
                if quote.last_done > 0 and multiplier > 0:
                    marks[symbol] = (quote.last_done, quote.prev_close, multiplier)

    values, changes, profits = [], [], []
    for symbol, pos in active.items():
        if symbol not in marks or pos.get("currency") != "USD":
            continue
        price, prev_close, multiplier = marks[symbol]
        units = Decimal(str(pos["volume"])) * multiplier
        values.append(price * units)
        if prev_close > 0:
            changes.append((price - prev_close) * units)
        if pos["cost"] is not None:
            profits.append((price - Decimal(str(pos["cost"]))) * units)
    return {
        "us_market_value": float(sum(values)) if len(values) == len(active) else None,
        "change_from_prev_close": float(sum(changes))
        if len(changes) == len(active)
        else None,
        "unrealized_pnl": float(sum(profits)) if len(profits) == len(active) else None,
    }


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
    broker: LongbridgeBroker,
    user_id: str,
    tenant_id: str,
    *,
    trading_view: bool = False,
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

    valuation = None
    if trading_view:
        indices = []
        account, executions = await trade_data()
        if account is not None:
            valuation = await section(
                "valuation",
                broker.read(_holding_valuation, broker, account["positions"]),
                None,
            )
    else:
        (account, executions), indices = await asyncio.gather(
            trade_data(), section("indices", broker.read(_indices, broker), [])
        )
    return {
        "account": account,
        "executions": executions,
        "indices": indices,
        "valuation": valuation,
        "errors": errors,
        "updated_at": to_utc_iso(utc_now()),
    }
