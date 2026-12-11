from datetime import datetime, timezone

from app import decided_live_run as run
from app.services import decided_live as dl
from app.services import order_guard as og
from data_pipeline.architecture.position_guard import position_guarded_submitter

DAY_ROWS = {
    "chef": [{"day": "2026-12-12", "metric": "requests", "chef_values": [["anthropic", 10.0]]},
             {"day": "2026-12-12", "metric": "cost", "chef_values": [["anthropic", 30.0]]}],
    "weightClass": [{"day": "2026-12-12", "metric": "tokens", "chef_values": [["Open Weights", 60.0]]}],
}


def vget(url):
    return DAY_ROWS["chef" if "groupBy=chef" in url else "weightClass"]


def mkt(tk, strike, yb, ya, status="active", close="2026-12-13T04:59:00Z"):
    return {"ticker": tk, "status": status, "strike_type": "greater", "floor_strike": strike, "cap_strike": None,
            "yes_bid_dollars": yb, "yes_ask_dollars": ya, "close_time": close, "exchange_index": 0}


class FakeApi:
    def __init__(self, markets):
        self.markets, self.placed, self.cancelled, self.resting, self.fills = markets, [], [], set(), []
        self.cash = 38.0
        self.extra = []

    def public(self, path, params=None):
        if path == "/markets":
            return {"markets": self.markets.get(params["event_ticker"], [])}
        tk = path.rsplit("/", 1)[1]
        for ms in self.markets.values():
            for m in ms:
                if m["ticker"] == tk:
                    return {"market": m}
        return {}

    def private(self, path, params=None):
        if path.endswith("/fills"):
            return {"fills": self.fills}
        if path.endswith("/orders"):
            return {"orders": [{"order_id": o, "client_order_id": "dv-x", "ticker": "T"} for o in self.resting] + self.extra}
        if path.endswith("/balance"):
            return {"balance_breakdown": [{"exchange_index": 0, "balance": str(self.cash)}]}
        if path.endswith("/positions"):
            return {"market_positions": []}
        raise AssertionError(path)

    def place(self, body):
        oid = "o%d" % len(self.placed)
        self.placed.append(body)
        self.resting.add(oid)
        return {"order_id": oid}

    def cancel(self, oid, ticker=None, shard=None):
        assert ticker, "cancels must be routed by market_ticker"
        self.cancelled.append((oid, ticker))
        self.resting.discard(oid)
        return True


def pilot(api, state, now, kill=lambda: False):
    submit = position_guarded_submitter(run.make_submit(api), lambda tk: 0)
    return run.Pilot(api, submit, state, now, kill=kill, vget=vget, sleep=lambda s: None, log=lambda m: None)


def books():
    return {
        "KXANTHVREQ-12DEC26": [mkt("KXANTHVREQ-12DEC26-T9P5", 9.5, "0.9000", "0.9900"),     # YES wins, bid 0.97
                               mkt("KXANTHVREQ-12DEC26-T9P8", 9.8, "0.5000", "0.9900"),     # 0.2pp: too close
                               mkt("KXANTHVREQ-12DEC26-T11", 11.0, "0.0200", "0.0400")],    # NO wins, ask 0.98 -> bid 0.97
        "KXOPENSOURCESHARE-26DEC13": [mkt("KXOPENSOURCESHARE-26DEC13-T55", 55.0, "0.9500", "0.9600",
                                          close="2026-12-13T15:00:00Z")],                   # take at 0.96
    }


def test_waits_for_final_then_buys_decided_winners_only():
    api, state = FakeApi(books()), {}
    t1 = datetime(2026, 12, 13, 0, 1, 40, tzinfo=timezone.utc)
    assert pilot(api, state, t1).tick()["skipped"] == "outside window"
    t2 = datetime(2026, 12, 13, 0, 4, 40, tzinfo=timezone.utc)
    assert pilot(api, state, t2).tick()["final"] is False
    assert api.placed == []
    out = pilot(api, state, datetime(2026, 12, 13, 0, 7, 40, tzinfo=timezone.utc)).tick()
    got = {(b["ticker"], b["side"], b["price"]) for b in api.placed}
    assert got == {("KXANTHVREQ-12DEC26-T9P5", "bid", "0.9700"),        # buy YES at 0.97
                   ("KXANTHVREQ-12DEC26-T11", "ask", "0.0300"),          # buy NO at 0.97 = YES ask at 0.03
                   ("KXOPENSOURCESHARE-26DEC13-T55", "bid", "0.9600")}   # take the 0.96 ask
    assert all(b["client_order_id"].startswith("dv-") and b["count"] == "3.00" for b in api.placed)
    assert len(out["placed"]) == 3
    # next tick: one order per market per day
    pilot(api, state, datetime(2026, 12, 13, 0, 10, 40, tzinfo=timezone.utc)).tick()
    assert len(api.placed) == 3


def test_budget_caps_at_thirty_and_cash():
    api, state = FakeApi(books()), {}
    api.cash = 4.0
    for m in (4, 7):
        pilot(api, state, datetime(2026, 12, 13, 0, m, 40, tzinfo=timezone.utc)).tick()
    assert len(api.placed) == 1           # 3 x 0.97 fits in $4, two do not
    st = {"orders": {"a": dict(ticker="X", side="yes", price=0.97, qty=3, status="resting", day="2026-12-12")},
          "fills": {"f": dict(ticker="Y", side="yes", qty=27, price=0.97, fee=0)}}
    money = dl.pnl(st, {})
    assert abs(dl.room(st, money, 100.0) - 0.90) < 1e-9   # 2.91 resting + 26.19 held = 29.10 of 30


def test_window_end_cancels_routed_and_loss_stop_halts_for_good():
    api, state = FakeApi(books()), {}
    for m in (4, 7):
        pilot(api, state, datetime(2026, 12, 13, 0, m, 40, tzinfo=timezone.utc)).tick()
    pilot(api, state, datetime(2026, 12, 13, 4, 58, 40, tzinfo=timezone.utc)).tick()
    lab = {tk for _, tk in api.cancelled}
    assert lab == {"KXANTHVREQ-12DEC26-T9P5", "KXANTHVREQ-12DEC26-T11"}   # the OSS bid keeps resting
    # a settled loser: 3 contracts lost at 0.97 is -2.91; two of them halt at <= -5
    state["fills"] = {"f1": dict(ticker="A", side="yes", qty=3, price=0.97, fee=0.01),
                      "f2": dict(ticker="B", side="no", qty=3, price=0.97, fee=0.01)}
    state["results"] = {"A": "no", "B": "yes"}
    out = pilot(api, state, datetime(2026, 12, 13, 5, 1, 40, tzinfo=timezone.utc)).tick()
    assert out["halted"] and state["halted"]
    assert not api.resting
    n = len(api.placed)
    pilot(api, state, datetime(2026, 12, 14, 0, 7, 40, tzinfo=timezone.utc)).tick()
    assert len(api.placed) == n


def test_kill_switch_cancels_and_places_nothing():
    api, state = FakeApi(books()), {}
    pilot(api, state, datetime(2026, 12, 13, 0, 4, 40, tzinfo=timezone.utc)).tick()
    out = pilot(api, state, datetime(2026, 12, 13, 0, 7, 40, tzinfo=timezone.utc), kill=lambda: True).tick()
    assert out["killed"] and api.placed == []


def test_fills_book_our_side_and_marks():
    api, state = FakeApi(books()), {}
    for m in (4, 7):
        pilot(api, state, datetime(2026, 12, 13, 0, m, 40, tzinfo=timezone.utc)).tick()
    no_oid = next(o for o, v in state["orders"].items() if v["side"] == "no")
    api.fills = [{"fill_id": "F1", "order_id": no_oid, "count_fp": "3.00", "yes_price_dollars": "0.0300", "fee_cost": "0.01"}]
    api.resting.discard(no_oid)
    out = pilot(api, state, datetime(2026, 12, 13, 0, 10, 40, tzinfo=timezone.utc)).tick()
    f = state["fills"]["F1"]
    assert (f["side"], f["price"], f["qty"]) == ("no", 0.97, 3.0)
    assert state["orders"][no_oid]["status"] == "closed"
    # NO bid = 1 - yes_ask 0.04 = 0.96: marked 3 x (0.96 - 0.97) - 0.01
    assert abs(out["money"]["total"] - (-0.04)) < 1e-9


def test_unmarked_lot_counts_at_cost_not_zero():
    st = {"fills": {"f": dict(ticker="Y", side="yes", qty=27, price=0.97, fee=0)}}
    assert dl.pnl(st, {})["total"] == 0.0
    assert not dl.should_halt(dl.pnl(st, {}))


def test_safe_rows_and_order_guard():
    rows = [dict(side="yes", price=0.97, qty=3), dict(side="yes", price=0.98, qty=3), dict(side="no", price=0.5, qty=4)]
    assert dl.safe_rows(rows) == rows[:1]
    k = og.Known(decided_live=True)
    order = {"order_id": "x", "client_order_id": "dv-abc", "created_time": "2026-12-13T00:00:00Z", "status": "resting"}
    now = datetime(2026, 12, 13, 0, 5, tzinfo=timezone.utc).timestamp()
    assert og.classify(order, k, now).kind == og.OK
    assert og.classify(order, og.Known(decided_live=False), now).kind == og.GHOST


def test_stray_order_of_ours_blocks_its_market_and_counts():
    api, state = FakeApi(books()), {}
    api.extra = [{"order_id": "lost", "client_order_id": "dv-lost", "ticker": "KXANTHVREQ-12DEC26-T9P5", "side": "bid",
                  "yes_price_dollars": "0.9700", "remaining_count_fp": "3.00"}]
    api.cash = 6.0
    for m in (4, 7):
        out = pilot(api, state, datetime(2026, 12, 13, 0, m, 40, tzinfo=timezone.utc)).tick()
    assert "KXANTHVREQ-12DEC26-T9P5" not in {b["ticker"] for b in api.placed}
    assert out["budget"] == round(6.0 - 2.91, 2) and len(api.placed) == 1
    assert dl.stray_collateral([{"side": "ask", "yes_price_dollars": "0.03", "remaining_count_fp": "3"}]) == 2.91
