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
- catalog  {"closed": bool, "end_date_min": "YYYY-MM-DD", "max_pages": n}: Gamma /events, sports and crypto
           events dropped, one compact row per market (question, conditionId, token ids, outcomes, end date,
           volume, result prices) -> out/<id>/catalog.json.gz
- trades   {"markets": [conditionId, ...], "start_ts": s, "end_ts": s}: the public trade tape of each market
           (data-api /trades, taker prints with timestamp, price, size, side, outcome) -> out/<id>/<conditionId>.json.gz

Timer tau-xvenue every 15 min; a run handles pending requests oldest first within DEADLINE_S.

    python -m app.xvenue_run                 # process pending requests
    python -m app.xvenue_run --no-s3 --mode catalog --closed --max-pages 1    # smoke test, prints counts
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


def catalog(req: Dict, get_events: Callable = pm.gamma_events, sleep=time.sleep) -> Dict:
    rows: List[Dict] = []
    pages = 0
    params = {"limit": PAGE, "closed": "true" if req.get("closed") else "false", "order": "id", "ascending": "false"}
    if req.get("end_date_min"):
        params["end_date_min"] = req["end_date_min"]
    for page in range(int(req.get("max_pages") or 40)):
        evs = get_events(offset=page * PAGE, **params)
        pages += 1
        if not evs:
            break
        for ev in evs:
            if not (_tags(ev) & SKIP_TAGS):
                rows.extend(compact_event(ev))
        sleep(PAUSE_S)
    return dict(files={"catalog.json.gz": rows}, stats=dict(pages=pages, markets=len(rows)))


def trades_for(condition_id: str, start_ts: int, end_ts: int, get: Callable, sleep=time.sleep) -> Dict:
    out: List[Dict] = []
    offset, cut = 0, False
    while True:
        res = get(f"{DATA_API}/trades", params={"market": condition_id, "limit": PAGE, "offset": offset, "takerOnly": "true"})
        batch = res if isinstance(res, list) else (res or {}).get("data") or []
        for t in batch:
            ts = int(t.get("timestamp") or 0)
            if start_ts <= ts <= end_ts:
                out.append(dict(ts=ts, price=pm._f(t.get("price")), size=pm._f(t.get("size")), side=t.get("side"),
                                outcome=t.get("outcome"), oi=t.get("outcomeIndex"), asset=t.get("asset")))
        sleep(PAUSE_S)
        oldest = min((int(t.get("timestamp") or 0) for t in batch), default=0)
        if len(batch) < PAGE or oldest < start_ts:
            break
        offset += PAGE
        if offset >= MAX_TRADE_OFFSET:
            cut = True
            break
    return dict(trades=sorted(out, key=lambda r: r["ts"]), cut=cut)


def trades(req: Dict, get: Optional[Callable] = None, sleep=time.sleep, deadline: Optional[float] = None) -> Dict:
    get = get or (lambda url, params: pm._request("GET", url, params=params))
    files, stats = {}, dict(markets=0, trades=0, cut=0, errors=0, unfinished=0)
    for cid in req.get("markets") or []:
        if deadline is not None and time.time() > deadline:
            stats["unfinished"] += 1
            continue
        try:
            r = trades_for(cid, int(req.get("start_ts") or 0), int(req.get("end_ts") or 2 ** 31), get, sleep)
        except pm.HttpError as e:
            stats["errors"] += 1
            if e.status in (401, 403):
                raise
            continue
        files["%s.json.gz" % cid] = r
        stats["markets"] += 1
        stats["trades"] += len(r["trades"])
        stats["cut"] += int(r["cut"])
    return dict(files=files, stats=stats)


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
    ap.add_argument("--max-pages", type=int, default=1)
    a = ap.parse_args(argv)
    log = lambda *x: print(time.strftime("%H:%M:%S"), "[xvenue]", *x, flush=True)  # noqa: E731
    if a.no_s3:
        res = catalog(dict(closed=a.closed, max_pages=a.max_pages))
        log(res["stats"])
        return 0
    import boto3
    process(boto3.client("s3"), log=log)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
