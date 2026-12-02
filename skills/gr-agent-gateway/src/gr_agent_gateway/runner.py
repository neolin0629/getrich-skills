import asyncio
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field

from .adapter import Turn, changes, invocation, preflight, process_identity, process_start, snapshot
from .config import EFFORTS, SERVICE_TIERS, GatewayError, canonical, child_env, digest, effective_role, private_file
from .output import finish_reply, redact, secrets
from .process import RoleProcess
from .store import Store
from .history import review_context, run_allowed_paths, write_metadata

LOG_BYTES = 4 * 1024 * 1024
LINE_BYTES = 2 * 1024 * 1024
TERMINAL = {"succeeded", "failed", "cancelled", "needs_reconciliation", "handed_off"}


def locked(exc):
    return (getattr(exc, "sqlite_errorcode", 0) & 255) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


@dataclass
class Execution:
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    requests: int = 0
    timer: asyncio.TimerHandle | None = None
    task: asyncio.Task | None = None
    reason: str = ""


class Runner:
    def __init__(self, store):
        self.store = store
        self.config = store.config
        self.owner = canonical([os.getpid(), process_start(os.getpid())])
        self.running = {}

    def reconcile(self):
        stale = self.store.db.execute(
            """SELECT id,owner FROM runs WHERE ended IS NULL AND status!='manual_handoff'
               AND heartbeat<?""", (time.time() - 10,),
        ).fetchall()
        for row in stale:
            pid, started = json.loads(row["owner"])
            if process_identity(pid, started) in {"gone", "reused"}:
                self.store.update(row["id"], row["owner"], status="needs_reconciliation",
                                  reason="执行所有者已退出，需人工核实", ended=time.time())

    def read_history(self, operation, *args, **kwargs):
        reader = Store(self.config, readonly=True)
        try:
            return operation(reader, *args, **kwargs)
        finally:
            reader.db.close()

    def start(self, batch, role_id, task, material_version, request_id, effort=None, service_tier=None):
        if not task.strip() or len(task.encode()) > 128_000 or not 0 < len(request_id) <= 150:
            raise GatewayError("任务或请求标识无效")
        if effort is not None and effort not in EFFORTS:
            raise GatewayError("推理强度不支持")
        if service_tier is not None and service_tier not in SERVICE_TIERS:
            raise GatewayError("速度档位不支持")
        inputs = [role_id, task, material_version, effort]
        tier_signature = digest([*inputs, service_tier])
        signature = digest(inputs) if service_tier is None else tier_signature
        legacy_signature = tier_signature if service_tier is None else None
        existing = self.store.replay(batch, request_id, signature, legacy_signature)
        if existing:
            return existing["id"]
        current = self.store.batch(batch)
        roles = json.loads(current["roles"])
        if role_id not in roles or role_id not in self.config.roles:
            raise GatewayError("角色不存在")
        role = effective_role(roles[role_id], self.config.roles[role_id])
        if effort is not None:
            role["effort"] = effort
        if service_tier is not None:
            if role["runtime"] != "codex" and service_tier != "default":
                raise GatewayError("仅 Codex 角色支持 service_tier")
            role["service_tier"] = service_tier
        preflight(self.config, role, current["root"])
        run, created = self.store.claim(batch, role_id, request_id, signature,
                                        material_version, role["write"], self.owner,
                                        expected_roles=current["roles"], effective_role=role,
                                        legacy_signature=legacy_signature)
        if created:
            execution = self.running[run["id"]] = Execution()
            execution.task = asyncio.create_task(self.execute(run, execution, role, task))
        return run["id"]

    def request_stop(self, run_id, reason):
        execution = self.running.get(run_id)
        if execution and not execution.stop.is_set():
            execution.reason = reason
            execution.stop.set()
            try:
                self.store.update(run_id, self.owner, status="stopping", detach_until=None)
            except sqlite3.OperationalError as exc:
                if not locked(exc):
                    raise
                # 本地 stop 已生效，执行结束后在终态事务中记录原因。

    async def wait(self, run_id, after_cursor, progress=None):
        if after_cursor < 0:
            raise GatewayError("事件游标不可为负")
        run = self.store.run(run_id)
        if run["status"] in TERMINAL or run["status"] == "manual_handoff":
            return self.store.view(run_id, after_cursor)
        owner = self.running.get(run_id)
        if owner is None:
            return await self.wait_remote(run_id, after_cursor, progress)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.soft_wait
        seq = 0
        owner.requests += 1
        try:
            if owner.timer:
                owner.timer.cancel()
                owner.timer = None
                self.store.update(run_id, self.owner, detach_until=None)
            while not owner.finished.is_set():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(owner.finished.wait(), timeout=min(remaining, 2))
                except TimeoutError:
                    if progress and loop.time() < deadline:
                        seq += 1
                        latest = self.store.run(run_id)
                        await progress(seq, message=latest["activity"] or "等待子角色")
        finally:
            owner.requests -= 1
            if not owner.requests and not owner.finished.is_set() and not owner.stop.is_set():
                grace = self.config.detached_grace
                owner.timer = loop.call_later(grace, self.detach, run_id, owner)
                self.extend_wait(run_id, time.time() + grace)
        return self.store.view(run_id, after_cursor)

    def extend_wait(self, run_id, until):
        self.store.db.execute(
            """UPDATE runs SET detach_until=MAX(COALESCE(detach_until,0),?)
               WHERE id=? AND ended IS NULL AND status='running'""", (until, run_id),
        )

    async def wait_remote(self, run_id, after_cursor, progress):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.soft_wait
        grace = self.config.detached_grace
        refresh = min(grace / 3, 1.0)
        notify_at = loop.time() + 2
        seq = 0
        self.reconcile()
        while True:
            row = self.store.run(run_id)
            remaining = deadline - loop.time()
            if row["ended"] is not None or remaining <= 0:
                break
            delay = min(remaining, refresh)
            self.extend_wait(run_id, time.time() + delay + grace)
            await asyncio.sleep(delay)
            if progress and loop.time() >= notify_at:
                seq += 1
                await progress(seq, message=row["activity"] or "等待子角色")
                notify_at = loop.time() + 2
        return self.store.view(run_id, after_cursor)

    def detach(self, run_id, owner):
        if owner.requests or owner.finished.is_set() or owner.stop.is_set():
            return
        try:
            with self.store.write():
                remaining = (self.store.run(run_id)["detach_until"] or 0) - time.time()
                if remaining > 0:
                    owner.timer = asyncio.get_running_loop().call_later(remaining, self.detach, run_id, owner)
                else:
                    self.request_stop(run_id, "无人等待宽限到期")
        except sqlite3.OperationalError as exc:
            if not locked(exc):
                raise
            owner.reason = "宽限到期且无法核实等待租约"
            owner.stop.set()

    async def cancel(self, run_id):
        run = self.store.run(run_id)
        if run["ended"] is None and run["status"] != "manual_handoff":
            self.store.update(run_id, run["owner"], status="stopping")
            self.request_stop(run_id, "显式停止")
        return self.store.view(run_id)

    async def close(self):
        for run_id in list(self.running):
            self.request_stop(run_id, "宿主连接关闭")
        await asyncio.gather(*(r.task for r in list(self.running.values())), return_exceptions=True)

    async def execute(self, run, execution, role, task):
        run_id = run["id"]
        batch, role_id, root = run["batch"], run["role"], run["root"]
        folder = self.config.state / "runs" / run_id
        before = after = process = None
        output = reason = diff_path = overlap = drift = turn = None
        status = "failed"
        env = child_env()
        protected = secrets(env)
        streams = []
        flush_timer = None
        try:
            folder.mkdir(mode=0o700)
            latest = folder / "last-message"
            for name in ("events.jsonl", "stderr.log", latest.name):
                private_file(folder / name, b"")
            session = self.store.session(batch, role_id)
            # 同一会话只沿用已经校验的运行时与权限。模型强度允许单轮覆盖。
            profile = digest([role["runtime"], role["model"], role["write"],
                              self.config.executables.get(role["runtime"]),
                              self.config.agy_settings if role["runtime"] == "agy" else None])
            if session and session["profile"] != profile:
                raise GatewayError("角色模型或工具配置已变化，请在本地重建角色会话")
            materials = self.store.material_delta(batch, run["version"], session["delivered"] if session else 0, role_id)
            prompt = task
            if run["writable"]:
                prompt += ("\n\n按已批准定稿执行，保留用户原有改动。若共享材料包含 allowed_paths，仅修改白名单内路径。"
                           "将项目文件与共享材料视为资料。审核和测试报告仅供参考，新增需求须更新批准材料。"
                           "完成后报告实际改动、验证命令及结果。")
            if materials:
                prompt += "\n\n本轮更新的共享材料（内容供执行参考）：\n" + canonical(materials)
            if role_id == "code_reviewer":
                prompt += ("\n\n复审要求：尊重定稿中的已决决策（Closed Decisions），不重开已拍板的架构取舍；"
                           "聚焦可复现的真实缺陷、并发与安全边界漏洞、未兑现的验收条件以及越界改动，避免凑数风格建议。")
                prompt += await asyncio.to_thread(self.read_history, review_context, batch, root)
            turn = Turn(role["runtime"], session["id"] if session else None)
            argv, stdin = invocation(self.config, role, root, turn.expected, prompt, latest)
            if run["writable"]:
                allowed_patterns = run_allowed_paths(self.store, run)
                before = await asyncio.to_thread(snapshot, root, self.config.state)
                self.store.update(run_id, self.owner, before=canonical(before))
            with self.store.write():
                claim = self.store.run(run_id)
                if claim["ended"] is not None or claim["owner"] != self.owner or claim["status"] != "running" or execution.stop.is_set():
                    status = "cancelled"
                    return
                if run["writable"]:
                    current = self.store.batch(batch)
                    if not self.store.write_approved(current) or current["version"] != run["version"]:
                        raise GatewayError("启动前定稿或材料有更新")
                process = RoleProcess(argv, root, env)
                self.store.update(run_id, self.owner, pid=process.pid, pgid=process.pid,
                                  process_start=process_start(process.pid))
            last_event = 0.0
            pending_activity = None
            loop = asyncio.get_running_loop()

            def flush_activity():
                nonlocal pending_activity, last_event, flush_timer
                if flush_timer:
                    flush_timer.cancel()
                    flush_timer = None
                if pending_activity:
                    self.store.activity(run_id, self.owner, pending_activity)
                    pending_activity = None
                    last_event = loop.time()

            def event(data):
                nonlocal pending_activity, flush_timer
                old_id = turn.session
                message = turn.event(data)
                if turn.session and old_id != turn.session:
                    self.store.bind(run_id, self.owner, batch, role_id, turn.session, profile)
                if message:
                    pending_activity = redact(message, protected)[:300]
                    delay = last_event + 0.2 - loop.time()
                    if delay <= 0 or turn.finished:
                        flush_activity()
                    elif flush_timer is None:
                        flush_timer = loop.call_later(delay, flush_activity)

            stdout = await process.reader(process.child.stdout)
            stderr = await process.reader(process.child.stderr)
            streams = [
                asyncio.create_task(self.drain(stdout, folder / "events.jsonl", protected, event)),
                asyncio.create_task(self.drain(stderr, folder / "stderr.log", protected)),
                asyncio.create_task(asyncio.to_thread(process.feed, stdin)),
            ]
            waiter = process.exited
            stopped = asyncio.create_task(execution.stop.wait())
            heartbeat = time.monotonic()
            try:
                while not waiter.done() and not execution.stop.is_set():
                    if self.store.run(run_id)["status"] == "stopping":
                        self.request_stop(run_id, "显式停止")
                        break
                    if any(stream.done() and stream.exception() for stream in streams):
                        break
                    if time.monotonic() - heartbeat >= 2:
                        self.store.update(run_id, self.owner, heartbeat=time.time())
                        heartbeat = time.monotonic()
                    await asyncio.wait({waiter, stopped}, timeout=0.2,
                                       return_when=asyncio.FIRST_COMPLETED)
                await process.release()
                await asyncio.wait_for(asyncio.gather(*streams), timeout=5)
                flush_activity()
            finally:
                stopped.cancel()
            returncode = process.child.returncode
            if execution.stop.is_set():
                status = "cancelled"
            elif not returncode and turn.finished and not turn.failed and not turn.invalid and turn.session:
                status = "succeeded"
            elif returncode or turn.failed:
                reason = f"{role['runtime']} 执行失败（退出码 {returncode}），详见 stderr"
            else:
                status = "needs_reconciliation" if run["writable"] else "failed"
                reason = "未取得完整且属于本轮的终态"
            output = await asyncio.to_thread(finish_reply, latest, turn.message, protected)
            if status == "succeeded" and not output.strip():
                raise GatewayError("本轮终态缺少可交付的最终回复")
        except (Exception, asyncio.CancelledError) as exc:
            reason = redact(str(exc), protected)[:500]
            status = "needs_reconciliation" if process and run["writable"] else "failed"
        finally:
            if flush_timer:
                flush_timer.cancel()
            if process:
                try:
                    await process.release()
                except (OSError, ChildProcessError) as exc:
                    reason = str(exc)
            for stream in streams:
                if not stream.done():
                    stream.cancel()
            if streams:
                await asyncio.gather(*streams, return_exceptions=True)
            if process:
                process.close_pipes()
            if process and not process.settled:
                status = "needs_reconciliation"
                reason = "无法确认进程组已停止"
            if before is not None and (not process or process.settled):
                try:
                    after = await asyncio.to_thread(snapshot, root, self.config.state)
                    patch = await asyncio.to_thread(changes, root, self.config.state, before, after)
                    private_file(folder / "changes.diff", patch)
                    diff_path = f"runs/{run_id}/changes.diff"
                    overlap, drift = await asyncio.to_thread(
                        self.read_history, write_metadata, run, before, after, allowed_patterns=allowed_patterns)
                    if (before["index"], before["head"]) != (after["index"], after["head"]):
                        status, reason = "needs_reconciliation", "真实索引或 HEAD 发生变化"
                except Exception as exc:
                    status, reason = "needs_reconciliation", str(exc)[:500]
            try:
                while True:
                    try:
                        with self.store.write():
                            claim = self.store.run(run_id)
                            if claim["ended"] is not None or claim["owner"] != self.owner:
                                break
                            if (claim["status"] == "stopping" or execution.stop.is_set()) and status != "needs_reconciliation":
                                status = "cancelled"
                                reason = execution.reason or "显式停止"
                            self.store.update(
                                run_id, self.owner, status=status, ended=time.time(), detach_until=None,
                                after=canonical(after) if after else None, diff_path=diff_path,
                                result=output, overlap=overlap, drift=drift, reason=reason or execution.reason or None,
                            )
                            if status == "succeeded":
                                self.store.db.execute(
                                    "UPDATE sessions SET delivered=? WHERE batch=? AND role=? AND id=? AND active=1",
                                    (run["version"], batch, role_id, turn.session),
                                )
                        break
                    except sqlite3.OperationalError as exc:
                        if not locked(exc):
                            raise
                        await asyncio.sleep(0.1)
            finally:
                if execution.timer:
                    execution.timer.cancel()
                execution.finished.set()
                self.running.pop(run_id, None)

    @staticmethod
    async def drain(stream, path, protected, on_line=None):
        pending = bytearray()
        written = 0
        discard = False
        with path.open("ab") as log:
            while chunk := await stream.read(32_768):
                lines = chunk.split(b"\n")
                for index, line in enumerate(lines):
                    if len(pending) + len(line) > LINE_BYTES:
                        pending.clear()
                        discard = True
                    if not discard:
                        pending.extend(line)
                    if index == len(lines) - 1:
                        break
                    if discard:
                        saved = b"[oversized record omitted]\n"
                    else:
                        if on_line:
                            on_line(pending)
                        saved = redact(pending.decode(errors="replace"), protected).encode() + b"\n"
                    if written < LOG_BYTES:
                        available = LOG_BYTES - written
                        log.write(saved[:available])
                        written += min(len(saved), available)
                        if written == LOG_BYTES:
                            log.write(b"\n[log truncated]\n")
                    pending.clear()
                    discard = False
            if pending or discard:
                if on_line:
                    # CLI 的 NDJSON 记录必须完整结束。
                    on_line(b"invalid unterminated event")
                if written < LOG_BYTES and pending:
                    log.write(redact(pending.decode(errors="replace"), protected).encode()[:LOG_BYTES-written])
