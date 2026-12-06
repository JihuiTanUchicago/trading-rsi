from app.services import ladder_watch as lw
from data_pipeline.kalshi_fees import taker_fee_dollars


def mk(t, e, st, floor=None, cap=None, bid=None, ask=None, bsz=10, asz=10):
    return dict(ticker=t, event_ticker=e, strike_type=st, floor_strike=floor, cap_strike=cap,
                yes_bid_dollars=None if bid is None else "%.4f" % bid, yes_ask_dollars=None if ask is None else "%.4f" % ask,
                yes_bid_size_fp="%.2f" % bsz, yes_ask_size_fp="%.2f" % asz, expected_expiration_time="2026-12-07T04:00:00Z")


E = "KXNBATEAMTOTAL-26DEC01ATLMIA"


def test_subjects_split_team_ladders():
    rows = [mk(E + "-ATL96", E, "greater", 95.5), mk(E + "-ATL98", E, "greater", 97.5),
            mk(E + "-MIA101", E, "greater", 100.5), mk(E + "-MIA103", E, "greater", 102.5)]
    keys = sorted(k for k, _ in lw.structures(rows)["ladder"])
    assert keys == [E + "|ATL", E + "|MIA"]


def test_ladder_break_net_of_fees_and_sizes():
    # lower strike ask 40c, higher strike bid 50c: buy YES low + NO high costs 0.40 + 0.50 < 1
    rows = [mk(E + "-ATL96", E, "greater", 95.5, bid=0.38, ask=0.40), mk(E + "-ATL98", E, "greater", 97.5, bid=0.50, ask=0.52)]
    b = lw.breaks(rows, taker_fee_dollars)
    assert len(b) == 1 and b[0]["buy_yes"] == E + "-ATL96" and b[0]["buy_no"] == E + "-ATL98"
    fee = (taker_fee_dollars(3, 0.40) + taker_fee_dollars(3, 0.50)) / 3
    assert abs(b[0]["net"] - round(0.10 - fee, 4)) < 1e-9
    rows[1]["yes_bid_size_fp"] = "2.00"           # too thin for a 3-contract order
    assert lw.breaks(rows, taker_fee_dollars) == []


def test_consistent_ladder_has_no_break():
    rows = [mk(E + "-ATL96", E, "greater", 95.5, bid=0.60, ask=0.61), mk(E + "-ATL98", E, "greater", 97.5, bid=0.55, ask=0.56)]
    assert lw.breaks(rows, taker_fee_dollars) == []


def test_bracket_buy_and_cross():
    e = "KXHIGHNY-26DEC07"
    rows = [mk(e + "-T40", e, "less", cap=40, ask=0.20), mk(e + "-B40.5", e, "between", 40, 41, ask=0.20),
            mk(e + "-T41", e, "greater", 41, ask=0.40)]
    b = lw.breaks(rows, taker_fee_dollars)
    assert [x["kind"] for x in b] == ["bracket_buy"] and b[0]["net"] > 0.15
    s = "KXNBASPREAD-26DEC06BOSNYK"
    g = "KXNBAGAME-26DEC06BOSNYK"
    rows = [mk(g + "-BOS", g, None, ask=0.50, bid=0.49), mk(s + "-BOS3", s, "greater", 2.5, bid=0.56, ask=0.57),
            mk(s + "-BOS6", s, "greater", 5.5, bid=0.40, ask=0.41)]
    st = lw.structures(rows)
    assert st["cross"] and st["cross"][0][1][0]["ticker"] == g + "-BOS"
    kinds = [x["kind"] for x in lw.breaks(rows, taker_fee_dollars)]
    assert "cross" in kinds   # spread by over 2.5 bid 56c above the game ask 50c


def test_tracker_counts_only_two_look_episodes():
    tr = lw.Tracker()
    b = dict(kind="ladder", key="k", buy_yes="a", buy_no="b", net=0.05)
    assert tr.update([b], 0) == []
    assert tr.update([dict(b, net=0.03)], 120) == []
    closed = tr.update([], 240)
    assert closed[0]["looks"] == 2 and closed[0]["exec_net"] == 0.03
    tr.update([dict(b, key="flash")], 300)
    flash = tr.update([], 420)
    assert flash[0]["exec_net"] is None
    s = lw.summarize(closed + flash)
    assert s["ladder"] == dict(episodes=2, executable=1, usd=0.09)


def test_watch_poll_with_fake_api():
    from app import ladder_watch_run as run
    rows = [mk(E + "-ATL96", E, "greater", 95.5, bid=0.38, ask=0.40), mk(E + "-ATL98", E, "greater", 97.5, bid=0.50, ask=0.52)]
    calls = []

    def get(path, params):
        calls.append(params["series_ticker"])
        return {"markets": rows if params["series_ticker"] == "KXNBATEAMTOTAL" else []}
    w = run.Watch(["KXNBATEAMTOTAL"], get=get, sleep=lambda s: None, log=lambda *a: None)
    assert len(w.poll()) == 1 and len(w.poll()) == 1
    w.tracker.update([], 1e12)
    assert calls and w.polls == 2


def test_game_pair_both_sides():
    e = "KXNBAGAME-26DEC07ATLMIA"
    rows = [mk(e + "-ATL", e, None, bid=0.55, ask=0.56), mk(e + "-MIA", e, None, bid=0.52, ask=0.53)]
    b = lw.breaks(rows, taker_fee_dollars)          # bids sum 1.07: NO on both costs 0.93, pays 1
    assert [x["kind"] for x in b] == ["pair_sell"]
    assert abs(b[0]["net"] - round(0.07 - (taker_fee_dollars(3, 0.45) + taker_fee_dollars(3, 0.48)) / 3, 4)) < 1e-9
    rows = [mk(e + "-ATL", e, None, bid=0.40, ask=0.41), mk(e + "-MIA", e, None, bid=0.50, ask=0.51)]
    assert [x["kind"] for x in lw.breaks(rows, taker_fee_dollars)] == ["pair_buy"]
    rows = [mk(e + "-ATL", e, None, bid=0.48, ask=0.50), mk(e + "-MIA", e, None, bid=0.50, ask=0.52)]
    assert lw.breaks(rows, taker_fee_dollars) == []
    assert lw.structures(rows[:1])["pair"] == []
