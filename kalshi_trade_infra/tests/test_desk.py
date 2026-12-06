"""Prop desk: tape recorder, structural scan, frozen-lead forward, and the book's kill rules."""
import math

import numpy as np
import pandas as pd
import pytest

from app.services import desk_book as book
from app.services import desk_scan as ds
from data_pipeline import kalshi_tape as kt

T0 = 1_790_000_000.0


def _m(tk, ev, result, close, exp=None):
    return {"ticker": tk, "event_ticker": ev, "result": result, "status": "finalized",
            "close_time": pd.Timestamp(close, unit="s", tz="UTC").isoformat(),
            "expected_expiration_time": None if exp is None else pd.Timestamp(exp, unit="s", tz="UTC").isoformat(),
            "can_close_early": exp is not None}  # noqa: E501


def test_maker_pnl_fee_and_ex_ante_time_to_close():
    # YES takers at 7c then 8c, 10 contracts each, on a market that settles NO. The 8c print clears the
    # 7c level, so a 3-contract order at the back of 7c fills (3 contracts, keeps 7c each); nothing
    # clears 8c, so no fill there.
    rows = [["A-1-X", int((T0 + 60) * 1000), 0.07, 10.0, 1], ["A-1-X", int((T0 + 70) * 1000), 0.08, 10.0, 1]]
    markets = {"A-1-X": _m("A-1-X", "A-1", "no", close=T0 + 3 * 86400, exp=T0 + 600)}
    df = ds.add_state(ds.tape_frame(rows), {"A-1-X": "A-1"})
    cells, uns = ds.cells_for_tape(df, markets, {"A": "Sports"})
    assert uns == [] and len(cells) == 1
    r = cells.iloc[0]
    assert r.side == "yes" and r.band == "05-10" and r.category == "Sports"
    # expected_expiration (9 min after the print) is the ex-ante end, not the actual close 3 days later
    assert r.ttc == "<15m"
    assert r.n == pytest.approx(3) and r.g == pytest.approx(0.21)
    fee3 = math.ceil(round(0.0175 * 3 * 0.07 * 0.93 * 100, 6)) / 100 / 3
    assert r.fee == pytest.approx(3 * fee3)
    assert (r.mk, r.mw, r.mp) == (1, 0.0, pytest.approx(0.07))
    assert r.nv == 20 and r.gv == pytest.approx(1.5)   # the all-volume view, kept for comparison only


def test_back_of_queue_fill_needs_the_level_cleared():
    rows = [
        ["Q-1-X", int(T0 * 1000), 0.40, 5, 1],          # YES taker at 40c ...
        ["Q-1-X", int((T0 + 5) * 1000), 0.40, 5, 1],    # ... same level again: not yet cleared
        ["Q-1-X", int((T0 + 10) * 1000), 0.42, 1, 1],   # higher YES price within 60s: 40c was cleared
        ["Q-1-X", int((T0 + 20) * 1000), 0.30, 2, 0],   # NO taker at YES 30c ...
        ["Q-1-X", int((T0 + 200) * 1000), 0.29, 1, 0],  # ... lower, but 180s later: too late to count
        ["Q-1-X", int((T0 + 300) * 1000), 0.60, 1, 1],  # YES taker, next YES print is LOWER: not cleared
        ["Q-1-X", int((T0 + 310) * 1000), 0.55, 1, 1],
    ]
    df = ds.tape_frame(rows)
    df["ticker"] = df.ticker.astype("category")
    assert list(ds.level_cleared(df)) == [True, True, False, False, False, False, False]


def test_a_huge_market_weighs_the_same_as_a_small_one():
    # 1,000 contracts of losing longshot flow in one market, 3 in another that the longshot won: the
    # capped order fills 3 contracts in each, so the desk's P&L is ~0, not the all-volume +7c
    rows = []
    for tk, n in (("H-1-X", 1000), ("H-2-X", 3)):
        rows += [[tk, int(T0 * 1000), 0.07, n, 1], [tk, int((T0 + 1) * 1000), 0.09, 1, 1]]
    markets = {"H-1-X": _m("H-1-X", "H-1", "no", close=T0 + 3600), "H-2-X": _m("H-2-X", "H-2", "yes", close=T0 + 3600)}
    df = ds.add_state(ds.tape_frame(rows), {"H-1-X": "H-1", "H-2-X": "H-2"})
    cells, _ = ds.cells_for_tape(df, markets, {})
    assert cells.n.sum() == pytest.approx(6)
    assert cells.g.sum() == pytest.approx(3 * 0.07 + 3 * (0.07 - 1.0))
    assert cells.gv.sum() / cells.nv.sum() > 0.05


def test_tail_z_and_power_sized_judging():
    # 0 taker wins where the prices implied 9.2: strongly negative z; wins equal to priced: ~0
    assert ds.tail_z([0.0], [9.2], [9.2 * 0.07])[0] < -2.9
    assert abs(ds.tail_z([5.0], [5.0], [0.5])[0]) < 1e-9
    # n = 4 z^2 k / t^2, floored at the minimum and capped
    assert ds.judge_events([100], [2.0])[0] == math.ceil(4 * ds.POWER_Z ** 2 * 100 / 4)
    assert ds.judge_events([100], [50.0])[0] == ds.FORWARD_JUDGE_EVENTS
    assert ds.judge_events([100], [0.1])[0] == ds.MAX_JUDGE_EVENTS


def test_an_early_close_is_never_the_ex_ante_end():
    # a match scheduled to end at T0+4h that actually ended at T0+1h: a print at T0+55m is 3h+ from
    # the end a trader could see, not "<15m" (the v1 look-ahead)
    m = _m("T-1-X", "T-1", "no", close=T0 + 3600, exp=T0 + 4 * 3600)
    assert ds.ex_ante_end(m) == pytest.approx(T0 + 4 * 3600)
    rows = [["T-1-X", int((T0 + 3300) * 1000), 0.07, 5, 1], ["T-1-X", int((T0 + 3310) * 1000), 0.08, 1, 1]]
    cells, _ = ds.cells_for_tape(ds.add_state(ds.tape_frame(rows), {"T-1-X": "T-1"}), {"T-1-X": m}, {})
    assert set(cells.ttc) == {"1-4h"}
    # a market that closes on schedule keeps its close_time; an early-closer with no schedule has none
    fixed = _m("K-1-X", "K-1", "no", close=T0 + 3600)
    assert ds.ex_ante_end(fixed) == pytest.approx(T0 + 3600)
    assert ds.ex_ante_end(dict(fixed, can_close_early=True)) is None
    # older market files carry no flag: an expected_expiration_time is taken over the close
    assert ds.ex_ante_end(dict(m, can_close_early=None)) == pytest.approx(T0 + 4 * 3600)


def test_extra_table_has_market_age_and_session():
    m = _m("A-1-X", "A-1", "no", close=T0 + 86400)
    t = T0 - (T0 % 86400) + 6 * 3600 + 86400                                    # 06:00 UTC: US night
    m["open_time"] = pd.Timestamp(t - 1800, unit="s", tz="UTC").isoformat()   # opened 30 min before the print
    m["close_time"] = pd.Timestamp(t + 86400, unit="s", tz="UTC").isoformat()
    rows = [["A-1-X", int(t * 1000), 0.07, 5, 1], ["A-1-X", int((t + 5) * 1000), 0.08, 1, 1]]
    df = ds.add_state(ds.tape_frame(rows), {"A-1-X": "A-1"})
    cells, _ = ds.cells_for_tape(df, {"A-1-X": m}, {}, dims=ds.EXTRA_DIMS)
    r = cells.iloc[0]
    assert (r.age, r.sess, r.n) == ("<1h", "night", 3)


def test_bh_runs_over_both_tables_and_far_leads_park():
    from app import desk_run as dr
    rng = np.random.default_rng(3)
    rows = (_synthetic_cells(60, 0.05, 0.02, T0, rng, series="REAL")
            + _synthetic_cells(30, 0.05, 0.02, T0 + 100 * 3600, rng, series="REAL"))
    R1 = ds.scan(pd.DataFrame(rows), holdout_from=T0 + 100 * 3600, flag=False)
    assert "lead" not in R1
    R = ds.flag_leads(pd.concat([R1, R1.assign(dims="side/band/age", cell="yes/05-10/<1h")], ignore_index=True))
    assert R[R.dims == "side/band/age"].lead.any() and R[R.dims == "side/band"].lead.any()
    assert len(R) == 2 * len(R1)   # one BH family over both tables
    lead = dict(judge_at=60, h_events=14, frozen_ts=T0, dims="side/band/age")
    assert dr.lead_table(lead) == "extra"
    assert dr.judge_eta_days(lead, {"events": 0}, T0 + 86400) == pytest.approx(60.0)        # holdout rate 1/day
    assert dr.judge_eta_days(lead, {"events": 0}, T0 + 8 * 86400) is None                   # a week, no events
    base = dict(id="x", level="series", group="S", dims="side/band", cell="yes/05-10")
    assert book.lead_row(base, {"eta_days": None})["action"] == "park"
    assert book.lead_row(base, {"eta_days": 200})["action"] == "park"
    assert book.lead_row(base, {"eta_days": 30})["action"] == "keep"
    assert book.lead_row(base, {"eta_days": None, "verdict": "fail"})["action"] == "stop"


def test_new_series_are_reported_once(monkeypatch):
    from app import desk_run as dr
    store = {dr.PREFIX + "/series_seen.json": ["KXA"]}
    monkeypatch.setattr(dr, "_json", lambda s3, k, gz=False: {"KXA": "Mentions", "KXB": "Mentions", "KXC": "Sports"} if k.endswith("series.json.gz") else store.get(k))
    monkeypatch.setattr(dr, "_put_json", lambda s3, k, obj, content_type=None: store.__setitem__(k, obj))
    assert dr.new_series(None) == {"Mentions": ["KXB"], "Sports": ["KXC"]}
    assert dr.new_series(None) == {}
    md = book.markdown(dict(new_series={"Mentions": ["KXB"]}))
    assert "New series" in md and "KXB" in md


def test_unsettled_markets_are_held_back():
    rows = [["B-1-X", int(T0 * 1000), 0.5, 1.0, 0]]
    m = _m("B-1-X", "B-1", "", close=T0 + 100)
    m["status"] = "active"
    df = ds.add_state(ds.tape_frame(rows), {"B-1-X": "B-1"})
    cells, uns = ds.cells_for_tape(df, {"B-1-X": m}, {})
    assert cells.empty and uns == ["B-1-X"]


def test_state_flags_live_and_move_are_ex_ante():
    rows = [
        ["E-1-A", int(T0 * 1000), 0.30, 1, 1],
        ["E-1-B", int((T0 + 10) * 1000), 0.50, 1, 1],
        ["E-1-A", int((T0 + 20) * 1000), 0.95, 1, 1],    # A jumps from <70c to >=90c: event goes live
        ["E-1-B", int((T0 + 30) * 1000), 0.40, 1, 0],    # after the trigger: live
        ["E-1-B", int((T0 + 400) * 1000), 0.20, 1, 0],   # 5+ min after 0.40: -20c move, a NO taker chases it
    ]
    df = ds.add_state(ds.tape_frame(rows), {"E-1-A": "E-1", "E-1-B": "E-1"})
    b = df[df.ticker == "E-1-B"].sort_values("t")
    assert list(b.live) == ["pre", "live", "live"]
    assert list(b.move) == ["flat", "flat", "chase"]


def _synthetic_cells(n_events, edge, noise, t_start, rng, series="S", band="05-10", taker_wins=0.0, priced=0.075):
    out = []
    for i in range(n_events):
        n = 100.0
        g = n * (edge + noise * rng.standard_normal())
        out.append(dict(category="C", series=series, event="%s-%d-%d" % (series, int(t_start), i), side="yes", band=band,
                        ttc="1-4h", live="pre", move="flat", size="small", n=n, g=g, fee=0.0, k=1,
                        mk=1, mw=taker_wins, mp=priced, mp2=priced * priced, nv=n, gv=g, t0=t_start + i * 3600))
    return out


def test_scan_finds_a_real_cell_and_ignores_noise():
    rng = np.random.default_rng(1)
    rows = (_synthetic_cells(60, 0.05, 0.02, T0, rng, series="REAL")
            + _synthetic_cells(30, 0.05, 0.02, T0 + 100 * 3600, rng, series="REAL")
            + _synthetic_cells(60, 0.0, 0.05, T0, rng, series="NOISE", band="35-50", taker_wins=0.4, priced=0.4)
            + _synthetic_cells(30, 0.0, 0.05, T0 + 100 * 3600, rng, series="NOISE", band="35-50", taker_wins=0.4, priced=0.4))
    C = pd.DataFrame(rows)
    R = ds.scan(C, holdout_from=T0 + 100 * 3600, improve_c=0.01)
    leads = R[R.lead]
    assert set(leads.group) == {"REAL", "C"}             # the series and its category view
    assert all(c.startswith("yes/05-10") for c in leads.cell)
    top = leads[leads.group == "REAL"].iloc[0]
    assert top.d_events == 60 and top.h_events == 30
    assert top.d_c == pytest.approx(4.0, abs=0.6)       # 5c edge minus the 1c improvement
    assert top.d_taker_wins == 0 and top.d_tail_z < -1.645 and top.judge_at >= ds.FORWARD_JUDGE_EVENTS
    assert not R[R.group == "NOISE"].lead.any()


def test_a_cell_whose_takers_win_as_priced_is_no_lead():
    # same P&L as the real cell, but takers won exactly as often as the prices said: no tail evidence
    rng = np.random.default_rng(1)
    rows = (_synthetic_cells(60, 0.05, 0.02, T0, rng, series="FLAT", taker_wins=0.075)
            + _synthetic_cells(30, 0.05, 0.02, T0 + 100 * 3600, rng, series="FLAT", taker_wins=0.075))
    R = ds.scan(pd.DataFrame(rows), holdout_from=T0 + 100 * 3600)
    assert not R.lead.any()


def test_clustered_stats_match_the_ratio_formula():
    ev = pd.DataFrame(dict(k=["x"] * 3, n=[10.0, 20.0, 30.0], net=[1.0, -1.0, 3.0], g=[0, 0, 0]))
    s = ds._agg_stats(ev, ["k"]).iloc[0]
    m = 3.0 / 60.0
    r = np.array([1 - m * 10, -1 - m * 20, 3 - m * 30])
    se = math.sqrt((r ** 2).sum() * 3 / 2) / 60
    assert s.c == pytest.approx(100 * m) and s.t == pytest.approx(m / se)


def test_forward_counts_only_events_after_the_freeze_and_judges_once():
    rng = np.random.default_rng(2)
    before = _synthetic_cells(40, 0.05, 0.01, T0, rng)
    after = _synthetic_cells(ds.FORWARD_JUDGE_EVENTS, 0.03, 0.01, T0 + 1000 * 3600, rng)
    C = pd.DataFrame(before + after)
    lead = dict(level="series", group="S", dims="side/band", cell="yes/05-10", frozen_ts=T0 + 999 * 3600)
    f = ds.forward(C, lead)
    assert f["events"] == ds.FORWARD_JUDGE_EVENTS and f["verdict"] == "pass"
    f2 = ds.forward(pd.DataFrame(before + after[:5]), lead)
    assert f2["events"] == 5 and f2["verdict"] == "accumulating"


def test_account_values_and_pnl_since_start():
    a = book.account_values({"balance": 3376, "portfolio_value": 0,
                             "balance_breakdown": [{"exchange_index": 0, "balance": "24.89"}, {"exchange_index": 2, "balance": "8.87"}]})
    assert a["total"] == pytest.approx(33.76) and a["pnl_since_start"] == pytest.approx(33.76 - book.START_USD)
    assert a["shards"] == {"0": 24.89, "2": 8.87}
    b = book.account_values({"balance_dollars": "30.00", "portfolio_value_dollars": "2.50"})
    assert b["total"] == pytest.approx(32.5)


def test_mention_kill_rule_fires_only_at_30_settled_events():
    losing = [dict(contracts=10, pnl=-0.1, done=True) for _ in range(29)] + [dict(contracts=10, pnl=5, done=False)]
    assert book.mention_live_tally(losing)["action"] == "keep"
    losing.append(dict(contracts=10, pnl=-0.1, done=True))
    t = book.mention_live_tally(losing)
    assert t["events"] == 30 and t["c"] < 0 and t["action"] == "stop" and t["open_events"] == 1


def test_mention_tally_says_how_many_events_a_4c_edge_needs():
    ev = [dict(done=True, contracts=12, pnl=(1.5 if i % 2 else -0.8)) for i in range(22)]
    t = book.mention_live_tally(ev)
    assert t["t"] > 0 and t["events_for_4c"] > 22


def test_implication_catcher_retires_when_nothing_is_fillable():
    rep = {"summary": {"triggers": 15, "triggers_with_fill": 0, "settled_triggers": 0, "verdict": "collecting"}}
    assert book.evaluate("implication-lag-catcher", rep)["action"] == "retire"
    rep["summary"]["triggers"] = 8
    assert book.evaluate("implication-lag-catcher", rep)["action"] == "keep"


def test_report_leads_with_the_account():
    md = book.markdown(dict(generated_at="x", account=book.account_values({"balance_dollars": "33.76"}), strategies=[], scan={}))
    first = [l for l in md.splitlines() if l.strip()][1]
    assert first.startswith("**Kalshi account $33.76**") and "-16.98 vs the $50.74 start" in first


def test_tape_compact_and_days():
    r = kt.compact({"ticker": "X", "created_time": "2026-11-01T00:00:01.5Z", "yes_price_dollars": "0.0700",
                    "count_fp": "2.50", "taker_side": "yes"})
    assert r == ["X", 1793491201500, 0.07, 2.5, 1]
    assert kt.compact({"ticker": "X"}) is None
    assert kt.day_range("2026-11-30:2026-12-02") == ["2026-11-30", "2026-12-01", "2026-12-02"]
    assert kt.settled({"result": "no"}) and not kt.settled({"result": "", "status": "active"})


class _FakeS3(kt.S3Store):
    def __init__(self):
        self.objs = {}
        self.s3 = self

    def head_object(self, Bucket, Key):
        if Key not in self.objs:
            raise KeyError(Key)

    def put_object(self, Bucket, Key, Body, **kw):
        self.objs[Key] = Body


class _FakeClient:
    def __init__(self):
        self.paths = []

    def get(self, path, params=None):
        self.paths.append(path)
        if params.get("cursor"):
            return {"trades": [], "cursor": None}
        return {"cursor": "c1", "trades": [
            {"ticker": "KXMVEFOO-1", "created_time": "2026-11-01T00:00:01Z", "yes_price_dollars": "0.5", "count_fp": "3"},
            {"ticker": "KXHIGHNY-1-B", "created_time": "2026-11-01T00:00:02Z", "yes_price_dollars": "0.5", "count_fp": "1", "taker_side": "no"},
        ]}


def test_pull_hour_skips_parlays_uses_historical_before_cutoff_and_is_idempotent():
    import gzip, json
    s3, cl = _FakeS3(), _FakeClient()
    day_ts = 1793491200  # 2026-11-01T00:00Z
    n, tick = kt.pull_hour(cl, s3, "2026-11-01", 0, cutoff_ts=day_ts + 7200)
    assert n == 1 and tick == {"KXHIGHNY-1-B"}
    assert cl.paths[0] == "/historical/trades"
    body = json.loads(gzip.decompress(s3.objs[kt.slice_key("2026-11-01", 0)]))
    assert [r[0] for r in body["rows"]] == ["KXHIGHNY-1-B"] and body["skipped"] == {"KXMVEFOO": 3.0}
    assert kt.pull_hour(cl, s3, "2026-11-01", 0, cutoff_ts=None) == (-1, None)   # already there
    kt.pull_hour(cl, s3, "2026-11-01", 5, cutoff_ts=day_ts + 7200)
    assert cl.paths[-1] == "/markets/trades"


class _SeqCursor:
    """Answers each execute with the next canned result set."""

    def __init__(self, results):
        self.results = list(results)
        self.cur = []

    def execute(self, sql, params=None):
        self.cur = self.results.pop(0)

    def fetchall(self):
        return self.cur


def test_mention_events_since_adds_exit_fills_and_marks_open_events():
    from datetime import datetime
    from app.adapters.kalshi import mention_pilot_repository as mrepo
    cur = _SeqCursor([
        [dict(id=1, event_ticker="E1", ticker="E1-A", status="closed", pnl=0.30),
         dict(id=2, event_ticker="E1", ticker="E1-B", status="closed", pnl=0.0),
         dict(id=3, event_ticker="E2", ticker="E2-A", status="open", pnl=None)],
        [dict(position_id=2, p=0.05)],
        [dict(ticker="E1-A", q=3), dict(ticker="E1-B", q=2.5), dict(ticker="E2-A", q=3)],
    ])
    ev = {e["event"]: e for e in mrepo.events_since(cur, 1, datetime(2026, 11, 18))}
    assert ev["E1"] == dict(event="E1", contracts=5.5, pnl=pytest.approx(0.35), done=True)
    assert ev["E2"]["done"] is False and ev["E2"]["contracts"] == 3


def test_a_429_pauses_every_thread_and_is_counted(monkeypatch):
    class R:
        def __init__(self, code):
            self.status_code, self.text = code, ""

        def json(self):
            return {"ok": 1}
    codes = [429, 200]
    cl = kt.Client(rate=1000)
    monkeypatch.setattr(cl.s, "get", lambda *a, **k: R(codes.pop(0)))
    slept = []
    monkeypatch.setattr(kt.time, "sleep", lambda s: slept.append(s))
    assert cl.get("/x") == {"ok": 1}
    assert cl.throttled == 1 and max(slept) >= kt.PAUSE_429_S - 0.01   # the next call waited out the pause
