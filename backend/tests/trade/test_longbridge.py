"""长桥模拟/实盘隔离、委托身份、真实 PostgreSQL 成交对账的回归测试。"""

import asyncio
import json
import os
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as Data
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from longbridge import openapi as sdk
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.services.live_trading.services.longbridge_reconciliation import (
    reconcile_order,
)
from backend.services.simulation.services.market_rules import Market, infer_market
from backend.services.trade.routers import (
    broker_config,
    longbridge_workspace,
    trading_orders,
)
from backend.services.trade.services.longbridge_broker import (
    LongbridgeBroker,
    LongbridgeError,
    SubmissionUnknown,
)
from backend.services.trade_shared.deps import (
    AuthContext,
    get_auth_context,
    get_db,
    get_redis,
)
from backend.services.trade_shared.models.order import Order, OrderStatus
from backend.services.trade_shared.models.trade import Trade
from backend.services.trade_shared.portfolio.models import Portfolio
from backend.services.trade_shared.redis_client import RedisClient
from backend.services.trade_shared.trade_config import settings
from backend.shared.stock_utils import StockCodeUtil
from backend.tests._fake_redis import FakeRedisClient

USER = "10000001"
TENANT = "test"
VALUES = {
    "app_key": "test-key",
    "app_secret": "test-secret",
    "paper_token": "test-paper",
    "live_token": "test-live",
    "region": "HK",
    "owner_user": USER,
    "owner_tenant": TENANT,
}


@pytest.fixture
def sdk_contexts(monkeypatch):
    config = Mock()
    config.from_apikey.side_effect = lambda *args, **kwargs: kwargs
    trade = Mock(spec=sdk.TradeContext)
    quotes = Mock(spec=sdk.QuoteContext)
    trade.stock_positions.return_value = Data(
        channels=[
            Data(
                account_channel="lb_papertrading",
                positions=[
                    Data(
                        symbol="AAPL.US",
                        symbol_name="Apple",
                        quantity=Decimal(2),
                        available_quantity=Decimal(1),
                        cost_price=Decimal(99),
                        currency="USD",
                    ),
                    Data(
                        symbol="AAPL261218C00200000.US",
                        symbol_name="AAPL Call",
                        quantity=Decimal(1),
                        available_quantity=Decimal(1),
                        cost_price=Decimal("2.50"),
                        currency="USD",
                    ),
                ],
            )
        ]
    )
    trade.account_balance.return_value = [
        Data(
            currency="USD",
            net_assets=Decimal(1000),
            total_cash=Decimal(800),
            cash_infos=[
                Data(currency="HKD", available_cash=Decimal(9000)),
                Data(
                    currency="USD", available_cash=Decimal(750), frozen_cash=Decimal(25)
                ),
            ],
        )
    ]
    trade.estimate_max_purchase_quantity.return_value = Data(cash_max_qty=Decimal(10))
    trade.submit_order.return_value = Data(order_id="12345")
    trade.today_executions.return_value = []
    trade.history_executions.return_value = []
    quotes.quote.return_value = [
        Data(
            symbol="AAPL.US",
            last_done=Decimal(100),
            prev_close=Decimal(99),
            timestamp=datetime(2026, 11, 27, 17, tzinfo=timezone.utc),
        )
    ]
    quotes.watchlist.return_value = []
    monkeypatch.setattr(sdk, "Config", config)
    monkeypatch.setattr(sdk, "TradeContext", Mock(return_value=trade))
    monkeypatch.setattr(sdk, "QuoteContext", Mock(return_value=quotes))
    monkeypatch.setattr(settings, "ENABLE_REAL_TRADING", False)
    return trade, quotes, config


def broker(**changes):
    return LongbridgeBroker(paper=True, values={**VALUES, **changes})


def dashboard_request(
    values,
    *,
    mode=None,
    view="home",
    user=USER,
    tenant=TENANT,
    admin=True,
    selected="longbridge",
):
    store = Data(
        client=FakeRedisClient(
            strings={
                "broker:selected:US": selected,
                **({"broker:config:longbridge": json.dumps(values)} if values else {}),
            }
        )
    )
    app = FastAPI()
    app.include_router(longbridge_workspace.router, prefix="/api/v1")
    app.dependency_overrides[get_redis] = lambda: store
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(
        user, tenant, user, [], admin
    )

    async def get():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.get(
                "/api/v1/broker-config/longbridge/dashboard",
                params={"view": view, **({"mode": mode} if mode else {})},
            )

    return asyncio.run(get())


def test_dashboard_reads_broker_fills_positions_and_indices(sdk_contexts):
    trade, quotes, config = sdk_contexts
    stamp = datetime(2026, 11, 25, 16, tzinfo=timezone.utc)

    def fill(trade_id, symbol, hour, side):
        return Data(
            order_id="external",
            trade_id=trade_id,
            symbol=symbol,
            trade_done_at=stamp.replace(hour=hour),
            quantity=Decimal("0.5"),
            price=Decimal("120.125"),
            side=side,
        )

    latest = fill("2", "AAPL.US", 16, sdk.OrderSide.Buy)
    trade.today_executions.return_value = [
        latest,
        fill("3", "700.HK", 17, sdk.OrderSide.Sell),
    ]
    trade.history_executions.return_value = [
        latest,
        fill("1", "BRK.B.US", 14, sdk.OrderSide.Unknown),
    ]
    quotes.quote.return_value = [
        Data(
            symbol=".SPX.US",
            last_done=Decimal(110),
            prev_close=Decimal(100),
            timestamp=stamp,
        )
    ]
    resp = dashboard_request(VALUES)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, no-store"
    data = resp.json()
    assert data["mode"] == "SHADOW" and data["modes"] == ["SHADOW", "REAL"]
    assert data["source"] == "longbridge" and not data["errors"]
    assert data["account"]["total_asset"] == 1000
    assert data["account"]["positions"]["AAPL261218C00200000.US"]["cost"] == 2.5
    assert [f["trade_id"] for f in data["executions"]] == ["2", "1"]
    assert (
        data["executions"][0]["side"] == "buy" and data["executions"][1]["side"] is None
    )
    assert data["executions"][0]["quantity"] == 0.5
    assert data["executions"][0]["executed_at"] == "2026-11-25T16:00:00Z"
    indices = {i["symbol"]: i for i in data["indices"]}
    assert indices["SPX.US"]["change_pct"] == pytest.approx(10)
    assert indices["DJI.US"]["price"] is None
    quotes.quote.assert_called_once_with([".DJI.US", ".IXIC.US", ".SPX.US", ".NDX.US"])
    assert all(
        c.args[2] == VALUES["paper_token"] for c in config.from_apikey.call_args_list
    )
    assert (
        VALUES["paper_token"] not in resp.text and VALUES["live_token"] not in resp.text
    )
    trade.submit_order.assert_not_called()


def test_trading_dashboard_values_the_paper_holdings(sdk_contexts):
    trade, quotes, config = sdk_contexts
    option = "AAPL261218C00200000.US"
    quotes.option_quote.return_value = [
        Data(
            symbol=option,
            last_done=Decimal(3),
            prev_close=Decimal("2.75"),
            contract_multiplier=Decimal(100),
        )
    ]
    result = dashboard_request(VALUES, view="trading", mode="SHADOW").json()
    assert result["mode"] == "SHADOW" and result["indices"] == []
    assert (
        result["account"]["market_value"] == 200
        and result["account"]["frozen_cash"] == 25
    )
    assert result["valuation"] == {
        "us_market_value": 500,
        "unrealized_pnl": 52,
        "change_from_prev_close": 27,
    }
    quotes.quote.assert_called_once_with(["AAPL.US"])
    quotes.option_quote.assert_called_once_with([option])
    assert all(
        c.args[2] == VALUES["paper_token"] for c in config.from_apikey.call_args_list
    )
    quotes.option_quote.return_value = []
    partial = dashboard_request(VALUES, view="trading", mode="SHADOW").json()
    assert partial["valuation"]["unrealized_pnl"] is None
    assert partial["account"]["available_cash"] == 750
    quotes.option_quote.return_value = [
        Data(
            symbol=option,
            last_done=Decimal(3),
            prev_close=Decimal(0),
            contract_multiplier=Decimal(100),
        )
    ]
    missing_close = dashboard_request(VALUES, view="trading", mode="SHADOW").json()[
        "valuation"
    ]
    assert (
        missing_close["unrealized_pnl"] == 52
        and missing_close["change_from_prev_close"] is None
    )
    quotes.option_quote.side_effect = RuntimeError("private quote details")
    denied = dashboard_request(VALUES, view="trading", mode="SHADOW").json()
    assert "valuation" in denied["errors"] and "private quote" not in str(denied)
    assert denied["account"]["total_asset"] == 1000
    trade.stock_positions.return_value.channels[0].positions = []
    quotes.quote.reset_mock()
    empty = dashboard_request(VALUES, view="trading").json()
    assert empty["mode"] == "SHADOW"
    assert empty["valuation"] == {
        "us_market_value": 0,
        "unrealized_pnl": 0,
        "change_from_prev_close": 0,
    }
    quotes.quote.assert_not_called()
    trade.submit_order.assert_not_called()


def test_live_only_dashboard_and_partial_data(sdk_contexts):
    trade, quotes, config = sdk_contexts
    trade.us_asset_overview.return_value = Data(
        stock_list=[
            Data(
                full_symbol="BRK.B.US",
                market="US",
                symbol="BRK.B",
                name="Berkshire",
                quantity="2.5",
                average_cost="420",
                position_side="LONG",
                currency="USD",
            ),
        ],
        option_list=[],
    )
    trade.us_cash_and_buy_power.return_value = Data(
        margin_status=Data(nlv="", currency=""),
        cash_list=[
            Data(
                currency="USD",
                total_amount="800",
                available_cash="750",
                frozen_cash="0",
            )
        ],
    )
    trade.today_executions.return_value = []
    trade.history_executions.side_effect = RuntimeError("private error details")
    quotes.quote.side_effect = RuntimeError("quote entitlements")
    values = {**VALUES, "paper_token": "", "region": "US"}
    assert dashboard_request(values, view="trading").status_code == 409
    config.from_apikey.assert_not_called()
    data = dashboard_request(values).json()
    assert data["mode"] == "REAL" and data["modes"] == ["REAL"]
    assert data["account"]["available_cash"] == 750
    assert data["account"]["total_asset"] is None
    assert data["account"]["positions"]["BRK.B.US"]["volume"] == 2.5
    assert data["account"]["positions"]["BRK.B.US"]["available_volume"] is None
    trade.stock_positions.assert_not_called()
    trade.account_balance.assert_not_called()
    trade.us_asset_overview.assert_called_once_with()
    assert set(data["errors"]) == {"history", "indices"}
    assert "private error details" not in str(data)
    assert all(
        c.args[2] == VALUES["live_token"] for c in config.from_apikey.call_args_list
    )
    trade.submit_order.assert_not_called()
    assert dashboard_request(values, mode="SHADOW").status_code == 409


def test_dashboard_permissions_and_local_accounts(sdk_contexts):
    _, _, config = sdk_contexts
    for wrong_identity in ({"admin": False}, {"user": "other"}, {"tenant": "other"}):
        assert dashboard_request(VALUES, **wrong_identity).status_code == 403
    for values, selected in [
        (None, "longbridge"),
        (VALUES, "tiger"),
        ({**VALUES, "app_key": ""}, "longbridge"),
    ]:
        assert dashboard_request(values, selected=selected).json()["source"] == "local"
    config.from_apikey.assert_not_called()


@pytest.mark.parametrize(
    "raw, canonical",
    [
        ("aapl", "AAPL.US"),
        ("BRK.B.US", "BRK.B.US"),
        ("brk-b", "BRK.B.US"),
        ("shop", "SHOP.US"),
        ("SOL.US", "SOL.US"),
    ],
)
def test_us_symbol(raw, canonical):
    assert StockCodeUtil.to_us_suffix(raw) == canonical
    assert infer_market(raw) == Market.US


def test_simulator_reads_old_and_suffixed_us_bars(monkeypatch):
    from backend.services.simulation.services.local_market_data import LocalMarketData

    market = LocalMarketData(market=Market.US)
    bars = {"BRK-B": Data(close=120), "AAPL.US": Data(close=200)}
    monkeypatch.setattr(market, "_load_date_cached", lambda day: bars)
    day = date(2026, 11, 27)
    assert market.get_bar("BRK.B.US", day) == bars["BRK-B"]
    assert market.load_date(day, ["aapl"]) == {"AAPL": bars["AAPL.US"]}


@pytest.mark.parametrize(
    "quantity,options",
    [
        (0.5, {}),
        (11, {}),
        (1, {"is_margin_trade": True}),
        (1, {"position_side": "short"}),
    ],
)
def test_cash_only_orders(sdk_contexts, quantity, options):
    trade, _, _ = sdk_contexts
    with pytest.raises(LongbridgeError):
        asyncio.run(
            broker().place_order(
                USER, "AAPL", "buy", quantity, "market", None, TENANT, "id", **options
            )
        )
    trade.submit_order.assert_not_called()


@pytest.mark.parametrize("symbol", ["600036.SH", "0700.HK", "BTCUSDT", "CL.FUT", ""])
def test_only_us_equities(symbol):
    with pytest.raises(ValueError):
        StockCodeUtil.to_us_suffix(symbol)


def test_paper_credentials_and_order_parameters(sdk_contexts):
    trade, _, config = sdk_contexts
    b = broker()
    result = asyncio.run(
        b.place_order(USER, "BRK.B", "sell", 1, "limit", 123.45, TENANT, "id")
    )
    assert result.exchange_order_id == "12345" and result.filled_quantity == 0
    params = trade.submit_order.call_args.kwargs
    assert params == {
        "symbol": "BRK.B.US",
        "submitted_quantity": Decimal(1),
        "submitted_price": Decimal("123.45"),
        "time_in_force": sdk.TimeInForceType.Day,
        "order_type": sdk.OrderType.LO,
        "side": sdk.OrderSide.Sell,
        "outside_rth": sdk.OutsideRTH.RTHOnly,
        "remark": "id",
        "client_request_id": "id",
    }
    assert config.from_apikey.call_args.args[-1] == VALUES["paper_token"]
    assert config.from_apikey.call_args.kwargs["enable_papertrading"] is True


def test_cash_and_quotes(sdk_contexts):
    b = broker()
    account = asyncio.run(b.query_account(USER, TENANT))
    assert account["available_cash"] == 750 and account["total_asset"] == 1000
    assert account["positions"]["AAPL.US"]["available_volume"] == 1
    assert asyncio.run(b.query_quote("AAPL"))["last_price"] == 100


@pytest.mark.parametrize(
    "changes",
    [{"region": "US"}, {"paper_token": ""}, {"paper_token": VALUES["live_token"]}],
)
def test_paper_does_not_fall_back_to_live(sdk_contexts, changes):
    trade, _, _ = sdk_contexts
    with pytest.raises(LongbridgeError):
        asyncio.run(
            broker(**changes).place_order(
                USER, "AAPL", "buy", 1, "market", None, TENANT, "id"
            )
        )
    trade.submit_order.assert_not_called()


def test_live_channel_rejected_even_if_paper_credentials_mislabelled(sdk_contexts):
    trade, _, _ = sdk_contexts
    trade.stock_positions.return_value = Data(
        channels=[Data(account_channel="lb", positions=[])]
    )
    with pytest.raises(LongbridgeError, match="模拟账户渠道"):
        asyncio.run(
            broker().place_order(USER, "AAPL", "buy", 1, "market", None, TENANT, "id")
        )
    trade.submit_order.assert_not_called()


def test_live_gate_and_correct_token(sdk_contexts, monkeypatch):
    trade, _, config = sdk_contexts
    b = LongbridgeBroker(paper=False, values=VALUES)
    args = (USER, "AAPL", "buy", 1, "market", None, TENANT, "id")
    with pytest.raises(LongbridgeError, match="尚未启用"):
        asyncio.run(b.place_order(*args))
    trade.submit_order.assert_not_called()
    monkeypatch.setattr(settings, "ENABLE_REAL_TRADING", True)
    trade.stock_positions.return_value = Data(
        channels=[Data(account_channel="lb", positions=[])]
    )
    assert asyncio.run(b.place_order(*args)).success
    assert config.from_apikey.call_args.args[-1] == VALUES["live_token"]
    assert trade.submit_order.call_args.kwargs["submitted_price"] is None


def test_owner_and_unknown_submission(sdk_contexts):
    trade, _, _ = sdk_contexts
    b = broker()
    with pytest.raises(LongbridgeError):
        asyncio.run(
            b.place_order("other", "AAPL", "buy", 1, "market", None, TENANT, "id")
        )
    trade.submit_order.assert_not_called()
    trade.submit_order.side_effect = TimeoutError("sensitive transport detail")
    with pytest.raises(SubmissionUnknown) as err:
        asyncio.run(b.place_order(USER, "AAPL", "buy", 1, "market", None, TENANT, "id"))
    assert "sensitive" not in str(err.value)
    assert trade.submit_order.call_count == 1


def test_watchlist_only_updates_own_group(sdk_contexts):
    _, quotes, _ = sdk_contexts
    b = broker()
    b.replace_watchlist(["AAPL", "aapl.us", "BRK.B"])
    quotes.create_watchlist_group.assert_called_once_with(
        "QuantMind US", ["AAPL.US", "BRK.B.US"]
    )
    quotes.watchlist.return_value = [
        Data(name="日常自选", id=1),
        Data(name="QuantMind US", id=2),
    ]
    b.replace_watchlist(["BRK.B"])
    quotes.update_watchlist_group.assert_called_once_with(
        2, securities=["BRK.B.US"], mode=sdk.SecuritiesUpdateMode.Replace
    )


def test_paper_order_http_and_reconciliation(sdk_contexts, monkeypatch):
    """提供临时 PostgreSQL DSN 后执行；所有数据位于本次测试独占的 schema。"""
    url = os.getenv("QUANTMIND_TEST_PG_URL")
    if not url:
        pytest.skip("requires QUANTMIND_TEST_PG_URL")
    import redis

    trade, quotes, _ = sdk_contexts
    monkeypatch.setattr(
        "backend.services.live_trading.services.trading_engine.publish_notification_async",
        AsyncMock(),
    )
    store = RedisClient()
    socket = os.getenv("QUANTMIND_TEST_REDIS_SOCKET")
    store.client = (
        redis.Redis(unix_socket_path=socket, decode_responses=True)
        if socket
        else pytest.importorskip("fakeredis").FakeRedis(decode_responses=True)
    )
    owner = AuthContext(USER, TENANT, USER, ["admin"], True)
    schema = "test_lb_" + uuid4().hex
    from backend.services.trade.services import broker_settings, longbridge_signals

    for module in (broker_config, broker_settings):
        for key in ("_CONFIG_KEY", "_SELECTED_KEY"):
            monkeypatch.setattr(module, key, schema + ":" + getattr(module, key))
    monkeypatch.setattr(
        "backend.services.trade_shared.redis_client.get_redis", lambda: store
    )
    notification = Mock()
    monkeypatch.setattr(
        "backend.shared.notification_publisher.publish_notification", notification
    )
    app = FastAPI()
    for router, prefix in (
        (broker_config.router, "/api/v1"),
        (longbridge_workspace.router, "/api/v1"),
        (trading_orders.router, "/api/v1/orders"),
    ):
        app.include_router(router, prefix=prefix)
    app.dependency_overrides[get_auth_context] = lambda: owner
    app.dependency_overrides[get_redis] = lambda: store

    async def scenario():
        admin = create_async_engine(url)
        engine = create_async_engine(
            url, connect_args={"server_settings": {"search_path": schema}}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def get_test_db():
            async with sessions() as db:
                yield db

        app.dependency_overrides[get_db] = get_test_db
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Order.metadata.create_all)
                await conn.run_sync(Portfolio.metadata.create_all)
                await conn.execute(
                    text(
                        "CREATE TABLE engine_signal_scores (run_id text, tenant_id text, user_id text, "
                        "trade_date date, symbol text, fusion_score float, signal_side text, "
                        "created_at timestamptz, model_version text)"
                    )
                )
                await conn.execute(
                    text(
                        "CREATE TABLE engine_feature_runs "
                        "(run_id text, tenant_id text, user_id text, status text)"
                    )
                )
                await conn.execute(
                    text(
                        "INSERT INTO engine_signal_scores VALUES "
                        "('US1','test','10000001',current_date,'BRK.B.US',2.3,'BUY',now()),"
                        "('US1','test','10000001',current_date,'ZZZZ.US',-1,'SELL',now()),"
                        "('US1','test','10000001',current_date,'MSFT.US',1,'HOLD',now()),"
                        "('CN1','test','10000001',current_date,'600036.SH',9,'BUY',now()),"
                        "('US2','test','other',current_date,'NVDA.US',9,'BUY',now())"
                    )
                )
                await conn.execute(
                    text(
                        "INSERT INTO engine_signal_scores VALUES "
                        "('partial','test','10000001',current_date+1,'TSLA.US',9,'BUY',now(),'inference_script')"
                    )
                )
            async with sessions() as db:
                db.add(Portfolio(id=1, name="美元组合", tenant_id=TENANT, user_id=USER))
                await db.commit()

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test/api/v1/"
            ) as client:
                config = {k: v for k, v in VALUES.items() if not k.startswith("owner_")}
                preview = await client.post(
                    "broker-config/longbridge/test", json={"values": config}
                )
                assert preview.json()["success"], preview.text
                assert not (await client.get("broker-config/longbridge")).json()[
                    "fields"
                ]["paper_token_configured"]
                home_path = "broker-config/longbridge/dashboard"
                assert (await client.get(home_path)).json()["source"] == "local"
                result = await client.put(
                    "broker-config/longbridge", json={"values": config}
                )
                assert result.status_code == 200, result.text
                assert (
                    result.json()["fields"]["paper_token_configured"]
                    and VALUES["paper_token"] not in result.text
                )
                await client.put(
                    "broker-config/selected/US", json={"broker": "longbridge"}
                )
                home = (await client.get(home_path)).json()
                assert home["source"] == "longbridge" and home["mode"] == "SHADOW"
                assert home["account"]["available_cash"] == 750 and not home["errors"]
                screen = (await client.get("broker-config/longbridge/workspace")).json()
                assert screen["account"]["available_cash"] == 750
                snapshot = (
                    await client.get(
                        "broker-config/longbridge/quote", params={"symbol": "aapl"}
                    )
                ).json()
                assert (
                    snapshot["symbol"] == "AAPL.US"
                    and snapshot["as_of"] == "2026-11-27T17:00:00Z"
                )
                assert [(s["symbol"], s["signal_side"]) for s in screen["signals"]] == [
                    ("BRK.B.US", "BUY"),
                    ("ZZZZ.US", "SELL"),
                ]
                assert screen["portfolios"] == [{"id": 1, "name": "美元组合"}]
                assert (
                    await client.post("broker-config/longbridge/watchlist")
                ).json() == {"count": 3}
                quotes.create_watchlist_group.assert_called_once_with(
                    "QuantMind US", ["BRK.B.US", "MSFT.US", "ZZZZ.US"]
                )
                async with sessions() as db:
                    await db.run_sync(
                        longbridge_signals.publish_us_run, TENANT, USER, "US1"
                    )
                    notification.assert_not_called()
                    await client.put(
                        "broker-config/longbridge",
                        json={"values": {"sync_watchlist": "true"}},
                    )
                    await db.run_sync(
                        longbridge_signals.publish_us_run, TENANT, USER, "old-run"
                    )
                    notification.assert_not_called()
                    await db.run_sync(
                        longbridge_signals.publish_us_run, TENANT, USER, "US1"
                    )
                    notification.assert_called_once()
                    assert notification.call_args.kwargs["market"] == "US"
                app.dependency_overrides[get_auth_context] = lambda: AuthContext(
                    "other", TENANT, "other", ["admin"], True
                )
                assert (
                    await client.put(
                        "broker-config/longbridge", json={"values": config}
                    )
                ).status_code == 403
                app.dependency_overrides[get_auth_context] = lambda: owner

                payload = {
                    "broker": "longbridge",
                    "trading_mode": "SHADOW",
                    "portfolio_id": 1,
                    "symbol": "AAPL",
                    "side": "buy",
                    "quantity": 2,
                    "order_type": "market",
                    "client_order_id": uuid4().hex,
                }
                request = await client.post("orders/", json=payload)
                assert request.status_code == 201, request.text
                response = request.json()
                assert response["status"] == "submitted" and response[
                    "submitted_at"
                ].endswith("Z"), response
                assert (
                    response["symbol"] == "AAPL.US"
                    and response["exchange_order_id"] == "12345"
                )
                assert (
                    trade.submit_order.call_args.kwargs["client_request_id"]
                    == response["order_id"]
                )
                retry = await client.post("orders/", json=payload)
                assert (
                    retry.status_code == 201
                    and retry.json()["order_id"] == response["order_id"]
                )
                assert trade.submit_order.call_count == 1
                duplicate = await client.post(
                    "orders/", json={**payload, "quantity": 1}
                )
                assert duplicate.status_code == 409
                assert trade.submit_order.call_count == 1

                reference = response["order_id"]
                when = datetime(2026, 11, 27, 15, 30, tzinfo=timezone.utc)
                detail = Data(
                    remark=reference,
                    order_id="12345",
                    symbol="AAPL.US",
                    side=sdk.OrderSide.Buy,
                    executed_quantity=Decimal(1),
                    status=sdk.OrderStatus.PartialFilled,
                    updated_at=when,
                    submitted_at=when,
                    charge_detail=None,
                )
                trade.order_detail.return_value = detail
                fill = Data(
                    order_id="12345",
                    trade_id="128",
                    price=Decimal(99),
                    quantity=Decimal(1),
                    trade_done_at=when,
                )
                trade.today_executions.return_value = [fill]
                async with sessions() as db:
                    order = await db.scalar(
                        select(Order).where(Order.order_id == UUID(reference))
                    )
                    await reconcile_order(db, store, broker(), order)
                    await reconcile_order(db, store, broker(), order)
                    assert order.status == OrderStatus.PARTIALLY_FILLED
                    assert order.filled_quantity == 1
                    assert (await db.scalar(select(Trade))).executed_at == when
                # 切换市场通道后，仍向原券商撤单；提交撤单不提前写终态。
                await client.put("broker-config/selected/US", json={"broker": "tiger"})
                cancelled = await client.post(
                    f"orders/{reference}/cancel", json={"order_id": reference}
                )
                assert cancelled.json()["status"] == "partially_filled", cancelled.text
                trade.cancel_order.assert_called_once_with("12345")
                detail.status = sdk.OrderStatus.PartialWithdrawal
                async with sessions() as db:
                    order = await db.scalar(
                        select(Order).where(Order.order_id == UUID(reference))
                    )
                    await reconcile_order(db, store, broker(), order)
                    assert (
                        order.status == OrderStatus.CANCELLED
                        and order.average_price == 99
                    )
                    assert order.cancelled_at == when
                    assert await db.scalar(select(func.count(Trade.id))) == 1

                # 受理后 HTTP 回执丢失，重启后从历史委托及成交找回。
                await client.put(
                    "broker-config/selected/US", json={"broker": "longbridge"}
                )
                trade.submit_order.side_effect = TimeoutError()
                payload["client_order_id"] = uuid4().hex
                pending = (await client.post("orders/", json=payload)).json()
                assert (
                    pending["status"] == "submitted"
                    and pending["exchange_order_id"] is None
                ), pending
                trade.today_orders.return_value = []
                detail.remark = pending["order_id"]
                detail.order_id = "999"
                detail.status = sdk.OrderStatus.Filled
                detail.executed_quantity = Decimal(2)
                trade.history_orders.return_value = [detail]
                trade.today_executions.return_value = []
                trade.history_executions.return_value = [
                    Data(
                        order_id="999",
                        trade_id="235",
                        price=Decimal(101),
                        quantity=2,
                        trade_done_at=when,
                    )
                ]
                async with sessions() as db:
                    order = await db.scalar(
                        select(Order).where(Order.order_id == UUID(detail.remark))
                    )
                    await reconcile_order(db, store, broker(), order)
                    assert (
                        order.status == OrderStatus.FILLED
                        and order.exchange_order_id == "999"
                    )
                    assert order.filled_quantity == 2 and order.filled_at == when
                assert trade.submit_order.call_count == 2
        finally:
            await engine.dispose()
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()

    asyncio.run(scenario())
