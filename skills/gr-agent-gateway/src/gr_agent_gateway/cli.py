import argparse
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import uuid

from .adapter import changes, group_exists, process_identity, snapshot
from .config import Config, GatewayError, USER_STATE, canonical, private_file
from .history import cumulative_diff, run_allowed_paths, write_history, write_metadata
from .runner import Runner
from .store import Store


def parser():
    root = argparse.ArgumentParser(prog="agent-gateway")
    root.add_argument("--config", default=str(USER_STATE / "config.toml"))
    cmds = root.add_subparsers(dest="command", required=True)
    cmds.add_parser("serve")
    batches = cmds.add_parser("list-batches")
    batches.add_argument("--project")
    batches.add_argument("--limit", type=int, default=50)
    batches.add_argument("--offset", type=int, default=0)
    for name, argument in (("watch", "batch_id"), ("cancel", "run_id"),
                           ("show-spec", "batch_id"), ("diff", "batch_id")):
        command = cmds.add_parser(name)
        command.add_argument(argument)
        if name == "watch":
            command.add_argument("--once", action="store_true")
        if name == "diff":
            command.add_argument("--cumulative", action="store_true")
    approve = cmds.add_parser("approve")
    approve.add_argument("batch_id")
    approve.add_argument("spec_version", type=int)
    handoff = cmds.add_parser("handoff")
    handoff.add_argument("action", choices=("begin", "end", "abort"))
    handoff.add_argument("batch_id")
    handoff.add_argument("role_id", nargs="?")
    reset = cmds.add_parser("reset-session")
    reset.add_argument("batch_id")
    reset.add_argument("role_id")
    recover = cmds.add_parser("resolve")
    recover.add_argument("run_id")
    return root


def latest_run(store, batch):
    return store.one("SELECT * FROM runs WHERE batch=? ORDER BY started DESC LIMIT 1", (batch,))


def display(store, batch, once):
    store.batch(batch)
    previous = None
    while True:
        row = latest_run(store, batch)
        if row:
            now = time.time()
            view = {
                "run_id": row["id"], "role": row["role"], "status": row["status"],
                "last_activity": row["activity"], "last_activity_at": row["activity_at"],
                "heartbeat_at": row["heartbeat"], "reason": row["reason"],
                "session": row["session"], "started_at": row["started"],
                "detach_until": row["detach_until"],
            }
            display_fields = tuple(view)
            if view != previous or row["ended"] is None:
                view["elapsed_seconds"] = int((row["ended"] or now) - row["started"])
                if row["ended"] is None:
                    view["heartbeat_age_seconds"] = round(now - row["heartbeat"], 1)
                    if row["activity_at"]:
                        view["silence_seconds"] = round(now - row["activity_at"], 1)
                    if row["detach_until"]:
                        view["grace_left_seconds"] = max(0, round(row["detach_until"] - now, 1))
                        view["may_write"] = bool(row["writable"])
                print(json.dumps(view, ensure_ascii=False), flush=True)
                previous = {key: view[key] for key in display_fields}
        elif once:
            print("批次尚未运行")
        if once:
            return
        time.sleep(1)


def confirm(text):
    if not sys.stdin.isatty() or input(text + " 输入 yes 确认：") != "yes":
        raise GatewayError("本地确认未完成")


def spec(store, batch):
    row = store.batch(batch)
    packet = store.approval_packet(batch, row["version"], bodies=True)
    if not packet:
        raise GatewayError("批次尚无定稿")
    for entry in packet["entries"]:
        label = f'{entry["key"]} [v{entry["version"]}] {entry["title"]}'
        detail = entry["body"] if not entry["deleted"] else "[已撤销]"
        # 保留正文换行，转义会改变终端显示或文字方向的控制字符。
        print("".join(ch if ch.isprintable() or ch == "\n" else ascii(ch)[1:-1]
                      for ch in f"{label}\n{detail}\n"))
    print(f'批准范围 v{packet["scope_version"]}  {packet["spec_digest"]}')
    return packet


def local_command(store, args):
    if args.command in {"approve", "reset-session", "handoff", "resolve"} and not store.config.local_boundary_verified:
        raise GatewayError("先按 README 验证本地授权边界")
    if args.command in {"show-spec", "approve"}:
        entry = spec(store, args.batch_id)
        if args.command == "approve":
            if entry["spec_version"] != args.spec_version:
                raise GatewayError("请求版本与当前定稿不匹配")
            confirm("批准以上定稿与约束材料")
            print(store.approve(args.batch_id, args.spec_version, entry["spec_digest"], entry["spec_title"]))
    elif args.command == "list-batches":
        print(json.dumps(store.list_batches(args.project, args.limit, args.offset), ensure_ascii=False))
    elif args.command == "diff":
        store.batch(args.batch_id)
        rows = write_history(store, args.batch_id)
        if args.cumulative:
            available = cumulative_diff(store, rows)
        elif rows and rows[-1]["diff_path"]:
            available = (store.config.state / rows[-1]["diff_path"]).read_bytes()
        else:
            raise GatewayError("最近写回合没有已登记的差异")
        sys.stdout.buffer.write(available)
    elif args.command == "cancel":
        print(asyncio.run(Runner(store).cancel(args.run_id))["status"])
    elif args.command == "reset-session":
        confirm("保留旧会话记录并重新开始此角色")
        with store.write():
            busy = store.one("SELECT id FROM runs WHERE batch=? AND (ended IS NULL OR status='needs_reconciliation')",
                             (args.batch_id,))
            if busy:
                raise GatewayError("批次仍占用")
            changed = store.db.execute("UPDATE sessions SET active=0 WHERE batch=? AND role=? AND active=1",
                                       (args.batch_id, args.role_id))
            if not changed.rowcount:
                raise GatewayError("未找到可重置的角色会话")
    elif args.command == "handoff":
        if args.action == "begin":
            identity = store.session(args.batch_id, args.role_id)
            if not identity:
                raise GatewayError("需要可交接的原生会话")
            batch = store.batch(args.batch_id)
            run, _ = store.claim(args.batch_id, args.role_id, uuid.uuid4().hex, "manual",
                                 batch["version"], True, "manual", manual=True)
            try:
                allowed_patterns = run_allowed_paths(store, run)
                before = snapshot(run["root"], store.config.state)
                folder = store.config.state / "runs" / run["id"]
                folder.mkdir(mode=0o700)
                private_file(folder / "allowed_paths.json", canonical(allowed_patterns).encode())
            except Exception:
                store.update(run["id"], "manual", status="failed", ended=time.time())
                raise
            with store.write():
                active = store.run(run["id"])
                if active["status"] != "manual_handoff" or store.session(args.batch_id, args.role_id) != identity:
                    raise GatewayError("采样期间交接状态或原生会话已变化")
                store.update(run["id"], "manual", before=canonical(before), session=identity["id"])
            print(f'工作树 {run["root"]}\n会话 {identity["id"]}')
        else:
            run = latest_run(store, args.batch_id)
            if (not run or run["owner"] != "manual"
                    or run["status"] not in {"manual_handoff", "needs_reconciliation"}):
                raise GatewayError("批次没有可结束的人工交接")
            confirm("已关闭手动会话并停止全部写入")
            finish_handoff(store, run, args.action)
    elif args.command == "resolve":
        Runner(store).reconcile()
        run = store.run(args.run_id)
        stale = False
        if run["status"] != "needs_reconciliation":
            if run["ended"] is None and run["owner"] != "manual" and time.time() - run["heartbeat"] > 10:
                pid, stamp = json.loads(run["owner"])
                stale = process_identity(pid, stamp) == "unknown"
            if not stale:
                raise GatewayError("运行不处于待核实状态")
        if run["pgid"] and group_exists(run["pgid"]):
            identity = process_identity(run["pid"] or run["pgid"], run["process_start"], run["ended"])
            if identity in {"same", "unknown"}:
                raise GatewayError("记录的组长仍在或其身份无法核实，请先核实并停止相关进程")
            print("旧组长已退出或其 PID 已复用，请检查同组子进程是否仍在写入。", file=sys.stderr)
        confirm("已检查会话、进程及工作树，确认全部原任务已停止，解除占用")
        with store.write():
            changed = store.db.execute(
                """UPDATE runs SET status='failed',ended=COALESCE(ended,?),reason='人工核实并解除占用'
                   WHERE id=? AND status=? AND heartbeat=? AND owner=? AND pid IS ?
                   AND pgid IS ? AND process_start IS ?""",
                (time.time(), args.run_id, run["status"], run["heartbeat"], run["owner"],
                 run["pid"], run["pgid"], run["process_start"]),
            )
            if not changed.rowcount:
                raise GatewayError("确认期间运行状态已变化")


def finish_handoff(store, run, action):
    fields = {"status": "needs_reconciliation", "reason": "人工放弃交接，需核实现场"}
    patch = None
    error = None
    if action == "end":
        try:
            if not run["before"]:
                raise GatewayError("缺少接手前快照")
            before = json.loads(run["before"])
            allowed_paths = store.config.state / "runs" / run["id"] / "allowed_paths.json"
            try:
                allowed_patterns = json.loads(allowed_paths.read_text())
            except FileNotFoundError:
                allowed_patterns = run_allowed_paths(store, run)
            after = snapshot(run["root"], store.config.state)
            patch = changes(run["root"], store.config.state, before, after)
            overlap, drift = write_metadata(store, run, before, after, allowed_patterns=allowed_patterns)
            fields.update(after=canonical(after), diff_path=f'runs/{run["id"]}/manual.diff',
                          overlap=overlap, drift=drift, status="handed_off", reason=None)
            if (before["index"], before["head"]) != (after["index"], after["head"]):
                fields.update(status="needs_reconciliation", reason="人工接手期间索引或 HEAD 发生变化")
        except Exception as exc:
            error = exc
            fields["reason"] = str(exc)[:500]
    with tempfile.TemporaryDirectory(dir=store.config.state) as temporary:
        if fields.get("diff_path"):
            path = store.config.state / fields["diff_path"]
            path.parent.mkdir(mode=0o700, exist_ok=True)
            pending = os.path.join(temporary, "manual.diff")
            private_file(pending, patch)
        with store.write():
            current = store.run(run["id"])
            if (current["status"], current["ended"]) != (run["status"], run["ended"]):
                raise GatewayError("交接状态已变化，请重新查看")
            if fields.get("diff_path"):
                os.replace(pending, path)
            store.db.execute(
                "UPDATE runs SET " + ",".join(key + "=?" for key in fields) + ", ended=? WHERE id=?",
                (*fields.values(), time.time(), run["id"]),
            )
    if fields["status"] == "needs_reconciliation":
        raise GatewayError(f'接手待核实 {run["id"]}：{fields["reason"]}。可重试 end 或核实后 resolve。') from error


def main():
    args = parser().parse_args()
    os.umask(0o077)
    try:
        if args.command == "serve" and os.environ.get("AGENT_GATEWAY_SPAWNED") == "1":
            from mcp.server.fastmcp import FastMCP
            FastMCP("gr-agent-gateway").run()
            return
        if os.environ.get("AGENT_GATEWAY_SPAWNED") == "1":
            raise GatewayError("子角色不能使用 Gateway 管理命令")
        config = Config.load(args.config)
        store = Store(config, readonly=args.command in {"watch", "show-spec", "diff", "list-batches"})
        try:
            if args.command == "serve":
                from .server import serve
                asyncio.run(serve(store))
            elif args.command == "watch":
                display(store, args.batch_id, args.once)
            else:
                local_command(store, args)
        finally:
            store.db.close()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
