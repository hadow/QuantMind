"""交易中心长桥工作区，只返回当前管理员自己的模型信号、组合与委托。"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.trade.services.longbridge_broker import (
    LongbridgeBroker,
    LongbridgeError,
)
from backend.services.trade.services.longbridge_signals import (
    latest_signals,
    sync_signals,
)
from backend.services.trade.services.broker_settings import (
    read_broker_config,
    resolved_broker,
)
from backend.services.trade.services.longbridge_dashboard import read_dashboard
from backend.shared.utc_datetime import to_utc_iso
from backend.services.trade_shared.deps import (
    AuthContext,
    get_db,
    get_redis,
    require_admin,
)
from backend.services.trade_shared.models.order import Order, TradingMode
from backend.services.trade_shared.portfolio.models import Portfolio
from backend.services.trade_shared.redis_client import RedisClient
from backend.services.trade_shared.trade_config import settings

router = APIRouter(prefix="/broker-config/longbridge")


@router.get("/dashboard")
async def dashboard(
    response: Response,
    mode: Literal["SHADOW", "REAL"] | None = None,
    view: Literal["home", "trading"] = "home",
    auth: AuthContext = Depends(require_admin),
    redis: RedisClient = Depends(get_redis),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        if resolved_broker(redis, "US") != "longbridge":
            return {"source": "local", "reason": "美股券商通道当前未选择长桥"}
        values = read_broker_config(redis, "longbridge", strict=True)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc

    if not values:
        return {"source": "local", "reason": "请在美股券商设置中保存长桥凭证"}
    modes = []
    if values.get("region") in {"HK", "SG"} and values.get("paper_token"):
        modes.append("SHADOW")
    if values.get("live_token"):
        modes.append("REAL")
    selected_mode = mode or ("SHADOW" if view == "trading" else next(iter(modes), None))
    broker = LongbridgeBroker(values=values, paper=selected_mode == "SHADOW")
    try:
        broker.verify_owner(auth.user_id, auth.tenant_id)
    except LongbridgeError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not (values.get("app_key") and values.get("app_secret") and modes):
        return {"source": "local", "reason": "请在美股券商设置中补全并保存长桥凭证"}
    if selected_mode not in modes:
        raise HTTPException(409, "所选长桥账户未配置，请重新选择账户")

    return {
        "source": "longbridge",
        "mode": selected_mode,
        "modes": modes,
        **await read_dashboard(
            broker, auth.user_id, auth.tenant_id, trading_view=view == "trading"
        ),
    }


@router.get("/quote")
async def quote(
    symbol: str,
    mode: Literal["SHADOW", "REAL"] = "SHADOW",
    auth: AuthContext = Depends(require_admin),
    redis: RedisClient = Depends(get_redis),
):
    broker = LongbridgeBroker(redis, paper=mode == "SHADOW")
    try:
        broker.verify_owner(auth.user_id, auth.tenant_id)
        return await broker.query_quote(symbol)
    except (LongbridgeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/workspace")
async def workspace(
    mode: Literal["SHADOW", "REAL"] = "SHADOW",
    auth: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: RedisClient = Depends(get_redis),
):
    broker = LongbridgeBroker(redis, paper=mode == "SHADOW")
    account = None
    error = None
    try:
        account = await broker.query_account(auth.user_id, auth.tenant_id)
    except LongbridgeError as exc:
        error = str(exc)
    portfolios = (
        (
            await db.execute(
                select(Portfolio.id, Portfolio.name)
                .where(
                    Portfolio.tenant_id == auth.tenant_id,
                    Portfolio.user_id == auth.user_id,
                    Portfolio.is_deleted.is_(False),
                    Portfolio.status == "active",
                )
                .order_by(Portfolio.id)
            )
        )
        .mappings()
        .all()
    )
    orders = (
        (
            await db.execute(
                select(
                    Order.order_id,
                    Order.exchange_order_id,
                    Order.symbol,
                    Order.side,
                    Order.status,
                    Order.quantity,
                    Order.filled_quantity,
                    Order.average_price,
                    Order.remarks,
                    Order.submitted_at,
                )
                .where(
                    Order.tenant_id == auth.tenant_id,
                    Order.user_id == auth.user_id,
                    Order.broker == "longbridge",
                    Order.trading_mode == TradingMode(mode),
                )
                .order_by(Order.id.desc())
                .limit(30)
            )
        )
        .mappings()
        .all()
    )
    return {
        "account": account,
        "account_error": error,
        "live_enabled": settings.ENABLE_REAL_TRADING,
        "selected": resolved_broker(redis, "US") == "longbridge",
        "signals": await db.run_sync(
            latest_signals, auth.tenant_id, auth.user_id, True
        ),
        "portfolios": [dict(p) for p in portfolios],
        "orders": [
            {**o, "submitted_at": to_utc_iso(o["submitted_at"])} for o in orders
        ],
    }


@router.post("/watchlist")
async def push_watchlist(
    mode: Literal["SHADOW", "REAL"] = "SHADOW",
    auth: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: RedisClient = Depends(get_redis),
):
    try:
        rows = await sync_signals(
            db,
            LongbridgeBroker(redis, paper=mode == "SHADOW"),
            auth.tenant_id,
            auth.user_id,
        )
    except LongbridgeError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"count": len(rows)}
