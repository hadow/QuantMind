"""美股模型信号与长桥专用自选分组。"""

from sqlalchemy import text

from backend.services.trade.services.broker_settings import (
    read_broker_config,
    resolved_broker,
)
from backend.services.trade.services.longbridge_broker import LongbridgeBroker
from backend.shared.stock_utils import StockCodeUtil


def latest_signals(db, tenant_id: str, user_id: str, radar: bool = False) -> list[dict]:
    # 完整脚本推理才有 feature_runs 记录，单股补推不应替换整组选股。
    rows = db.execute(
        text("""
        WITH eligible AS NOT MATERIALIZED (
            SELECT run_id, symbol, trade_date, fusion_score, signal_side, created_at
            FROM engine_signal_scores s
            WHERE tenant_id = :tenant AND user_id = :uid
              AND symbol ~* '^[A-Z]{1,6}([.-][A-Z])?([.]US)?$'
              AND symbol !~* 'USD[TC]$'
              AND (s.model_version IS DISTINCT FROM 'inference_script' OR EXISTS (
                  SELECT 1 FROM engine_feature_runs f
                  WHERE f.run_id = s.run_id AND f.tenant_id = s.tenant_id
                    AND f.user_id = s.user_id AND f.status = 'signal_ready'
              ))
        ), ranked AS (
            SELECT *, row_number() OVER (
                PARTITION BY upper(signal_side)
                ORDER BY CASE WHEN upper(signal_side) = 'SELL' THEN -fusion_score ELSE fusion_score END
                         DESC NULLS LAST, symbol
            ) AS side_rank
            FROM eligible WHERE run_id = (
                SELECT run_id FROM eligible ORDER BY trade_date DESC, created_at DESC, run_id DESC LIMIT 1
            )
        )
        SELECT run_id, symbol, trade_date, fusion_score, upper(signal_side) AS signal_side
        FROM ranked
        WHERE NOT :radar OR (upper(signal_side) IN ('BUY', 'SELL') AND side_rank <= 20)
        ORDER BY fusion_score DESC NULLS LAST, symbol LIMIT :limit
    """),
        {
            "tenant": tenant_id,
            "uid": str(user_id),
            "radar": radar,
            "limit": 40 if radar else 20,
        },
    ).mappings()
    return [{**r, "symbol": StockCodeUtil.to_us_suffix(r["symbol"])} for r in rows]


def _locked_signals(db, tenant_id, user_id, run_id=None) -> list[dict]:
    # 串行化同名分组的查找与创建；较老的推理任务也只能发布最新批次。
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('quantmind.longbridge.watchlist'))")
    )
    rows = latest_signals(db, tenant_id, user_id)
    if run_id and (not rows or rows[0]["run_id"] != run_id):
        return []
    return rows


async def sync_signals(db, broker, tenant_id, user_id) -> list[dict]:
    broker.verify_owner(user_id, tenant_id)
    rows = await db.run_sync(_locked_signals, tenant_id, user_id)
    await broker.read(broker.replace_watchlist, [r["symbol"] for r in rows])
    return rows


def publish_us_run(db, tenant_id, user_id, run_id):
    from backend.services.trade_shared.redis_client import get_redis
    from backend.shared.notification_publisher import publish_notification

    redis = get_redis()
    values = read_broker_config(redis, "longbridge")
    if (
        values.get("sync_watchlist") != "true"
        or (values.get("owner_tenant"), values.get("owner_user"))
        != (tenant_id, user_id)
        or resolved_broker(redis, "US") != "longbridge"
    ):
        return
    rows = _locked_signals(db, tenant_id, user_id, run_id)
    if rows:
        paper = values.get("region") != "US" and bool(values.get("paper_token"))
        broker = LongbridgeBroker(paper=paper, values=values)
        broker.replace_watchlist([r["symbol"] for r in rows])
        db.commit()
        publish_notification(
            user_id=user_id,
            tenant_id=tenant_id,
            title="美股选股信号已更新",
            content=f"{rows[0]['trade_date']} · {len(rows)} 只标的已同步至长桥 QuantMind US 自选分组",
            type="trading",
            level="info",
            action_url="/trading",
            market="US",
        )
