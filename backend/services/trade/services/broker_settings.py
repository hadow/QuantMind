"""按市场读取交易 Redis 中的券商选择与配置。"""

import json
import logging

from backend.services.trade_shared.redis_client import RedisClient

logger = logging.getLogger(__name__)
_CONFIG_KEY = "broker:config:{broker}"
MARKET_BROKERS: dict[str, list[str]] = {
    "CN": ["qmt_exec", "tdx"],
    "HK": ["futu", "tiger"],
    "US": ["longbridge", "tiger", "futu"],
    "FUTURES": [],
    "CRYPTO": [],
}

_SELECTED_KEY = "broker:selected:{market}"


def selected_broker(redis, market: str) -> str:
    client = getattr(redis, "client", None)
    try:
        selected = client.get(_SELECTED_KEY.format(market=market)) if client else None
    except Exception:
        if market == "US":
            raise ValueError("暂时无法确认美股券商通道") from None
        return ""
    if selected:
        return selected.decode() if isinstance(selected, bytes) else str(selected)
    return ""


def resolved_broker(redis, market: str) -> str:
    from backend.services.trade_shared.trade_config import settings

    if selected := selected_broker(redis, market):
        return selected
    fallback = settings.REAL_BROKER_TYPE.lower()
    if market == "US" and fallback not in MARKET_BROKERS["US"]:
        return "longbridge"
    return fallback


def read_broker_config(
    redis: RedisClient, broker: str, *, strict: bool = False
) -> dict[str, str]:
    if not redis.client:
        if strict:
            raise ValueError("暂时无法读取券商配置")
        return {}
    try:
        raw = redis.client.get(_CONFIG_KEY.format(broker=broker))
        return json.loads(raw) if raw else {}
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise ValueError("暂时无法读取券商配置") from exc
        logger.warning("读取券商配置失败 broker=%s: %s", broker, exc)
        return {}
