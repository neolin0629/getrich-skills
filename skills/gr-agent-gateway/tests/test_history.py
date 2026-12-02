import asyncio
import json
import os
import pty
import stat
import subprocess
import sys

import pytest

from gr_agent_gateway import adapter
from gr_agent_gateway.config import Config, GatewayError, digest
from gr_agent_gateway.history import run_allowed_paths
from gr_agent_gateway.runner import Runner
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


def test_allowed_paths_out_of_scope_and_closed_decisions_review(fixture):
    cfg, _ = fixture
    from gr_agent_gateway.history import out_of_scope_paths, parse_allowed_paths

    patterns = parse_allowed_paths("# 注释\n\n./src/*.py\ntests/\ndocs/**/*.md\n")
    assert patterns == ["src/*.py", "tests/", "docs/**/*.md"]
    assert out_of_scope_paths(
        ["src/app.py", "src/sub/deep.py", "tests/a/b.py", "docs/a.md", "docs/sub/b.md", "README.md"],
        patterns,
    ) == ["README.md", "src/sub/deep.py"]

    async def scenario():
        async with Client(cfg) as c:
            batch = await c.batch()
            await c.save(batch, 0, key="spec", body="## Closed Decisions\n- 保持串行架构\n")
            scope = await c.save(batch, 1, key="allowed_paths", body="keep.txt\n")
            await c.approve(batch, scope)
            # fake_runtime 的 write 任务会创建 agent.txt，超出 allowed_paths=["keep.txt"]。
            run = await c.finish(await c.start(batch, "write", 2, "implementer", "impl-oos"))
            assert run["status"] == "succeeded", run
            assert json.loads(run["drift"])["out_of_scope"] == ["agent.txt"]
            review = await c.finish(await c.start(batch, "review", 2, "code_reviewer", "rev-oos"))
            assert review["status"] == "succeeded", review
            assert "Closed Decisions" in review["result"]
            assert "超出 allowed_paths 白名单" in review["result"] and "agent.txt" in review["result"]
            # 修改 allowed_paths 属于约束材料变更，原批准自动失效。
            await c.save(batch, 2, key="allowed_paths", body="keep.txt\nagent.txt\n")
            with pytest.raises(GatewayError, match="定稿批准"):
                await c.start(batch, "write", 3, "implementer", "impl-reapprove")

    asyncio.run(scenario())


@pytest.mark.parametrize(("rule", "allowed", "excluded"), [
    ("/src/a.py", ["src/a.py"], ["src/a.py/child", "src/A.py", "src/a.py\n"]),
    ("src/**/", ["src/a.py", "src/x/y/a.py", "src/x\ny"], ["src2/a.py", "src"]),
    ("src/*/", ["src/x/a.py", "src/x/y/a.py"], ["src/a.py", "src2/x/a.py"]),
    ("README.md", ["README.md"], ["README.md/child"]),
    ("./keep#1.txt \t# 注释\r\n# 整行注释", ["keep#1.txt"], ["keep.txt"]),
])
def test_allowed_paths_matching(rule, allowed, excluded):
    from gr_agent_gateway.history import out_of_scope_paths, parse_allowed_paths

    assert out_of_scope_paths([*allowed, *excluded], parse_allowed_paths(rule, strict=True)) == sorted(excluded)


def test_invalid_allowed_paths_cannot_change_approval(fixture):
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    try:
        batch = store.open("demo", "validation")["id"]
        spec = store.save(batch, "spec", "定稿", "body", 0)
        store.approve(batch, spec["spec_version"], spec["spec_digest"], spec["spec_title"])
        for invalid in ("/src/../a.py", "../file", "# only comment\n\t", "/\n./", "a\x0b", "# a\x00", "a\x7f"):
            with pytest.raises(GatewayError, match="allowed_paths"):
                store.save(batch, "allowed_paths", "范围", invalid, 1)
            assert store.batch(batch)["version"] == 1 and store.write_approved(store.batch(batch))
        store.save(batch, "allowed_paths", "范围", "", 1, deleted=True)
        assert store.latest_material(batch, 2, "allowed_paths") is None
    finally:
        store.db.close()


def test_legacy_allowed_paths_must_be_updated_or_deleted(fixture):
    cfg, repo = fixture
    store = Store(Config.load(cfg))
    try:
        batch = store.open("demo", "legacy-scope")["id"]
        store.save(batch, "spec", "定稿", "body", 0)
        store.save(batch, "allowed_paths", "范围", "keep.txt", 1)
        # 模拟旧版保存的单行 /，让摘要和批准都与该旧材料匹配。
        checksum = digest(["范围", "/\n"])
        (store.config.state / "materials" / checksum).write_text("/\n")
        store.db.execute("UPDATE materials SET digest=? WHERE batch=? AND version=2", (checksum, batch))
        spec = store.approval_packet(batch, 2)
        store.db.execute("UPDATE batches SET scope_digest=? WHERE id=?", (spec["spec_digest"], batch))
        store.approve(batch, spec["spec_version"], spec["spec_digest"], spec["spec_title"])

        async def scenario():
            runner = Runner(store)

            async def write(version, request):
                run_id = runner.start(batch, "implementer", "write", version, request)
                await asyncio.wait_for(runner.running[run_id].task, timeout=10)
                return store.run(run_id)

            invalid = await write(2, "invalid")
            assert invalid["status"] == "failed" and "请更新 allowed_paths 材料" in invalid["reason"]
            assert not (repo / "agent.txt").exists()

            spec = store.save(batch, "allowed_paths", "范围", "", 2, deleted=True)
            store.approve(batch, spec["spec_version"], spec["spec_digest"], spec["spec_title"])
            deleted = await write(3, "deleted")
            assert deleted["status"] == "succeeded", deleted["reason"]
            assert run_allowed_paths(store, deleted) == []
            assert "out_of_scope" not in json.loads(deleted["drift"])
            assert (repo / "agent.txt").is_file()

        asyncio.run(scenario())
    finally:
        store.db.close()


@pytest.mark.parametrize("legacy", [False, True])
def test_handoff_allowed_paths_are_pinned_and_report_drift(fixture, legacy):
    cfg, repo = fixture

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            await client.approve(batch, await client.save(batch))
            result = await client.finish(await client.start(batch, "write", 1, "implementer"))
            assert result["status"] == "succeeded", result
            await client.save(batch, 1, key="allowed_paths", body="keep.txt # 仅允许该文件\r\n")
            cli(cfg, "handoff", "begin", batch, "implementer")
            store = Store(Config.load(cfg))
            try:
                run = store.one("SELECT * FROM runs WHERE batch=? AND owner='manual'", (batch,))
                pinned = store.config.state / "runs" / run["id"] / "allowed_paths.json"
                assert stat.S_IMODE(pinned.stat().st_mode) == 0o600
                assert json.loads(pinned.read_text()) == ["keep.txt"]
                if legacy:
                    pinned.unlink()
                else:
                    # 移除旧材料正文，验证 end 及其重试都使用已固定的规则。
                    material = store.one("SELECT digest FROM materials WHERE batch=? AND version=2", (batch,))
                    (store.config.state / "materials" / material["digest"]).unlink()
                await client.save(batch, 2, key="allowed_paths", body="manual.txt\n")
                (repo / "manual.txt").write_text("handoff edit")
                index = repo / ".git" / "index"
                original_index = index.read_bytes()
                git(repo, "update-index", "--skip-worktree", "keep.txt")
                assert "待核实" in cli(cfg, "handoff", "end", batch, yes=True, expect=1)
                index.write_bytes(original_index)
                cli(cfg, "handoff", "end", batch, yes=True)
                record = store.run(run["id"])
                assert record["status"] == "handed_off"
                assert json.loads(record["drift"])["out_of_scope"] == ["manual.txt"]
            finally:
                store.db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("reconciliation", [False, True])
def test_agy_and_writers_exclude_each_other_across_batches(fixture, reconciliation):
    cfg, _ = fixture
    cfg.write_text("allow_agy_subagent = true\n" + cfg.read_text())
    store = Store(Config.load(cfg))
    agy, writer = "independent_reviewer", "implementer"

    def occupy(batch, role, writable):
        run, _ = store.claim(batch, role, "hold", "hold", store.batch(batch)["version"], writable,
                             "test", effective_role=store.config.roles[role])
        if reconciliation:
            store.update(run["id"], "test", status="needs_reconciliation", ended=run["started"])
        return run

    def release(run):
        if reconciliation:
            cli(cfg, "resolve", run["id"], yes=True)
        else:
            store.update(run["id"], "test", status="succeeded", ended=run["started"])

    async def scenario():
        async with Client(cfg) as client:
            review_batch = await client.batch("review")
            write_batch = await client.batch("write")
            await client.approve(write_batch, await client.save(write_batch))
            session = await client.finish(await client.start(write_batch, "prepare", 1, writer))
            assert session["status"] == "succeeded", session

            run = occupy(review_batch, agy, False)
            with pytest.raises(GatewayError, match="批次或工作树已占用"):
                await client.start(write_batch, "write", 1, writer, "blocked")
            assert "批次或工作树已占用" in cli(cfg, "handoff", "begin", write_batch, writer, expect=1)
            assert (await client.call("get_batch", batch_id=write_batch))["latest"]["run_id"] == session["run_id"]
            release(run)

            run = occupy(write_batch, writer, True)
            with pytest.raises(GatewayError, match="批次或工作树已占用"):
                await client.start(review_batch, "review", role=agy)
            release(run)

            cli(cfg, "handoff", "begin", write_batch, writer)
            if reconciliation:
                cli(cfg, "handoff", "abort", write_batch, yes=True, expect=1)
            with pytest.raises(GatewayError, match="批次或工作树已占用"):
                await client.start(review_batch, "review", role=agy)
            cli(cfg, "handoff", "end", write_batch, yes=True)
            review = await client.finish(await client.start(review_batch, "review", role=agy))
            assert review["status"] == "succeeded", review

    try:
        asyncio.run(scenario())
    finally:
        store.db.close()


@pytest.mark.parametrize("old_root_kind", ["alias", "parent", "child", "missing_child"])
def test_agy_respects_old_handoff_worktree_identity(fixture, old_root_kind):
    cfg, repo = fixture
    cfg.write_text("allow_agy_subagent = true\n" + cfg.read_text())
    repo = repo.resolve()
    if old_root_kind == "alias":
        old_root = repo.with_name(repo.name.upper())
        # APFS 上使用真实大小写别名。区分大小写的卷用符号链接覆盖同一文件身份。
        if not old_root.exists():
            old_root.symlink_to(repo, target_is_directory=True)
        assert old_root.samefile(repo)
    elif old_root_kind == "parent":
        old_root = repo.parent
    else:
        old_root = repo / "previous-root"
        if old_root_kind == "child":
            old_root.mkdir()

    store = Store(Config.load(cfg))
    try:
        old_batch = store.open("demo", "old-handoff")["id"]
        handoff, _ = store.claim(old_batch, "implementer", "handoff", "manual", 0, True, "manual", manual=True)
        store.update(handoff["id"], "manual", root=str(old_root), status="needs_reconciliation",
                     ended=handoff["started"])
        current = store.open("demo", "new-review")
        assert store.run(handoff["id"])["root"] != current["root"]

        async def scenario():
            async with Client(cfg) as client:
                if old_root_kind == "missing_child":
                    review = await client.finish(await client.start(current["id"], "review", role="independent_reviewer"))
                    assert review["status"] == "succeeded", review
                else:
                    with pytest.raises(GatewayError, match="批次或工作树已占用"):
                        await client.start(current["id"], "review", role="independent_reviewer")
                    assert (await client.call("get_batch", batch_id=current["id"]))["latest"] is None

        asyncio.run(scenario())
    finally:
        store.db.close()


def test_automatic_write_uses_rules_parsed_before_snapshot(fixture, monkeypatch):
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    try:
        batch = store.open("demo", "pin")["id"]
        store.save(batch, "spec", "定稿", "body", 0)
        spec = store.save(batch, "allowed_paths", "范围", "keep.txt", 1)
        store.approve(batch, spec["spec_version"], spec["spec_digest"], spec["spec_title"])
        material = store.one("SELECT digest FROM materials WHERE batch=? AND version=2", (batch,))
        path = store.config.state / "materials" / material["digest"]

        def snapshot(root, state):
            path.unlink(missing_ok=True)
            return adapter.snapshot(root, state)

        monkeypatch.setattr("gr_agent_gateway.runner.snapshot", snapshot)

        async def scenario():
            runner = Runner(store)
            run_id = runner.start(batch, "implementer", "write", 2, "pinned")
            await asyncio.wait_for(runner.running[run_id].task, timeout=10)
            return store.run(run_id)

        record = asyncio.run(scenario())
        assert record["status"] == "succeeded", record["reason"]
        assert json.loads(record["drift"])["out_of_scope"] == ["agent.txt"]
    finally:
        store.db.close()
