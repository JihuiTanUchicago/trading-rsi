"""Exercise archive validation without AWS credentials or remote commands."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import shlex
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy_web.sh"


def _dry_run(tmp_path: Path, *, missing: str = "", large: bool = False):
    repo = tmp_path / "repo"
    package = repo / "kalshi_trade_infra"
    (package / "app").mkdir(parents=True)
    for filename in ("app/server.py", "app/schema.py"):
        target = filename + ".backup" if missing == filename else filename
        (package / target).write_text("pass\n")
    if missing == "data_pipeline/":
        # A file with this name is not the required package directory.
        (package / "data_pipeline").write_text("not a package directory\n")
    else:
        (package / "data_pipeline").mkdir()
        (package / "data_pipeline" / "__init__.py").write_text("")
    (package / "trading_core").mkdir()
    core = "__init__.py.backup" if missing == "trading_core/__init__.py" else "__init__.py"
    (package / "trading_core" / core).write_text("")
    if large:
        assets = package / "app" / "static"
        assets.mkdir()
        # Exceed pipe buffers so an early grep exit reliably breaks tar's writer.
        for index in range(1200):
            (assets / (f"asset-{index:04d}-" + "x" * 180 + ".js")).write_text("// fixture\n")
    script = package / "scripts" / "deploy_web.sh"
    script.parent.mkdir()
    shutil.copyfile(SCRIPT, script)
    (package / "scripts" / "systemd").mkdir()
    for unit in ("tau-lip-maker-paper.service", "tau-lip-maker-paper.timer",
                 "tau-code-paper.service", "tau-code-paper.timer", "tau-maker-lab.service", "tau-maker-lab.timer",
                 "tau-maker-scan.service", "tau-maker-scan.timer", "tau-sports-rescore.service", "tau-sports-rescore.timer", "tau-maker-scan-once.timer", "tau-maker-confirm.service", "tau-maker-confirm.timer", "tau-maker-holdout.service", "tau-maker-holdout.timer", "tau-arb-scan.service", "tau-arb-scan.timer", "tau-favorite-bid.service", "tau-favorite-bid.timer", "tau-long-dated-calib.service", "tau-long-dated-calib.timer", "tau-mention-calib.service", "tau-mention-calib.timer", "tau-mention-maker.service", "tau-mention-maker.timer",
                 "tau-mention-pilot.service", "tau-mention-pilot.timer", "tau-btc-maker-pilot.service",
                 "tau-btc-maker-pilot.timer", "tau-implication-watch.service", "tau-implication-watch.timer",
                 "tau-implication-map.service", "tau-implication-map.timer", "tau-desk.service", "tau-desk.timer",
                 "tau-order-guard.service", "tau-order-guard.timer", "tau-box-health-web.service",
                 "tau-box-health-web.timer", "tau-ladder-watch.service", "tau-ladder-watch.timer", "tau-xvenue.service", "tau-xvenue.timer", "tau-settle-watch.service", "tau-settle-watch.timer", "tau-decided-watch.service", "tau-decided-watch.timer", "tau-decided-live.service", "tau-decided-live.timer", "tau-scout.service",
                 "tau-scout.timer"):
        (package / "scripts" / "systemd" / unit).write_text("[Unit]\n")
    git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
           "-c", "user.name=Tau Test", "-c", "user.email=tau-test@example.invalid"]
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "fixture"]):
        subprocess.run(git + args, cwd=repo, check=True, capture_output=True, text=True)
    tools = tmp_path / "bin"
    tools.mkdir()
    if large:
        # BSD tar can ignore EPIPE. Forward its real listing through a writer that
        # propagates SIGPIPE, matching GNU tar on the GitHub Actions Linux runner.
        tar = tools / "tar"
        tar.write_text('#!/bin/bash\nset -o pipefail\n' +
                       shlex.quote(shutil.which("tar")) + ' "$@" | cat\n')
        tar.chmod(0o755)
    marker = tmp_path / "aws-called"
    aws = tools / "aws"
    aws.write_text('#!/bin/sh\nprintf called > "$TAU_TEST_AWS_MARKER"\nexit 99\n')
    aws.chmod(0o755)
    env = os.environ.copy()
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        env.pop(name, None)
    env.update(PATH=str(tools) + os.pathsep + env.get("PATH", ""),
               AWS_PROFILE="", TAU_TEST_AWS_MARKER=str(marker))
    result = subprocess.run(["bash", str(script), "--ref", "HEAD", "--dry-run"],
                            cwd=repo, env=env, capture_output=True, text=True, timeout=30)
    assert not marker.exists(), "archive verification must never contact AWS"
    return result


def test_large_valid_bundle_passes_without_contacting_aws(tmp_path):
    result = _dry_run(tmp_path, large=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "bundle ok" in result.stdout
    assert "DRY RUN" in result.stdout


@pytest.mark.parametrize("missing", ["app/server.py", "app/schema.py", "data_pipeline/", "trading_core/__init__.py"])
def test_missing_required_entry_rejects_prefix_decoys(tmp_path, missing):
    result = _dry_run(tmp_path, missing=missing)
    assert result.returncode != 0, result.stdout + result.stderr
    assert f"bundle missing {missing}" in result.stdout
    assert "DRY RUN" not in result.stdout


def test_core_package_ships_with_its_own_backup_and_rollback(tmp_path):
    out = _dry_run(tmp_path).stdout
    assert "py_compile app/*.py app/*/*.py app/*/*/*.py data_pipeline/*.py trading_core/*.py" in out
    assert "mkdir -p trading_core" in out and "trading_core.bak." in out
    assert "mv trading_core.bak." in out  # rollback restores it with app/ and data_pipeline/



def test_owned_units_ship_in_the_bundle_and_are_installed_on_the_box(tmp_path):
    out = _dry_run(tmp_path).stdout
    assert "bundle ok" in out
    assert "cp scripts/systemd/$u /etc/systemd/system/$u" in out and "systemctl daemon-reload" in out
    assert ("for u in tau-lip-maker-paper.service tau-lip-maker-paper.timer tau-code-paper.service "
            "tau-code-paper.timer") in out
    assert 'systemctl enable --now "$u"' in out


def test_every_owned_unit_exists_in_the_repo():
    import re
    units = re.search(r'UNITS=\$\{UNITS:-"([^"]*)"\}', SCRIPT.read_text()).group(1).split()
    assert units and all((SCRIPT.parent / "systemd" / u).is_file() for u in units)
