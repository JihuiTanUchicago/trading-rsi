"""Order guard runner (WEB box, unit tau-order-guard): every POLL_S, list the account's resting orders on
every shard and compare them with what our live paths think is resting (app.services.order_guard).

Modes (env, /opt/kalshi/.env.app):
- TAU_ORDER_GUARD_ENFORCE=0: observe only. Ghosts are reported as "would cancel", nothing is sent to Kalshi.
- TAU_ORDER_GUARD_ENFORCE=1 (default since 2026-12-08, after observe mode ran 12-03..12-08 with 0 ghosts,
  including the pilot's first live call since deploy, Toll Brothers earnings, ~118 orders): ghosts past
  the grace are cancelled, routed by market_ticker. A ghost that
  survives MAX_CANCEL_TRIES cancels turns the shared kill switch on (TAU_ORDER_GUARD_AUTO_KILL=0 turns that
  off) and sends one urgent alert.

Readout: s3://<datalake>/research-watch/infra/order-guard/latest.json (each pass) with the last 200 ghost
sightings, so observe mode can be checked before enforcement goes on. Log: /opt/kalshi/logs/order_guard.log.
Each run lasts RUN_S (55 min) and the timer starts the next one 20s later, like the mention pilot.
"""
from __future__ import annotations

import json
import os
import signal
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from app.services import order_guard as og

BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
REPORT_KEY = "research-watch/infra/order-guard/latest.json"
ORDERS = "/trade-api/v2/portfolio/orders"
GHOST_LOG_MAX = 200
MAX_PAGES = 10


def maker_live() -> bool:
    return (os.getenv("TAU_BTC_MAKER_PILOT_ENABLED") == "1" and os.getenv("TAU_BTC_MAKER_PILOT_DRY_RUN", "1") == "0"
            and os.getenv("APP_LIVE_TRADING_ENABLED") == "1")


def decided_live() -> bool:
    """app.decided_live_run.enabled(), read here without importing the pilot."""
    return os.getenv("TAU_DECIDED_LIVE_ENABLED") == "1" and os.getenv("APP_LIVE_TRADING_ENABLED") == "1"


def load_known(cur, kill_on: bool) -> og.Known:
    k = og.Known(maker_live=maker_live(), decided_live=decided_live(), kill_switch=kill_on)
    try:
        cur.execute("SELECT order_id, status FROM app_mention_pilot_orders WHERE placed_at >= NOW() - INTERVAL 30 DAY")
        for r in cur.fetchall():
            k.mention_all.add(r["order_id"])
            if r["status"] == "resting":
                k.mention_resting.add(r["order_id"])
    except Exception as e:  # noqa: BLE001 - no table yet on a fresh DB: nothing of the pilot's is known
        print("[order-guard] mention orders unreadable: %r" % e, flush=True)
    cur.execute("SELECT client_order_id, status FROM app_order_intents WHERE created_at >= NOW() - INTERVAL 30 DAY")
    for r in cur.fetchall():
        k.engine_all.add(r["client_order_id"])
        if r["status"] == "sent":
            k.engine_sent.add(r["client_order_id"])
    return k


def resting_orders(api) -> List[Dict]:
    """Every resting order on the account, all shards (no exchange_index = all of them)."""
    out, cursor = [], None
    for _ in range(MAX_PAGES):
        params = {"status": "resting", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        page = api.private(ORDERS, params)
        out.extend(page.get("orders") or [])
        cursor = page.get("cursor")
        if not cursor:
            return out
    raise RuntimeError("resting orders did not finish paging after %d pages" % MAX_PAGES)


LIMIT_PATHS = {"limits": "/trade-api/v2/account/limits",
               "endpoint_costs": "/trade-api/v2/account/endpoint_costs",
               "volume_progress": "/trade-api/v2/account/api_usage_level/volume_progress"}


def api_limits(api) -> Dict:
    """The account's Kalshi API usage tier, token buckets and endpoint costs (read once per run). The
    pilot, the guard and the engine all share these buckets on one key, so the readout says how much
    headroom is left before 429s."""
    out: Dict = {}
    for name, path in LIMIT_PATHS.items():
        try:
            out[name] = api.private(path)
        except Exception as e:  # noqa: BLE001 - a readout only
            out[name] = {"error": str(e)[:200]}
    return out


class Guard:
    def __init__(self, api, cur_fn: Callable[[], object], kill_read: Callable[[], bool],
                 kill_set: Callable[[str], None], alert: Callable[[str, str], None],
                 enforce: bool, auto_kill: bool, now: Callable[[], float] = time.time,
                 log: Callable[[str], None] = lambda m: print("[order-guard] " + m, flush=True),
                 put: Optional[Callable[[Dict], None]] = None, ghost_log: Optional[List[Dict]] = None):
        self.api, self.cur_fn, self.kill_read, self.kill_set, self.alert = api, cur_fn, kill_read, kill_set, alert
        self.enforce, self.auto_kill, self.now, self.log, self.put = enforce, auto_kill, now, log, put
        self.tries = og.Tries()
        self.ghost_log: List[Dict] = list(ghost_log or [])
        self.logged: Dict[str, float] = {g["order_id"]: 0.0 for g in self.ghost_log if g.get("order_id")}
        self.alerted: set = set()
        self.passes = 0
        self.cancels = 0
        self.last: Dict = {}
        self.limits: Optional[Dict] = None
        self.seen: Dict[str, set] = {}   # distinct order ids per verdict kind this run: proof of what was checked

    def _note_ghost(self, v: og.Verdict, action: str) -> None:
        if v.order_id in self.logged:
            return
        self.logged[v.order_id] = self.now()
        row = v.as_dict()
        row.update(seen_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), action=action)
        self.ghost_log.append(row)
        self.ghost_log = self.ghost_log[-GHOST_LOG_MAX:]
        self.log("GHOST %s %s %s rem %.2f @%s (%s) -> %s" % (v.ticker, v.order_id[:8], v.client_order_id[:12],
                                                             v.remaining, v.yes_price, v.why, action))

    def step(self) -> Dict:
        now = self.now()
        kill_on = bool(self.kill_read())
        known = load_known(self.cur_fn(), kill_on)
        verdicts = og.review(resting_orders(self.api), known, now)
        ghosts = [v for v in verdicts if v.kind == og.GHOST]
        for v in verdicts:
            self.seen.setdefault(v.kind, set()).add(v.order_id)
        self.tries.forget_gone(v.order_id for v in ghosts)
        stuck = self.tries.stuck(v.order_id for v in ghosts) if self.enforce else []
        for v in ghosts:
            if not self.enforce:
                self._note_ghost(v, "would cancel (observe mode)")
                continue
            self._note_ghost(v, "cancel")
            self.tries.note(v.order_id)
            try:
                self.api.cancel(v.order_id, ticker=v.ticker or None)
                self.cancels += 1
            except Exception as e:  # noqa: BLE001 - counted as a try; the next pass sees if it still rests
                self.log("cancel %s %s failed: %s" % (v.ticker, v.order_id[:8], str(e)[:160]))
        if stuck:
            new = [o for o in stuck if o not in self.alerted]
            if new:
                self.alerted.update(new)
                msg = ("%d order(s) still resting after %d cancels each: %s. Cancels are not landing."
                       % (len(stuck), og.MAX_CANCEL_TRIES, ", ".join(o[:12] for o in stuck)))
                if self.auto_kill and not kill_on:
                    self.kill_set("order-guard: " + msg[:180])
                    msg += " The kill switch is now ON (new buys and pilot asks stop; exits still run)."
                self.log("STUCK " + msg)
                self.alert("[Tau URGENT] order guard: cancels not landing", msg)
        self.passes += 1
        rep = og.summary(verdicts)
        rep.update(generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), enforce=self.enforce,
                   auto_kill=self.auto_kill, kill_switch=kill_on, maker_live=known.maker_live,
                   ghosts_now=[v.as_dict() for v in ghosts], stuck=stuck,
                   foreign_now=[v.as_dict() for v in verdicts if v.kind == og.FOREIGN],
                   passes=self.passes, cancels_this_run=self.cancels, ghost_log=self.ghost_log,
                   api_limits=self.limits, seen_this_run={k: len(v) for k, v in sorted(self.seen.items())})
        self.last = rep
        if self.put is not None:
            try:
                self.put(rep)
            except Exception as e:  # noqa: BLE001 - the readout never stops the guard
                self.log("report not written: %s" % str(e)[:120])
        return rep


def _s3_put(rep: Dict) -> None:
    import boto3
    boto3.client("s3").put_object(Bucket=BUCKET, Key=REPORT_KEY, Body=json.dumps(rep, default=str).encode(),
                                  ContentType="application/json")


def _s3_ghost_log() -> List[Dict]:
    try:
        import boto3
        body = boto3.client("s3").get_object(Bucket=BUCKET, Key=REPORT_KEY)["Body"].read()
        return list(json.loads(body).get("ghost_log") or [])
    except Exception:  # noqa: BLE001 - first run or unreadable: start a fresh log
        return []


def _alert(subject: str, body: str) -> None:
    arn = os.getenv("SNS_TOPIC_ARN", "")
    if not arn:
        print("[order-guard] SNS_TOPIC_ARN not set; would have sent: %s | %s" % (subject, body), flush=True)
        return
    import boto3
    boto3.client("sns", region_name=arn.split(":")[3]).publish(TopicArn=arn, Subject=subject[:99], Message=body)


def main() -> None:
    from app.adapters.db.kalshi_keys_repository import get_kalshi_key
    from app.adapters.kalshi import kalshi_account
    from app.execution import kill_switch as ks
    from app.mention_pilot_run import Api
    from data_pipeline.common import get_db_conn

    user_id = int(os.getenv("TAU_ORDER_GUARD_USER", "1"))
    run_s = float(os.getenv("TAU_ORDER_GUARD_RUN_S", "3300"))
    poll_s = float(os.getenv("TAU_ORDER_GUARD_POLL_S", "20"))
    enforce = os.getenv("TAU_ORDER_GUARD_ENFORCE", "1") == "1"
    auto_kill = os.getenv("TAU_ORDER_GUARD_AUTO_KILL", "1") == "1"
    conn = get_db_conn()
    key = get_kalshi_key(conn.cursor(), user_id)
    if key is None:
        print("[order-guard] user %d has no live Kalshi key; nothing to guard" % user_id, flush=True)
        time.sleep(600)
        return
    api = Api(kalshi_account.credentials_from_row(user_id, key))
    switch = ks.DbKillSwitch()

    def kill_set(reason: str) -> None:
        c = ks._default_connect()
        try:
            with c.cursor() as cur:
                ks.write_state(cur, True, reason, "order-guard")
            c.commit()
        finally:
            c.close()

    state = {"conn": conn}

    def cur_fn():
        try:
            state["conn"].ping(reconnect=True)
        except Exception:  # noqa: BLE001 - a fresh connection on any ping trouble
            state["conn"] = get_db_conn()
        return state["conn"].cursor()

    guard = Guard(api, cur_fn, switch.is_on, kill_set, _alert, enforce, auto_kill, put=_s3_put,
                  ghost_log=_s3_ghost_log())
    stop = {"now": False}

    def _term(_sig, _frm):
        stop["now"] = True
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    guard.limits = api_limits(api)
    guard.log("api limits: %s" % json.dumps(guard.limits, default=str)[:600])
    guard.log("start: user %d, enforce=%s auto_kill=%s poll %.0fs" % (user_id, enforce, auto_kill, poll_s))
    deadline = time.time() + run_s
    errors = 0
    while not stop["now"] and time.time() < deadline:
        t0 = time.time()
        try:
            guard.step()
            errors = 0
        except Exception as e:  # noqa: BLE001 - keep guarding; a long error streak ends the run (timer restarts)
            errors += 1
            guard.log("pass error %d: %r" % (errors, e))
            if errors >= 20:
                break
        time.sleep(max(0.0, poll_s - (time.time() - t0)))
    guard.log("exit after %d passes, %d cancels" % (guard.passes, guard.cancels))


if __name__ == "__main__":
    main()
