"""Best bid/ask of the traded contract from PaperTrade's Kafka feed, only to price orders.

Signals never read this feed (they come from DNSE). The SDK consumes Kafka on
its own thread and calls back synchronously (REBUILD_NOTES #10); the latest
merged snapshot is read with ``query``.

The feed stopped sending ceiling, floor and reference prices between 18/12 and 21/12/2026. When they
are missing the day's limits come from VPS's public board, read once a day per contract.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib import request

from .execution import Quote

VPS_URL = "https://bgapidatafeed.vps.com.vn/getpsalldatalsnapshot/"
VPS_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://banggia.vps.com.vn/", "Origin": "https://banggia.vps.com.vn"}
BAND_RETRY_S = 60.0
YEAR_CODES = "ABCDEFGHJKLMNPQRSTVW"  # KRX year letters from 2020 (G = 2026)
ICT = timezone(timedelta(hours=7))


def exchange_code(symbol: str) -> str:
    """HNXDS:VN30F2701 -> 41I1H1000."""
    yymm = symbol.rsplit("F", 1)[1]
    return f"41I1{YEAR_CODES[int(yymm[:2]) - 20]}{'123456789ABC'[int(yymm[2:]) - 1]}000"


def vps_band(symbol: str) -> tuple[float, float]:
    """(ceiling, floor) of the day."""
    code = exchange_code(symbol)
    with request.urlopen(request.Request(VPS_URL + code, headers=VPS_HEADERS), timeout=5) as response:
        row = next(row for row in json.loads(response.read()) if row["sym"] == code)
    return float(row["c"]), float(row["f"])


class KafkaQuotes:
    def __init__(self, fetch_band: Callable[[str], tuple[float, float]] = vps_band) -> None:
        from paperbroker.market_data import KafkaMarketDataClient

        self.client = KafkaMarketDataClient(
            bootstrap_servers=os.environ["PAPERBROKER_KAFKA_BOOTSTRAP_SERVERS"],
            username=os.environ["PAPERBROKER_KAFKA_USERNAME"],
            password=os.environ["PAPERBROKER_KAFKA_PASSWORD"],
            env_id=os.environ["PAPERBROKER_ENV_ID"],
            auto_offset_reset="latest",
            merge_updates=True,
        )
        self.symbols: set[str] = set()
        self.received: dict[str, float] = {}
        self.started = False
        self.fetch_band = fetch_band
        self.bands: dict[tuple[str, str], tuple[float, float]] = {}  # (symbol, day) -> (ceiling, floor)
        self.band_tried = float("-inf")

    def _on_quote(self, instrument: str, quote: Any) -> None:
        self.received[instrument] = time.time()

    def follow(self, symbol: str) -> None:
        """Subscribe to ``symbol`` (once) and start the consumer on first use."""
        if symbol in self.symbols:
            return
        asyncio.run(self.client.subscribe(symbol, self._on_quote))
        self.symbols.add(symbol)
        if not self.started:
            asyncio.run(self.client.start())
            self.started = True

    def quote(self, symbol: str, max_age_s: float = 30.0) -> Quote | None:
        snapshot = self.client.query(symbol)
        if snapshot is None or time.time() - self.received.get(symbol, 0.0) > max_age_s:
            return None
        bid, ask = snapshot.bid_price_1, snapshot.ask_price_1
        ceiling, floor = snapshot.ceiling_price, snapshot.floor_price
        if not (bid and ask):
            return None
        if not (ceiling and floor):
            ceiling, floor = self.band(symbol, (float(bid) + float(ask)) / 2)
        return Quote(bid=float(bid), ask=float(ask), ceiling=float(ceiling) if ceiling else None,
                     floor=float(floor) if floor else None)

    def band(self, symbol: str, mid: float) -> tuple[float | None, float | None]:
        """The day's limits from the board; (None, None) if it fails or its limits do not hold the market price."""
        now = datetime.now(ICT)
        key = (symbol, now.date().isoformat())
        if key not in self.bands:
            # Before the open the board may still show the previous session's limits.
            if now.hour < 9 or time.monotonic() - self.band_tried < BAND_RETRY_S:
                return None, None
            self.band_tried = time.monotonic()
            try:
                ceiling, floor = self.fetch_band(symbol)
            except Exception as exc:  # orders in continuous trading do not need it
                print(f"price limits unavailable: {type(exc).__name__}: {exc}", flush=True)
                return None, None
            if not 0 < floor <= mid <= ceiling:
                print(f"price limits rejected: {floor}-{ceiling} around {mid}", flush=True)
                return None, None
            self.bands[key] = (ceiling, floor)
        return self.bands[key]

    def age_seconds(self, symbol: str) -> float | None:
        stamp = self.received.get(symbol)
        return None if stamp is None else time.time() - stamp

    def stop(self) -> None:
        if self.started:
            asyncio.run(self.client.stop())
