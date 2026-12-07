"""Background discovery refresh: runs only when discovery is stale, never under
the off switch, a benchmark profile or inside its own session, and one at a
time per project."""
from __future__ import annotations

import importlib.util
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_CORE = Path(__file__).resolve().parents[2] / "core" / "scripts" / "discovery_refresh.py"


def _load():
    spec = importlib.util.spec_from_file_location("_dr_mod", _CORE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


dr = _load()


def _project(tmp_path, age_days=None, dirty=False):
    root = tmp_path / "proj"
    memory = root / ".workflow_artifacts" / "memory"
    memory.mkdir(parents=True)
    if age_days is not None:
        ts = (datetime.now(tz=timezone.utc) - timedelta(days=age_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cache = root / ".workflow_artifacts" / "cache"
        cache.mkdir()
        (cache / "_staleness.md").write_text(f"| Repo | HEAD | Updated |\n|--|--|--|\n| r | abc | {ts} |\n")
    if dirty:
        (memory / "discovery-dirty").write_text("2026-12-01 t: structure\n")
    return root


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (dr.DISABLE_ENV, dr.CHILD_ENV, dr.PROFILE_ENV, "QUOIN_DISCOVERY_STALE_DAYS"):
        monkeypatch.delenv(name, raising=False)


def test_runs_only_when_stale(tmp_path):
    assert dr.skip_reason(_project(tmp_path / "a", age_days=10)) is None
    assert dr.skip_reason(_project(tmp_path / "b", age_days=1, dirty=True)) is None
    assert dr.skip_reason(_project(tmp_path / "c", age_days=1)) == "discovery fresh"
    assert dr.skip_reason(_project(tmp_path / "d")) == "discovery absent"


@pytest.mark.parametrize("env", [
    {dr.DISABLE_ENV: "1"},
    {dr.PROFILE_ENV: "bench-lean"},
    {dr.PROFILE_ENV: "bench-memory"},
    {dr.CHILD_ENV: "1"},
])
def test_switches_turn_it_off(tmp_path, env):
    assert dr.skip_reason(_project(tmp_path, age_days=10), env=env) is not None


def test_one_refresh_at_a_time(tmp_path):
    lock = tmp_path / "m" / dr.LOCK_NAME
    first = dr.acquire_lock(lock)
    assert first is not None
    assert dr.acquire_lock(lock) is None  # held
    first.close()
    second = dr.acquire_lock(lock)  # released with its holder
    assert second is not None
    second.close()


def test_runs_discover_headless_and_releases_the_lock(tmp_path, monkeypatch):
    root = _project(tmp_path, age_days=10)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text('#!/bin/sh\necho "args: $*"\necho "child: $QUOIN_DISCOVERY_REFRESH_CHILD $QUOIN_HEADLESS_CHILD"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    assert dr.main(["--project-root", str(root)]) == 0
    memory = root / ".workflow_artifacts" / "memory"
    log = (memory / dr.LOG_NAME).read_text()
    assert "args: -p /q:discover [no-redispatch] [autonomous] --allowedTools" in log
    assert "Write(.workflow_artifacts/**)" in log and " Bash " not in log and "--disallowedTools WebFetch" in log
    assert "child: 1 1" in log and "exit 0" in log
    assert "ran (exit 0)" in (memory / dr.LAST_NAME).read_text()
    held = dr.acquire_lock(memory / dr.LOCK_NAME)
    assert held is not None  # released after the run
    held.close()


def test_held_lock_skips_without_running(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path, age_days=10)
    monkeypatch.setattr(dr.shutil, "which", lambda _: "/usr/bin/claude")
    held = dr.acquire_lock(root / ".workflow_artifacts" / "memory" / dr.LOCK_NAME)
    monkeypatch.setattr(dr, "run_refresh", lambda *a: pytest.fail("ran while locked"))
    assert dr.main(["--project-root", str(root)]) == 0
    assert "another refresh is running" in capsys.readouterr().out
    held.close()
