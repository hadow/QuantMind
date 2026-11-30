"""长桥美股股票/ETF 通道。SHADOW 使用模拟账户授权，REAL 使用实盘授权。"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import timezone
from decimal import Decimal
from functools import cached_property
from typing import Any

from backend.services.live_trading.services.broker_client import (
    BaseBroker,
    BrokerResult,
)
from backend.services.trade_shared.trade_config import settings
from backend.shared.stock_utils import StockCodeUtil
from backend.shared.utc_datetime import to_utc_iso


class LongbridgeError(RuntimeError):
    pass


class SubmissionUnknown(LongbridgeError):
    """柜台可能已接单，只能按本地订单 UUID 查询。"""


def us_account_symbol(code: str, *, include_contracts: bool) -> str | None:
    symbol = StockCodeUtil.normalize(code)
    if not symbol.endswith(".US"):
        return None
    try:
        return StockCodeUtil.to_us_suffix(symbol)
    except ValueError:
        return symbol if include_contracts else None


def _token_channel(token: str) -> str:
    # 官方终端用 JWT sub.account_channel 区分空仓账户。签名校验由长桥服务端完成。
    try:
        payload = token.split(".")[1]
        subject = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )["sub"]
        claims = json.loads(subject) if isinstance(subject, str) else subject
        return str(claims["account_channel"]).lower()
    except (IndexError, KeyError, ValueError, TypeError):
        return ""


def _sdk_error(exc: Exception) -> str:
    # SDK 异常原文可能包含请求细节，界面只展示券商错误码。
    code = getattr(exc, "code", None)
    return (
        f"长桥接口调用失败（{code}）" if isinstance(code, int) else "长桥接口连接失败"
    )


class LongbridgeBroker(BaseBroker):
    def __init__(self, redis=None, *, paper: bool, values=None):
        self.redis = redis
        self.paper = paper
        self._values = values
        self._us_read_trade = None

    @cached_property
    def values(self) -> dict[str, str]:
        if self._values is not None:
            return self._values
        from backend.services.trade.services.broker_settings import read_broker_config
        from backend.services.trade_shared.redis_client import get_redis

        return read_broker_config(self.redis or get_redis(), "longbridge")

    def verify_owner(self, user_id: str, tenant_id: str) -> None:
        if (str(user_id), tenant_id) != (
            self.values.get("owner_user"),
            self.values.get("owner_tenant"),
        ):
            raise LongbridgeError("请由关联此长桥账户的管理员操作")

    @cached_property
    def _config(self):
        from longbridge.openapi import Config

        region = self.values.get("region")
        if region not in {"HK", "SG", "US"}:
            raise LongbridgeError("请配置长桥账户的开户地区")
        if self.paper and region == "US":
            raise LongbridgeError(
                "长桥美国实体账户仅支持实盘，可使用 QuantMind 本地模拟"
            )
        key = self.values.get("app_key")
        secret = self.values.get("app_secret")
        token = self.values.get("paper_token" if self.paper else "live_token")
        if not (key and secret and token):
            raise LongbridgeError(
                "请填写 App Key、App Secret 和对应账户的 Access Token"
            )
        if self.values.get("paper_token") == self.values.get("live_token"):
            raise LongbridgeError("模拟和实盘必须使用各自账户的 Access Token")
        return Config.from_apikey(
            key,
            secret,
            token,
            enable_papertrading=self.paper,
            enable_print_quote_packages=False,
        )

    @cached_property
    def trade(self):
        from longbridge.openapi import TradeContext

        ctx = TradeContext(self._config)
        channels = {c.account_channel.lower() for c in ctx.stock_positions().channels}
        token = self.values["paper_token" if self.paper else "live_token"]
        if channel := _token_channel(token):
            channels.add(channel)
        paper_channel = "lb_papertrading"
        if self.paper and channels != {paper_channel}:
            raise LongbridgeError(
                "未能确认长桥模拟账户渠道，请核对开户地区和模拟账户授权"
            )
        if not self.paper and paper_channel in channels:
            raise LongbridgeError("实盘授权对应的是长桥模拟账户")
        return ctx

    @cached_property
    def quotes(self):
        from longbridge.openapi import QuoteContext

        return QuoteContext(self._config)

    @property
    def account_trade(self):
        """美国实体的成交查询使用本次账户读取已经验证的上下文。"""
        if self.values.get("region") != "US":
            return self.trade
        if self._us_read_trade is None:
            raise LongbridgeError("未能验证长桥美国账户")
        return self._us_read_trade

    async def read(self, fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except LongbridgeError:
            raise
        except Exception as exc:
            raise LongbridgeError(_sdk_error(exc)) from None

    def _account(self, include_all_us: bool = False) -> dict[str, Any]:
        if self.values.get("region") == "US":
            return self._us_account(include_all_us)
        balances = self.trade.account_balance("USD")
        balance = next((b for b in balances if b.currency == "USD"), None)
        if balance is None:
            raise LongbridgeError("长桥未返回美元账户资产")
        positions = {}
        for channel in self.trade.stock_positions().channels:
            for row in channel.positions:
                symbol = us_account_symbol(row.symbol, include_contracts=include_all_us)
                if not symbol:
                    continue
                pos = positions.setdefault(
                    symbol,
                    {
                        "volume": 0.0,
                        "available_volume": 0.0,
                        "name": row.symbol_name,
                        "currency": row.currency,
                        "cost_value": 0.0,
                    },
                )
                pos["volume"] += float(row.quantity)
                pos["available_volume"] += float(row.available_quantity)
                pos["cost_value"] += float(row.quantity * row.cost_price)
        for pos in positions.values():
            cost_value = pos.pop("cost_value")
            pos["cost"] = cost_value / pos["volume"] if pos["volume"] else None
        usd_cash = [c for c in balance.cash_infos if c.currency == "USD"]
        return {
            "currency": "USD",
            "total_asset": float(balance.net_assets),
            "cash": float(balance.total_cash),
            "available_cash": sum(float(c.available_cash) for c in usd_cash),
            "frozen_cash": sum(float(c.frozen_cash) for c in usd_cash),
            # 长桥亚太账户 portfolio 的整户市值口径，余额已折合美元。
            "market_value": float(balance.net_assets - balance.total_cash),
            "positions": positions,
        }

    def _us_account(self, include_all_us: bool) -> dict[str, Any]:
        from longbridge.openapi import TradeContext

        if (
            self.paper
            or _token_channel(self.values.get("live_token", "")) == "lb_papertrading"
        ):
            raise LongbridgeError("长桥美国实体没有模拟账户")
        ctx = self._us_read_trade or TradeContext(self._config)
        self._us_read_trade = None
        overview = ctx.us_asset_overview()
        self._us_read_trade = ctx
        balances = ctx.us_cash_and_buy_power("USD")
        cash = next((c for c in balances.cash_list if c.currency == "USD"), None)
        margin = balances.margin_status
        rows = [
            {
                key: getattr(stock, key)
                for key in (
                    "full_symbol",
                    "market",
                    "symbol",
                    "name",
                    "currency",
                    "quantity",
                    "average_cost",
                    "position_side",
                )
            }
            for stock in overview.stock_list
        ]
        if include_all_us:
            rows.extend(row for row in overview.option_list if isinstance(row, dict))
        positions = {}
        for row in rows:
            raw = row.get("full_symbol") or row.get("symbol") or ""
            if raw and row.get("market") == "US" and not raw.endswith(".US"):
                raw = f"{raw}.US"
            symbol = us_account_symbol(raw, include_contracts=include_all_us)
            if symbol and row.get("quantity") not in (None, ""):
                cost = row.get("average_cost")
                volume = float(row["quantity"])
                positions[symbol] = {
                    "name": row.get("name") or symbol,
                    "currency": row.get("currency"),
                    "volume": -abs(volume)
                    if row.get("position_side") == "SHORT"
                    else volume,
                    "available_volume": None,
                    "cost": float(cost) if cost not in (None, "") else None,
                }
        return {
            "currency": "USD",
            "total_asset": float(margin.nlv)
            if margin.currency == "USD" and margin.nlv
            else None,
            "cash": float(cash.total_amount) if cash and cash.total_amount else None,
            "frozen_cash": float(cash.frozen_cash)
            if cash and cash.frozen_cash
            else None,
            "market_value": None,
            "available_cash": float(cash.available_cash)
            if cash and cash.available_cash
            else None,
            "positions": positions,
        }

    async def query_account(
        self, user_id: str, tenant_id: str = "default", *, include_all_us: bool = False
    ) -> dict:
        self.verify_owner(user_id, tenant_id)
        return await self.read(self._account, include_all_us)

    async def query_quote(self, symbol: str) -> dict:
        canonical = StockCodeUtil.to_us_suffix(symbol)
        rows = await self.read(lambda: self.quotes.quote([canonical]))
        for row in rows:
            if row.symbol == canonical:
                return {
                    "symbol": canonical,
                    "last_price": float(row.last_done),
                    "price": float(row.last_done),
                    "pre_close": float(row.prev_close),
                    "as_of": to_utc_iso(row.timestamp.astimezone(timezone.utc)),
                }
        raise LongbridgeError("长桥未返回该标的行情")

    async def place_order(
        self,
        user_id: str,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str,
        price: float | None = None,
        tenant_id: str = "default",
        client_order_id: str = "",
        position_side: str | None = None,
        is_margin_trade: bool = False,
        trade_action: str | None = None,
    ) -> BrokerResult:
        from longbridge.openapi import OrderSide, OrderType, OutsideRTH, TimeInForceType

        self.verify_owner(user_id, tenant_id)
        if not self.paper and not settings.ENABLE_REAL_TRADING:
            raise LongbridgeError("实盘交易尚未启用")
        symbol = StockCodeUtil.to_us_suffix(symbol)
        qty = Decimal(str(quantity))
        if not qty.is_finite() or qty <= 0 or qty != qty.to_integral_value():
            raise LongbridgeError("数量必须为正整数股")
        if (
            position_side == "short"
            or is_margin_trade
            or trade_action in {"open_reverse", "close_reverse"}
        ):
            raise LongbridgeError("该通道仅支持现金买入和卖出已有持仓")
        if side.lower() not in {"buy", "sell"} or order_type.lower() not in {
            "limit",
            "market",
        }:
            raise LongbridgeError("支持买入/卖出的限价单和市价单")
        if not client_order_id:
            raise LongbridgeError("缺少本地订单编号")
        limit = None
        if order_type.lower() == "limit":
            limit = Decimal(str(price or 0))
            if not limit.is_finite() or limit <= 0:
                raise LongbridgeError("限价必须大于零")

        def submit():
            ctx = self.trade
            sdk_type = OrderType.LO if limit is not None else OrderType.MO
            sdk_side = OrderSide.Buy if side.lower() == "buy" else OrderSide.Sell
            estimate = ctx.estimate_max_purchase_quantity(
                symbol=symbol,
                order_type=sdk_type,
                side=sdk_side,
                price=limit,
                currency="USD",
            )
            if qty > estimate.cash_max_qty:
                raise LongbridgeError("委托超过长桥账户当前的现金可买或可卖股数")
            try:
                result = ctx.submit_order(
                    symbol=symbol,
                    order_type=sdk_type,
                    side=sdk_side,
                    submitted_quantity=qty,
                    submitted_price=limit,
                    time_in_force=TimeInForceType.Day,
                    outside_rth=OutsideRTH.RTHOnly,
                    remark=client_order_id,
                    client_request_id=client_order_id,
                )
                if not result.order_id:
                    raise SubmissionUnknown("长桥未返回委托编号，等待对账")
                return BrokerResult(
                    success=True, exchange_order_id=str(result.order_id)
                )
            except Exception as exc:
                from longbridge.openapi import ErrorKind, OpenApiException

                # SDK 区分柜台返回的业务错误、HTTP 状态和无回执的传输异常。
                if isinstance(exc, OpenApiException) and (
                    exc.kind == ErrorKind.OpenApi
                    or (exc.kind == ErrorKind.Http and exc.code in {400, 401, 403, 422})
                ):
                    return BrokerResult(success=False, message=_sdk_error(exc))
                raise SubmissionUnknown(
                    f"{_sdk_error(exc)}，等待核对柜台委托"
                ) from None

        return await self.read(submit)

    async def cancel_order(self, exchange_order_id: str, **kwargs) -> bool:
        self.verify_owner(kwargs["user_id"], kwargs["tenant_id"])
        if not exchange_order_id:
            raise LongbridgeError("正在核对长桥委托编号")

        def cancel():
            detail = self.trade.order_detail(exchange_order_id)
            if detail.remark != kwargs["client_order_id"]:
                raise LongbridgeError("当前账户中的委托与本地订单不匹配")
            self.trade.cancel_order(exchange_order_id)
            return True

        return await self.read(cancel)

    def replace_watchlist(self, symbols: list[str]) -> None:
        from longbridge.openapi import SecuritiesUpdateMode

        name = "QuantMind US"
        securities = list(dict.fromkeys(StockCodeUtil.to_us_suffix(s) for s in symbols))
        if not securities:
            return
        # 核实该授权对应的账户，再修改其专用分组。
        _ = self.trade
        group = next((g for g in self.quotes.watchlist() if g.name == name), None)
        if group is None:
            self.quotes.create_watchlist_group(name, securities)
        else:
            self.quotes.update_watchlist_group(
                group.id, securities=securities, mode=SecuritiesUpdateMode.Replace
            )
