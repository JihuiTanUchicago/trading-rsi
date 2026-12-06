"""Cross-venue research pulls from Polymarket (keyless, read only), run on request from the WEB box.

Research (Kalshi vs Polymarket lead-lag where Polymarket is the bigger venue: politics, world, economics)
needs Polymarket data that the sandbox cannot reach. This runner does the pulls on the box, driven by
request files, so a new pull needs no deploy:

    s3://<datalake>/research-watch/xvenue/requests/<id>.json    {"mode": "catalog" | "trades", ...}
    s3://<datalake>/research-watch/xvenue/done/<id>.json        stats, written when the request is finished
    s3://<datalake>/research-watch/xvenue/status/<id>.json      running / failed (with the traceback) / done
    s3://<datalake>/research-watch/xvenue/out/<id>/...          the data

Modes (every call is an unauthenticated GET; if Polymarket ever asks for a key the request fails, it is
never worked around):
- catalog  {"closed": bool, "end_date_min"/"end_date_max": "YYYY-MM-DD", "tags": [...], "window_days": n}: Gamma /events by
           tag and end-date window (Gamma refuses offsets past ~1000), sports and crypto
           events dropped, one compact row per market (question, conditionId, token ids, outcomes, end date,
           volume, result prices) -> out/<id>/catalog.json.gz
- trades   {"markets": [conditionId, ...], "start_ts": s, "end_ts": s, "base": optional data-api base}: the public
           trade tape of each market (data-api trades, taker prints with timestamp, price, size, side, outcome)
           -> out/<id>/<conditionId>.json.gz. v1 answered 410 "retired" in 12-2026; a 410 moves to the v2 base.
- probe    {"urls": [url, ...]}: raw GET of Polymarket pages (docs, API shapes), only on PROBE_HOSTS, the first
           200 kB of each answer with its status -> out/<id>/probe.json.gz. For learning an API change on the box,
           which can reach Polymarket when the sandbox cannot.

Timer tau-xvenue every 15 min; a run handles pending requests oldest first within DEADLINE_S.

    python -m app.xvenue_run                 # process pending requests
    python -m app.xvenue_run --no-s3 --mode catalog --closed    # smoke test: one week of politics, prints counts
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import time
from typing import Callable, Dict, List, Optional

from data_pipeline import polymarket as pm

BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
PREFIX = "research-watch/xvenue"
DATA_API = os.getenv("TAU_POLYMARKET_DATA_API", "https://data-api.polymarket.com")
PAUSE_S = 0.35
PAGE = 500
MAX_TRADE_OFFSET = 10_000          # data-api refuses deeper offsets; a busier market is cut and says so
DEADLINE_S = float(os.getenv("TAU_XVENUE_DEADLINE_S", str(50 * 60)))
SKIP_TAGS = {"sports", "crypto", "nba", "nfl", "nhl", "mlb", "soccer", "esports", "tennis", "bitcoin"}


def _tags(ev: Dict) -> set:
    out = set()
    for t in ev.get("tags") or []:
        for k in ("slug", "label"):
            v = t.get(k) if isinstance(t, dict) else t
            if v:
                out.add(str(v).lower())
    return out


def compact_event(ev: Dict) -> List[Dict]:
    rows = []
    for m in ev.get("markets") or []:
        rows.append(dict(event_slug=ev.get("slug"), event_title=ev.get("title"), tags=sorted(_tags(ev)),
                         question=m.get("question"), condition_id=m.get("conditionId"), slug=m.get("slug"),
                         tokens=pm._jlist(m.get("clobTokenIds")), outcomes=pm._jlist(m.get("outcomes")),
                         prices=pm._jlist(m.get("outcomePrices")), end=m.get("endDate") or ev.get("endDate"),
                         closed=m.get("closed"), volume=pm._f(m.get("volumeNum") or m.get("volume"))))
    return rows


DEFAULT_TAGS = ["politics", "elections", "world", "geopolitics", "economy", "finance", "culture", "tech", "science"]
MAX_OFFSET = 1000          # Gamma answers 422 "offset too large" past this; windows keep every query shallow


def _day(s: str):
    from datetime import datetime
    return datetime.strptime(s, "%Y-%m-%d")


def catalog(req: Dict, get_events: Callable = pm.gamma_events, sleep=time.sleep) -> Dict:
    """Gamma events by tag and end-date window (each query stays under Gamma's offset cap), sports and
    crypto dropped, deduplicated by conditionId. A query that still runs too deep keeps what it got."""
    from datetime import timedelta
    seen: Dict[str, Dict] = {}
    calls, deep = 0, 0
    lo = _day(req.get("end_date_min") or time.strftime("%Y-%m-%d"))
    hi = _day(req.get("end_date_max")) if req.get("end_date_max") else lo + timedelta(days=int(req.get("horizon_days") or 400))
    step = timedelta(days=int(req.get("window_days") or 7))
    for tag in req.get("tags") or DEFAULT_TAGS:
        w = lo
        while w < hi:
            params = {"limit": PAGE, "closed": "true" if req.get("closed") else "false", "tag_slug": tag,
                      "end_date_min": w.strftime("%Y-%m-%dT00:00:00Z"), "end_date_max": (w + step).strftime("%Y-%m-%dT00:00:00Z")}
            offset = 0
            while True:
                try:
                    evs = get_events(offset=offset, **params)
                except pm.HttpError as e:
                    if e.status in (401, 403):
                        raise
                    deep += 1
                    break
                calls += 1
                for ev in evs:
                    if not (_tags(ev) & SKIP_TAGS):
                        for r in compact_event(ev):
                            if r["condition_id"]:
                                seen.setdefault(r["condition_id"], r)
                sleep(PAUSE_S)
                offset += PAGE
                if len(evs) < PAGE or offset >= MAX_OFFSET:
                    deep += int(len(evs) >= PAGE)
                    break
            w += step
    rows = list(seen.values())
    return dict(files={"catalog.json.gz": rows}, stats=dict(calls=calls, cut_queries=deep, markets=len(rows)))


# data-api has refused query shapes before; the first page tries these in order and the rest reuse the one that worked
DATA_API_V2 = os.getenv("TAU_POLYMARKET_DATA_API_V2", DATA_API + "/v2")
PROBE_HOSTS = ("docs.polymarket.com", "data-api.polymarket.com", "gamma-api.polymarket.com", "clob.polymarket.com")
TRADE_PARAM_SETS = ({"limit": PAGE, "takerOnly": "true"}, {"limit": 100, "takerOnly": "true"}, {"limit": 100})


def trades_for(condition_id: str, start_ts: int, end_ts: int, get: Callable, sleep=time.sleep, base: str = DATA_API) -> Dict:
    out: List[Dict] = []
    offset, cut, shape = 0, False, None
    while True:
        if shape is None:
            last = None
            for cand in TRADE_PARAM_SETS:
                try:
                    res = get(f"{base}/trades", params=dict(cand, market=condition_id, offset=0))
                    shape = cand
                    break
                except pm.HttpError as e:
                    if e.status in (401, 403):
                        raise
                    last = e
                    sleep(PAUSE_S)
            if shape is None:
                raise last
        else:
            res = get(f"{base}/trades", params=dict(shape, market=condition_id, offset=offset))
        batch = res if isinstance(res, list) else (res or {}).get("data") or (res or {}).get("trades") or []
        for t in batch:
            ts = int(t.get("timestamp") or 0)
            if start_ts <= ts <= end_ts:
                out.append(dict(ts=ts, price=pm._f(t.get("price")), size=pm._f(t.get("size")), side=t.get("side"),
                                outcome=t.get("outcome"), oi=t.get("outcomeIndex"), asset=t.get("asset")))
        sleep(PAUSE_S)
        oldest = min((int(t.get("timestamp") or 0) for t in batch), default=0)
        if len(batch) < shape["limit"] or oldest < start_ts:
            break
        offset += shape["limit"]
        if offset >= MAX_TRADE_OFFSET:
            cut = True
            break
    return dict(trades=sorted(out, key=lambda r: r["ts"]), cut=cut, params=shape, base=base)


def trades(req: Dict, get: Optional[Callable] = None, sleep=time.sleep, deadline: Optional[float] = None) -> Dict:
    get = get or (lambda url, params: pm._request("GET", url, params=params))
    files, stats = {}, dict(markets=0, trades=0, cut=0, errors=0, unfinished=0, error_samples=[])
    base = req.get("base") or DATA_API
    for cid in req.get("markets") or []:
        if deadline is not None and time.time() > deadline:
            stats["unfinished"] += 1
            continue
        try:
            try:
                r = trades_for(cid, int(req.get("start_ts") or 0), int(req.get("end_ts") or 2 ** 31), get, sleep, base)
            except pm.HttpError as e:
                if e.status != 410 or base == DATA_API_V2:
                    raise
                base = DATA_API_V2          # v1 retired: this and every later market use v2
                r = trades_for(cid, int(req.get("start_ts") or 0), int(req.get("end_ts") or 2 ** 31), get, sleep, base)
        except pm.HttpError as e:
            if e.status in (401, 403):
                raise
            stats["errors"] += 1
            if len(stats["error_samples"]) < 5:
                stats["error_samples"].append(str(e)[:300])
            continue
        except Exception as e:  # noqa: BLE001 - one bad market must not sink the request; the reason is kept
            stats["errors"] += 1
            if len(stats["error_samples"]) < 5:
                stats["error_samples"].append(repr(e)[:300])
            continue
        files["%s.json.gz" % cid] = r
        stats["markets"] += 1
        stats["trades"] += len(r["trades"])
        stats["cut"] += int(r["cut"])
    return dict(files=files, stats=stats)


def probe(req: Dict, fetch: Optional[Callable] = None, sleep=time.sleep) -> Dict:
    """Raw keyless GETs of Polymarket pages, for learning an API change from the box."""
    from urllib.parse import urlparse
    if fetch is None:
        import requests

        def fetch(url):
            r = requests.get(url, timeout=20, headers={"User-Agent": "research-client"})
            return r.status_code, r.text
    rows = []
    for url in (req.get("urls") or [])[:40]:
        if urlparse(url).scheme != "https" or urlparse(url).hostname not in PROBE_HOSTS:
            rows.append(dict(url=url, status=None, body="host not allowed"))
            continue
        try:
            st, body = fetch(url)
        except Exception as e:  # noqa: BLE001 - recorded, next url runs
            st, body = None, repr(e)[:500]
        rows.append(dict(url=url, status=st, body=(body or "")[:200_000]))
        sleep(PAUSE_S)
    return dict(files={"probe.json.gz": rows}, stats=dict(urls=len(rows), ok=sum(1 for r in rows if r["status"] == 200)))


def process(s3, log=print, deadline_s: float = DEADLINE_S) -> List[str]:
    t0 = time.time()
    keys = []
    for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=PREFIX + "/requests/"):
        keys += [(o["LastModified"], o["Key"]) for o in pg.get("Contents", [])]
    done = []
    for _, k in sorted(keys):
        rid = k.rsplit("/", 1)[-1][:-5]
        try:
            s3.head_object(Bucket=BUCKET, Key="%s/done/%s.json" % (PREFIX, rid))
            continue
        except Exception:  # noqa: BLE001 - no done marker: still to do
            pass
        if time.time() - t0 > deadline_s:
            break
        req = json.loads(s3.get_object(Bucket=BUCKET, Key=k)["Body"].read())
        log("request %s: %s" % (rid, req.get("mode")))
        s3.put_object(Bucket=BUCKET, Key="%s/status/%s.json" % (PREFIX, rid),
                      Body=json.dumps(dict(state="running", started_at=time.time())).encode())
        try:
            if req.get("mode") == "catalog":
                res = catalog(req)
            elif req.get("mode") == "probe":
                res = probe(req)
            elif req.get("mode") == "trades":
                res = trades(req, deadline=t0 + deadline_s)
            else:
                res = dict(files={}, stats=dict(error="unknown mode"))
        except Exception as e:  # noqa: BLE001 - the error is written where research can read it, then the next request runs
            import traceback
            s3.put_object(Bucket=BUCKET, Key="%s/status/%s.json" % (PREFIX, rid),
                          Body=json.dumps(dict(state="failed", error=repr(e)[:500], trace=traceback.format_exc()[-3000:],
                                               failed_at=time.time())).encode())
            log("request %s failed: %r" % (rid, e))
            continue
        for name, obj in res["files"].items():
            s3.put_object(Bucket=BUCKET, Key="%s/out/%s/%s" % (PREFIX, rid, name),
                          Body=gzip.compress(json.dumps(obj, default=str).encode()))
        s3.put_object(Bucket=BUCKET, Key="%s/status/%s.json" % (PREFIX, rid),
                      Body=json.dumps(dict(res["stats"], state="unfinished" if res["stats"].get("unfinished") else "done")).encode())
        if not res["stats"].get("unfinished"):
            s3.put_object(Bucket=BUCKET, Key="%s/done/%s.json" % (PREFIX, rid),
                          Body=json.dumps(dict(res["stats"], finished_at=time.time())).encode())
        log("request %s: %s" % (rid, res["stats"]))
        done.append(rid)
    return done


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-s3", action="store_true")
    ap.add_argument("--mode", default="catalog")
    ap.add_argument("--closed", action="store_true")
    a = ap.parse_args(argv)
    log = lambda *x: print(time.strftime("%H:%M:%S"), "[xvenue]", *x, flush=True)  # noqa: E731
    if a.no_s3:
        res = catalog(dict(closed=a.closed, tags=["politics"], window_days=7, horizon_days=7))
        log(res["stats"])
        return 0
    import boto3
    process(boto3.client("s3"), log=log)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
