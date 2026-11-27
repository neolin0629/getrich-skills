import asyncio
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
import pytest

from gr_agent_gateway.adapter import changes, invocation, snapshot
from gr_agent_gateway.config import Config, GatewayError, child_env
from gr_agent_gateway.store import Store


def git(root, *args):
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root, stderr=subprocess.DEVNULL,
    ).decode().strip()


@pytest.fixture
def fixture(tmp_path):
    # 状态放在项目外的独立目录。离线假 CLI 不模拟实际 OS 沙盒。
    base = os.environ.get("GR_GATEWAY_TEST_PARENT", Path(__file__).resolve().parents[2])
    with tempfile.TemporaryDirectory(prefix=".test-state-", dir=base) as home:
        home = Path(home)
        repo = tmp_path / "my.repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "keep.txt").write_text("original\n")
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        fake = home / "fake"
        fake.write_text("#!" + sys.executable + "\n" + (Path(__file__).parent / "fake_runtime.py").read_text())
        fake.chmod(0o700)
        cfg = home / "config.toml"
        cfg.write_text(f"""
state_dir={json.dumps(str(home / 'state'))}
soft_wait_seconds=0.12
detached_grace_seconds=0.4
local_boundary_verified=true
approval_mode="agy_ask"
[projects]
demo={json.dumps(str(repo))}
[executables]
codex={json.dumps(str(fake))}
agy={json.dumps(str(fake))}
[roles.independent_reviewer]
enabled=true
""")
        yield cfg, repo


class Client:
    def __init__(self, cfg, **env):
        self.cfg = cfg
        self.params = StdioServerParameters(command=sys.executable, args=[
            "-m", "gr_agent_gateway.cli", "--config", str(cfg), "serve",
        ], env={**os.environ, **env})

    async def __aenter__(self):
        from contextlib import AsyncExitStack
        self.stack = AsyncExitStack()
        streams = await self.stack.enter_async_context(stdio_client(self.params))
        self.session = await self.stack.enter_async_context(ClientSession(*streams))
        await self.session.initialize()
        return self

    async def __aexit__(self, *args):
        return await self.stack.__aexit__(*args)

    async def call(self, tool, **args):
        answer = await self.session.call_tool(tool, args)
        if answer.isError:
            raise GatewayError(answer.content[0].text)
        return answer.structuredContent

    async def batch(self, name="A"):
        return (await self.call("open_batch", project="demo", name=name))["id"]

    async def save(self, batch, version=0, key="spec", body="验收正文"):
        return await self.call("save_material", batch_id=batch, key=key, title="测试 定稿",
                               body=body, expected_version=version)

    async def approve(self, batch, spec):
        # 测试驱动为自己创建的夹具记录批准；服务端 MCP 始终不能批准。
        store = Store(Config.load(self.cfg))
        try:
            return store.approve(batch, spec["spec_version"], spec["spec_digest"], spec["spec_title"])
        finally:
            store.db.close()

    async def start(self, batch, task, version=0, role="design_reviewer", request="r", **extra):
        return await self.call("run_role", batch_id=batch, role_id=role, task=task,
                               material_version=version, request_id=request, **extra)

    async def finish(self, result):
        for _ in range(25):
            if result["status"] not in {"running", "stopping"}:
                return result
            result = await self.call("wait_run", run_id=result["run_id"], after_cursor=result["next_cursor"])
        raise AssertionError(result)


def test_t01_t10_t11_approval_and_review(fixture):
    cfg, repo = fixture
    (repo / "keep.txt").write_text("user change\n")

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            old = await client.save(batch)
            with pytest.raises(GatewayError, match="定稿批准"):
                await client.start(batch, "write", 1, "implementer")
            with pytest.raises(GatewayError, match="不匹配"):
                await client.approve(batch, {**old, "spec_title": "其他标题"})
            await client.approve(batch, old)
            current = await client.save(batch, 1)
            with pytest.raises(GatewayError, match="不匹配"):
                await client.approve(batch, old)
            await client.approve(batch, current)
            run = await client.finish(await client.start(batch, "write", 2, "implementer"))
            assert run["status"] == "succeeded", (run["reason"], run["activity"])
            review = await client.finish(await client.start(batch, "review", 2, "code_reviewer", "review"))
            assert "+write" in review["result"]
            assert "user change" not in review["result"]
        assert (repo / "keep.txt").read_text() == "user change\n"
        assert (repo / "agent.txt").read_text() == "write\n"

    asyncio.run(scenario())


def test_t02_t07_t09_t17_resume_and_material_delta(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            version = await client.save(batch, key="requirements", body="旧正文")
            a = await client.finish(await client.start(batch, "initial", version["material_version"]))
            assert "旧正文" in a["result"]
            b = await client.batch("B")
            other = await client.finish(await client.start(b, "other"))
            assert a["session"] != other["session"]
        async with Client(cfg) as client:
            version = await client.save(batch, 1, key="requirements", body="新完整正文")
            next_run = await client.finish(await client.start(batch, "continue", 2, request="next", effort="medium"))
            assert a["session"] == next_run["session"]
            assert "新完整正文" in next_run["result"] and "旧正文" not in next_run["result"]
            await client.call("set_role_effort", batch_id=batch, role_id="design_reviewer",
                              effort="medium", expected_effort="high")
            with pytest.raises(GatewayError, match="配置已变化"):
                await client.call("set_role_effort", batch_id=batch, role_id="design_reviewer",
                                  effort="low", expected_effort="high")
            unchanged = await client.finish(await client.start(batch, "check", 2, request="third"))
            assert unchanged["result"] == "check"
            state = Store(Config.load(cfg), readonly=True)
            try:
                assert json.loads(state.run(unchanged["run_id"])["effective_role"])["effort"] == "medium"
            finally:
                state.db.close()
            bad = await client.finish(await client.start(batch, "wrong-session", 2, request="wrong"))
            assert bad["status"] == "failed"
            assert bad["session"] is None

    asyncio.run(scenario())


def test_t03_t04_t06_t13_wait_replay_and_detach(fixture):
    cfg, repo = fixture

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            spec = await client.save(batch)
            await client.approve(batch, spec)
            first, replay = await asyncio.gather(*(
                client.start(batch, "write-slow", 1, "implementer") for _ in range(2)
            ))
            assert first["run_id"] == replay["run_id"]
            with pytest.raises(GatewayError, match="不同输入"):
                await client.start(batch, "write-new", 1, "implementer")
            seen = await client.finish(first)
            assert seen["status"] == "succeeded", seen
            assert (repo / "agent.txt").read_text() == "write\n"
            pending = await client.start(batch, "forever", 1, request="detach")
            assert pending["status"] == "running" and pending["detach_until"] is not None
            subprocess.run([sys.executable, "-m", "gr_agent_gateway.cli", "--config", str(cfg),
                            "watch", batch, "--once"], check=True, capture_output=True)
            await asyncio.sleep(0.65)
            last = await client.finish(await client.call("wait_run", run_id=pending["run_id"]))
            assert last["status"] == "cancelled" and "宽限" in last["reason"]

    asyncio.run(scenario())


def test_t05_t16_output_and_ambiguous_completion(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            result = await client.finish(await client.start(batch, "spam"))
            assert result["status"] == "succeeded", result
            state = Config.load(cfg).state
            log = state / "runs" / result["run_id"] / "stderr.log"
            assert log.stat().st_size < 4_200_000
            assert log.stat().st_mode & 0o077 == 0
            assert len(result["events"]) < 64
            broken = await client.finish(await client.start(batch, "old-turn", request="malformed"))
            assert broken["status"] == "failed"

    asyncio.run(scenario())


def test_t08_t12_t15_carbon_and_nested_tools(fixture, monkeypatch):
    cfg, _ = fixture
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    monkeypatch.setenv("PYTHONPATH", str(Path(sys.prefix) / "lib"))
    assert "VIRTUAL_ENV" not in child_env()

    async def scenario():
        async with Client(cfg, AGENT_GATEWAY_SPAWNED="1") as child:
            assert not (await child.session.list_tools()).tools
        async with Client(cfg) as client:
            batch = await client.batch()
            await client.save(batch)
            result = await client.finish(await client.start(batch, "复核", 1, "independent_reviewer"))
            assert result["status"] == "failed" and result["session"] is None
            assert "Carbon" in result["reason"] or "AGY" in result["reason"]

    asyncio.run(scenario())


@pytest.mark.parametrize("linked", [False, True])
def test_t14_git_snapshot(fixture, linked):
    cfg, repo = fixture
    if linked:
        sibling = repo.parent / "linked"
        git(repo, "worktree", "add", "--detach", str(sibling), "HEAD")
        repo = sibling
    keep = repo / "keep.txt"
    keep.write_text("staged\n")
    git(repo, "add", "keep.txt")
    keep.write_text("working\n")
    index = (repo / git(repo, "rev-parse", "--git-path", "index")).resolve()
    original = index.read_bytes()
    state = Config.load(cfg).state
    monitor = state / "fsmonitor"
    marker = state / "monitor-called"
    monitor.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    monitor.chmod(0o700)
    git(repo, "config", "core.fsmonitor", str(monitor))
    before = snapshot(str(repo), state)
    (repo / "new file").write_text("added\n")
    after = snapshot(str(repo), state)
    patch = changes(str(repo), state, before, after)
    assert b"+added" in patch and b"keep.txt" not in patch
    assert before["index"] == after["index"] and index.read_bytes() == original
    assert before["head"] == after["head"] and not marker.exists()


def test_t16_cross_server_claim_and_eof(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg) as one, Client(cfg) as two:
            batch = await one.batch()
            active = await one.start(batch, "forever")
            with pytest.raises(GatewayError, match="占用"):
                await two.start(batch, "other", request="other")
        row = Store(Config.load(cfg)).run(active["run_id"])
        assert row["status"] == "cancelled" and "关闭" in row["reason"], row

    asyncio.run(scenario())


def test_t18_pairwise_warm_overhead(fixture):
    cfg, repo = fixture

    async def scenario():
        times = []
        config = Config.load(cfg)
        async with Client(cfg) as client:
            batch = await client.batch()
            session_id = None
            for i in range(32):
                argv, stdin = invocation(config, config.roles["design_reviewer"], str(repo), session_id,
                                         "immediate", config.state / "baseline")
                mark = time.monotonic()
                await asyncio.to_thread(subprocess.run, argv, input=stdin, env=child_env(), cwd=repo,
                                        capture_output=True, check=True)
                direct = time.monotonic() - mark
                mark = time.monotonic()
                result = await client.finish(await client.start(batch, "immediate", request=str(i)))
                gateway = time.monotonic() - mark
                assert result["status"] == "succeeded"
                session_id = result["session"]
                if i >= 2:
                    times.append((gateway - direct) * 1000)
        p95 = sorted(times)[28]
        print(f"\nT18 额外耗时 p50={statistics.median(times):.1f}ms p95={p95:.1f}ms")
        assert p95 <= 250

    asyncio.run(scenario())


def test_local_approval_is_not_exposed_and_verified_boundary_is_required(fixture):
    cfg, _ = fixture
    cfg.write_text(cfg.read_text().replace('approval_mode="agy_ask"', 'approval_mode="local"')
                   .replace("local_boundary_verified=true", "local_boundary_verified=false"))

    async def scenario():
        async with Client(cfg) as client:
            tools = {tool.name for tool in (await client.session.list_tools()).tools}
            assert "approve_batch" not in tools
            batch = await client.batch()
            spec = await client.save(batch)
            # 即使状态里已有旧批准，撤销边界验证也会立即阻断下一轮。
            store = Store(Config.load(cfg))
            try:
                store.approve(batch, spec["spec_version"], spec["spec_digest"], spec["spec_title"])
            finally:
                store.db.close()
            with pytest.raises(GatewayError, match="授权边界"):
                await client.start(batch, "write", 1, "implementer")

    asyncio.run(scenario())


def test_explicit_cancel_from_another_connection(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg) as first, Client(cfg) as second:
            batch = await first.batch()
            run = await first.start(batch, "forever")
            stopped = await second.call("cancel_run", run_id=run["run_id"])
            assert stopped["status"] == "stopping"
            finished = await first.finish(stopped)
            assert finished["status"] == "cancelled"
            assert finished["reason"] == "显式停止"

    asyncio.run(scenario())


def test_user_material_tombstone(fixture):
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    try:
        batch = store.open("demo", "A")["id"]
        store.save(batch, "requirements", "需求", "旧正文", 0)
        store.save(batch, "requirements", "需求", "", 1, deleted=True)
        assert store.material_delta(batch, 1, 0)[0]["body"] == "旧正文"
        [tombstone] = store.material_delta(batch, 2, 1)
        assert tombstone["deleted"] == 1 and not tombstone["body"]
    finally:
        store.db.close()


def test_mcp_request_cancel_stops_detached_writer(fixture):
    cfg, repo = fixture
    cfg.write_text(cfg.read_text().replace("soft_wait_seconds=0.12", "soft_wait_seconds=5"))

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            await client.approve(batch, await client.save(batch))
            request_id = client.session._request_id
            caller = asyncio.create_task(client.start(batch, "write-forever", 1, "implementer"))
            for _ in range(100):
                if (repo / "agent.txt").exists():
                    break
                await asyncio.sleep(0.01)
            assert (repo / "agent.txt").exists()
            await client.session.send_notification(types.ClientNotification(
                types.CancelledNotification(params=types.CancelledNotificationParams(
                    requestId=request_id, reason="fixture Esc",
                )),
            ))
            for _ in range(50):
                latest = (await client.call("get_batch", batch_id=batch))["latest"]
                if latest["detach_until"]:
                    break
                await asyncio.sleep(0.01)
            assert latest["detach_until"], latest
            for _ in range(100):
                latest = (await client.call("get_batch", batch_id=batch))["latest"]
                if latest["status"] == "cancelled":
                    break
                await asyncio.sleep(0.02)
            assert latest["status"] == "cancelled" and "宽限" in latest["reason"]
            assert (repo / "agent.txt").read_text() == "write\n"
            caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)

    asyncio.run(scenario())


def test_output_errors_and_private_full_answer(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg, DEMO_TEST_SECRET="sensitive-fixture-value") as client:
            batch = await client.batch()
            for task, role, status in (
                ("big-event", "design_reviewer", "succeeded"),
                ("long-answer", "code_reviewer", "succeeded"),
            ):
                run = await client.finish(await client.start(batch, task, role=role, request=task))
                assert run["status"] == status, run
            text = (Config.load(cfg).state / "runs" / run["run_id"] / "last-message").read_text()
            assert text.startswith("opening") and text.endswith("[redacted]validation tail")
            assert len(text) > 32000 and len(run["result"].encode()) <= 16384
            assert run["result"].endswith("validation tail")

    asyncio.run(scenario())


def test_cross_connection_renewal_and_progress(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg) as first:
            batch = await first.batch()
            # 两个 Gateway 读取不同软窗口。第二个等待者必须存活超过第一个的宽限。
            cfg.write_text(cfg.read_text().replace("soft_wait_seconds=0.12", "soft_wait_seconds=5"))
            async with Client(cfg) as second:
                run = await first.start(batch, "progress-test")
                messages = []

                async def progress(value, total, message):
                    messages.append(message)

                answer = await second.session.call_tool("wait_run", {"run_id": run["run_id"]},
                                                        progress_callback=progress)
                assert answer.structuredContent["status"] == "succeeded"
                assert any("fixture activity" in line for line in messages), messages
                assert (await first.call("get_batch", batch_id=batch))["latest"]["run_id"] == run["run_id"]

    asyncio.run(scenario())


def test_finalization_cancel_or_index_change_keeps_delivery_cursor(fixture, monkeypatch):
    from gr_agent_gateway import runner as module
    cfg, repo = fixture
    store = Store(Config.load(cfg))
    executor = module.Runner(store)
    batch = store.open("demo", "race")["id"]
    spec = store.save(batch, "spec", "title", "body", 0)
    store.approve(batch, spec["spec_version"], spec["spec_digest"], spec["spec_title"])
    real_snapshot = snapshot
    mode = None
    samples = 0
    run_id = None

    def sample(root, state):
        nonlocal samples
        samples += 1
        if samples % 2 == 0:
            if mode == "index":
                git(repo, "add", "agent.txt")
            else:
                other = Store(Config.load(cfg))
                try:
                    other.db.execute("UPDATE runs SET status='stopping' WHERE id=?", (run_id,))
                finally:
                    other.db.close()
        return real_snapshot(root, state)

    monkeypatch.setattr(module, "snapshot", sample)

    async def scenario():
        nonlocal mode, run_id
        for mode, status in [("cancel", "cancelled"), ("index", "needs_reconciliation")]:
            run_id = executor.start(batch, "implementer", "write", 1, mode)
            result = await executor.wait(run_id, 0)
            while result["status"] in {"running", "stopping"}:
                result = await executor.wait(run_id, 0)
            assert result["status"] == status, result
            assert store.session(batch, "implementer")["delivered"] == 0

    try:
        asyncio.run(scenario())
    finally:
        store.db.close()


def test_process_identity_and_resolve_reused_pgid(fixture, monkeypatch):
    from gr_agent_gateway import adapter, cli
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    try:
        batch = store.open("demo", "orphan")["id"]
        run, _ = store.claim(batch, "design_reviewer", "one", "abc", 0, False, "[1,null]")
        store.update(run["id"], run["owner"], pid=1234, pgid=1234, process_start="darwin:old",
                     status="needs_reconciliation", ended=time.time())
        monkeypatch.setattr(cli, "group_exists", lambda group: True)
        monkeypatch.setattr(adapter.os, "kill", lambda pid, sig: None)
        monkeypatch.setattr(adapter, "process_start", lambda pid: "darwin:new")
        monkeypatch.setattr(cli, "confirm", lambda text: None)
        cli.local_command(store, cli.parser().parse_args(["resolve", run["id"]]))
        assert store.run(run["id"])["status"] == "failed"
    finally:
        store.db.close()


def test_cursor_gap_and_stale_owner_without_start_stamp(fixture):
    from gr_agent_gateway.runner import Runner
    cfg, _ = fixture
    store = Store(Config.load(cfg))
    try:
        batch = store.open("demo", "stale")["id"]
        run, _ = store.claim(batch, "design_reviewer", "one", "abc", 0, False, "[2147483647,null]")
        for i in range(68):
            store.activity(run["id"], run["owner"], str(i))
        assert store.view(run["id"], 1)["cursor_gap"]
        store.update(run["id"], run["owner"], heartbeat=0)
        Runner(store).reconcile()
        assert store.run(run["id"])["status"] == "needs_reconciliation"
    finally:
        store.db.close()


def test_agy_protocol_rejects_errors_even_with_zero_exit():
    from gr_agent_gateway.adapter import Turn
    for event in ({"event": "error"}, {"event": "init"}, {"event": "result", "result": []},
                  {"event": "result", "result": {"conversation_id": "other", "status": "SUCCESS"}}):
        turn = Turn("agy", "test")
        turn.event(b'{"event":"init","conversation_id":"test"}')
        turn.event(json.dumps(event))
        turn.event(b'{"event":"result","result":{"conversation_id":"test","status":"SUCCESS"}}')
        assert turn.failed or turn.invalid


def test_reply_redacts_across_chunk_boundary_and_limits_utf8_bytes(tmp_path):
    from gr_agent_gateway.output import finish_reply
    path = tmp_path / "last-message"
    value = b"secret-at-boundary"
    expected = b"A" * 65530 + b"[redacted]" + ("测试" * 10000).encode()
    path.write_bytes(expected.replace(b"[redacted]", value))
    reply = finish_reply(path, "", [value.decode()])
    assert path.read_bytes() == expected
    assert len(reply.encode()) <= 16384


@pytest.mark.parametrize("legacy_darwin", [False, True] if sys.platform == "darwin" else [False])
def test_bounded_executor_does_not_deadlock_process_stdin(monkeypatch, legacy_darwin):
    from concurrent.futures import ThreadPoolExecutor
    from gr_agent_gateway.process import RoleProcess
    if legacy_darwin:
        monkeypatch.delattr(os, "waitid", raising=False)

    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        proc = RoleProcess([sys.executable, "-c", "import sys; assert sys.stdin.buffer.read() == b'OK'"],
                           ".", child_env())
        try:
            await asyncio.wait_for(asyncio.to_thread(proc.feed, b"OK"), timeout=3)
            await asyncio.wait_for(asyncio.shield(proc.exited), timeout=3)
        finally:
            await proc.release()
            proc.close_pipes()
        assert proc.child.returncode == 0 and proc.settled

    asyncio.run(scenario())


def test_busy_store_does_not_lose_detach_or_finalization(fixture):
    from gr_agent_gateway.runner import Runner
    cfg, _ = fixture
    main = Store(Config.load(cfg))
    other = Store(Config.load(cfg))
    main.db.execute("PRAGMA busy_timeout=30")
    runner = Runner(main)
    batch = main.open("demo", "busy-test")["id"]

    async def scenario():
        run_id = runner.start(batch, "design_reviewer", "forever", 0, "busy")
        run = await runner.wait(run_id, 0)
        assert run["detach_until"]
        with other.write():
            await asyncio.sleep(0.8)
            assert runner.running[run_id].stop.is_set()
            assert main.run(run_id)["ended"] is None
        for _ in range(50):
            if main.run(run_id)["ended"] is not None:
                break
            await asyncio.sleep(0.05)
        assert main.run(run_id)["status"] == "cancelled"
        assert run_id not in runner.running

    try:
        asyncio.run(scenario())
    finally:
        main.db.close()
        other.db.close()


def test_eof_cleanup_survives_sigterm(monkeypatch):
    import signal
    from gr_agent_gateway import server

    async def scenario():
        got_term = asyncio.Event()

        async def eof(_):
            pass

        class SlowCleanup:
            def __init__(self, store):
                pass

            def reconcile(self):
                pass

            async def close(self):
                os.kill(os.getpid(), signal.SIGTERM)
                await asyncio.sleep(0.03)

        monkeypatch.setattr(server.FastMCP, "run_stdio_async", eof)
        monkeypatch.setattr(server, "Runner", SlowCleanup)
        from types import SimpleNamespace
        # 外层安全处理器让回归变成断言失败，而不会误杀 pytest。
        old = signal.signal(signal.SIGTERM, lambda *_: got_term.set())
        loop = asyncio.get_running_loop()
        remove = loop.remove_signal_handler

        def restore(signum):
            result = remove(signum)
            signal.signal(signum, lambda *_: got_term.set())
            return result

        monkeypatch.setattr(loop, "remove_signal_handler", restore)
        try:
            await server.serve(SimpleNamespace(config=SimpleNamespace(approval_mode="local")))
            assert not got_term.is_set()
        finally:
            signal.signal(signal.SIGTERM, old)

    asyncio.run(scenario())


def test_lost_read_only_artifact_allows_retry_without_advancing(fixture):
    cfg, _ = fixture

    async def scenario():
        async with Client(cfg) as client:
            batch = await client.batch()
            await client.save(batch, body="完整交接")
            failed = await client.finish(await client.start(batch, "missing-output", 1))
            assert failed["status"] == "failed"
            ok = await client.finish(await client.start(batch, "retry", 1, request="retry"))
            assert ok["session"] == failed["session"] and "完整交接" in ok["result"]

    asyncio.run(scenario())


def test_descendant_cleanup_before_reaping_leader(tmp_path):
    from gr_agent_gateway.process import RoleProcess
    journal = tmp_path / "descendant.txt"
    code = """
import os, signal, sys, time
if os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(sys.argv[1], 'a') as log:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            log.write('.')
            log.flush()
            time.sleep(.02)
else:
    while not os.path.exists(sys.argv[1]):
        time.sleep(.01)
"""

    async def scenario():
        proc = RoleProcess([sys.executable, "-c", code, str(journal)], tmp_path, child_env())
        try:
            await asyncio.wait_for(asyncio.shield(proc.exited), timeout=3)
        finally:
            await proc.release()
            proc.close_pipes()
        assert proc.child.returncode == 0 and proc.settled
        count = journal.stat().st_size
        await asyncio.sleep(0.12)
        assert count > 0 and journal.stat().st_size == count

    asyncio.run(scenario())
