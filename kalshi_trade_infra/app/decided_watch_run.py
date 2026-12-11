"""PAPER watcher for decided Vercel markets (app.services.decided_vercel). Never places an order.

Each tick (timer tau-decided-watch, every 2 min, 00:02-13:58Z) reads Vercel's public leaderboard API for
yesterday (UTC). Once two reads agree after 00:02Z the day is final; the tick then reads yesterday's Kalshi
lab-share events (until 04:57Z) and the KXOPENSOURCESHARE event (until 13:57Z) through public GET /markets,
and records the resting-bid plan on each decided winner with the book it saw:

    s3://<datalake>/research-watch/decided/state/<day>.json              last Vercel read (finality check)
    s3://<datalake>/research-watch/decided/paper/date=<day>/<HHMMSS>.json  values, plan, book rows

Fills are judged offline against the trade tape: a planned bid fills when a later print sells the winner at
or below its price. Live trading needs Todd's decision (card 2026-12-07).

    python -m app.decided_watch_run              # one tick
    python -m app.decided_watch_run --no-s3 --day 2026-12-06 --force   # smoke test on a past day
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from app.services import decided_vercel as dv
from data_pipeline.common import api_get

BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
PREFIX = "research-watch/decided"
VERCEL = "https://vercel.com/api/ai/v5/gateway-model-leaderboard?groupBy=%s&from=%s&to=%s"
LAB_END_MIN = 4 * 60 + 57
OSS_END_MIN = 13 * 60 + 57
GAP_S = 0.6


def vercel_get(url: str) -> List[Dict]:
    assert url.startswith("https://vercel.com/"), url
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (research)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def read_values(day: date, get: Callable[[str], List[Dict]] = vercel_get) -> Dict[str, float]:
    iso = day.isoformat()
    out: Dict[str, float] = {}
    for g in ("chef", "weightClass"):
        for (metric, name), v in dv.api_values(get(VERCEL % (g, iso, iso)), day).items():
            out["%s|%s" % (metric, name)] = v
    return out


def tick(now: datetime, *, day: Optional[date] = None, force: bool = False, vget=vercel_get, kget=api_get,
         load_state=lambda d: None, save=lambda key, obj: None, sleep=time.sleep, log=print) -> Dict:
    minute = now.hour * 60 + now.minute
    day = day or (now - timedelta(days=1)).date()
    if not force and not (2 <= minute <= OSS_END_MIN):
        return dict(skipped="outside window")
    cur = read_values(day, vget)
    prev = load_state(day)
    save("%s/state/%s.json" % (PREFIX, day.isoformat()), dict(read_at=now.isoformat(), values=cur))
    if not (force or dv.is_final(prev and prev.get("values"), cur, minute)):
        log("not final yet (%d values)" % len(cur))
        return dict(final=False, values=len(cur))
    events = []
    if force or minute <= LAB_END_MIN:
        events += [(e, "%s|%s" % (metric, lab)) for e, lab, metric in dv.lab_events(day)]
    events.append((dv.oss_event(day), "tokens|Open Weights"))
    rows, plans = [], []
    for ev, key in events:
        try:
            mk = (kget("/markets", {"event_ticker": ev, "limit": 200}) or {}).get("markets") or []
        except Exception as e:  # noqa: BLE001 - one bad event must not stop the others
            log("GET %s failed: %s" % (ev, str(e)[:160]))
            mk = []
        sleep(GAP_S)
        val = cur.get(key)
        p = dv.plan([m for m in mk if m.get("status") in (None, "active", "open")], lambda m, v=val: v, budget=1e9)
        plans += p
        rows += [dict(ticker=m.get("ticker"), strike=m.get("floor_strike"), yes_bid=m.get("yes_bid_dollars"),
                      yes_ask=m.get("yes_ask_dollars"), status=m.get("status"), volume=m.get("volume_fp") or m.get("volume"),
                      value=val) for m in mk]
    out = dict(at=now.isoformat(), day=day.isoformat(), final=True, plan=plans, markets=rows)
    save("%s/paper/date=%s/%s.json" % (PREFIX, day.isoformat(), now.strftime("%H%M%S")), out)
    log("final: %d markets, %d planned (%d take)" % (len(rows), len(plans), sum(p["action"] == "take" for p in plans)))
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-s3", action="store_true")
    ap.add_argument("--day")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    save, load = (lambda k, o: None), (lambda d: None)
    if not a.no_s3:
        import boto3
        s3 = boto3.client("s3")
        save = lambda k, o: s3.put_object(Bucket=BUCKET, Key=k, Body=json.dumps(o, default=str).encode(),  # noqa: E731
                                          ContentType="application/json")

        def load(d):
            try:
                return json.loads(s3.get_object(Bucket=BUCKET, Key="%s/state/%s.json" % (PREFIX, d.isoformat()))["Body"].read())
            except Exception:  # noqa: BLE001 - first read of the day
                return None
    log = lambda *x: print(time.strftime("%H:%M:%S"), "[decided-watch]", *x, flush=True)  # noqa: E731
    r = tick(datetime.now(timezone.utc), day=date.fromisoformat(a.day) if a.day else None, force=a.force,
             load_state=load, save=save, log=log)
    if a.no_s3:
        print(json.dumps({k: (v[:5] if isinstance(v, list) else v) for k, v in r.items()}, default=str)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
