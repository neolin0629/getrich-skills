import asyncio
import json
import os
import pty
import subprocess
import sys

import pytest

from gr_agent_gateway import adapter
from gr_agent_gateway.config import Config, GatewayError
from gr_agent_gateway.store import Store
from test_gateway import Client, fixture, git


def cli(cfg, *args, yes=False, expect=0):
    master, slave = pty.openpty()
    try:
        with subprocess.Popen([sys.executable, "-m", "gr_agent_gateway.cli", "--config", str(cfg), *args],
                              stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as child:
            os.close(slave)
            slave = -1
            if yes:
                os.write(master, b"yes\n")
            out, err = child.communicate(timeout=20)
            assert child.returncode == expect, (out, err)
            return out + err
    finally:
        os.close(master)
        if slave >= 0:
            os.close(slave)


def test_filters_use_actual_candidates_and_safe_add(fixture, monkeypatch):
    cfg, repo = fixture
    state = Config.load(cfg).state
    home = state.parent / "git-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    marker = state / "filter.log"
    driver = home / "clean-tool"
    driver.write_text(f'#!/bin/sh\necho called >> "{marker}"\n/bin/cat\n')
    driver.chmod(0o700)
    git(repo, "config", "--global", "filter.lfs.clean", str(driver))
    (repo / ".gitattributes").write_text("*.bin filter=lfs\n")
    adapter.snapshot(str(repo), state)
    sample = repo / "untracked.bin"
    sample.write_text("fixture")
    with pytest.raises(GatewayError, match="filter"):
        adapter.snapshot(str(repo), state)
    sample.rename(repo / "spaced name.txt")
    native_git = adapter.git

    def change_attribute_after_precheck(root, *args, **kwargs):
        if "add" in args and "-A" in args:
            (repo / ".gitattributes").write_text("*.txt filter=lfs\n")
        return native_git(root, *args, **kwargs)

    monkeypatch.setattr(adapter, "git", change_attribute_after_precheck)
    with pytest.raises(GatewayError, match="filter"):
        adapter.snapshot(str(repo), state)
    assert not marker.exists()


def test_replacing_tracked_file_with_directory_respects_ignore_rules(fixture):
    cfg, repo = fixture
    state = Config.load(cfg).state
    before = adapter.snapshot(str(repo), state)
    source = repo / "keep.txt"
    source.unlink()
    source.mkdir()
    (repo / ".git" / "info" / "exclude").write_text("*.ignored\n")
    (source / "hidden.ignored").write_text("fixture ignored content")
    (source / "visible").write_text("new file")
    patch = adapter.changes(str(repo), state, before, adapter.snapshot(str(repo), state))
    assert b"keep.txt/visible" in patch and b"hidden.ignored" not in patch


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_hidden_index_flags_are_reported(fixture, flag):
    cfg, repo = fixture
    git(repo, "update-index", flag, "keep.txt")
    with pytest.raises(GatewayError, match="索引项"):
        adapter.snapshot(str(repo), Config.load(cfg).state)


def test_original_dirty_set_includes_unborn_and_staged_only(fixture):
    cfg, repo = fixture
    state = Config.load(cfg).state
    empty = repo.parent / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    target = empty / "preexisting"
    target.write_text("original")
    before = adapter.snapshot(str(empty), state)
    target.write_text("edited")
    after = adapter.snapshot(str(empty), state)
    assert adapter.dirty_overlap(str(empty), state, before, after) == ["preexisting"]

    keep = repo / "keep.txt"
    keep.write_text("staged only")
    git(repo, "add", "keep.txt")
    keep.write_text("original\n")
    before = adapter.snapshot(str(repo), state)
    keep.write_text("edited\n")
    after = adapter.snapshot(str(repo), state)
    assert adapter.dirty_overlap(str(repo), state, before, after) == ["keep.txt"]


def test_cumulative_handoff_review_and_drift(fixture):
    cfg, repo = fixture
    (repo / "keep.txt").write_text("USER_DIRTY\n")

    async def scenario():
        async with Client(cfg) as c:
            batch = await c.batch()
            await c.approve(batch, await c.save(batch))
            a = await c.finish(await c.start(batch, "write FIRST_REPORT", 1, "implementer"))
            assert a["status"] == "succeeded", a["reason"]
            partial = await c.finish(await c.start(batch, "write-fail", 1, "implementer", "partial"))
            assert partial["status"] == "failed" and (repo / "partial.txt").exists(), partial
            (repo / "outside.txt").write_text("BETWEEN_ROUNDS\n")
            b = await c.finish(await c.start(batch, "write SECOND_REPORT", 1, "implementer", "two"))
            assert b["status"] == "succeeded", b
            store = Store(Config.load(cfg), readonly=True)
            try:
                record = store.run(b["run_id"])
                assert json.loads(record["overlap"]) == []
                assert json.loads(record["drift"])["paths"] == ["outside.txt"]
            finally:
                store.db.close()
            assert a["session"] in cli(cfg, "handoff", "begin", batch, "implementer")
            (repo / "manual.txt").write_text("MANUAL_EDIT\n")
            cli(cfg, "handoff", "end", batch, yes=True)
            cumulative = cli(cfg, "diff", batch, "--cumulative")
            assert "partial.txt" in cumulative and "+write\n+write" in cumulative and "+MANUAL_EDIT" in cumulative
            assert "+BETWEEN_ROUNDS" in cumulative and "USER_DIRTY" not in cumulative
            increment = cli(cfg, "diff", batch)
            assert "agent.txt" not in increment and "+MANUAL_EDIT" in increment
            r = await c.finish(await c.start(batch, "review", 1, "code_reviewer", "review"))
            assert r["status"] == "succeeded", r
            report = r["result"]
            assert "partial.txt" in report and "+write\n+write" in report and "SECOND_REPORT" in report
            assert report.count("+MANUAL_EDIT") == 2 and "轮间变化" in report

    asyncio.run(scenario())


def test_handoff_end_can_retry_or_resolve_and_preserves_index_drift(fixture):
    cfg, repo = fixture

    async def scenario():
        async with Client(cfg) as c:
            batch = await c.batch()
            await c.approve(batch, await c.save(batch))
            run = await c.finish(await c.start(batch, "write", 1, "implementer"))
            assert run["status"] == "succeeded", run["reason"]
            cli(cfg, "handoff", "begin", batch, "implementer")
            git(repo, "update-index", "--skip-worktree", "keep.txt")
            assert "待核实" in cli(cfg, "handoff", "end", batch, yes=True, expect=1)
            with pytest.raises(GatewayError, match="占用"):
                await c.start(batch, "blocked", 1, request="blocked")
            git(repo, "update-index", "--no-skip-worktree", "keep.txt")
            (repo / "manual").write_text("staged edit")
            git(repo, "add", "manual")
            assert "HEAD" in cli(cfg, "handoff", "end", batch, yes=True, expect=1)
            store = Store(Config.load(cfg), readonly=True)
            try:
                manual = store.one("SELECT * FROM runs WHERE owner='manual' AND batch=?", (batch,))
                assert manual["status"] == "needs_reconciliation" and manual["after"]
                assert "+staged edit" in (store.config.state / manual["diff_path"]).read_text()
            finally:
                store.db.close()
            cli(cfg, "resolve", manual["id"], yes=True)
            cli(cfg, "handoff", "begin", batch, "implementer")
            assert "放弃" in cli(cfg, "handoff", "abort", batch, yes=True, expect=1)
            latest = (await c.call("get_batch", batch_id=batch))["latest"]
            cli(cfg, "resolve", latest["run_id"], yes=True)

    asyncio.run(scenario())
