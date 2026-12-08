"""Order guard: ghosts (our prefix, our records say not resting) are found on every shard and cancelled
with a routed cancel; a ghost that survives the cancels turns the kill switch on once."""
from datetime import datetime, timezone

from app import order_guard_run as run
from app.services import order_guard as og

T0 = 1_796_000_000.0


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def order(oid, coid, tk="KXX-26DEC03-A", age=120, px="0.3000", rem="3.00", side="ask"):
    return {"order_id": oid, "client_order_id": coid, "ticker": tk, "status": "resting",
            "created_time": iso(T0 - age), "yes_price_dollars": px, "remaining_count_fp": rem, "side": side}


def test_classify_each_path():
    k = og.Known(mention_resting={"m1"}, mention_all={"m1", "m2"}, engine_sent={"e-sent"},
                 engine_all={"e-sent", "e-done"})
    kinds = {o["order_id"]: og.classify(o, k, T0).kind for o in [
        order("m1", "mp-aaa"), order("m2", "mp-bbb"), order("m3", "mp-ccc"), order("x1", "mpx-ddd"),
        order("b1", "tbm-eee"), order("e1", "e-sent"), order("e2", "e-done"), order("h1", ""),
        order("h2", "my-own-order"), order("y1", "mp-young", age=5)]}
    assert kinds == {"m1": og.OK, "m2": og.GHOST, "m3": og.GHOST, "x1": og.EXIT, "b1": og.GHOST,
                     "e1": og.GHOST, "e2": og.GHOST, "h1": og.FOREIGN, "h2": og.FOREIGN, "y1": og.YOUNG}


def test_live_maker_orders_are_ok_and_kill_switch_makes_ours_ghosts_but_not_exits_or_manual():
    assert og.classify(order("b1", "tbm-x"), og.Known(maker_live=True), T0).kind == og.OK
    k = og.Known(mention_resting={"m1"}, mention_all={"m1"}, maker_live=True, kill_switch=True)
    assert og.classify(order("m1", "mp-a"), k, T0).kind == og.GHOST
    assert og.classify(order("b1", "tbm-a"), k, T0).kind == og.GHOST
    assert og.classify(order("x1", "mpx-a"), k, T0).kind == og.EXIT
    assert og.classify(order("h1", ""), k, T0).kind == og.FOREIGN


def test_collateral_of_an_ask_and_a_bid():
    v = og.classify(order("m1", "mp-a", px="0.2000", rem="3.00", side="ask"), og.Known(), T0)
    assert og.collateral(v) == 2.4
    v = og.classify(order("x1", "mpx-a", px="0.0100", rem="3.00", side="bid"), og.Known(), T0)
    assert og.collateral(v) == 0.03


class FakeApi:
    def __init__(self, orders):
        self.orders, self.cancelled, self.land = orders, [], True

    def private(self, path, params=None):
        assert path == run.ORDERS and params["status"] == "resting" and "exchange_index" not in params
        return {"orders": [dict(o) for o in self.orders], "cursor": ""}

    def cancel(self, oid, ticker=None, shard=None):
        self.cancelled.append((oid, ticker))
        if self.land:
            self.orders = [o for o in self.orders if o["order_id"] != oid]
        return True


class Cur:
    def __init__(self, mention, intents):
        self.mention, self.intents, self.q = mention, intents, ""

    def execute(self, q, args=None):
        self.q = q

    def fetchall(self):
        return self.mention if "mention" in self.q else self.intents


def make(api, enforce=True, kill=False):
    sets, alerts, reports = [], [], []
    g = run.Guard(api, lambda: Cur([{"order_id": "m1", "status": "resting"}, {"order_id": "m2", "status": "cancelled"}],
                                   []),
                  lambda: kill, sets.append, lambda s, b: alerts.append((s, b)), enforce=enforce, auto_kill=True,
                  now=lambda: T0, log=lambda m: None, put=reports.append)
    return g, sets, alerts, reports


def test_observe_mode_reports_but_never_cancels():
    api = FakeApi([order("m1", "mp-a"), order("m2", "mp-b", tk="KXBTC-26DEC03-B")])
    g, sets, alerts, reports = make(api, enforce=False)
    rep = g.step()
    assert api.cancelled == [] and not sets and not alerts
    assert [x["order_id"] for x in rep["ghosts_now"]] == ["m2"]
    assert rep["ghost_log"][0]["action"].startswith("would cancel") and reports


def test_enforce_cancels_a_ghost_routed_by_its_ticker():
    api = FakeApi([order("m1", "mp-a"), order("m2", "mp-b", tk="KXBTC-26DEC03-B")])
    g, sets, alerts, _ = make(api)
    g.step()
    assert api.cancelled == [("m2", "KXBTC-26DEC03-B")]
    rep = g.step()
    assert rep["ghosts_now"] == [] and not sets and not alerts


def test_a_cancel_that_never_lands_turns_the_kill_switch_on_once():
    api = FakeApi([order("m2", "mp-b", tk="KXBTC-26DEC03-B")])
    api.land = False
    g, sets, alerts, _ = make(api)
    g.step()
    g.step()
    assert not sets                      # two tries first
    rep = g.step()
    assert rep["stuck"] == ["m2"] and len(sets) == 1 and len(alerts) == 1 and "URGENT" in alerts[0][0]
    g.step()
    assert len(sets) == 1 and len(alerts) == 1   # said once


def test_api_limits_readout_keeps_errors_per_endpoint():
    class A:
        def private(self, path, params=None):
            if path.endswith("/limits"):
                return {"usage_tier": "basic", "grants": []}
            raise RuntimeError("GET failed 404")
    got = run.api_limits(A())
    assert got["limits"]["usage_tier"] == "basic" and "404" in got["volume_progress"]["error"]


def test_the_readout_counts_every_distinct_order_checked_this_run():
    api = FakeApi([order("m1", "mp-a"), order("x9", "mpx-a")])
    g, _, _, _ = make(api, enforce=False)
    g.step()
    rep = g.step()
    assert rep["seen_this_run"] == {"exit": 1, "ok": 1}


def test_enforcement_is_the_default():
    import inspect
    assert 'os.getenv("TAU_ORDER_GUARD_ENFORCE", "1")' in inspect.getsource(run.main)
