"""Orders still go out when PaperTrade's Kafka feed carries no ceiling, floor or reference price (seen from 21/12/2026)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
import pytest

import papertrade.calibrum.quotes as quotes_module
import papertrade.calibrum.runner as runner_module
from papertrade.calibrum.execution import NO_BAND, NO_QUOTE, Account, Order, Quote, plan

BARE = Quote(bid=1712.1, ask=1712.4, ceiling=None, floor=None)
MORNING = pd.Timestamp("2026-12-22 10:15:03")
AUCTION = pd.Timestamp("2026-12-22 14:31:02")
SYMBOL = "HNXDS:VN30F2701"


def order_for(signal, account, quote, now):
    return plan(signal, 10, account, quote, now, lambda side, price: 99)


def test_continuous_orders_need_no_band_and_the_auction_does() -> None:
    short, flat = Account(-10, 73e6, 0), Account(0, 500e6, 0)
    assert order_for(1, short, BARE, MORNING) == Order("BUY", 10, 1712.7, "close")
    assert order_for(-1, flat, BARE, MORNING) == Order("SELL", 10, 1711.8, "open")
    assert order_for(1, short, BARE, AUCTION) is None
    assert order_for(1, short, Quote(1712.1, 1712.4, 1830.0, 1590.0), AUCTION) == Order("BUY", 10, 1830.0, "close")


def kafka(monkeypatch, fetch, hour=10, **limits):
    clock = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(quotes_module, "time", SimpleNamespace(time=lambda: clock.t, monotonic=lambda: clock.t))
    monkeypatch.setattr(quotes_module, "datetime", SimpleNamespace(now=lambda tz: pd.Timestamp(f"2026-12-22 {hour:02d}:00")))
    feed = quotes_module.KafkaQuotes.__new__(quotes_module.KafkaQuotes)
    snapshot = SimpleNamespace(**{"bid_price_1": 1712.1, "ask_price_1": 1712.4, "ceiling_price": None, "floor_price": None, **limits})
    feed.client = SimpleNamespace(query=lambda symbol: snapshot)
    feed.received, feed.fetch_band, feed.bands, feed.band_tried = {SYMBOL: 1e9}, fetch, {}, float("-inf")
    return feed, clock


def test_missing_limits_come_from_the_board_once_a_day(monkeypatch) -> None:
    calls = []
    feed, _ = kafka(monkeypatch, lambda symbol: calls.append(symbol) or (1830.0, 1590.0))
    assert feed.quote(SYMBOL) == feed.quote(SYMBOL) == Quote(1712.1, 1712.4, 1830.0, 1590.0)
    assert calls == [SYMBOL]
    feed, _ = kafka(monkeypatch, lambda symbol: pytest.fail("not needed"), ceiling_price=1829.0, floor_price=1591.0)
    assert feed.quote(SYMBOL) == Quote(1712.1, 1712.4, 1829.0, 1591.0)
    feed, _ = kafka(monkeypatch, lambda symbol: pytest.fail("yesterday's limits"), hour=8)
    assert feed.quote(SYMBOL) == BARE


def test_a_failing_board_leaves_the_quote_usable_and_is_retried_each_minute(monkeypatch) -> None:
    calls = []

    def fail(symbol):
        calls.append(symbol)
        raise OSError("down")

    feed, clock = kafka(monkeypatch, fail)
    assert feed.quote(SYMBOL) == feed.quote(SYMBOL) == BARE and len(calls) == 1
    clock.t += 61
    assert feed.quote(SYMBOL) == BARE and len(calls) == 2
    feed, _ = kafka(monkeypatch, lambda symbol: (1500.0, 1300.0))  # limits that do not hold the price
    assert feed.quote(SYMBOL) == BARE


def test_exchange_codes() -> None:
    assert quotes_module.exchange_code(SYMBOL) == "41I1H1000"
    assert quotes_module.exchange_code("HNXDS:VN30F2611") == "41I1GB000"


class Broker:
    symbol = SYMBOL

    def __init__(self) -> None:
        self.position, self.sent, self.status = -10, [], "Rejected"

    account = lambda self: Account(self.position, 73e6, 0)  # noqa: E731
    logged_on = lambda self: True  # noqa: E731
    max_placeable = lambda self, side, price: 11  # noqa: E731
    wait = lambda self, cl_ord_id, timeout: self.status  # noqa: E731
    filled = lambda self, cl_ord_id: 0  # noqa: E731
    reject_text = lambda self, cl_ord_id: "ceiling/floor price band is unavailable"  # noqa: E731

    def place(self, order):
        self.sent.append(order)
        return f"id{len(self.sent)}"


def build(tmp_path, monkeypatch, quote):
    clock = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(runner_module.time, "time", lambda: clock.t)
    feed = SimpleNamespace(age_seconds=lambda series, now: 4.0, books={})
    quotes = SimpleNamespace(value=quote, follow=lambda symbol: None)
    quotes.quote = lambda symbol: quotes.value
    broker = Broker()
    runner = runner_module.Runner("active", 10, tmp_path, broker, quotes, feed=feed)
    runner.targets = SimpleNamespace(contract="VN30F2701", vote=1, signal=1)
    return runner, broker, quotes, clock


def test_a_stuck_short_is_closed_without_a_band_and_a_reject_backs_off(tmp_path, monkeypatch) -> None:
    runner, broker, _, clock = build(tmp_path, monkeypatch, BARE)
    runner.trade(MORNING)
    assert broker.sent == [Order("BUY", 10, 1712.7, "close")]
    runner.trade(MORNING)  # rejected
    clock.t += 10
    runner.trade(MORNING)
    assert len(broker.sent) == 1
    clock.t += 21
    runner.trade(MORNING)
    assert len(broker.sent) == 2


def test_a_lasting_quote_problem_is_reported_once_and_cleared(tmp_path, monkeypatch) -> None:
    runner, broker, quotes, clock = build(tmp_path, monkeypatch, None)
    runner.trade(MORNING)
    assert runner.blocked_by is None  # the first quote takes a moment
    for _ in range(3):
        clock.t += 11
        runner.trade(MORNING)
    assert runner.blocked_by == NO_QUOTE and broker.sent == []
    quotes.value = BARE
    runner.trade(AUCTION)
    clock.t += 11
    runner.trade(AUCTION)
    assert runner.blocked_by == NO_BAND and broker.sent == []
    runner.trade(MORNING)
    assert runner.blocked_by is None and len(broker.sent) == 1
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert [e["reason"] for e in events if e["event"] == "blocked"] == [NO_QUOTE, NO_BAND]
