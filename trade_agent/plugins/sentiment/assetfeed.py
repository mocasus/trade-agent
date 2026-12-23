"""AssetFeed sentiment plugin — daily mentions and Sentiment Index, no LLM call.

API reference:
https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=trade-agent
The key is read from the ASSETFEED_API_KEY environment variable.
The values are daily (UTC) and can be a few days old. The last 7 days are read,
ASSETFEED_DAYS changes that.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from trade_agent.interfaces import SentimentInterface
from trade_agent.models import SentimentScore

logger = logging.getLogger("trade-agent.sentiment.assetfeed")

_BASE_URL = "https://api.assetfeed.com/api/v2"
_QUOTES = ("FDUSD", "USDT", "USDC", "TUSD", "BUSD", "USD")
_DAYS = 7
_ALLOWED_DAYS = (3, 7, 14, 30, 90, 180, 365)
_RETRY_SECONDS = 3600


def _base_coin(symbol: str) -> str:
    """BTCUSDT, BTC/USDT and BTC/USDT:USDT all give BTC."""
    base = symbol.upper().split(":")[0].split("/")[0]
    for quote in _QUOTES:
        if base.endswith(quote) and len(base) > len(quote):
            return base[: -len(quote)]
    return base


class AssetFeedSentiment(SentimentInterface):
    def __init__(self):
        self._identifiers: dict[str, str] = {}
        self._refresh_hours: float = 24
        self._cache: dict[str, tuple[float, SentimentScore | None]] = {}
        self._warned_no_key = False

    def init(self, config: dict[str, Any]) -> None:
        cfg = config.get("assetfeed") or {}
        identifiers = cfg.get("identifiers") or {}
        self._identifiers = {coin.upper(): slug for coin, slug in identifiers.items()}
        self._refresh_hours = cfg.get("refresh_hours", 24)

    def get_sentiment(self, symbol: str) -> SentimentScore | None:
        cached = self._cache.get(symbol)
        if cached and time.time() < cached[0]:
            return cached[1]

        key = os.environ.get("ASSETFEED_API_KEY")
        if not key:
            if not self._warned_no_key:
                logger.warning("ASSETFEED_API_KEY is not set, no sentiment")
                self._warned_no_key = True
            return None

        days = os.environ.get("ASSETFEED_DAYS") or str(_DAYS)
        if days not in map(str, _ALLOWED_DAYS):
            logger.warning(
                "ASSETFEED_DAYS must be one of %s",
                ", ".join(map(str, _ALLOWED_DAYS)),
            )
            return None

        try:
            result = self._fetch(symbol, key, int(days))
            ttl = self._refresh_hours * 3600
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if code == 401:
                reason = "AssetFeed rejected the key, check ASSETFEED_API_KEY"
            elif code == 403:
                reason = f"the key does not allow {days} days of history"
            elif code in (402, 429):
                reason = "the request limit of the key is reached"
            else:
                reason = f"HTTP {code}"
            logger.warning("AssetFeed request for %s failed: %s", symbol, reason)
            result, ttl = None, _RETRY_SECONDS
        except (
            httpx.HTTPError,
            ValueError,
            LookupError,
            TypeError,
            AttributeError,
        ) as e:
            logger.warning("AssetFeed request for %s failed: %s", symbol, e)
            result, ttl = None, _RETRY_SECONDS
        self._cache[symbol] = (time.time() + ttl, result)
        return result

    def _fetch(self, symbol: str, key: str, days: int) -> SentimentScore | None:
        coin = _base_coin(symbol)
        asset = self._identifiers.get(coin) or self._find_coin(coin, key)
        if not asset:
            logger.warning("AssetFeed has no coin with the symbol %s", coin)
            return None

        name, index = self._series(asset, "index", key, days)
        if not index:
            return None
        day = max(index)
        value = index[day]
        mentions = self._series(asset, "mentions", key, days)[1].get(day)

        posts = "" if mentions is None else f"{mentions} posts mentioned it, "
        summary = (
            f"AssetFeed data for {name} on {day} (UTC): {posts}"
            f"Sentiment Index {value} of 100 (0 very bearish, 100 very bullish). "
            "Daily figures that can be a few days old: background mood only, "
            "not a trading signal."
        )
        return SentimentScore(
            symbol=symbol,
            score=max(-1.0, min(1.0, (value - 50) / 50)),
            summary=summary,
            sources=["assetfeed"],
        )

    def _find_coin(self, coin: str, key: str) -> str | None:
        """Return the symbol of the best ranked coin whose symbol matches exactly."""
        for found in self._request("search_cryptos", {"query": coin}, key):
            if str(found.get("symbol", "")).upper() == coin:
                return found.get("symbol")
        return None

    def _series(
        self, asset: str, kind: str, key: str, days: int
    ) -> tuple[str, dict[str, Any]]:
        """Return the asset name and its finished days that have a value."""
        data = self._request(
            "get_chart_data",
            {"class": "crypto", "identifier": asset, "kind": kind, "days": days},
            key,
        )
        today = datetime.now(UTC).date().isoformat()
        # A null value means too few posts to tell, so it is dropped, not read as 0.
        values = {
            point["date"]: point["value"]
            for point in data["series"]
            if point["value"] is not None and point["date"] < today
        }
        return data["asset"].get("name") or asset, values

    def _request(self, endpoint: str, params: dict[str, Any], key: str) -> Any:
        resp = httpx.get(
            f"{_BASE_URL}/{endpoint}",
            params=params,
            headers={"Authorization": f"Bearer {key}"},
            timeout=15,
        )
        resp.raise_for_status()
        body = resp.json()
        if not body.get("success"):
            raise ValueError(f"{endpoint} was not successful")
        return body["data"]


def register():
    return {
        "name": "assetfeed",
        "class": AssetFeedSentiment,
        "description": "Daily mentions and Sentiment Index from AssetFeed (no LLM call)",
    }
