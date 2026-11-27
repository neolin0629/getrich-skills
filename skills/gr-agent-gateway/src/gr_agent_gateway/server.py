import asyncio
import json
import signal
from typing import Any

import anyio
from mcp.server.fastmcp import Context, FastMCP

from .runner import Runner

PUBLIC_FIELDS = (
    "run_id", "request_id", "batch", "role", "status", "version", "started", "heartbeat", "ended",
    "session", "activity", "activity_at", "detach_until", "result", "reason", "events",
    "next_cursor", "cursor_gap", "diff_path", "overlap", "drift",
)


def public_run(run):
    return {key: run[key] for key in PUBLIC_FIELDS if key in run}


def public_batch(batch, config):
    roles = json.loads(batch["roles"])
    for name, role in roles.items():
        policy = config.roles.get(name, {})
        role["enabled"] = bool(role.get("enabled") and policy.get("enabled"))
        if policy.get("blocked_reason"):
            role["blocked_reason"] = policy["blocked_reason"]
    return {**batch, "effective_roles": roles}


async def serve(store):
    server = FastMCP("gr-agent-gateway")
    runner = Runner(store)
    runner.reconcile()

    @server.tool()
    def open_batch(project: str, name: str, conversation: str | None = None,
                   create: bool = True) -> dict[str, Any]:
        """打开命名批次。恢复工作时传 create=false，名称有误会报错。"""
        return public_batch(store.open(project, name, conversation, create), store.config)

    @server.tool()
    def list_batches(project: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """按已登记的项目查找批次，可用 next_offset 继续翻页。"""
        return store.list_batches(project, limit, offset)

    @server.tool()
    def get_batch(batch_id: str) -> dict[str, Any]:
        """查看批次、当前定稿与最后一次运行。状态查询不会延长运行宽限。"""
        batch = store.batch(batch_id)
        packet = store.approval_packet(batch_id, batch["version"])
        spec = ({"title": packet["spec_title"], "version": packet["spec_version"],
                 "digest": packet["spec_digest"], **packet} if packet else None)
        latest = store.one("SELECT id FROM runs WHERE batch=? ORDER BY started DESC LIMIT 1", (batch_id,))
        sessions = [dict(row) for row in store.db.execute(
            "SELECT role,id FROM sessions WHERE batch=? AND active=1", (batch_id,),
        )]
        return {"batch": public_batch(batch, store.config), "spec": spec, "sessions": sessions,
                "latest": public_run(store.view(latest["id"])) if latest else None}

    @server.tool()
    def save_material(batch_id: str, key: str, title: str, body: str,
                      expected_version: int, deleted: bool = False,
                      audience: list[str] | None = None) -> dict[str, Any]:
        """保存材料并返回批准字段。design_review/code_review/test_results/run_report 可指定接收角色。"""
        return store.save(batch_id, key, title, body, expected_version, deleted, audience)

    @server.tool()
    def set_role_effort(batch_id: str, role_id: str, effort: str, expected_effort: str) -> dict[str, Any]:
        """更新本批次的推理强度，保留其他配置与原生会话。单轮覆盖请用 run_role 的 effort。"""
        return store.set_role_effort(batch_id, role_id, effort, expected_effort)

    @server.tool()
    async def run_role(batch_id: str, role_id: str, task: str, material_version: int,
                       request_id: str, ctx: Context, effort: str | None = None) -> dict[str, Any]:
        """派发一次角色运行。相同 request_id 和输入续等原运行，直到终态或软窗口结束。"""
        run_id = runner.start(batch_id, role_id, task, material_version, request_id, effort)
        return public_run(await runner.wait(run_id, 0, ctx.report_progress))

    @server.tool()
    async def wait_run(run_id: str, ctx: Context, after_cursor: int = 0) -> dict[str, Any]:
        """续等同一运行。after_cursor 传入上次 next_cursor。"""
        return public_run(await runner.wait(run_id, after_cursor, ctx.report_progress))

    @server.tool()
    async def cancel_run(run_id: str) -> dict[str, Any]:
        """请求停止本轮。stopping 表示清理中，确认终态后方可接手。"""
        return public_run(await runner.cancel(run_id))

    loop = asyncio.get_running_loop()
    stdio = asyncio.create_task(server.run_stdio_async())
    loop.add_signal_handler(signal.SIGTERM, stdio.cancel)
    try:
        await stdio
    except asyncio.CancelledError:
        # 宿主可以先发 SIGTERM，再关闭管道。
        pass
    finally:
        try:
            with anyio.CancelScope(shield=True):
                await runner.close()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
