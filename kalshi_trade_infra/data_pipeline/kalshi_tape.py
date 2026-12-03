"""Full Kalshi trade tape to S3 for the prop desk scan (app.desk_run). Public endpoints only, no keys.

Every day it pulls yesterday's global trade prints (/markets/trades, min_ts/max_ts, one file per UTC
hour), then the metadata and result of every market that printed, and refreshes the results of
earlier tape days whose markets had not settled yet. Runs on the COLLECTOR box: its own IP, so the
~15k requests a day never compete with the live mention pilot's rate limit on the web box.

    s3://<datalake>/research-watch/desk/tape/date=YYYY-MM-DD/HH.json.gz     {"rows": [[ticker, ms, yes_price, count, taker_yes]], "skipped": {...}, "pages": n}
    s3://<datalake>/research-watch/desk/markets/date=YYYY-MM-DD.json.gz     {ticker: {event_ticker, result, close_time, expected_expiration_time, ...}}
    s3://<datalake>/research-watch/desk/series.json.gz                      /series (category per series)

    python -m data_pipeline.kalshi_tape                         # yesterday + result refresh
    python -m data_pipeline.kalshi_tape --days 2026-10-01:2026-11-30 --rate 12 --newest-first   # backfill (skips done hours)

Skipped (counted, not stored): the high-frequency crypto ladders (our tick recorders cover BTC) and
KXMVE parlays (millions of prints, priced at about the product of their legs, 2026-11-11 tape study).
Days before Kalshi's historical cutoff come from /historical/trades and /historical/markets.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import random
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

import requests

BASE = os.getenv("KALSHI_BASE_URL", "https://api.elections.kalshi.com/trade-api/v2")
BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
PREFIX = "research-watch/desk"
SKIP = ("KXMVE", "KXBTC15M-", "KXBTCD-", "KXBTC-", "KXETH15M-", "KXETHD-", "KXETH-", "KXSOL15M-", "KXXRP15M-",
        "KXDOGE15M-", "KXBNB15M-", "KXHYPE15M-", "KXNEAR15M-", "KXSOLD-", "KXXRPD-")
KEEP = ("ticker", "event_ticker", "result", "status", "close_time", "open_time", "expected_expiration_time",
        "settlement_value_dollars", "settlement_value", "yes_sub_title", "title", "market_type", "strike_type",
        "floor_strike", "cap_strike", "can_close_early")
REFRESH_AGES = (1, 2, 3, 5, 7, 10, 14, 21, 30, 45, 60)  # tape days (days ago) whose unsettled results are re-read
SETTLED = ("settled", "finalized", "determined")
PAUSE_429_S = float(os.getenv("TAU_TAPE_429_PAUSE_S", "5"))


class Client:
    """Rate-limited public GETs with 429/5xx backoff, shared by worker threads."""

    def __init__(self, rate: float):
        self.gap = 1.0 / max(rate, 0.1)
        self.lock = threading.Lock()
        self.next = 0.0
        self.s = requests.Session()
        self.calls = 0
        self.throttled = 0

    def get(self, path: str, params: Optional[Dict] = None) -> Dict:
        for attempt in range(10):
            with self.lock:
                now = time.time()
                wait = self.next - now
                self.next = max(now, self.next) + self.gap
                self.calls += 1
            if wait > 0:
                time.sleep(wait)
            try:
                r = self.s.get(BASE + path, params=params, timeout=30)
            except requests.RequestException:
                time.sleep(2 + 2 * attempt)
                continue
            if r.status_code == 429:
                # pause EVERY thread, not just this one: the collector box shares its IP with the
                # BTC recorders and feature builders, which must win (2026-12-03: 429s in feature-1m)
                with self.lock:
                    self.throttled += 1
                    self.next = max(self.next, time.time() + PAUSE_429_S * (attempt + 1))
                time.sleep(random.random())
                continue
            if r.status_code >= 500:
                time.sleep(2 + attempt)
                continue
            if r.status_code >= 400:
                return {"_err": r.status_code, "_body": r.text[:300]}
            return r.json()
        return {"_err": "retries"}


def compact(t: Dict) -> Optional[List]:
    """One trade -> [ticker, ms, yes_price, count, taker_yes] (None when a field is missing)."""
    p = t.get("yes_price_dollars")
    if p is None and t.get("yes_price") is not None:
        p = float(t["yes_price"]) / 100.0
    c = t.get("count_fp")
    if c is None:
        c = t.get("count")
    ts = t.get("created_time")
    if p is None or c is None or not ts or not t.get("ticker"):
        return None
    try:
        ms = int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None
    return [t["ticker"], ms, round(float(p), 4), float(c), 1 if t.get("taker_side") == "yes" else 0]


def log(*a) -> None:
    print(time.strftime("%H:%M:%S"), "[tape]", *a, flush=True)


class S3Store:
    """Reads and writes the datalake with the box's credentials."""
    readable = True

    def __init__(self):
        import boto3
        self.s3 = boto3.client("s3", region_name="us-east-1")

    def exists(self, key: str) -> bool:
        try:
            self.s3.head_object(Bucket=BUCKET, Key=key)
            return True
        except Exception:  # noqa: BLE001 - missing (or unreadable) = pull it
            return False

    def put(self, key: str, obj) -> None:
        self.s3.put_object(Bucket=BUCKET, Key=key, Body=gzip.compress(json.dumps(obj, separators=(",", ":")).encode()))

    def read(self, key: str):
        return json.loads(gzip.decompress(self.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()))


class PostStore:
    """Write-only store for a credential-less helper instance: an S3 presigned POST scoped to the
    desk prefix (backfills from a fresh IP). Nothing is readable, so every hour is pulled."""
    readable = False

    def __init__(self, post: Dict):
        self.url, self.fields = post["url"], post["fields"]

    def exists(self, key: str) -> bool:
        return False

    def put(self, key: str, obj) -> None:
        body = gzip.compress(json.dumps(obj, separators=(",", ":")).encode())
        for attempt in range(5):
            r = requests.post(self.url, data=dict(self.fields, key=key), files={"file": (key, body)}, timeout=120)
            if r.status_code < 300:
                return
            time.sleep(2 + 2 * attempt)
        raise RuntimeError("presigned post %s: %s %s" % (key, r.status_code, r.text[:200]))

    def read(self, key: str):
        raise KeyError(key)


def slice_key(day: str, hour: int) -> str:
    return "%s/tape/date=%s/%02d.json.gz" % (PREFIX, day, hour)


def pull_hour(cl: Client, s3, day: str, hour: int, cutoff_ts: Optional[float]):
    """(rows stored, tickers) for one UTC hour; (-1, None) when the file exists, (0, None) on error."""
    key = slice_key(day, hour)
    if s3.exists(key):
        return -1, None
    t0 = int(datetime.fromisoformat(day + "T00:00:00+00:00").timestamp()) + hour * 3600
    path = "/historical/trades" if (cutoff_ts and t0 + 3600 <= cutoff_ts) else "/markets/trades"
    rows: List[List] = []
    skipped: Counter = Counter()
    cursor, pages = None, 0
    while True:
        params = {"limit": 1000, "min_ts": t0, "max_ts": t0 + 3599}
        if cursor:
            params["cursor"] = cursor
        d = cl.get(path, params)
        pages += 1
        if "_err" in d:
            log("ERR", day, hour, path, d)
            return 0, None   # no file: the next run retries this hour
        for t in d.get("trades") or []:
            tk = t.get("ticker") or ""
            if tk.startswith(SKIP):
                skipped[tk.split("-")[0]] += float(t.get("count_fp") or t.get("count") or 0)
                continue
            r = compact(t)
            if r:
                rows.append(r)
        cursor = d.get("cursor")
        if not cursor or not d.get("trades"):
            break
    s3.put(key, {"rows": rows, "skipped": skipped, "pages": pages, "path": path})
    return len(rows), {r[0] for r in rows}


def markets_for(cl: Client, tickers: Iterable[str], threads: int = 4) -> Dict[str, Dict]:
    """Metadata + result per ticker: /markets?tickers= in chunks, /historical/markets for the rest."""
    tl = sorted(set(tickers))
    out: Dict[str, Dict] = {}

    def chunk(c: List[str], path: str) -> List[Dict]:
        d = cl.get(path, {"tickers": ",".join(c), "limit": 1000})
        if "_err" in d:
            return []
        return [{k: m.get(k) for k in KEEP} for m in d.get("markets") or []]

    for path in ("/markets", "/historical/markets"):
        todo = [t for t in tl if t not in out]
        if not todo:
            break
        chunks = [todo[i:i + 40] for i in range(0, len(todo), 40)]
        with ThreadPoolExecutor(threads) as ex:
            for res in ex.map(lambda c: chunk(c, path), chunks):
                for m in res:
                    out[m["ticker"]] = m
    return out


def settled(m: Dict) -> bool:
    return (m.get("result") or "") in ("yes", "no", "scalar") or (m.get("status") or "") in SETTLED and bool(m.get("result"))


def day_tickers(s3, day: str) -> List[str]:
    tick = set()
    for h in range(24):
        try:
            tick.update(r[0] for r in s3.read(slice_key(day, h))["rows"])
        except Exception:  # noqa: BLE001 - a missing hour is retried by the next run
            pass
    return sorted(tick)


def refresh_markets(cl: Client, s3, day: str, tickers: Optional[Iterable[str]] = None) -> Dict:
    """Create or update the day's markets file; only unsettled tickers are re-read. A write-only
    store passes the day's tickers in (it cannot read the hour files back)."""
    key = "%s/markets/date=%s.json.gz" % (PREFIX, day)
    have: Dict[str, Dict] = {}
    if s3.readable and s3.exists(key):
        have = s3.read(key)
    want = sorted(tickers) if tickers is not None and not s3.readable else day_tickers(s3, day)
    todo = [t for t in want if t not in have or not settled(have[t])]
    if not todo:
        return dict(day=day, tickers=len(want), refreshed=0, unsettled=0)
    got = markets_for(cl, todo)
    have.update(got)
    s3.put(key, have)
    uns = sum(1 for t in want if t not in have or not settled(have[t]))
    return dict(day=day, tickers=len(want), refreshed=len(todo), unsettled=uns)


def cutoff(cl: Client) -> Optional[float]:
    d = cl.get("/historical/cutoff")
    for k in ("trades_created_ts", "market_settled_ts"):
        v = d.get(k) if isinstance(d, dict) else None
        if v:
            try:
                return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
    return None


def day_range(spec: str) -> List[str]:
    a, _, b = spec.partition(":")
    d0 = date.fromisoformat(a)
    d1 = date.fromisoformat(b or a)
    return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", help="YYYY-MM-DD[:YYYY-MM-DD]; default yesterday (UTC)")
    ap.add_argument("--rate", type=float, default=float(os.getenv("TAU_TAPE_RATE", "3")))
    ap.add_argument("--threads", type=int, default=int(os.getenv("TAU_TAPE_THREADS", "2")))
    ap.add_argument("--no-refresh", action="store_true")
    ap.add_argument("--newest-first", action="store_true", help="backfill the most recent days first")
    ap.add_argument("--post-json", help="write through this presigned POST (JSON {url, fields}) instead of S3 creds")
    a = ap.parse_args()
    today = datetime.now(timezone.utc).date()
    days = day_range(a.days) if a.days else [(today - timedelta(days=1)).isoformat()]
    if a.newest_first:
        days = days[::-1]
    cl = Client(a.rate)
    s3 = PostStore(json.load(open(a.post_json))) if a.post_json else S3Store()
    cut = cutoff(cl)
    log("start days", days[0], "..", days[-1], "rate", a.rate, "historical cutoff", cut)
    t0 = time.time()
    for day in days:
        jobs = list(range(24))
        with ThreadPoolExecutor(a.threads) as ex:
            res = list(ex.map(lambda h: pull_hour(cl, s3, day, h, cut), jobs))
        n = [r[0] for r in res]
        tick = set().union(*[r[1] for r in res if r[1]])
        log("day", day, "rows", sum(x for x in n if x > 0), "hours pulled", sum(1 for x in n if x >= 0),
            "failed", sum(1 for x in n if x == 0), "calls", cl.calls, "throttled", cl.throttled)
        log("markets", refresh_markets(cl, s3, day, tick))
    if not a.no_refresh:
        for age in REFRESH_AGES:
            d = (today - timedelta(days=age)).isoformat()
            if d in days or not s3.readable or not s3.exists(slice_key(d, 0)):
                continue
            log("refresh", refresh_markets(cl, s3, d))
    ser = cl.get("/series", {})
    if "_err" not in ser:
        s3.put(PREFIX + "/series.json.gz", {s["ticker"]: s.get("category") for s in ser.get("series") or [] if s.get("ticker")})
    log("done in %.0fs, %d calls" % (time.time() - t0, cl.calls))


if __name__ == "__main__":
    main()
