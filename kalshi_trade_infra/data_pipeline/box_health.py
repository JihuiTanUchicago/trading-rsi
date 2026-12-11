"""Box health: failed units, OOM kills, memory near its cap, full disks and stale readouts, on BOTH boxes,
with one page per new serious problem, and a careful self-heal for failed daemons.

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

Paging (2026-12-05/06, Todd got repeated pages): only NEW high problems page, and a key that paged in the
last REALERT_S does not page again (flapping). Recoveries never page (readout only); warnings ride along in
a page. Timer jobs by kind:
- money path (MONEY_TIMERS: the live pilots, the order guard, the live alerter): a failure pages at once;
- data path (other kalshi-* timers: tick archiver, forecasts, odds): a warning that pages after ESCALATE_S
  of failing run after run (the 10-25 features outage was one of these);
- research and paper jobs (every other tau-* timer: scout, maker lab, desk, scans): a warning only, in the
  readout; their own research reports show the gap. A kernel OOM
line inside one unit's cgroup is a warning (the unit's own check covers it); a box-wide OOM pages. The
disk alarm clears only DISK_CLEAR below its trigger, so a disk breathing around 85% pages once.

Disk grow: when the root volume is grown in EC2, the next pass grows the partition and filesystem to
match (growpart + resize2fs/xfs_growfs), so a bigger disk needs no shell on the box.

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
MONEY_TIMERS = {"tau-mention-pilot.service", "tau-order-guard.service", "tau-btc-maker-pilot.service",
                "tau-decided-live.service",
                "kalshi-alerter.service", "tau-watchdog.service"}
HEAL_COOLDOWN_S = float(os.getenv("TAU_HEALTH_HEAL_COOLDOWN_S", "1800"))
MEM_WARN = float(os.getenv("TAU_HEALTH_MEM_WARN", "0.90"))   # peak or current over this share of MemoryMax
DISK_WARN = float(os.getenv("TAU_HEALTH_DISK_WARN", "0.85"))
DISK_CLEAR = 0.05            # a disk problem clears only below DISK_WARN - DISK_CLEAR
REALERT_S = float(os.getenv("TAU_HEALTH_REALERT_S", str(6 * 3600)))
ESCALATE_S = float(os.getenv("TAU_HEALTH_ESCALATE_S", str(3 * 3600)))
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
    # a timer job is retried by its timer: a warning (escalate() pages data-path ones); money path pages at once
    sev = "medium" if u.get("TriggeredBy") and name not in MONEY_TIMERS else "high"
    if result == "oom-kill":
        out.append((name + "|oom", sev, "%s was OOM-killed (MemoryMax %s)" % (name, _mb(_int(u.get("MemoryMax"))))))
    elif active == "failed":
        out.append((name + "|failed", sev, "%s failed (result %s)" % (name, result)))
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


def kernel_oom_severity(lines: List[str]) -> str:
    """A box-wide OOM (no cgroup limit hit) pages; one inside a unit's MemoryMax is that unit's problem."""
    return "high" if any("constraint_none" in ln.lower() for ln in lines) else "medium"


def disk_problems(path: str = "/", usage=shutil.disk_usage, was: bool = False) -> List[Tuple[str, str, str]]:
    u = usage(path)
    share = u.used / float(u.total) if u.total else 0.0
    if share >= (DISK_WARN - DISK_CLEAR if was else DISK_WARN):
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


def escalate(problems: List[Tuple[str, str, str]], since: Dict[str, float], now: float) -> List[Tuple[str, str, str]]:
    """A data-path (kalshi-*) timer job failing run after run for ESCALATE_S becomes high. Research and paper
    jobs (tau-*) stay warnings: their gaps show in their own reports and never page Todd."""
    out = []
    for k, sev, msg in problems:
        if (sev == "medium" and ("|oom" in k or "|failed" in k) and k.startswith("kalshi-")
                and now - float(since.get(k, now)) >= ESCALATE_S):
            sev, msg = "high", msg + " (still failing after %.0fh of retries)" % ((now - float(since[k])) / 3600)
        out.append((k, sev, msg))
    return out


def page_items(new: List[Tuple[str, str, str]], alerted: Dict[str, float], now: float) -> List[Tuple[str, str, str]]:
    """New high problems that did not page in the last REALERT_S."""
    return [p for p in new if p[1] == "high" and now - float(alerted.get(p[0], 0.0)) >= REALERT_S]


def diff(prev_keys: Dict[str, str], problems: List[Tuple[str, str, str]]) -> Tuple[List[Tuple[str, str, str]], List[str]]:
    """(new problems, resolved keys) against the last pass."""
    now_keys = {k for k, _, _ in problems}
    new = [p for p in problems if p[0] not in prev_keys]
    gone = sorted(k for k in prev_keys if k not in now_keys)
    return new, gone


def alert_text(box: str, new: List[Tuple[str, str, str]], gone: List[str], healed: List[str],
               prev_keys: Dict[str, str], page: Optional[List[Tuple[str, str, str]]] = None) -> Optional[Tuple[str, str]]:
    """The page, or None. With ``page`` (the paging rules), only those items or a heal send anything; the
    other new warnings and the recoveries ride along. Without it, every change sends (old behaviour)."""
    if page is not None:
        if not page and not healed:
            return None
        new = list(page) + [p for p in new if p not in page]
    elif not new and not gone and not healed:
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


def _lsblk(run=subprocess.run) -> List[Dict]:
    r = run(["lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,MOUNTPOINT,FSTYPE,PKNAME"], capture_output=True, text=True,
            timeout=30)
    out: List[Dict] = []

    def walk(nodes, parent=None):
        for n in nodes or []:
            n = dict(n)
            n.setdefault("pkname", parent)
            out.append(n)
            walk(n.get("children"), n.get("name"))
    walk(json.loads(r.stdout or "{}").get("blockdevices"))
    return out


def grow_plan(devs: List[Dict], slack: int = 1 << 30) -> Optional[Tuple[str, str, str, str]]:
    """(disk, partition number, partition, fstype) when / sits on a partition at least ``slack`` smaller
    than its disk (the EBS volume was grown), else None."""
    part = next((d for d in devs if d.get("mountpoint") == "/" and d.get("type") == "part"), None)
    if not part or not part.get("pkname"):
        return None
    disk = next((d for d in devs if d.get("name") == part["pkname"]), None)
    if not disk or int(disk.get("size") or 0) - int(part.get("size") or 0) < slack:
        return None
    num = "".join(ch for ch in part["name"][len(disk["name"]):] if ch.isdigit())
    if not num or part.get("fstype") not in ("ext4", "xfs"):
        return None
    return disk["name"], num, part["name"], part["fstype"]


def grow_root(run=subprocess.run) -> Optional[str]:
    """Grow / to fill its (grown) volume. Idempotent; a no-op on a full-size partition."""
    try:
        plan = grow_plan(_lsblk(run))
        if not plan:
            return None
        disk, num, part, fs = plan
        steps = [["growpart", "/dev/" + disk, num],
                 ["resize2fs", "/dev/" + part] if fs == "ext4" else ["xfs_growfs", "/"]]
        for cmd in steps:
            r = run(cmd, capture_output=True, text=True, timeout=120)
            if r.returncode != 0 and "NOCHANGE" not in (r.stdout or ""):
                return "failed at %s: %s" % (cmd[0], ((r.stderr or "") + (r.stdout or "")).strip()[:200])
        return "grew /dev/%s (%s) to fill /dev/%s" % (part, fs, disk)
    except Exception as e:  # noqa: BLE001 - never fail the health pass over this
        return "error: %r" % (e,)


def disk_top(root: str = "/opt/kalshi", run=subprocess.run) -> List[Tuple[str, int]]:
    """The biggest directories under /opt/kalshi plus the journal, in MB, so the readout says what fills
    the disk (no shell on the box needed)."""
    try:
        r = run(["du", "-xsm"] + sorted(os.path.join(root, n) for n in os.listdir(root)) + ["/var/log", "/tmp"],
                capture_output=True, text=True, timeout=60)
        rows = []
        for ln in (r.stdout or "").splitlines():
            mb, _, path = ln.partition("\t")
            if mb.isdigit():
                rows.append((path, int(mb)))
        return sorted(rows, key=lambda x: -x[1])[:12]
    except Exception:  # noqa: BLE001
        return []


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
    kern = oom_lines(last_ts)
    for line in kern:
        problems.append(("kernel-oom|%d" % int(now // 3600), kernel_oom_severity(kern), "kernel OOM killer: " + line))
    grown = grow_root()
    if grown:
        print("[box-health] disk grow: %s" % grown, flush=True)
    prev = state.get("problems") or {}
    problems.extend(disk_problems("/", was="disk|/" in prev))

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

    since = {k: float(v) for k, v in (state.get("since") or {}).items() if k in {p[0] for p in problems}}
    for k, _, _ in problems:
        since.setdefault(k, now)
    problems = escalate(problems, since, now)
    # an escalated warning is "new" as a high problem: track keys by severity so it pages once
    prev_sev = state.get("severity") or {}
    new, gone = diff(prev, problems)
    if "severity" in state:   # a state from before severities were kept: nothing escalated yet
        new += [p for p in problems if p[1] == "high" and p[0] in prev and prev_sev.get(p[0]) != "high"]
    alerted = {k: float(v) for k, v in (state.get("alerted") or {}).items() if now - float(v) < REALERT_S}
    page = page_items(new, alerted, now)
    # recoveries never page (Todd 12-06): kept in the readout for the last day
    pending = [r for r in (state.get("recovered") or []) if isinstance(r, list) and now - float(r[0]) < 86400]
    pending += [[now, prev.get(k, k)] for k in gone]
    msg = alert_text(box, new, [], healed, prev, page=page)
    for k, _, _ in page:
        alerted[k] = now
    state.update(since=since, severity={k: s for k, s, _ in problems}, alerted=alerted, recovered=pending[-50:])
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
    du = shutil.disk_usage("/")
    top = state.get("disk_top") or []
    if now - float(state.get("disk_top_ts") or 0) >= 1800 or "disk|/" in {p[0] for p in problems}:
        top = disk_top()   # du walks the venvs: every 30 min, or each pass while the disk is a problem
        state.update(disk_top=top, disk_top_ts=now)
    report = dict(box=box, generated_at=_iso(now), units=len(shows),
                  disk=dict(total_g=round(du.total / 1e9, 1), used_g=round(du.used / 1e9, 1),
                            free_g=round(du.free / 1e9, 1), grown=grown, top=top),
                  recovered_last_day=[[_iso(t), m] for t, m in pending], alerted=alerted,
                  problems=[dict(key=k, severity=s, message=m) for k, s, m in problems],
                  healed_now=healed, healed_ever=state.get("healed") or {},
                  memory=[dict(unit=u.get("Id"), current=_int(u.get("MemoryCurrent")), cap=_int(u.get("MemoryMax")),
                               peak=read_peak(u.get("ControlGroup", "")),
                               anon=read_stat(u.get("ControlGroup", "")).get("anon"),
                               file=read_stat(u.get("ControlGroup", "")).get("file"), state=u.get("ActiveState"),
                               result=u.get("Result"), restarts=_int(u.get("NRestarts"))) for u in shows])
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except OSError as e:
        print("[box-health] state not saved: %r" % e, flush=True)
    try:
        s3.put_object(Bucket=BUCKET, Key="research-watch/infra/health/%s.json" % box,
                      Body=json.dumps(report, default=str).encode(), ContentType="application/json")
    except Exception as e:  # noqa: BLE001
        print("[box-health] report not written: %r" % e, flush=True)
    print("[box-health] %s: %d units, %d problems, %d new, %d resolved, healed %s"
          % (box, len(shows), len(problems), len(new), len(gone), healed or "none"), flush=True)


if __name__ == "__main__":
    main()
