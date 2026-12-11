"""LIVE pilot: buy the already-decided winner of Vercel AI-share markets (limits in app.services.decided_live).

One tick per timer fire (tau-decided-live, every 3 min 00:00-13:57Z). OFF unless TAU_DECIDED_LIVE_ENABLED=1
and APP_LIVE_TRADING_ENABLED=1. Each tick:

1. Book new fills of our orders from /portfolio/fills, close orders no longer resting, read results of
   markets we hold (public /markets/<ticker>).
2. Money = settled lots at their result + open lots at our side's bid. At -$5 the pilot halts for good:
   it cancels its orders and never places another (state.halted in S3).
3. Kill switch on (DB exec_kill_switch) -> cancel ours, place nothing.
4. Cancel orders past their window (labs after 04:57Z, the open-weights market after 13:57Z, another day's).
5. Once yesterday's Vercel values are final (two equal reads after 00:02Z), plan bids on each decided
   winner (app.services.decided_vercel.plan, |value - strike| >= 0.3pp) within the $30 room, one order
   per market per day, and send them through position_guarded_submitter (buys only; a sell would be
   checked against Kalshi's position).

State: s3://<datalake>/research-watch/decided/live/state.json; readout .../live/latest.json.
Every order carries client_order_id "dv-..." (order guard: OK while this pilot is enabled, else a ghost).

    python -m app.decided_live_run                 # one tick
    python -m app.decided_live_run --prove TICKER  # place a 1c YES bid x1 on TICKER, cancel it, read back
"""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from app.decided_watch_run import GAP_S, LAB_END_MIN, OSS_END_MIN, read_values, vercel_get
from app.services import decided_live as dl
from app.services import decided_vercel as dv
from data_pipeline.architecture.execution_kernel import order_wire_params

BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
STATE_KEY = "research-watch/decided/live/state.json"
REPORT_KEY = "research-watch/decided/live/latest.json"
ORDERS = "/trade-api/v2/portfolio/events/orders"


def enabled() -> bool:
    return os.getenv("TAU_DECIDED_LIVE_ENABLED") == "1" and os.getenv("APP_LIVE_TRADING_ENABLED") == "1"


def _ts(iso: Optional[str]) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp() if iso else None
    except ValueError:
        return None


def make_submit(api) -> Callable[..., Dict]:
    """The raw submitter (kernel signature) for position_guarded_submitter: a good-till-cancelled limit."""
    def submit(ticker: str, action: str, side: str, qty: int, price: float, client_order_id: Optional[str] = None):
        wire_side, wire_px = order_wire_params(action, side, price)
        cents = max(1, min(99, int(round(wire_px * 100))))
        body = {"ticker": ticker, "side": wire_side, "count": "%d.00" % int(qty), "price": "%.4f" % (cents / 100.0),
                "time_in_force": "good_till_canceled", "self_trade_prevention_type": "taker_at_cross",
                "client_order_id": client_order_id}
        return {"client_order_id": client_order_id, "body": body, "resp": api.place(body) or {}}
    return submit


class Pilot:
    def __init__(self, api, submit, state: Dict, now: datetime, kill: Callable[[], bool] = lambda: False,
                 vget=vercel_get, sleep=time.sleep, log: Callable[[str], None] = print):
        self.api, self.submit, self.state, self.now, self.kill = api, submit, state, now, kill
        self.vget, self.sleep, self.log = vget, sleep, log
        for k in ("orders", "fills", "results", "reads"):
            state.setdefault(k, {})
        state.setdefault("halted", False)
        self.marks: Dict[str, Optional[float]] = {}
        self.exchange_resting: set = set()
        self.strays: List[Dict] = []

    # -- bookkeeping ------------------------------------------------------------------------------

    def read_strays(self) -> None:
        """Every resting order on the exchange, and ours ("dv-") that the state does not know (a lost S3
        write, a reply without an order id). Strays count against the $30 and block their market."""
        page = self.api.private("/trade-api/v2/portfolio/orders", {"status": "resting", "limit": 200})
        self.exchange_resting = set()
        self.strays = []
        for o in page.get("orders") or []:
            self.exchange_resting.add(o.get("order_id"))
            if str(o.get("client_order_id") or "").startswith(dl.CLIENT_PREFIX) and o.get("order_id") not in self.state["orders"]:
                self.strays.append(o)

    def sync(self) -> None:
        orders = self.state["orders"]
        if not orders:
            self.read_strays()
            return
        min_ts = int(min(o["placed_ts"] for o in orders.values())) - 60
        cursor = None
        for _ in range(10):
            params = {"min_ts": min_ts, "limit": 200}
            if cursor:
                params["cursor"] = cursor
            page = self.api.private("/trade-api/v2/portfolio/fills", params)
            for f in page.get("fills") or []:
                o = orders.get(f.get("order_id"))
                fid = f.get("fill_id") or f.get("trade_id")
                if not o or not fid or fid in self.state["fills"]:
                    continue
                px = dl.fill_price(f, o["side"])
                q = float(f.get("count_fp") or f.get("count") or 0)
                if px is None or q <= 0:
                    continue
                self.state["fills"][fid] = dict(order_id=f["order_id"], ticker=o["ticker"], side=o["side"], qty=q,
                                                price=px, fee=float(f.get("fee_cost") or 0), ts=f.get("ts"))
                o["filled"] = float(o.get("filled") or 0) + q
                self.log("FILL %s %s x%.2f @%.2f" % (o["ticker"], o["side"], q, px))
            cursor = page.get("cursor")
            if not cursor:
                break
        self.read_strays()
        resting = set(self.exchange_resting)
        for oid, o in orders.items():
            if o.get("status") == "resting" and oid not in resting:
                o["status"] = "closed"

    def settle_and_mark(self) -> None:
        held = {f["ticker"]: f["side"] for f in self.state["fills"].values()
                if self.state["results"].get(f["ticker"]) not in ("yes", "no")}
        for tk, side in held.items():
            try:
                m = (self.api.public("/markets/" + tk) or {}).get("market") or {}
            except Exception as e:  # noqa: BLE001 - unread = marked at 0 this tick (worst case)
                self.log("market %s unreadable: %s" % (tk, str(e)[:120]))
                continue
            res = str(m.get("result") or "").lower()
            if res in ("yes", "no") and m.get("status") in ("settled", "finalized", "determined"):
                self.state["results"][tk] = res
            elif m.get("status") in ("active", "open"):
                bid = dv.side_book(m, side)[0]
                if bid is not None and bid > 0:
                    self.marks[tk] = bid
            self.sleep(GAP_S)

    def cancel(self, oid: str, why: str) -> None:
        o = self.state["orders"][oid]
        try:
            self.api.cancel(oid, o["ticker"])
        except Exception as e:  # noqa: BLE001 - stays resting in our view; next tick retries
            self.log("cancel %s failed (%s): %s" % (oid, why, str(e)[:160]))
            return
        o["status"] = "closed"
        self.log("cancel %s %s @%.2f (%s)" % (o["ticker"], o["side"], o["price"], why))

    def cancel_all(self, why: str) -> None:
        for oid, o in list(self.state["orders"].items()):
            if o.get("status") == "resting":
                self.cancel(oid, why)
        try:
            page = self.api.private("/trade-api/v2/portfolio/orders", {"status": "resting", "limit": 200})
        except Exception as e:  # noqa: BLE001
            self.log("resting orders unreadable: %s" % str(e)[:160])
            return
        for o in page.get("orders") or []:   # strays of ours that the state lost
            if str(o.get("client_order_id") or "").startswith(dl.CLIENT_PREFIX) and o.get("order_id") not in self.state["orders"]:
                try:
                    self.api.cancel(o["order_id"], o.get("ticker"))
                    self.log("cancel stray %s" % o["order_id"])
                except Exception as e:  # noqa: BLE001
                    self.log("cancel stray %s failed: %s" % (o.get("order_id"), str(e)[:160]))

    def cash(self) -> Optional[float]:
        try:
            b = self.api.private("/trade-api/v2/portfolio/balance")
            for x in b.get("balance_breakdown") or []:
                if int(x.get("exchange_index", -1)) == 0:
                    return float(x.get("balance"))
            return None
        except Exception as e:  # noqa: BLE001 - unknown cash = no new orders this tick
            self.log("balance unreadable: %s" % str(e)[:160])
            return None

    # -- the tick ---------------------------------------------------------------------------------

    def tick(self) -> Dict:
        now = self.now
        minute = now.hour * 60 + now.minute
        day = (now - timedelta(days=1)).date()
        iso = day.isoformat()
        self.sync()
        self.settle_and_mark()
        money = dl.pnl(self.state, self.marks)
        out = dict(at=now.isoformat(), day=iso, money=money, halted=self.state["halted"], placed=[])
        if not self.state["halted"] and dl.should_halt(money):
            self.state["halted"] = True
            self.state["halted_at"] = now.isoformat()
            self.log("HALT for good: total %.2f <= -%.2f" % (money["total"], dl.LOSS_STOP_USD))
        if self.state["halted"]:
            self.cancel_all("halted")
            return dict(out, halted=True)
        if self.kill():
            self.cancel_all("kill switch")
            return dict(out, killed=True)
        for oid in dl.to_cancel(self.state, minute, iso, LAB_END_MIN, OSS_END_MIN):
            self.cancel(oid, "window over")
        if not (2 <= minute <= OSS_END_MIN):
            return dict(out, skipped="outside window")
        try:
            cur = read_values(day, self.vget)
        except Exception as e:  # noqa: BLE001 - Vercel down: place nothing, try again next tick
            self.log("vercel unreadable: %s" % str(e)[:160])
            return dict(out, final=False, vercel_error=str(e)[:160])
        prev = self.state["reads"].get(iso)
        self.state["reads"] = {iso: cur}
        if not dv.is_final(prev, cur, minute):
            return dict(out, final=False)
        events = [(e, "%s|%s" % (metric, lab)) for e, lab, metric in dv.lab_events(day)] if minute <= LAB_END_MIN else []
        events.append((dv.oss_event(day), "tokens|Open Weights"))
        done = dl.ordered_today(self.state, iso) | {str(o.get("ticker")) for o in self.strays}
        cands: List[Dict] = []
        values: Dict[str, float] = {}
        ts = now.timestamp()
        for ev, key in events:
            try:
                mk = (self.api.public("/markets", {"event_ticker": ev, "limit": 200}) or {}).get("markets") or []
            except Exception as e:  # noqa: BLE001 - one bad event must not stop the others
                self.log("GET %s failed: %s" % (ev, str(e)[:160]))
                mk = []
            self.sleep(GAP_S)
            for m in mk:
                tk = m.get("ticker") or ""
                if tk.startswith(ev + "-") and tk not in done and dl.tradable(m, ts, _ts(m.get("close_time"))):
                    cands.append(m)
                    values[tk] = cur.get(key)
        budget = max(0.0, dl.room(self.state, money, self.cash()) - dl.stray_collateral(self.strays))
        if self.strays:
            self.log("%d resting dv- orders not in state: counted against the cap" % len(self.strays))
        rows = dl.safe_rows(dv.plan(cands, lambda m: values.get(m["ticker"]), qty=dl.QTY, budget=budget))
        for r in rows:
            coid = dl.CLIENT_PREFIX + uuid.uuid4().hex[:24]
            try:
                res = self.submit(r["ticker"], "buy", r["side"], int(r["qty"]), float(r["price"]), client_order_id=coid)
            except Exception as e:  # noqa: BLE001 - a refusal skips this market this tick
                self.log("place %s %s @%.2f refused: %s" % (r["ticker"], r["side"], r["price"], str(e)[:200]))
                continue
            resp = res.get("resp") or {}
            oid = (resp.get("order") or {}).get("order_id") or resp.get("order_id")
            if not oid:
                # keep a closed record so this market is not tried again today; if it does rest, the
                # next tick sees it as a stray and counts it
                self.state["orders"]["noid-" + coid] = dict(client_order_id=coid, ticker=r["ticker"], side=r["side"],
                                                            price=r["price"], qty=r["qty"], day=iso, placed_ts=ts,
                                                            status="closed", filled=0.0)
                self.log("place %s: no order id (%s)" % (r["ticker"], res.get("position_guard_blocked") or "?"))
                continue
            self.state["orders"][oid] = dict(client_order_id=coid, ticker=r["ticker"], side=r["side"], price=r["price"],
                                             qty=r["qty"], day=iso, placed_ts=ts, status="resting", filled=0.0,
                                             value=r["value"], strike=r["strike"], action=r["action"])
            out["placed"].append(dict(r, order_id=oid))
            self.log("post %s %s @%.2f x%d (%s, value %.2f vs %.2f)" % (r["ticker"], r["side"], r["price"], r["qty"],
                                                                        r["action"], r["value"], r["strike"]))
        return dict(out, final=True, candidates=len(cands), budget=round(budget, 2))


def prove(api, ticker: str, log=print) -> bool:
    """Place a 1c YES bid for 1 contract on ``ticker``, cancel it routed by market_ticker, and read back that it
    no longer rests. True when the cancel path works."""
    coid = dl.CLIENT_PREFIX + "prove-" + uuid.uuid4().hex[:16]
    r = api.place({"ticker": ticker, "side": "bid", "count": "1.00", "price": "0.0100", "time_in_force": "good_till_canceled",
                   "post_only": True, "self_trade_prevention_type": "taker_at_cross", "client_order_id": coid})
    oid = (r.get("order") or {}).get("order_id") or r.get("order_id")
    log("placed %s on %s" % (oid, ticker))
    if not oid:
        return False
    time.sleep(1.0)
    api.cancel(oid, ticker)
    time.sleep(1.5)
    page = api.private("/trade-api/v2/portfolio/orders", {"status": "resting", "limit": 200})
    still = any(o.get("order_id") == oid for o in page.get("orders") or [])
    log("after cancel: %s" % ("STILL RESTING" if still else "gone"))
    if still:
        api.cancel(oid, ticker)
    return not still


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prove")
    a = ap.parse_args(argv)
    log = lambda m: print(time.strftime("%H:%M:%S"), "[decided-live]", m, flush=True)  # noqa: E731
    if not a.prove and not enabled():
        log("off (TAU_DECIDED_LIVE_ENABLED / APP_LIVE_TRADING_ENABLED not 1)")
        return 0
    import boto3
    from app.adapters.db.kalshi_keys_repository import get_kalshi_key
    from app.adapters.kalshi import kalshi_account
    from app.execution.kill_switch import DbKillSwitch
    from app.mention_pilot_run import Api
    from data_pipeline.architecture.position_guard import exchange_net_reader, position_guarded_submitter
    from data_pipeline.common import get_db_conn

    user_id = int(os.getenv("TAU_DECIDED_LIVE_USER", "1"))
    cur = get_db_conn().cursor()
    key = get_kalshi_key(cur, user_id)
    if key is None:
        log("user %d has no live Kalshi key" % user_id)
        return 1
    creds = kalshi_account.credentials_from_row(user_id, key)
    api = Api(creds)
    if a.prove:
        return 0 if prove(api, a.prove, log) else 2
    s3 = boto3.client("s3")
    try:
        state = json.loads(s3.get_object(Bucket=BUCKET, Key=STATE_KEY)["Body"].read())
    except s3.exceptions.NoSuchKey:
        try:   # a readout without a state means the state was lost (and with it maybe "halted"): fail closed
            s3.head_object(Bucket=BUCKET, Key=REPORT_KEY)
            log("state missing but the pilot has run before: refusing to trade until it is restored")
            return 1
        except s3.exceptions.ClientError:
            state = {}
    submit = position_guarded_submitter(make_submit(api), exchange_net_reader(creds))
    pilot = Pilot(api, submit, state, datetime.now(timezone.utc), kill=DbKillSwitch().is_on, log=log)
    try:
        out = pilot.tick()
        state["errors"] = 0
    except Exception as e:  # noqa: BLE001 - a passing Kalshi hiccup retries next tick; 3 in a row fail the unit
        state["errors"] = int(state.get("errors") or 0) + 1
        log("tick error %d: %r" % (state["errors"], e))
        out = dict(at=datetime.now(timezone.utc).isoformat(), error=repr(e)[:300], errors=state["errors"])
    finally:
        s3.put_object(Bucket=BUCKET, Key=STATE_KEY, Body=json.dumps(state, default=str).encode(),
                      ContentType="application/json")
    out["limits"] = dict(max_collateral=dl.MAX_COLLATERAL_USD, loss_stop=dl.LOSS_STOP_USD, max_price=dl.MAX_PRICE, qty=dl.QTY)
    s3.put_object(Bucket=BUCKET, Key=REPORT_KEY, Body=json.dumps(out, default=str).encode(), ContentType="application/json")
    log("tick: %s" % json.dumps({k: v for k, v in out.items() if k != "placed"}, default=str)[:600])
    return 1 if int(state.get("errors") or 0) >= 3 else 0


if __name__ == "__main__":
    raise SystemExit(main())
