"""Settle-source watcher: timed snapshots of the public pages and JSON that Kalshi markets settle on.
Research only: reads public pages without login, never places an order, never touches the account.

Todd allowed the server to read these public sources on 2026-12-06 (decision card). Every fetch is an
unauthenticated GET or POST to a host in HOSTS; anything else is refused in code.

Why: several Kalshi series settle on a public number (Vercel AI gateway shares, OpenRouter token usage,
Rotten Tomatoes scores, Truth Social post counts, YouTube charts). Whether the market lags that number can
only be tested forward, from timestamped snapshots, because the sources revise or overwrite their history.

Sources = DEFAULT_SOURCES, merged by name with s3://<datalake>/research-watch/settle-watch/config.json
({"sources": [{...}]}; an entry with "disabled": true drops a default). The config is re-read every
CONFIG_S, so a new source needs no deploy. A source is
    {"name", "url", "method": "GET"|"POST", "json": body, "every_s": 300,
     "fast_every_s": 60, "fast_utc": ["23:00", "01:15"], "extract": [regex, ...]}
A source may instead be {"name", "kalshi_series": "KXRT", "every_s": 120}: the public top of book (bid, ask,
sizes, last, volume) of every open market of that Kalshi series, through data_pipeline.common, so a forward
test can price the market at the moment the settle source changed.
"url" may hold {today} / {yesterday} (UTC dates, YYYY-MM-DD). With "extract", only the regex matches are
kept (for big HTML pages such as Rotten Tomatoes, where only the embedded score JSON matters).

Output (S3, bucket DATALAKE_BUCKET):
    research-watch/settle-watch/raw/<name>/date=D/<HHMMSS>.json.gz   {ts, url, status, body | matches}
        written only when the content changed since the previous fetch of that source
    research-watch/settle-watch/index/<name>/date=D/<run>_<HH>.json   every fetch: [ts, status, sha1, changed]
    research-watch/settle-watch/latest.json                          run totals

Runs on the WEB box as tau-settle-watch.service; each run lasts at most RUN_S (4h) and its timer starts
the next one 20s later, so a deploy's code is picked up.

    python -m app.settle_watch_run
    python -m app.settle_watch_run --run-s 120 --no-s3      # smoke test, prints what it fetched
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import signal
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
PREFIX = "research-watch/settle-watch"
HOSTS = ("vercel.com", "openrouter.ai", "www.rottentomatoes.com", "truthsocial.com", "rollcall.com",
         "www.rollcall.com", "charts.youtube.com", "www.youtube.com",
         # public keyless scoreboard (Todd 2026-12-11: sports score feed for research only)
         "site.api.espn.com")
RUN_S = float(os.getenv("TAU_SETTLE_WATCH_RUN_S", str(4 * 3600)))
TICK_S = 10.0
CONFIG_S = 900.0
MAX_BODY = 3_000_000
MIN_EVERY_S = 30.0
PAUSE_S = 0.5

_VERCEL = "https://vercel.com/api/ai/v5/gateway-model-leaderboard?groupBy=%s&from={%s}&to={%s}"
_OR = "https://openrouter.ai/api/frontend/v1/public/stats/rankings/"
_DAY_END = ["23:00", "01:15"]
_ESPN = "https://site.api.espn.com/apis/site/v2/sports/%s/scoreboard%s"
_ESPN_LEAGUES = [("nba", ("basketball/nba", "")), ("ncaamb", ("basketball/mens-college-basketball", "?groups=50&limit=400")),
                 ("nhl", ("hockey/nhl", "")), ("nfl", ("football/nfl", "")), ("ncaaf", ("football/college-football", ""))]
_GAME_SERIES = ["KXNBAGAME", "KXNCAAMBGAME", "KXNHLGAME", "KXNFLGAME", "KXNCAAFGAME"]
DEFAULT_SOURCES: List[Dict] = [
    # Vercel AI gateway: lab shares (KX*VREQ/VSPEND daily) and open-weights share (KXOPENSOURCESHARE). The current
    # UTC day is a live partial row; yesterday's row is watched for late changes. Close is 04:59Z / 14:00Z next day.
    dict(name="vercel_chef_today", url=_VERCEL % ("chef", "today", "today"), every_s=300, fast_every_s=60, fast_utc=_DAY_END),
    dict(name="vercel_chef_yday", url=_VERCEL % ("chef", "yesterday", "yesterday"), every_s=900, fast_every_s=120, fast_utc=_DAY_END),
    dict(name="vercel_weight_today", url=_VERCEL % ("weightClass", "today", "today"), every_s=300, fast_every_s=60, fast_utc=_DAY_END),
    dict(name="vercel_weight_yday", url=_VERCEL % ("weightClass", "yesterday", "yesterday"), every_s=900, fast_every_s=120,
         fast_utc=_DAY_END),
    # OpenRouter weekly rankings (KXTOKENUSE, KX*SHARE weekly; weeks close Monday 04:59Z) and the rolling 24h view.
    dict(name="or_model_chart", url=_OR + "model-rankings-chart", every_s=600),
    dict(name="or_author_tokens", url=_OR + "author-market-share", every_s=600),
    dict(name="or_author_requests", url=_OR + "author-market-share?metric=requests", every_s=600),
    dict(name="or_open_closed", url=_OR + "open-closed", every_s=600),
    dict(name="or_models_day", url=_OR + "models?view=day", every_s=600),
    # Truth Social: Trump's public statuses (Mastodon API, no login) for post-count markets.
    dict(name="truth_trump", url="https://truthsocial.com/api/v1/accounts/107780257626128497/statuses?limit=40", every_s=300),
    # Kalshi books of the series these sources settle, at the same cadence (Rotten Tomatoes score ladders).
    dict(name="kalshi_KXRT", kalshi_series="KXRT", every_s=120),
    dict(name="kalshi_KXRTTV", kalshi_series="KXRTTV", every_s=300),
    # Live scores (research only, Todd 2026-12-11): when a game goes final vs when Kalshi game markets reach 97c+.
    *[dict(name="espn_" + k, url=_ESPN % path, every_s=30) for k, path in _ESPN_LEAGUES],
    *[dict(name="kalshi_" + s, kalshi_series=s, every_s=30) for s in _GAME_SERIES],
]
RT_EXTRACT = [r'"criticsScore":\{[^{}]*\}', r'"audienceScore":\{[^{}]*\}']


def allowed(src: Dict) -> bool:
    if src.get("kalshi_series"):
        return bool(re.fullmatch(r"[A-Z0-9]{2,40}", str(src["kalshi_series"])))
    u = urlparse(src.get("url") or "")
    return u.scheme == "https" and u.hostname in HOSTS and (src.get("method") or "GET").upper() in ("GET", "POST")


def merge_sources(defaults: List[Dict], extra: List[Dict]) -> List[Dict]:
    by = {s["name"]: dict(s) for s in defaults}
    for s in extra or []:
        if not isinstance(s, dict) or not s.get("name"):
            continue
        if s.get("disabled"):
            by.pop(s["name"], None)
            continue
        if "url" in s and "www.rottentomatoes.com" in s["url"] and "extract" not in s:
            s = dict(s, extract=RT_EXTRACT)
        by[s["name"]] = dict(by.get(s["name"], {}), **s)
    return [s for s in by.values() if allowed(s)]


def _hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def interval(src: Dict, now: datetime) -> float:
    every = float(src.get("every_s") or 600)
    win = src.get("fast_utc")
    if win and src.get("fast_every_s"):
        a, b, t = _hm(win[0]), _hm(win[1]), now.hour * 60 + now.minute
        if (a <= t < b) if a <= b else (t >= a or t < b):
            every = float(src["fast_every_s"])
    return max(MIN_EVERY_S, every)


def render(url: str, now: datetime) -> str:
    return url.replace("{today}", now.strftime("%Y-%m-%d")).replace(
        "{yesterday}", (now - timedelta(days=1)).strftime("%Y-%m-%d"))


def book_rows(markets: List[Dict]) -> List[List]:
    """[ticker, yes_bid, bid size, yes_ask, ask size, last, volume] per market, sorted (stable for change detection)."""
    from app.services.ladder_watch import quote

    def f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    out = []
    for m in markets:
        b, bs, a, as_ = quote(m)
        last = f(m.get("last_price_dollars"))
        out.append([m.get("ticker"), b, bs, a, as_, last if last is not None else f(m.get("last_price")),
                    f(m.get("volume_fp")) if m.get("volume_fp") is not None else f(m.get("volume"))])
    return sorted(out, key=lambda r: str(r[0]))


def default_kalshi(series: str) -> List[Dict]:
    from data_pipeline.common import fetch_open_markets
    return fetch_open_markets(series, max_pages=5)


def default_fetch(url: str, method: str = "GET", body=None) -> Tuple[Optional[int], str]:
    import requests
    r = requests.request(method, url, json=body, timeout=30,
                         headers={"User-Agent": "Mozilla/5.0 (research-client)", "Accept": "*/*"})
    return r.status_code, r.text


class Watch:
    def __init__(self, sources: List[Dict], fetch: Callable = default_fetch, put: Optional[Callable] = None,
                 now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep, log=print,
                 kalshi: Callable[[str], List[Dict]] = default_kalshi) -> None:
        self.sources, self.fetch, self.put, self.now, self.sleep, self.log = sources, fetch, put, now, sleep, log
        self.kalshi = kalshi
        self.next_at: Dict[str, float] = {}
        self.last_hash: Dict[str, str] = {}
        self.index: Dict[str, List] = {}
        self.stats = dict(fetches=0, ok=0, changed=0, errors=0)

    def set_sources(self, sources: List[Dict]) -> None:
        self.sources = sources

    def due(self) -> List[Dict]:
        t = self.now()
        return [s for s in self.sources if self.next_at.get(s["name"], 0.0) <= t]

    def run_one(self, src: Dict) -> Dict:
        t = self.now()
        dt = datetime.fromtimestamp(t, timezone.utc)
        self.next_at[src["name"]] = t + interval(src, dt)
        self.stats["fetches"] += 1
        if src.get("kalshi_series"):
            try:
                st, rows = 200, book_rows(self.kalshi(src["kalshi_series"]))
            except Exception as e:  # noqa: BLE001 - recorded in the index, the next source runs
                st, rows = None, [repr(e)[:500]]
            return self._record(src, t, dt, dict(ts=round(t, 3), series=src["kalshi_series"], status=st, matches=rows),
                                json.dumps(rows))
        url, method = render(src["url"], dt), (src.get("method") or "GET").upper()
        try:
            st, body = (self.fetch(url, method, src.get("json")) if method == "POST" or src.get("json") is not None
                        else self.fetch(url))
        except Exception as e:  # noqa: BLE001 - recorded in the index, the next source runs
            st, body = None, repr(e)[:500]
        body = (body or "")[:MAX_BODY]
        if st == 200:
            self.stats["ok"] += 1
        else:
            self.stats["errors"] += 1
        rec: Dict = dict(ts=round(t, 3), url=url, status=st)
        if src.get("extract") and st == 200:
            rec["matches"] = [m for rx in src["extract"] for m in re.findall(rx, body)]
            content = json.dumps(rec["matches"])
        else:
            rec["body"] = body
            content = body
        return self._record(src, t, dt, rec, content)

    def _record(self, src: Dict, t: float, dt: datetime, rec: Dict, content: str) -> Dict:
        st = rec["status"]
        if src.get("kalshi_series"):
            self.stats["ok" if st == 200 else "errors"] += 1
        h = hashlib.sha1(("%s|%s" % (st, content)).encode()).hexdigest()[:16]
        changed = h != self.last_hash.get(src["name"])
        self.last_hash[src["name"]] = h
        if changed:
            self.stats["changed"] += 1
            if self.put:
                self.put("%s/raw/%s/date=%s/%s.json.gz" % (PREFIX, src["name"], dt.strftime("%Y-%m-%d"), dt.strftime("%H%M%S")),
                         gzip.compress(json.dumps(rec).encode()))
        self.index.setdefault(src["name"], []).append([round(t, 3), st, h, changed])
        return dict(rec, sha=h, changed=changed)

    def flush_index(self, run_id: str) -> None:
        d = datetime.fromtimestamp(self.now(), timezone.utc)
        for name, rows in self.index.items():
            if rows and self.put:
                self.put("%s/index/%s/date=%s/%s_%02d.json" % (PREFIX, name, d.strftime("%Y-%m-%d"), run_id, d.hour),
                         json.dumps(rows).encode())
        self.index = {}


def load_config(s3) -> List[Dict]:
    try:
        return json.loads(s3.get_object(Bucket=BUCKET, Key=PREFIX + "/config.json")["Body"].read()).get("sources") or []
    except Exception:  # noqa: BLE001 - no config yet: the defaults run
        return []


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-s", type=float, default=RUN_S)
    ap.add_argument("--no-s3", action="store_true")
    a = ap.parse_args(argv)
    log = lambda *x: print(time.strftime("%H:%M:%S"), "[settle-watch]", *x, flush=True)  # noqa: E731
    s3 = put = None
    if not a.no_s3:
        import boto3
        s3 = boto3.client("s3")
        put = lambda k, b: s3.put_object(Bucket=BUCKET, Key=k, Body=b)  # noqa: E731
    w = Watch(merge_sources(DEFAULT_SOURCES, load_config(s3) if s3 else []), put=put, log=log)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    start, cfg_at, hour = time.time(), time.time(), time.gmtime().tm_hour

    def flush() -> None:
        w.flush_index(run_id)
        summary = dict(generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), run=run_id,
                       sources=[s["name"] for s in w.sources], **w.stats)
        if put:
            put(PREFIX + "/latest.json", json.dumps(summary).encode())
        log("flush", w.stats)

    log("watching %d sources" % len(w.sources))
    while not stop["now"] and time.time() - start < a.run_s:
        for src in w.due():
            if stop["now"]:
                break
            r = w.run_one(src)
            if a.no_s3:
                log(src["name"], r["status"], "changed" if r["changed"] else "same", len(r.get("body") or json.dumps(r.get("matches"))))
            time.sleep(PAUSE_S)
        if s3 and time.time() - cfg_at > CONFIG_S:
            cfg_at = time.time()
            w.set_sources(merge_sources(DEFAULT_SOURCES, load_config(s3)))
        if time.gmtime().tm_hour != hour:
            hour = time.gmtime().tm_hour
            flush()
        time.sleep(TICK_S)
    flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
