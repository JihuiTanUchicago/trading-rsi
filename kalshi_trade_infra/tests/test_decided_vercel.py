from datetime import date, datetime, timezone

from app import decided_watch_run as dw
from app.services import decided_vercel as dv


def test_event_tickers():
    ev = dv.lab_events(date(2026, 12, 6))
    assert ("KXANTHVREQ-06DEC26", "anthropic", "requests") in ev and len(ev) == 12
    assert dv.oss_event(date(2026, 10, 28)) == "KXOPENSOURCESHARE-26OCT29"


def test_values_finality_and_winner():
    rows = [{"day": "2026-12-06T00:00:00.000Z", "metric": "requests", "chef_values": [["anthropic", 5.62]]},
            {"day": "2026-12-07T00:00:00.000Z", "metric": "requests", "chef_values": [["anthropic", 1.0]]}]
    assert dv.api_values(rows, date(2026, 12, 6)) == {("requests", "anthropic"): 5.62}
    assert not dv.is_final({"a": 1.0}, {"a": 1.0}, 1) and dv.is_final({"a": 1.0}, {"a": 1.0}, 3)
    assert not dv.is_final({"a": 1.0}, {"a": 1.1}, 30) and not dv.is_final(None, {"a": 1.0}, 30)
    assert dv.winner(5.62, 5.0) == "yes" and dv.winner(5.62, 6.0) == "no" and dv.winner(5.62, 5.4) is None


def test_plan_bids_above_best_bid_takes_cheap_ask_and_caps_budget():
    mk = [dict(ticker="A", floor_strike=5.0, yes_bid_dollars="0.93", yes_ask_dollars="0.99"),   # yes wins, bid 0.93 -> 0.97
          dict(ticker="B", floor_strike=6.0, yes_bid_dollars="0.04", yes_ask_dollars="0.08"),   # no wins, no ask 0.96 -> take
          dict(ticker="C", floor_strike=5.5, yes_bid_dollars="0.50", yes_ask_dollars="0.60"),   # too close: skipped
          dict(ticker="D", floor_strike=4.0, yes_bid_dollars="0.98", yes_ask_dollars="0.99")]   # best bid 0.98: no level beats it
    p = dv.plan(mk, lambda m: 5.62)
    assert [(x["ticker"], x["side"], x["action"], x["price"]) for x in p] == [("A", "yes", "bid", 0.97), ("B", "no", "take", 0.96)]
    assert len(dv.plan(mk, lambda m: 5.62, budget=3.0)) == 1


def test_tick_waits_for_final_then_plans():
    day = date(2026, 12, 6)

    def vget(url):
        if "weightClass" in url:
            return [{"day": "2026-12-06T00:00:00Z", "metric": "tokens", "chef_values": [["Open Weights", 64.04]]}]
        return [{"day": "2026-12-06T00:00:00Z", "metric": "requests", "chef_values": [["anthropic", 5.62]]}]
    calls, saved = [], {}

    def kget(path, params):
        calls.append(params["event_ticker"])
        if params["event_ticker"] == "KXANTHVREQ-06DEC26":
            return {"markets": [dict(ticker="KXANTHVREQ-06DEC26-T5", floor_strike=5.0, yes_bid_dollars="0.90",
                                     yes_ask_dollars="0.99", status="active")]}
        return {"markets": []}
    now = datetime(2026, 12, 7, 0, 3, tzinfo=timezone.utc)
    r = dw.tick(now, vget=vget, kget=kget, load_state=lambda d: None, save=saved.__setitem__, sleep=lambda s: None, log=lambda *a: None)
    assert r["final"] is False and not calls
    prev = saved["research-watch/decided/state/2026-12-06.json"]
    r = dw.tick(now, vget=vget, kget=kget, load_state=lambda d: prev, save=saved.__setitem__, sleep=lambda s: None, log=lambda *a: None)
    assert r["final"] and len(calls) == 13 and calls[-1] == "KXOPENSOURCESHARE-26DEC07"
    assert r["plan"][0]["ticker"] == "KXANTHVREQ-06DEC26-T5" and r["plan"][0]["price"] == 0.97
    late = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)
    calls.clear()
    dw.tick(late, vget=vget, kget=kget, load_state=lambda d: prev, save=saved.__setitem__, sleep=lambda s: None, log=lambda *a: None)
    assert calls == ["KXOPENSOURCESHARE-26DEC07"]
    assert dw.tick(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc), vget=vget, kget=kget)["skipped"]
