"""PAPER ladder-consistency watcher (app.services.ladder_watch). Never places an order.

Runs on the WEB box as tau-ladder-watch.service, restarted by its timer; each run lasts at most
TAU_LADDER_RUN_S (4h) so a deploy's new code is picked up. Every POLL_S seconds it reads the public top
of book (price and size) of every open market in TAU_LADDER_SERIES through GET /markets?series_ticker=
(paged, MIN_GAP_S between calls, ~0.2 req/s on average), finds the breaks, and tracks them across
snapshots. Closed episodes go to s3://<datalake>/research-watch/ladder-watch/episodes/date=D/<run>_<HH>.json
every hour, and latest.json carries the run's totals.

Rule fixed in advance (2026-12-06): judged once after 7 full days of data. Executable episodes (seen on
two snapshots in a row, valued at the smaller net of the first two looks, 3 contracts, after taker
fees) must average >= $1.00/day outside live games (more than 3h before the leg's expected expiration).
Pass -> a live execution test goes to Todd as a decision. Fail -> the family goes on the desk DEAD list.

    python -m app.ladder_watch_run
    python -m app.ladder_watch_run --run-s 300 --no-s3      # smoke test
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from app.services import ladder_watch as lw
from data_pipeline.common import api_get, fetch_open_markets
from data_pipeline.kalshi_fees import taker_fee_dollars

BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
PREFIX = "research-watch/ladder-watch"
DEFAULT_SERIES = ("KXNCAAFSPREAD,KXNCAAFGAME,KXNCAAFTOTAL,KXNCAAMBSPREAD,KXNCAAMBGAME,KXNCAAMBTOTAL,"
                  "KXNCAAWBSPREAD,KXNCAAWBGAME,KXNCAAWBTOTAL,KXNBASPREAD,KXNBAGAME,KXNBATOTAL,KXNFLRECYDS,"
                  "KXHYPED,KXYTVIEWSHIGH")
SERIES = [s.strip() for s in os.getenv("TAU_LADDER_SERIES", DEFAULT_SERIES).split(",") if s.strip()]
POLL_S = float(os.getenv("TAU_LADDER_POLL_S", "120"))
RUN_S = float(os.getenv("TAU_LADDER_RUN_S", str(4 * 3600)))
MIN_GAP_S = 0.5
MAX_PAGES = 5


class Watch:
    def __init__(self, series: List[str], get: Callable = api_get, now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, log=print) -> None:
        self.series, self.get, self.now, self.sleep, self.log = series, get, now, sleep, log
        self.tracker = lw.Tracker()
        self.closed: List[Dict] = []
        self.polls = 0
        self.markets_seen = 0
        self.errors = 0
        self._last = 0.0

    def _get(self, path: str, params: Optional[Dict] = None) -> Dict:
        wait = MIN_GAP_S - (self.now() - self._last)
        if wait > 0:
            self.sleep(wait)
        self._last = self.now()
        try:
            return self.get(path, params) or {}
        except RuntimeError as e:
            self.errors += 1
            self.log("GET %s failed: %s" % (path, str(e)[:200]))
            return {}

    def snapshot(self) -> List[Dict]:
        rows: List[Dict] = []
        for s in self.series:
            rows.extend(fetch_open_markets(s, get=self._get, max_pages=MAX_PAGES))
        return rows

    def poll(self) -> List[Dict]:
        rows = self.snapshot()
        ts = self.now()
        found = lw.breaks(rows, taker_fee_dollars)
        self.closed.extend(self.tracker.update(found, ts))
        self.polls += 1
        self.markets_seen = len(rows)
        return found


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-s", type=float, default=RUN_S)
    ap.add_argument("--no-s3", action="store_true")
    a = ap.parse_args(argv)
    put = None
    if not a.no_s3:
        import boto3
        s3 = boto3.client("s3")
        put = lambda k, o: s3.put_object(Bucket=BUCKET, Key=k, Body=json.dumps(o, default=str).encode(),  # noqa: E731
                                         ContentType="application/json")
    log = lambda *x: print(time.strftime("%H:%M:%S"), "[ladder-watch]", *x, flush=True)  # noqa: E731
    w = Watch(SERIES, log=log)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    start = time.time()
    hour = time.gmtime().tm_hour

    def flush(final: bool = False) -> None:
        eps = w.closed + (w.tracker.flush(time.time()) if final else [])
        w.closed = []
        d = datetime.now(timezone.utc)
        if eps and put:
            put("%s/episodes/date=%s/%s_%02d.json" % (PREFIX, d.strftime("%Y-%m-%d"), run_id, d.hour), eps)
        summary = dict(generated_at=d.strftime("%Y-%m-%dT%H:%M:%SZ"), run=run_id, polls=w.polls, markets=w.markets_seen,
                       errors=w.errors, series=SERIES, flushed=lw.summarize(eps), open=len(w.tracker.open))
        if put:
            put(PREFIX + "/latest.json", summary)
        log("flush", {k: v for k, v in summary.items() if k != "series"})

    log("watching %d series every %.0fs" % (len(SERIES), POLL_S))
    while not stop["now"] and time.time() - start < a.run_s:
        t0 = time.time()
        try:
            found = w.poll()
            if w.polls % 10 == 1:
                log("poll %d: %d markets, %d breaks, %d open" % (w.polls, w.markets_seen, len(found), len(w.tracker.open)))
        except Exception as e:  # noqa: BLE001 - a bad snapshot is logged and skipped, the watcher keeps going
            w.errors += 1
            log("poll failed: %r" % e)
        if time.gmtime().tm_hour != hour:
            hour = time.gmtime().tm_hour
            flush()
        time.sleep(max(0.0, POLL_S - (time.time() - t0)))
    flush(final=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
