"""Box health: failed units, OOM kills, memory near its cap, full disks and stale readouts, on BOTH boxes,
with one alert per new problem and one per recovery, and a careful self-heal for failed daemons.

Why: the 10-25..10-27 features_1s outage was a unit OOM-killed every 10 minutes for 30 hours with no
[ERROR] line, and nobody was told; the research watch and the live alerter only see what reaches the
database or S3. This looks at systemd and the kernel on the box itself.

Runs every 5 min from tau-box-health.timer (as root). Per pass:
- every loaded kalshi-*/tau-*/recursive-*/*-recorder service: ActiveState, Result (oom-kill, exit-code,
  timeout ...), MemoryCurrent and the cgroup's memory.peak against MemoryMax;
- kernel OOM-killer lines since the last pass (journalctl -k);
- disk use of / ;
- S3 readouts that must stay fresh (TAU_HEALTH_S3_MAX_AGE, per box defaults below);
- research watch flags of severity high (features_stale etc.) are forwarded as problems.

Self-heal (TAU_HEALTH_HEAL=1, default on): a FAILED long-running service that no timer drives is
reset-failed and started, at most once per HEAL_COOLDOWN_S per unit. Never the live engine or the live
pilots (a restart there is an operator call: sent intents must be checked first). Timer-driven units are
retried by their timer anyway.

Readout: s3://<datalake>/research-watch/infra/health/<box>.json. Alerts: SNS_TOPIC_ARN (.env.alerts).
data_pipeline never imports app (collector tier).
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

BUCKET = os.getenv("DATALAKE_BUCKET", "kalshi-trade-datalake-568386354218-us-east-1")
STATE_FILE = os.getenv("TAU_HEALTH_STATE", "/opt/kalshi/.box_health_state.json")
PREFIXES = ("kalshi-", "tau-", "recursive-")
SUFFIXES = ("-recorder.service",)
NEVER_HEAL = {"recursive-engine.service", "tau-mention-pilot.service", "tau-btc-maker-pilot.service",
              "tau-order-guard.service", "kalshi-live-engine.service"}
HEAL_COOLDOWN_S = float(os.getenv("TAU_HEALTH_HEAL_COOLDOWN_S", "1800"))
MEM_WARN = float(os.getenv("TAU_HEALTH_MEM_WARN", "0.90"))   # peak or current over this share of MemoryMax
DISK_WARN = float(os.getenv("TAU_HEALTH_DISK_WARN", "0.85"))
PROPS = "Id,Type,ActiveState,SubState,Result,NRestarts,MemoryCurrent,MemoryMax,ControlGroup,TriggeredBy"

# S3 readouts that must stay fresh, per box: key -> max age in minutes. Only checked when the writer is
# meant to run (the mention pilot writes each minute only while enabled).
S3_DEFAULTS = {
    "web": {"research-watch/latest.json": 60, "research-watch/infra/order-guard/latest.json": 10},
    "collector": {},
}
S3_IF_ENV = {"research-watch/mention-pilot/latest.json": ("TAU_MENTION_PILOT_ENABLED", 10)}


def _now() -> float:
    return time.time()


def _iso(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else _now(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def box_name() -> str:
    return os.getenv("TAU_BOX") or socket.gethostname()


def _int(v) -> Optional[int]:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return None if n >= 2 ** 63 - 2 or n < 0 else n   # systemd's "infinity" / [not set]


def parse_show(text: str) -> List[Dict[str, str]]:
    """`systemctl show -p A,B u1 u2 ...` output: blocks of key=value separated by blank lines."""
    out, cur = [], {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                out.append(cur)
                cur = {}
            continue
        k, _, v = line.partition("=")
        cur[k] = v
    if cur:
        out.append(cur)
    return out


def ours(unit: str) -> bool:
    return unit.endswith(".service") and (unit.startswith(PREFIXES) or unit.endswith(SUFFIXES))


def read_peak(cgroup: str) -> Optional[int]:
    if not cgroup:
        return None
    try:
        with open("/sys/fs/cgroup" + cgroup + "/memory.peak") as f:
            return _int(f.read().strip())
    except OSError:
        return None


def read_stat(cgroup: str) -> Dict[str, int]:
    """The cgroup's memory.stat (anon = the process's own memory, file = page cache it can drop)."""
    out: Dict[str, int] = {}
    if not cgroup:
        return out
    try:
        with open("/sys/fs/cgroup" + cgroup + "/memory.stat") as f:
            for line in f:
                k, _, v = line.partition(" ")
                n = _int(v.strip())
                if n is not None:
                    out[k] = n
    except OSError:
        pass
    return out


def unit_problems(u: Dict[str, str], peak: Optional[int], anon: Optional[int] = None) -> List[Tuple[str, str, str]]:
    """(key, severity, message) for one service's show block. With ``anon`` (memory.stat) the memory check
    counts only the process's own memory: MemoryCurrent and memory.peak include page cache, which the kernel
    drops at the cap, so a recorder writing big hourly files sits at 100% while far from an OOM kill."""
    name = u.get("Id", "?")
    out = []
    active, result = u.get("ActiveState", ""), u.get("Result", "success")
    if result == "oom-kill":
        out.append((name + "|oom", "high", "%s was OOM-killed (MemoryMax %s)" % (name, _mb(_int(u.get("MemoryMax"))))))
    elif active == "failed":
        out.append((name + "|failed", "high", "%s failed (result %s)" % (name, result)))
    cap = _int(u.get("MemoryMax"))
    cur = _int(u.get("MemoryCurrent"))
    if cap and anon is not None:
        if anon >= MEM_WARN * cap:
            out.append((name + "|mem", "medium", "%s own memory (anon) at %s of its %s cap (%.0f%%); page cache "
                        "not counted" % (name, _mb(anon), _mb(cap), 100.0 * anon / cap)))
    elif cap:
        used = max(cur or 0, peak or 0)
        if used >= MEM_WARN * cap:
            out.append((name + "|mem", "medium", "%s memory at %s of its %s cap (%.0f%%)"
                        % (name, _mb(used), _mb(cap), 100.0 * used / cap)))
    return out


def _mb(n: Optional[int]) -> str:
    return "?" if n is None else ("%.0fM" % (n / 1048576.0) if n < 10 * 1073741824 else "%.1fG" % (n / 1073741824.0))


def oom_lines(since_ts: float, run=subprocess.run) -> List[str]:
    """Kernel OOM-killer lines since the last pass: 'Out of memory: Killed process 123 (python) ...' and
    the cgroup line that names the unit."""
    try:
        r = run(["journalctl", "-k", "--since", "@%d" % int(since_ts), "-o", "cat", "--no-pager"],
                capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001 - no journal access: say nothing rather than fail the pass
        return []
    keep = []
    for line in (r.stdout or "").splitlines():
        low = line.lower()
        if "killed process" in low or ("oom-kill" in low and "task_memcg" in low):
            keep.append(line.strip()[:240])
    return keep[-10:]


def disk_problems(path: str = "/", usage=shutil.disk_usage) -> List[Tuple[str, str, str]]:
    u = usage(path)
    share = u.used / float(u.total) if u.total else 0.0
    if share >= DISK_WARN:
        return [("disk|" + path, "high", "disk %s is %.0f%% full (%.1fG free)" % (path, 100 * share, u.free / 1073741824.0))]
    return []


def s3_checks(box: str) -> Dict[str, float]:
    raw = os.getenv("TAU_HEALTH_S3_MAX_AGE")
    if raw:
        try:
            return {k: float(v) for k, v in json.loads(raw).items()}
        except (TypeError, ValueError):
            pass
    checks = dict(S3_DEFAULTS.get(box, {}))
    if box == "web":
        for key, (env, mins) in S3_IF_ENV.items():
            if os.getenv(env) == "1":
                checks[key] = mins
    return checks


def s3_problems(checks: Dict[str, float], head: Callable[[str], Optional[float]], now: float) -> List[Tuple[str, str, str]]:
    out = []
    for key, mins in sorted(checks.items()):
        ts = head(key)
        if ts is None:
            out.append(("s3|" + key, "high", "readout %s is missing" % key))
        elif now - ts > mins * 60:
            out.append(("s3|" + key, "high", "readout %s is %.0f min old (limit %.0f): its writer stalled"
                        % (key, (now - ts) / 60, mins)))
    return out


def watch_flags(report: Optional[Dict]) -> List[Tuple[str, str, str]]:
    """High-severity research-watch anomalies (features_stale, ...) become box problems so they alert."""
    out = []
    for a in (report or {}).get("anomalies") or []:
        if a.get("severity") == "high" and not a.get("stale"):
            out.append(("watch|%s|%s" % (a.get("kind"), a.get("run_id") or a.get("market") or ""), "high",
                        "research watch: %s: %s" % (a.get("kind"), str(a.get("detail") or "")[:200])))
    return out


def heal_candidates(units: List[Dict[str, str]], state: Dict, now: float) -> List[str]:
    """Failed daemons (no timer drives them) outside NEVER_HEAL and past their cooldown."""
    healed = state.get("healed") or {}
    out = []
    for u in units:
        name = u.get("Id", "")
        if u.get("ActiveState") != "failed" or name in NEVER_HEAL or u.get("TriggeredBy"):
            continue
        if u.get("Type") == "oneshot":
            continue
        if name in healed and now - float(healed[name]) < HEAL_COOLDOWN_S:
            continue
        out.append(name)
    return out


def diff(prev_keys: Dict[str, str], problems: List[Tuple[str, str, str]]) -> Tuple[List[Tuple[str, str, str]], List[str]]:
    """(new problems, resolved keys) against the last pass."""
    now_keys = {k for k, _, _ in problems}
    new = [p for p in problems if p[0] not in prev_keys]
    gone = sorted(k for k in prev_keys if k not in now_keys)
    return new, gone


def alert_text(box: str, new: List[Tuple[str, str, str]], gone: List[str], healed: List[str],
               prev_keys: Dict[str, str]) -> Optional[Tuple[str, str]]:
    if not new and not gone and not healed:
        return None
    lines = []
    for _, sev, msg in sorted(new, key=lambda p: p[1] != "high"):
        lines.append("%s: %s" % ("PROBLEM" if sev == "high" else "WARN", msg))
    for name in healed:
        lines.append("SELF-HEAL: restarted %s (it had failed)" % name)
    for k in gone:
        lines.append("Recovered: %s" % prev_keys.get(k, k))
    urgent = any(sev == "high" for _, sev, _ in new)
    subject = "[Tau %s] %s box health: %s" % ("URGENT" if urgent else "ops", box, lines[0][:60])
    return subject, "\n".join(lines)


def main() -> None:  # pragma: no cover - thin I/O shell; the decisions above are tested
    box = box_name()
    now = _now()
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    last_ts = float(state.get("ts") or now - 600)

    names = subprocess.run(["systemctl", "list-units", "--all", "--type=service", "--plain", "--no-legend",
                            "--no-pager"], capture_output=True, text=True, timeout=30).stdout.split("\n")
    units_list = sorted({ln.split()[0] for ln in names if ln.strip() and ours(ln.split()[0])})
    shows = parse_show(subprocess.run(["systemctl", "show", "-p", PROPS] + units_list, capture_output=True,
                                      text=True, timeout=30).stdout) if units_list else []
    problems: List[Tuple[str, str, str]] = []
    for u in shows:
        st = read_stat(u.get("ControlGroup", ""))
        problems.extend(unit_problems(u, read_peak(u.get("ControlGroup", "")), st.get("anon")))
    for line in oom_lines(last_ts):
        problems.append(("kernel-oom|%d" % int(now // 3600), "high", "kernel OOM killer: " + line))
    problems.extend(disk_problems("/"))

    import boto3
    s3 = boto3.client("s3")

    def head(key: str) -> Optional[float]:
        try:
            return s3.head_object(Bucket=BUCKET, Key=key)["LastModified"].timestamp()
        except Exception:  # noqa: BLE001
            return None
    problems.extend(s3_problems(s3_checks(box), head, now))
    if box == "web":
        try:
            rep = json.loads(s3.get_object(Bucket=BUCKET, Key="research-watch/latest.json")["Body"].read())
        except Exception:  # noqa: BLE001
            rep = None
        problems.extend(watch_flags(rep))

    healed = []
    if os.getenv("TAU_HEALTH_HEAL", "1") == "1":
        for name in heal_candidates(shows, state, now):
            subprocess.run(["systemctl", "reset-failed", name], timeout=30)
            r = subprocess.run(["systemctl", "start", "--no-block", name], timeout=30)
            if r.returncode == 0:
                healed.append(name)
                state.setdefault("healed", {})[name] = now

    prev = state.get("problems") or {}
    new, gone = diff(prev, problems)
    msg = alert_text(box, new, gone, healed, prev)
    if msg:
        arn = os.getenv("SNS_TOPIC_ARN", "")
        print("[box-health] %s\n%s" % msg, flush=True)
        if arn:
            try:
                boto3.client("sns", region_name=arn.split(":")[3]).publish(TopicArn=arn, Subject=msg[0][:99],
                                                                            Message=msg[1])
            except Exception as e:  # noqa: BLE001
                print("[box-health] alert not sent: %r" % e, flush=True)
    state.update(ts=now, problems={k: m for k, _, m in problems})
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except OSError as e:
        print("[box-health] state not saved: %r" % e, flush=True)
    report = dict(box=box, generated_at=_iso(now), units=len(shows),
                  problems=[dict(key=k, severity=s, message=m) for k, s, m in problems],
                  healed_now=healed, healed_ever=state.get("healed") or {},
                  memory=[dict(unit=u.get("Id"), current=_int(u.get("MemoryCurrent")), cap=_int(u.get("MemoryMax")),
                               peak=read_peak(u.get("ControlGroup", "")),
                               anon=read_stat(u.get("ControlGroup", "")).get("anon"),
                               file=read_stat(u.get("ControlGroup", "")).get("file"), state=u.get("ActiveState"),
                               result=u.get("Result"), restarts=_int(u.get("NRestarts"))) for u in shows])
    try:
        s3.put_object(Bucket=BUCKET, Key="research-watch/infra/health/%s.json" % box,
                      Body=json.dumps(report, default=str).encode(), ContentType="application/json")
    except Exception as e:  # noqa: BLE001
        print("[box-health] report not written: %r" % e, flush=True)
    print("[box-health] %s: %d units, %d problems, %d new, %d resolved, healed %s"
          % (box, len(shows), len(problems), len(new), len(gone), healed or "none"), flush=True)


if __name__ == "__main__":
    main()
