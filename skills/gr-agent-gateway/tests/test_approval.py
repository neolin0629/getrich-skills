import asyncio
import json
import os
import pty
import sqlite3
import subprocess
import sys

import pytest

from gr_agent_gateway.config import Config, GatewayError, child_env, within
from gr_agent_gateway.store import Store
from test_gateway import Client, fixture


def cli(cfg, *args, confirm=False):
    command = [sys.executable, "-m", "gr_agent_gateway.cli", "--config", str(cfg), *args]
    if not confirm:
        return subprocess.run(command, input="", capture_output=True, text=True, timeout=10)
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(command, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as process:
            os.write(master, b"yes\n")
            out, err = process.communicate(timeout=10)
            return subprocess.CompletedProcess(command, process.returncode, out, err)
    finally:
        os.close(master)
        os.close(slave)


def test_approval_scope_and_cli(fixture):
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    try:
        batch = store.open("demo", "first")["id"]
        spec = store.save(batch, "spec", "定稿", "旧正文", 0)
        req = store.save(batch, "requirements", "需求", "保留原文", 1)
        assert req["spec_version"] == spec["spec_version"] and req["spec_digest"] != spec["spec_digest"]
        with pytest.raises(GatewayError, match="不匹配"):
            store.approve(batch, 1, spec["spec_digest"], spec["spec_title"])
        display = cli(cfg, "show-spec", batch)
        assert display.returncode == 0 and all(s in display.stdout for s in ("旧正文", "保留原文", req["spec_digest"]))
        assert cli(cfg, "approve", batch, "1").returncode == 1
        approved = cli(cfg, "approve", batch, "1", confirm=True)
        assert approved.returncode == 0, approved.stderr
        assert store.write_approved(store.batch(batch))
        report = store.save(batch, "test_results", "报告", "通过", 2)
        assert report["spec_digest"] == req["spec_digest"] and store.write_approved(store.batch(batch))
        changed = store.save(batch, "requirements", "需求", "", 3, deleted=True)
        assert not store.write_approved(store.batch(batch))
        with pytest.raises(GatewayError, match="不匹配"):
            store.approve(batch, 1, req["spec_digest"], req["spec_title"])
        assert changed["scope_version"] == 4
        assert cli(cfg, "approve", batch, "1", confirm=True).returncode == 0
        store.save(batch, "acceptance", "验收", "核对文件", 4)
        assert not store.write_approved(store.batch(batch))
        listing = cli(cfg, "list-batches", "--project", "demo")
        assert json.loads(listing.stdout)["batches"][0]["id"] == batch
    finally:
        store.db.close()


def test_visible_delta_and_preflight_budget(fixture):
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    try:
        batch = store.open("demo", "first")["id"]
        writer, reviewer = "implementer", "code_reviewer"
        store.save(batch, "spec", "定稿", "s" * 90_000, 0)
        store.save(batch, "test_results", "报告", "a" * 90_000, 1, audience=[writer])
        with pytest.raises(GatewayError, match="总量"):
            store.save(batch, "run_report", "报告", "b" * 90_000, 2)
        assert store.batch(batch)["version"] == 2
        with pytest.raises(GatewayError, match="约束材料"):
            store.save(batch, "requirements", "报告", "", 2, audience=[writer])
        store.save(batch, "run_report", "报告", "b" * 90_000, 2, audience=[reviewer])
        assert {r["key"] for r in store.material_delta(batch, 3, 0, writer)} == {"spec", "test_results"}
        assert {r["key"] for r in store.material_delta(batch, 3, 0, reviewer)} == {"spec", "run_report"}
        store.save(batch, "test_results", "密封报告", "新内容", 3, audience=[reviewer])
        [removed] = store.material_delta(batch, 4, 3, writer)
        assert removed == {"key": "test_results", "version": 4, "deleted": 1, "body": ""}
        store.save(batch, "run_report", "撤销", "", 4, deleted=True)
        assert {r["key"] for r in store.material_delta(batch, 5, 0, reviewer)} == {"spec", "test_results"}
    finally:
        store.db.close()


def test_list_then_reopen_without_creation(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg) as client:
            first = await client.batch("一")
            await client.batch("二")
            with pytest.raises(GatewayError, match="不存在"):
                await client.call("open_batch", project="demo", name="误拼", create=False)
            page = await client.call("list_batches", project="demo", limit=1)
            rows = page["batches"] + (await client.call("list_batches", offset=page["next_offset"]))["batches"]
            assert {r["name"] for r in rows} == {"一", "二"}
            opened = await client.call("open_batch", project="demo", name="一", create=False)
            assert opened["id"] == first

    asyncio.run(scenario())


def test_migrate_old_store(fixture):
    cfg, _ = fixture
    config = Config.load(cfg)
    store = Store(config)
    batch = store.open("demo", "first")["id"]
    store.save(batch, "spec", "定稿", "内容", 0)
    run, _ = store.claim(batch, "design_reviewer", "req", "sig", 1, False, "owner")
    store.bind(run["id"], "owner", batch, "design_reviewer", "old-id", "profile")
    store.update(run["id"], "owner", status="succeeded", ended=1)
    store.db.execute("UPDATE batches SET approved=1")
    for table, columns in (("batches", ("scope_digest", "approved_digest")),
                           ("materials", ("audience", "wire_bytes")), ("runs", ("drift",))):
        for column in columns:
            store.db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    store.db.execute("PRAGMA user_version=0")
    store.db.close()
    with pytest.raises(GatewayError, match="升级状态库"):
        Store(config, readonly=True)
    store = Store(config)
    try:
        row = store.batch(batch)
        assert row["approved"] is None and not store.write_approved(row) and row["scope_digest"]
        assert store.run(run["id"])["status"] == "succeeded"
        assert store.session(batch, "design_reviewer")["id"] == "old-id"
        assert store.material_delta(batch, 1, 0)[0]["body"] == "内容"
        scope = store.save(batch, "requirements", "需求", "新内容", 1)
        store.approve(batch, 1, scope["spec_digest"], scope["spec_title"])
        assert store.write_approved(store.batch(batch))
    finally:
        store.db.close()


def test_external_private_paths(fixture, monkeypatch):
    cfg, repo = fixture
    cfg.write_text(cfg.read_text().replace(json.dumps(str(cfg.parent / "state")), '"/private/var/tmp/gr-test"'))
    with pytest.raises(GatewayError, match="临时目录"):
        Config.load(cfg)
    state = repo / "missing" / "state"
    alias = repo.parent / "directory-alias"
    alias.symlink_to(repo, target_is_directory=True)
    assert within(alias / "missing/state", repo)
    alias_by_case = repo.with_name(repo.name.swapcase())
    if alias_by_case.exists() and alias_by_case.samefile(repo):
        state = alias_by_case / "missing" / "state"
    assert within(state, repo)
    # 用非临时的配置夹具目录模拟一个注册项目，检验尚未创建的子路径。
    registered = cfg.parent / "registered"
    registered.mkdir()
    candidate = registered.with_name(registered.name.upper())
    if not candidate.exists():
        candidate = registered
    cfg.write_text(f'state_dir={json.dumps(str(candidate / "missing"))}\n[projects]\ndemo={json.dumps(str(registered))}\n')
    with pytest.raises(GatewayError, match="授权项目"):
        Config.load(cfg)
    assert not (registered / "missing").exists()
    monkeypatch.setenv("PATH", ":/usr/bin::")
    assert child_env()["PATH"] == "/usr/bin"


def test_sqlite_errors_are_readable(fixture):
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    path = store.path
    store.db.close()
    reader = Store(Config.load(cfg), readonly=True)
    try:
        assert reader.db.execute("PRAGMA busy_timeout").fetchone()[0] == 3000
    finally:
        reader.db.close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE batches")
    result = cli(cfg, "list-batches")
    assert result.returncode == 1 and "no such table" in result.stderr and "Traceback" not in result.stderr


def test_cli_cancel_and_reset_session(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            warm = await client.finish(await client.start(batch, "initial", request="init"))
            assert warm["status"] == "succeeded"
            run = await client.start(batch, "forever")
            reset = await asyncio.to_thread(cli, cfg, "reset-session", batch, "design_reviewer", confirm=True)
            assert reset.returncode == 1 and "占用" in reset.stderr
            result = await asyncio.to_thread(cli, cfg, "cancel", run["run_id"])
            assert result.returncode == 0 and result.stdout.strip() in {"stopping", "cancelled"}
            ended = await client.finish(await client.call("wait_run", run_id=run["run_id"]))
            assert ended["status"] == "cancelled"
            assert cli(cfg, "reset-session", batch, "design_reviewer", confirm=True).returncode == 0
            fresh = await client.finish(await client.start(batch, "new session", request="fresh"))
            assert fresh["status"] == "succeeded" and fresh["session"] != warm["session"]

    asyncio.run(scenario())


def test_legacy_ask_mode_cannot_approve_over_mcp(fixture):
    cfg, _ = fixture
    assert Config.load(cfg).approval_mode == "local"

    async def scenario():
        async with Client(cfg) as client:
            tools = {tool.name for tool in (await client.session.list_tools()).tools}
            assert "approve_batch" not in tools
            batch = await client.batch()
            spec = await client.save(batch)
            with pytest.raises(GatewayError):
                await client.call("approve_batch", batch_id=batch, spec_version=1,
                                  spec_digest=spec["spec_digest"], spec_title=spec["spec_title"])
            assert (await client.call("get_batch", batch_id=batch))["batch"]["approved"] is None

    asyncio.run(scenario())


def test_upgrade_revokes_approval_without_local_provenance(fixture):
    cfg, _ = fixture
    config = Config.load(cfg)
    store = Store(config)
    batch = store.open("demo", "upgrade")["id"]
    spec = store.save(batch, "spec", "旧批准", "范围", 0)
    store.approve(batch, 1, spec["spec_digest"], spec["spec_title"])
    store.db.execute("PRAGMA user_version=1")
    store.db.close()
    store = Store(config)
    try:
        assert not store.write_approved(store.batch(batch))
        assert store.material_delta(batch, 1, 0)[0]["body"] == "范围"
    finally:
        store.db.close()


def test_readonly_commands_before_store_initialization(fixture):
    cfg, _ = fixture
    config = Config.load(cfg)
    db_path = config.state / "gateway.sqlite3"
    assert not db_path.exists()

    listing = cli(cfg, "list-batches", "--project", "demo")
    assert listing.returncode == 0
    assert json.loads(listing.stdout) == {"batches": [], "next_offset": None}

    bad_project = cli(cfg, "list-batches", "--project", "unknown")
    assert bad_project.returncode == 1 and "无效" in bad_project.stderr

    for args in (("watch", "missing", "--once"), ("show-spec", "missing"), ("diff", "missing")):
        res = cli(cfg, *args)
        assert res.returncode == 1
        assert "状态库尚未初始化" in res.stderr
        assert "unable to open database file" not in res.stderr
        assert "Traceback" not in res.stderr

    reader = Store(config, readonly=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            reader.open("demo", "readonly-write")
    finally:
        reader.db.close()
    assert not db_path.exists()

