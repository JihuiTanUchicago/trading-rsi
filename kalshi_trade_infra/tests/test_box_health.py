"""Box health: systemd/kernel/disk/S3 checks become keyed problems; new ones alert once, recoveries once;
only failed daemons outside the live set are self-healed, once per cooldown."""
from collections import namedtuple

from data_pipeline import box_health as bh

G = 1073741824
SHOW = """Id=kalshi-tick-archiver.service
Type=oneshot
ActiveState=failed
SubState=failed
Result=oom-kill
MemoryCurrent=[not set]
MemoryMax=2147483648
ControlGroup=
TriggeredBy=kalshi-tick-archiver.timer

Id=kalshi-tick-recorder.service
Type=simple
ActiveState=active
SubState=running
Result=success
MemoryCurrent=700000000
MemoryMax=734003200
ControlGroup=/system.slice/kalshi-tick-recorder.service
TriggeredBy=

Id=polymarket-recorder.service
Type=simple
ActiveState=failed
SubState=failed
Result=exit-code
MemoryCurrent=[not set]
MemoryMax=infinity
ControlGroup=
TriggeredBy=

Id=recursive-engine.service
Type=simple
ActiveState=failed
SubState=failed
Result=exit-code
MemoryCurrent=[not set]
MemoryMax=1073741824
ControlGroup=
TriggeredBy=
"""


def test_parse_show_and_unit_problems():
    units = bh.parse_show(SHOW)
    assert [u["Id"] for u in units] == ["kalshi-tick-archiver.service", "kalshi-tick-recorder.service",
                                        "polymarket-recorder.service", "recursive-engine.service"]
    keys = {k: (s, m) for u in units for k, s, m in bh.unit_problems(u, None)}
    assert keys["kalshi-tick-archiver.service|oom"][0] == "high" and "OOM" in keys["kalshi-tick-archiver.service|oom"][1]
    assert "kalshi-tick-recorder.service|mem" in keys                      # 700M of a 700M cap
    assert keys["polymarket-recorder.service|failed"][0] == "high"
    assert bh._int("18446744073709551615") is None and bh._int("[not set]") is None


def test_peak_counts_against_the_cap_even_when_current_is_low():
    u = {"Id": "x.service", "ActiveState": "active", "Result": "success", "MemoryCurrent": str(G // 10),
         "MemoryMax": str(2 * G)}
    assert bh.unit_problems(u, None) == []
    assert bh.unit_problems(u, int(1.9 * G))[0][0] == "x.service|mem"


def test_ours_picks_our_services_only():
    assert bh.ours("tau-desk.service") and bh.ours("coinbase-tick-recorder.service")
    assert bh.ours("recursive-web.service") and not bh.ours("sshd.service") and not bh.ours("tau-desk.timer")


def test_heal_only_failed_daemons_outside_the_live_set_and_past_cooldown():
    units = bh.parse_show(SHOW)
    assert bh.heal_candidates(units, {}, 1000.0) == ["polymarket-recorder.service"]
    state = {"healed": {"polymarket-recorder.service": 900.0}}
    assert bh.heal_candidates(units, state, 1000.0) == []                 # cooldown
    assert bh.heal_candidates(units, state, 900.0 + bh.HEAL_COOLDOWN_S) == ["polymarket-recorder.service"]


def test_disk_and_s3_and_watch_flags():
    U = namedtuple("U", "total used free")
    assert bh.disk_problems("/", lambda p: U(100, 90, 10))[0][1] == "high"
    assert bh.disk_problems("/", lambda p: U(100, 50, 50)) == []
    heads = {"a.json": 1000.0, "b.json": 1000.0 - 3600}
    got = bh.s3_problems({"a.json": 10, "b.json": 10, "c.json": 10}, heads.get, 1000.0)
    assert [k for k, _, _ in got] == ["s3|b.json", "s3|c.json"]
    rep = {"anomalies": [{"severity": "high", "kind": "features_stale", "detail": "3h behind"},
                         {"severity": "low", "kind": "idle", "detail": "x"},
                         {"severity": "high", "kind": "old", "stale": True, "detail": "y"}]}
    assert [k for k, _, _ in bh.watch_flags(rep)] == ["watch|features_stale|"]


def test_s3_checks_add_the_pilot_readout_only_while_it_is_enabled(monkeypatch):
    monkeypatch.delenv("TAU_HEALTH_S3_MAX_AGE", raising=False)
    monkeypatch.delenv("TAU_MENTION_PILOT_ENABLED", raising=False)
    assert "research-watch/mention-pilot/latest.json" not in bh.s3_checks("web")
    monkeypatch.setenv("TAU_MENTION_PILOT_ENABLED", "1")
    assert bh.s3_checks("web")["research-watch/mention-pilot/latest.json"] == 10
    assert bh.s3_checks("collector") == {}


def test_alert_once_per_new_problem_and_once_on_recovery():
    p1 = ("a|oom", "high", "a was OOM-killed")
    new, gone = bh.diff({}, [p1])
    subj, body = bh.alert_text("collector", new, gone, [], {})
    assert "URGENT" in subj and "PROBLEM: a was OOM-killed" in body
    prev = {"a|oom": "a was OOM-killed"}
    assert bh.alert_text("collector", *bh.diff(prev, [p1]), [], prev) is None   # still there: quiet
    subj, body = bh.alert_text("collector", *bh.diff(prev, []), [], prev)
    assert "Recovered: a was OOM-killed" in body and "URGENT" not in subj


def test_oom_lines_keep_only_killer_lines():
    class R:
        stdout = "noise\nOut of memory: Killed process 4242 (python) total-vm:3G\noom-kill:constraint=CONSTRAINT_MEMCG,task_memcg=/system.slice/kalshi-tick-archiver.service\n"
    got = bh.oom_lines(0, run=lambda *a, **k: R())
    assert len(got) == 2 and "Killed process" in got[0]


def test_page_cache_at_the_cap_is_not_a_memory_problem_but_anon_is():
    u = {"Id": "kalshi-tick-recorder.service", "ActiveState": "active", "Result": "success",
         "MemoryCurrent": str(700 * 2 ** 20), "MemoryMax": str(700 * 2 ** 20)}
    assert bh.unit_problems(u, 700 * 2 ** 20, anon=200 * 2 ** 20) == []
    got = bh.unit_problems(u, 700 * 2 ** 20, anon=680 * 2 ** 20)
    assert got and "anon" in got[0][2]
    assert bh.unit_problems(u, 700 * 2 ** 20)          # no memory.stat: falls back to current/peak
