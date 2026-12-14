import asyncio
import json
import os
import pty
import sqlite3
import subprocess
import sys

import pytest

from gr_agent_gateway.config import Config, GatewayError, child_env, digest, within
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


def test_astra_defaults_and_role_overrides(fixture):
    cfg, repo = fixture
    from gr_agent_gateway.adapter import invocation

    original = cfg.read_text()
    defaults = Config.load(cfg)
    for name in ("design_reviewer", "code_reviewer", "implementer"):
        role = defaults.roles[name]
        assert role["model"] == "gpt-6.3-astra"
        assert role["effort"] == "high"
        assert role["service_tier"] == "fast"
        argv, _ = invocation(defaults, role, str(repo), None, "hi", cfg.parent / "m")
        assert 'service_tier="fast"' in argv
        assert 'model_reasoning_effort="high"' in argv
    assert defaults.roles["independent_reviewer"]["service_tier"] == "default"

    cfg.write_text(original + '\n[roles.design_reviewer]\neffort = "low"\nservice_tier = "default"\n'
                   + '\n[roles.code_reviewer]\nmodel = "alternative"\n')
    custom = Config.load(cfg)
    assert custom.roles["design_reviewer"]["effort"] == "low"
    assert custom.roles["design_reviewer"]["service_tier"] == "default"
    assert custom.roles["code_reviewer"]["service_tier"] == "default"


def test_service_tier_and_opt_in_agy_opus_reviewer(fixture):
    cfg, repo = fixture
    from gr_agent_gateway.adapter import invocation

    # 默认配置中 independent_reviewer 模型为 claude-opus-5-5-high 且需 allow_agy_subagent=true 才启用。
    base_cfg = Config.load(cfg)
    assert base_cfg.roles["independent_reviewer"]["model"] == "claude-opus-5-5-high"
    assert base_cfg.roles["independent_reviewer"]["enabled"] is False
    assert base_cfg.roles["implementer"]["model"] == "gpt-6.3-astra"
    assert base_cfg.roles["implementer"]["effort"] == "high"
    assert base_cfg.roles["implementer"]["service_tier"] == "fast"

    # 开启 allow_agy_subagent 后允许派发，但工作树存在项目级 MCP/hooks 时仍被拒绝。
    cfg.write_text("allow_agy_subagent = true\n" + cfg.read_text())
    enabled_cfg = Config.load(cfg)
    assert enabled_cfg.roles["independent_reviewer"]["enabled"] is True

    # 验证 Codex service_tier 参数构造与单次覆盖不破坏会话续接。
    argv_fast, _ = invocation(enabled_cfg, enabled_cfg.roles["implementer"], str(repo), None, "hi", cfg.parent / "m")
    assert 'service_tier="fast"' in argv_fast
    argv_default, _ = invocation(
        enabled_cfg, {**enabled_cfg.roles["implementer"], "service_tier": "default"},
        str(repo), None, "hi", cfg.parent / "m",
    )
    assert not any(a.startswith("service_tier=") for a in argv_default)
    argv_agy, _ = invocation(enabled_cfg, enabled_cfg.roles["independent_reviewer"], str(repo), None, "hi", cfg.parent / "m")
    agy_settings = json.loads(argv_agy[argv_agy.index("--settings") + 1])
    assert agy_settings["permissions"]["deny"] == [
        "mcp(*)", "write_file(*)", "command(*)", "read_url(*)", "execute_url(*)", "download_url(*)",
    ]

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            await client.save(batch)
            first = await client.finish(await client.start(batch, "first", 1, "design_reviewer", "r1"))
            second = await client.finish(
                await client.start(batch, "second", 1, "design_reviewer", "r2", service_tier="fast")
            )
            assert first["status"] == "succeeded" and second["status"] == "succeeded"
            assert first["session"] == second["session"]
            for invalid_tier in ("turbo", ""):
                with pytest.raises(GatewayError, match="速度档位"):
                    await client.start(batch, "bad", 1, "design_reviewer", "r3", service_tier=invalid_tier)
            with pytest.raises(GatewayError, match="仅 Codex"):
                await client.start(batch, "bad-agy", 1, "independent_reviewer", "r4", service_tier="fast")

            # 受信任空工作树可正常启动并续接 AGY independent_reviewer（默认模型 claude-opus-5-5-high）。
            opus1 = await client.finish(await client.start(batch, "会审", 1, "independent_reviewer", "op1"))
            opus2 = await client.finish(await client.start(batch, "追问", 1, "independent_reviewer", "op2"))
            assert opus1["status"] == "succeeded" and opus2["status"] == "succeeded"
            assert opus1["session"] and opus1["session"] == opus2["session"]

            for relative_path in (".agents/mcp_config.json", ".gemini/settings.json", ".agents/plugins/p/hooks.json"):
                unsafe = repo / relative_path
                unsafe.parent.mkdir(parents=True, exist_ok=True)
                unsafe.write_text("{}")
                with pytest.raises(GatewayError, match=relative_path):
                    await client.start(batch, "拦截", 1, "independent_reviewer", "op3")
                assert (await client.call("get_batch", batch_id=batch))["latest"]["run_id"] == opus2["run_id"]
                unsafe.unlink()

    asyncio.run(scenario())


def test_old_batch_uses_live_role_policy_and_replays_after_disable(fixture):
    cfg, _ = fixture
    role = "independent_reviewer"
    base_config = cfg.read_text()

    async def scenario():
        cfg.write_text("allow_agy_subagent = false\n" + base_config)
        async with Client(cfg) as client:
            batch = await client.call("open_batch", project="demo", name="policy")
            batch_id = batch["id"]
            assert all(set(preferences) == {"runtime", "model", "effort", "write"}
                       for preferences in json.loads(batch["roles"]).values())
            with pytest.raises(GatewayError, match="allow_agy_subagent"):
                await client.start(batch_id, "review", role=role)
            assert (await client.call("get_batch", batch_id=batch_id))["latest"] is None

        # 模拟旧快照中的禁用策略和缺失档位，保留非规范 JSON 验证 claim 使用原始字符串。
        store = Store(Config.load(cfg))
        try:
            roles = Config.load(cfg).roles
            for preferences in roles.values():
                preferences.pop("service_tier")
            old_roles = json.dumps(roles, indent=2)
            store.db.execute("UPDATE batches SET roles=? WHERE id=?", (old_roles, batch_id))
        finally:
            store.db.close()

        cfg.write_text("allow_agy_subagent = true\n" + base_config
                       + '\n[roles.design_reviewer]\nservice_tier = "fast"\n')
        async with Client(cfg) as client:
            reopened = (await client.call("get_batch", batch_id=batch_id))["batch"]
            assert reopened["roles"] == old_roles
            assert reopened["effective_roles"][role]["enabled"]
            assert "blocked_reason" not in reopened["effective_roles"][role]
            assert reopened["effective_roles"]["design_reviewer"]["service_tier"] == "fast"
            opus = await client.finish(await client.start(batch_id, "review", role=role))
            assert opus["status"] == "succeeded", opus
            await client.finish(await client.start(batch_id, "live tier", request="live-tier"))
            await client.finish(await client.start(batch_id, "override", request="explicit", service_tier="default"))

        store = Store(Config.load(cfg))
        try:
            for request, expected in (("live-tier", "fast"), ("explicit", "default")):
                record = store.one("SELECT effective_role FROM runs WHERE request=?", (request,))
                assert json.loads(record["effective_role"])["service_tier"] == expected
            assert store.batch(batch_id)["roles"] == old_roles
        finally:
            store.db.close()

        cfg.write_text("allow_agy_subagent = false\n" + base_config)
        async with Client(cfg) as client:
            assert (await client.start(batch_id, "review", role=role))["run_id"] == opus["run_id"]
            with pytest.raises(GatewayError, match="不同输入"):
                await client.start(batch_id, "changed review", role=role)
            with pytest.raises(GatewayError, match="allow_agy_subagent"):
                await client.start(batch_id, "new review", role=role, request="new")

    asyncio.run(scenario())


def test_service_tier_replay_signatures(fixture):
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    role, task = "design_reviewer", "review"
    inputs = [role, task, 0, None]
    legacy = digest([*inputs, None])
    try:
        batch = store.open("demo", "signatures")["id"]
        old, _ = store.claim(batch, role, "old", legacy, 0, False, "owner")
        store.update(old["id"], "owner", status="succeeded", ended=old["started"])
        # claim 内先按签名识别旧请求，再校验派发版本。
        replayed, created = store.claim(batch, role, "old", digest(inputs), 1, False, "other",
                                        legacy_signature=legacy)
        assert replayed["id"] == old["id"] and not created

        async def scenario():
            async with Client(cfg) as client:
                assert (await client.start(batch, task, request="old"))["run_id"] == old["id"]
                with pytest.raises(GatewayError, match="不同输入"):
                    await client.start(batch, task, request="old", service_tier="default")
                with pytest.raises(GatewayError, match="速度档位"):
                    await client.start(batch, task, request="unsupported-flex", service_tier="flex")
                for tier in (None, "default", "fast"):
                    request = tier or "implicit"
                    result = await client.finish(await client.start(batch, task, request=request, service_tier=tier))
                    assert result["status"] == "succeeded", result
                    assert (await client.start(batch, task, request=request, service_tier=tier))["run_id"] == result["run_id"]
                    assert store.run(result["run_id"])["signature"] == digest(inputs if tier is None else [*inputs, tier])
                    with pytest.raises(GatewayError, match="不同输入"):
                        await client.start(batch, task, request=request, service_tier="default" if tier is None else None)

        asyncio.run(scenario())
    finally:
        store.db.close()
