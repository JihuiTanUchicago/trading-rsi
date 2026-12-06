"""Prop desk daily run: tape -> cells -> structural scan -> frozen leads + forward -> book + report.

Reads the full Kalshi tape that data_pipeline.kalshi_tape (collector box) writes, and the reports the
live and paper strategies already write. No orders. Writes

    s3://<datalake>/research-watch/desk/cells_v2/date=YYYY-MM-DD.parquet  per (event, cell) sums of capped fills
    s3://<datalake>/research-watch/desk/leads_v2.json                    frozen leads (never re-frozen, never tuned)
    s3://<datalake>/research-watch/desk/scan/date=YYYY-MM-DD.json       the day's board
    s3://<datalake>/research-watch/desk/latest.json                     book: account, strategies, actions, scan
    s3://<datalake>/research-watch/desk/report.md                       the same, for people

    python -m app.desk_run                 # full run (web box, daily)
    python -m app.desk_run --book-only     # account + strategies, no scan
    python -m app.desk_run --no-account    # skip the Kalshi key and DB (local replays)

A cells file is rebuilt whenever its tape day's markets file is newer (results arrived).
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import pandas as pd

from app.services import desk_book as book
from app.services import desk_scan as ds

BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
PREFIX = "research-watch/desk"
# v2 (2026-12-04): cells carry back-of-queue, size-capped fills (desk_scan docstring). v1 cells and
# their leads (cells/, leads.json) measured all-volume P&L, the wrong unit for a 3-contract desk; they
# stay on S3 for the record and are never read again.
CELLS = PREFIX + "/cells_v2"
CELLS_EXTRA = PREFIX + "/cells_extra_v2"   # market age x session table (desk_scan.EXTRA_DIMS)
PARK_AFTER_DAYS = int(os.getenv("TAU_DESK_PARK_AFTER_DAYS", "120"))
LEADS_KEY = PREFIX + "/leads_v2.json"
SCAN_DAYS = int(os.getenv("TAU_DESK_SCAN_DAYS", "60"))
HOLD_DAYS = int(os.getenv("TAU_DESK_HOLD_DAYS", "14"))
MAX_NEW_LEADS = int(os.getenv("TAU_DESK_MAX_NEW_LEADS", "8"))
BALANCE_PATH = "/trade-api/v2/portfolio/balance"


def log(*a) -> None:
    print(time.strftime("%H:%M:%S"), "[desk]", *a, flush=True)


def _s3():
    import boto3
    return boto3.client("s3", region_name="us-east-1")


def _list(s3, prefix: str) -> Dict[str, Dict]:
    out = {}
    for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix):
        for o in pg.get("Contents", []):
            out[o["Key"]] = o
    return out


def _json(s3, key: str, gz: bool = False):
    try:
        body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
    except Exception:  # noqa: BLE001 - a missing report is shown as missing, not fatal
        return None
    return json.loads(gzip.decompress(body) if gz else body)


def _put_json(s3, key: str, obj, content_type: str = "application/json") -> None:
    body = obj if isinstance(obj, (bytes, str)) else json.dumps(obj, default=str)
    s3.put_object(Bucket=BUCKET, Key=key, Body=body.encode() if isinstance(body, str) else body, ContentType=content_type)


# -- cells -----------------------------------------------------------------------------------------

def build_cells(s3, day: str, keys: Dict[str, Dict], category_of: Dict[str, str]) -> Optional[Dict]:
    mk = "%s/markets/date=%s.json.gz" % (PREFIX, day)
    markets = _json(s3, mk, gz=True) or {}
    # hour by hour into frames with a categorical ticker: a busy day is ~9M prints, too many for a
    # plain list of lists under the unit's memory cap
    frames: List[pd.DataFrame] = []
    for h in range(24):
        k = "%s/tape/date=%s/%02d.json.gz" % (PREFIX, day, h)
        if k in keys:
            rows = (_json(s3, k, gz=True) or {}).get("rows") or []
            if rows:
                f = pd.DataFrame(rows, columns=["ticker", "ms", "p", "c", "ty"])
                f["ticker"] = f.ticker.astype("category")
                frames.append(f)
    if not frames or not markets:
        return None
    from pandas.api.types import union_categoricals
    tick = union_categoricals([f.ticker for f in frames])
    raw = pd.concat([f.drop(columns="ticker") for f in frames], ignore_index=True)
    raw.insert(0, "ticker", tick)
    del frames
    df = ds.tape_frame(raw)
    del raw
    df = ds.add_state(df, {tk: m.get("event_ticker") for tk, m in markets.items() if m.get("event_ticker")})
    cells, unsettled = ds.cells_for_tape(df, markets, category_of)
    extra, _ = ds.cells_for_tape(df, markets, category_of, dims=ds.EXTRA_DIMS)
    for prefix, frame in ((CELLS_EXTRA, extra), (CELLS, cells)):   # main table last: its date marks the day done
        buf = io.BytesIO()
        frame.to_parquet(buf, index=False)
        s3.put_object(Bucket=BUCKET, Key="%s/date=%s.parquet" % (prefix, day), Body=buf.getvalue())
    return dict(day=day, prints=len(df), cells=len(cells), extra_cells=len(extra), unsettled_markets=len(unsettled))


def refresh_cells(s3) -> List[Dict]:
    keys = _list(s3, PREFIX + "/tape/")
    days = sorted({k.split("date=")[1][:10] for k in keys if "date=" in k})
    markets = _list(s3, PREFIX + "/markets/")
    cells = _list(s3, CELLS + "/")
    extra = {k.replace(CELLS_EXTRA, CELLS): v for k, v in _list(s3, CELLS_EXTRA + "/").items()}
    category_of = _json(s3, PREFIX + "/series.json.gz", gz=True) or {}
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=SCAN_DAYS + 2)).isoformat()
    done = []
    for day in days:
        if day < cutoff:
            continue
        mk = markets.get("%s/markets/date=%s.json.gz" % (PREFIX, day))
        ck = cells.get("%s/date=%s.parquet" % (CELLS, day))
        if ck is not None and "%s/date=%s.parquet" % (CELLS, day) not in extra:
            ck = None   # built before the extra table existed
        if mk is None or (ck is not None and ck["LastModified"] >= mk["LastModified"]):
            continue
        t0 = time.time()
        r = build_cells(s3, day, keys, category_of)
        if r:
            r["seconds"] = round(time.time() - t0, 1)
            log("cells", r)
            done.append(r)
    return done


def load_cells(s3, prefix: str = CELLS, dims=None) -> pd.DataFrame:
    dims = ds.CELL_DIMS if dims is None else dims
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=SCAN_DAYS)).isoformat()
    frames = []
    for k in sorted(_list(s3, prefix + "/")):
        day = k.split("date=")[1][:10]
        if day < cutoff:
            continue
        frames.append(pd.read_parquet(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=k)["Body"].read())))
    if not frames:
        return pd.DataFrame()
    C = pd.concat(frames, ignore_index=True)
    for k in ["category", "series", "event"] + list(dims):
        C[k] = C[k].astype(str).astype("category")
    return C


def new_series(s3, write: bool = True) -> Dict[str, List[str]]:
    """Series that appeared in the tape's series map since the last run, by category. Mention markets
    for politicians and news shows stopped listing around 2026-11-11..18 (the desk's best mention
    family); this is how the desk sees them, or anything like them, come back."""
    now_map = _json(s3, PREFIX + "/series.json.gz", gz=True) or {}
    seen = _json(s3, PREFIX + "/series_seen.json")
    out: Dict[str, List[str]] = {}
    if seen is not None:
        for tk in sorted(set(now_map) - set(seen)):
            out.setdefault(now_map[tk] or "Unknown", []).append(tk)
    if write and now_map:
        _put_json(s3, PREFIX + "/series_seen.json", sorted(set(now_map) | set(seen or [])))
    return out


def lead_table(lead: Dict) -> str:
    return "extra" if set(lead["dims"].split("/")) - set(ds.CELL_DIMS) else "main"


def judge_eta_days(lead: Dict, fwd: Dict, now: float) -> Optional[float]:
    """Days until the lead's one look. Its forward event rate once it has been frozen a week, else its
    holdout rate (events per holdout day): a lead from a one-off cluster (an election night) shows a
    rate that will never come back, and the forward rate exposes it."""
    left = max(int(lead.get("judge_at") or ds.FORWARD_JUDGE_EVENTS) - int(fwd.get("events") or 0), 0)
    if left == 0:
        return 0.0
    since = (now - float(lead.get("frozen_ts") or now)) / 86400
    if since >= 7:
        rate = (fwd.get("events") or 0) / since
    else:
        rate = (lead.get("h_events") or 0) / HOLD_DAYS
    return round(left / rate, 1) if rate > 0 else None


# -- leads -----------------------------------------------------------------------------------------

def _family(r: Dict) -> str:
    """Overlapping views of one effect (same group, taker side and band) count as one lead."""
    return "%s|%s|%s" % (r["level"], r["group"], "/".join(r["cell"].split("/")[:2]))


def freeze_new(ledger: Dict[str, Dict], board: pd.DataFrame, now: float) -> List[Dict]:
    have = {_family(v) for v in ledger.values()}
    new = []
    for r in ds.records(board[board.lead].sort_values("d_t", ascending=False)):
        if len(new) >= MAX_NEW_LEADS:
            break
        fam = _family(r)
        if r["id"] in ledger or fam in have:
            continue
        r.update(frozen_ts=now, frozen_at=datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%MZ"))
        ledger[r["id"]] = r
        have.add(fam)
        new.append(r)
    return new


# -- book ------------------------------------------------------------------------------------------

def account_and_tally(user_id: int):
    from app.adapters.db.kalshi_keys_repository import get_kalshi_key
    from app.adapters.kalshi import kalshi_account
    from app.adapters.kalshi import mention_pilot_repository as mrepo
    from data_pipeline import common
    cur = common.get_db_conn().cursor()
    acct, tally = None, None
    since = datetime.fromisoformat(book.MENTION_FILTER_FROM.replace("Z", "+00:00")).replace(tzinfo=None)
    try:
        tally = book.mention_live_tally(mrepo.events_since(cur, user_id, since))
    except Exception as e:  # noqa: BLE001 - the report says so instead of failing the run
        log("mention tally failed: %r" % e)
    try:
        key = get_kalshi_key(cur, user_id)
        if key is not None:
            creds = kalshi_account.credentials_from_row(user_id, key)
            for attempt in range(6):   # the live pilot shares this key's rate limit: back off, never hammer
                try:
                    acct = book.account_values(common.api_get_auth(BALANCE_PATH, credentials=creds) or {})
                    break
                except RuntimeError as e:
                    if "429" not in str(e) or attempt == 5:
                        raise
                    time.sleep(2.0 * (attempt + 1))
    except Exception as e:  # noqa: BLE001
        log("balance failed: %r" % e)
    return acct, tally


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book-only", action="store_true")
    ap.add_argument("--no-account", action="store_true")
    ap.add_argument("--no-s3-write", action="store_true")
    a = ap.parse_args()
    s3 = _s3()
    now = time.time()
    out: Dict = dict(generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    ledger: Dict[str, Dict] = _json(s3, LEADS_KEY) or {}
    scan_info: Dict = {}
    if not a.book_only:
        out["cells_built"] = refresh_cells(s3)
        C = load_cells(s3)
        CX = load_cells(s3, CELLS_EXTRA, ds.EXTRA_DIMS)
        if not C.empty:
            hold_from = now - HOLD_DAYS * 86400
            t0 = time.time()
            parts = [ds.scan(C, hold_from, flag=False)]
            if not CX.empty:
                parts.append(ds.scan(CX, hold_from, views=ds.VIEWS_EXTRA, flag=False))
            parts = [x for x in parts if not x.empty]
            board = ds.flag_leads(pd.concat(parts, ignore_index=True)) if parts else pd.DataFrame()
            new = freeze_new(ledger, board, now) if not board.empty else []
            days = sorted({datetime.fromtimestamp(t, timezone.utc).date().isoformat() for t in C.t0.astype(float).iloc[::5000]})
            scan_info = dict(days=len(days), first_day=days[0] if days else None, cells=len(C), extra_cells=len(CX),
                             tested=len(board), leads=int(board.lead.sum()) if not board.empty else 0,
                             new_frozen=[r["id"] for r in new],
                             holdout_from=datetime.fromtimestamp(hold_from, timezone.utc).strftime("%Y-%m-%d"),
                             seconds=round(time.time() - t0, 1),
                             top=ds.records(board.head(40)) if not board.empty else [])
            for lid, lead in ledger.items():
                table = CX if lead_table(lead) == "extra" else C
                lead["forward"] = ds.forward(table, lead) if not table.empty else lead.get("forward") or {}
                lead["forward"]["eta_days"] = judge_eta_days(lead, lead["forward"], now)
            if not a.no_s3_write:
                _put_json(s3, "%s/scan/date=%s.json" % (PREFIX, out["generated_at"][:10]),
                          dict(scan_info, board=ds.records(board.head(500)) if not board.empty else []))
                _put_json(s3, LEADS_KEY, ledger)
            log("scan", {k: v for k, v in scan_info.items() if k != "top"})
    else:
        prev = _json(s3, PREFIX + "/latest.json") or {}
        scan_info = prev.get("scan") or {}
    acct, tally = (None, None) if a.no_account else account_and_tally(int(os.getenv("TAU_DESK_USER", "1")))
    rows = []
    for s in book.STRATEGIES:
        rep = _json(s3, s["report"])
        rows.append(dict(s, **book.evaluate(s["id"], rep, dict(tally=tally))))
    for lead in ledger.values():
        rows.append(book.lead_row(lead, lead.get("forward") or {}, PARK_AFTER_DAYS))
    try:
        out["new_series"] = new_series(s3, write=not a.no_s3_write)
    except Exception as e:  # noqa: BLE001 - a listing hiccup must not stop the book
        log("new series failed: %r" % e)
    out.update(account=acct, mention_tally=tally, strategies=rows, scan=scan_info, dead=book.DEAD)
    md = book.markdown(out)
    if a.no_s3_write:
        print(md)
        return
    _put_json(s3, PREFIX + "/latest.json", out)
    _put_json(s3, PREFIX + "/report.md", md, content_type="text/markdown; charset=utf-8")
    log("book written: account %s, actions %s" % ((acct or {}).get("total"),
                                                  [(r["id"], r["action"]) for r in rows if r.get("action") != "keep"]))


if __name__ == "__main__":
    main()
