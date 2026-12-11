import gzip
import json
from datetime import datetime, timezone

from app import settle_watch_run as sw


def test_merge_drops_disabled_adds_rt_extract_and_refuses_other_hosts():
    out = sw.merge_sources([dict(name="a", url="https://vercel.com/x"), dict(name="b", url="https://openrouter.ai/y")],
                           [dict(name="b", disabled=True), dict(name="rt", url="https://www.rottentomatoes.com/m/x"),
                            dict(name="evil", url="https://evil.example.com/z"), dict(name="p", url="https://vercel.com/q", method="DELETE")])
    names = {s["name"]: s for s in out}
    assert set(names) == {"a", "rt"} and names["rt"]["extract"] == sw.RT_EXTRACT


def test_interval_fast_window_wraps_midnight_and_render_dates():
    src = dict(every_s=300, fast_every_s=60, fast_utc=["23:00", "01:15"])
    at = lambda h, m: datetime(2026, 12, 6, h, m, tzinfo=timezone.utc)  # noqa: E731
    assert sw.interval(src, at(23, 30)) == 60 and sw.interval(src, at(1, 0)) == 60 and sw.interval(src, at(12, 0)) == 300
    assert sw.render("x?from={today}&to={yesterday}", at(0, 5)) == "x?from=2026-12-06&to=2026-12-05"


def test_watch_saves_only_changes_and_indexes_every_fetch():
    bodies = iter(['<x>"criticsScore":{"scorePercent":"43%"}</x>', '<y>"criticsScore":{"scorePercent":"43%"}</y>',
                   '"criticsScore":{"scorePercent":"45%"}'])
    puts, clock = {}, [1765000000.0]
    w = sw.Watch(sw.merge_sources([], [dict(name="rt", url="https://www.rottentomatoes.com/m/x", every_s=60)]),
                 fetch=lambda u: (200, next(bodies)), put=lambda k, b: puts.__setitem__(k, b), now=lambda: clock[0])
    for _ in range(3):
        assert [s["name"] for s in w.due()] == ["rt"]
        w.run_one(w.due()[0])
        assert w.due() == []
        clock[0] += 61
    raw = sorted(k for k in puts if "/raw/" in k)
    assert len(raw) == 2 and json.loads(gzip.decompress(puts[raw[1]]))["matches"] == ['"criticsScore":{"scorePercent":"45%"}']
    w.flush_index("r1")
    idx = [json.loads(v) for k, v in puts.items() if "/index/" in k][0]
    assert [r[3] for r in idx] == [True, False, True] and w.stats == dict(fetches=3, ok=3, changed=2, errors=0)


def test_failed_fetch_is_recorded_not_raised():
    def boom(u):
        raise RuntimeError("down")
    w = sw.Watch([dict(name="v", url="https://vercel.com/a")], fetch=boom, put=None, now=lambda: 1.0)
    r = w.run_one(w.sources[0])
    assert r["status"] is None and "down" in r["body"] and w.stats["errors"] == 1


def test_kalshi_series_source_saves_book_rows_on_change():
    books = iter([[{"ticker": "KXRT-X-55", "yes_bid_dollars": "0.40", "yes_bid_size_fp": "10", "yes_ask_dollars": "0.44",
                    "yes_ask_size_fp": "5", "last_price_dollars": "0.42", "volume_fp": "100"}],
                  [{"ticker": "KXRT-X-55", "yes_bid_dollars": "0.40", "yes_bid_size_fp": "10", "yes_ask_dollars": "0.44",
                    "yes_ask_size_fp": "5", "last_price_dollars": "0.42", "volume_fp": "100"}]])
    puts, clock = {}, [1765000000.0]
    srcs = sw.merge_sources([], [dict(name="k", kalshi_series="KXRT", every_s=60), dict(name="bad", kalshi_series="x; rm")])
    assert [s["name"] for s in srcs] == ["k"]
    w = sw.Watch(srcs, put=lambda k, b: puts.__setitem__(k, b), now=lambda: clock[0], kalshi=lambda s: next(books))
    r1 = w.run_one(srcs[0])
    clock[0] += 61
    r2 = w.run_one(srcs[0])
    assert r1["matches"] == [["KXRT-X-55", 0.40, 10.0, 0.44, 5.0, 0.42, 100.0]] and r1["changed"] and not r2["changed"]
    assert len([k for k in puts if "/raw/k/" in k]) == 1 and w.stats["ok"] == 2


def test_default_score_and_game_sources_pass_the_allowlist():
    names = {s["name"]: s for s in sw.merge_sources(sw.DEFAULT_SOURCES, [])}
    assert names["espn_ncaamb"]["url"] == ("https://site.api.espn.com/apis/site/v2/sports/basketball/"
                                           "mens-college-basketball/scoreboard?groups=50&limit=400")
    assert {"espn_nba", "espn_nhl", "espn_nfl", "espn_ncaaf", "kalshi_KXNBAGAME", "kalshi_KXNCAAMBGAME"} <= set(names)
