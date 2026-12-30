"""Tests for the AssetFeed sentiment plugin. All API responses are mocked."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from trade_agent.plugin_loader import PluginLoader
from trade_agent.plugins.sentiment import assetfeed

BUILTIN = Path(__file__).parent.parent / "trade_agent" / "plugins"


def _day(days_ago: int) -> str:
    return (datetime.now(UTC).date() - timedelta(days=days_ago)).isoformat()


def _series(values: list, last_days_ago: int = 2) -> list[dict]:
    """Seven daily points, by default ending the day before yesterday."""
    first = last_days_ago + len(values) - 1
    return [{"date": _day(first - i), "value": v} for i, v in enumerate(values)]


class FakeAPI:
    def __init__(self):
        self.index = _series([40, 42, 45, 50, 55, 60, 65])
        self.mentions = _series([100, 110, 120, 130, 140, 150, 160])
        self.coins = [
            {"symbol": "BTC", "name": "Bitcoin"}
        ]
        self.status = 200
        self.calls: list[tuple[str, dict, dict]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        endpoint = url.rsplit("/", 1)[-1]
        self.calls.append((endpoint, params, headers))
        if endpoint == "search_cryptos":
            data = self.coins
        else:
            series = self.index if params["kind"] == "index" else self.mentions
            data = {"asset": {"name": "Bitcoin"}, "series": series}
        return httpx.Response(
            self.status,
            json={"success": self.status == 200, "data": data},
            request=httpx.Request("GET", url),
        )


@pytest.fixture
def api(monkeypatch):
    fake = FakeAPI()
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")
    monkeypatch.setattr(assetfeed.httpx, "get", fake.get)
    return fake


def test_reports_latest_day_of_a_seven_day_window(api):
    result = assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT")

    assert result.symbol == "BTCUSDT"
    assert result.score == pytest.approx(0.3)  # index 65 on a 0-100 scale
    assert result.sources == ["assetfeed"]
    assert _day(2) in result.summary
    assert "160 posts" in result.summary
    assert "65 of 100" in result.summary
    assert [c[0] for c in api.calls] == [
        "search_cryptos",
        "get_chart_data",
        "get_chart_data",
    ]
    assert [c[1]["days"] for c in api.calls[1:]] == [7, 7]
    assert api.calls[0][2] == {"Authorization": "Bearer test-key"}


def test_null_days_are_skipped_not_read_as_zero(api):
    api.index = _series([40, 42, 45, None, 55, 60, None])

    result = assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT")

    assert result.score == pytest.approx(0.2)  # index 60, one day earlier
    assert _day(3) in result.summary
    assert "150 posts" in result.summary


def test_no_index_value_in_the_window_gives_no_sentiment(api):
    api.index = _series([None] * 7)

    assert assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT") is None


def test_missing_mention_count_is_left_out(api):
    api.mentions = _series([100, 110, 120, 130, 140, 150, None])

    result = assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT")

    assert "posts" not in result.summary
    assert "65 of 100" in result.summary


def test_unfinished_current_day_is_ignored(api):
    api.index = _series([40, 42, 45, 50, 55, 60, 99], last_days_ago=0)

    result = assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT")

    assert result.score == pytest.approx(0.2)


def test_without_a_key_nothing_is_requested(api, monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY")

    assert assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT") is None
    assert api.calls == []


def test_result_is_cached_between_agent_cycles(api):
    plugin = assetfeed.AssetFeedSentiment()

    first = plugin.get_sentiment("BTCUSDT")
    second = plugin.get_sentiment("BTCUSDT")

    assert first == second
    assert len(api.calls) == 3


def test_failed_request_is_retried_only_after_an_hour(api, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(assetfeed.time, "time", lambda: clock[0])
    api.status = 429
    plugin = assetfeed.AssetFeedSentiment()

    assert plugin.get_sentiment("BTCUSDT") is None
    assert plugin.get_sentiment("BTCUSDT") is None
    assert len(api.calls) == 1

    api.status = 200
    clock[0] += 3601
    assert plugin.get_sentiment("BTCUSDT") is not None


def test_symbol_without_an_exact_coin_match_is_skipped(api):
    api.coins = [
        {"symbol": "WBTC", "name": "Wrapped Bitcoin"}
    ]

    assert assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT") is None
    assert [c[0] for c in api.calls] == ["search_cryptos"]


def test_configured_identifier_skips_the_search(api):
    plugin = assetfeed.AssetFeedSentiment()
    plugin.init({"assetfeed": {"identifiers": {"btc": "bitcoin"}}})

    assert plugin.get_sentiment("BTCUSDT") is not None
    assert [c[0] for c in api.calls] == ["get_chart_data", "get_chart_data"]


@pytest.mark.parametrize(
    "symbol", ["BTCUSDT", "BTC/USDT", "BTC/USDT:USDT", "BTCUSD", "btcusdc"]
)
def test_quote_currency_is_stripped_from_the_symbol(api, symbol):
    assetfeed.AssetFeedSentiment().get_sentiment(symbol)

    assert api.calls[0][1] == {"query": "BTC"}


def test_loader_finds_the_plugin():
    loader = PluginLoader(BUILTIN)

    assert "assetfeed" in loader.get_available("sentiment")
    # The shipped config has a sentiment section written for rss_llm.
    loader.load(
        "sentiment", "assetfeed", {"enabled": True, "feeds": [], "cache_hours": 2}
    )


@pytest.mark.parametrize(
    "status, expected",
    [
        (401, "rejected the key"),
        (403, "does not allow 7 days of history"),
        (402, "request limit of the key is reached"),
        (429, "request limit of the key is reached"),
    ],
)
def test_key_and_limit_errors_are_explained(api, caplog, status, expected):
    api.status = status

    assert assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT") is None
    assert expected in caplog.text


def test_days_can_be_raised(api, monkeypatch):
    monkeypatch.setenv("ASSETFEED_DAYS", "30")

    assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT")

    assert [c[1]["days"] for c in api.calls[1:]] == [30, 30]


def test_unsupported_days_requests_nothing(api, caplog, monkeypatch):
    monkeypatch.setenv("ASSETFEED_DAYS", "10")

    assert assetfeed.AssetFeedSentiment().get_sentiment("BTCUSDT") is None
    assert "ASSETFEED_DAYS must be one of 3, 7, 14" in caplog.text
    assert api.calls == []
