"""Regression tests for scripts/ci/pr_probado.sh (skip main tests gate)."""
import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "pr_probado.sh"
FAKE_GH = r"""#!/usr/bin/env bash
[ -n "${FAKE_GH_FAIL:-}" ] && { echo "gh: boom" >&2; exit 1; }
case "$2" in
  */check-runs*) j=$FAKE_CHECKS ;;
  repos/*/compare/*)
    r=${2##*/compare/}; b=${r%%...*}; h=${r##*...}
    j="{\"behind_by\":$(git -C "$FAKE_ORIGIN" rev-list --count "$h..$b")}" ;;
  repos/*/commits/*/pulls) j=$FAKE_PULLS ;;
  repos/*/pulls/*) j=$FAKE_PR ;;
  *) exit 1 ;;
esac
printf '%s' "$j" | jq -r "${4:-.}"
"""
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _check(conclusion, app="github-actions"):
    return {"name": "test", "conclusion": conclusion, "app": {"slug": app}}


GREEN = [_check("success")]


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True, capture_output=True,
        env={**os.environ, **GIT_ENV},
    ).stdout.strip()


def _commit(repo, name, msg):
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", msg)


@pytest.mark.parametrize("main_mode, checks, gh_fail, expected", [
    ("up_to_date", GREEN, False, "true"),
    ("up_to_date", [_check("failure")], False, "false"),
    ("behind", GREEN, False, "false"),
    ("revert", GREEN, False, "false"),
    ("up_to_date", [_check("failure"), _check("success", "other-app")], False, "false"),
    ("up_to_date", GREEN, True, "false"),
], ids=["up_to_date_green", "up_to_date_red", "behind_main",
        "revert_on_main", "other_app_test", "gh_failure"])
def test_pr_probado_decision(tmp_path, main_mode, checks, gh_fail, expected):
    origin, work, bindir = tmp_path / "o.git", tmp_path / "w", tmp_path / "bin"
    bindir.mkdir()
    (bindir / "gh").write_text(FAKE_GH)
    (bindir / "gh").chmod(0o755)
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _commit(work, "a", "M0")
    _git(work, "checkout", "-qb", "pr")
    _commit(work, "b", "H")
    head = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "main")
    if main_mode in ("behind", "revert"):
        _commit(work, "c", "M1")
    if main_mode == "revert":
        _git(work, "revert", "--no-edit", "HEAD")
    _git(work, "merge", "-q", "--squash", "pr")
    _git(work, "commit", "-qm", "squash")
    squash = _git(work, "rev-parse", "HEAD")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main", "pr:refs/pull/7/head")
    out = tmp_path / "out"
    out.write_text("")
    env = {
        **os.environ, **GIT_ENV,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": squash,
        "GITHUB_OUTPUT": str(out), "GH_TOKEN": "x",
        "FAKE_GH_FAIL": "1" if gh_fail else "",
        # The compare API sees full history; the script's depth=1 fetch makes
        # the local clone shallow, so the fake answers from the origin.
        "FAKE_ORIGIN": str(origin),
        "FAKE_PULLS": json.dumps([{"number": 7, "merged_at": "2026-01-01"}]),
        "FAKE_PR": json.dumps({"head": {"sha": head}}),
        "FAKE_CHECKS": json.dumps({"check_runs": checks}),
    }
    res = subprocess.run(["bash", str(SCRIPT)], cwd=work, env=env,
                         text=True, capture_output=True, timeout=60)
    assert res.returncode == 0, res.stderr
    assert out.read_text().strip() == f"saltar={expected}", res.stdout
