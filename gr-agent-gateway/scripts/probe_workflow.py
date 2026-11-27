"""在一次性工作树中，用真实 Codex 验证设计审核、两轮开发和累计复审。"""

import argparse
import asyncio
import json
import os
import pty
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def agy_turn(root, args, conversation):
    tools = ["mcp(gr-fixture/run_role)", "mcp(gr-fixture/wait_run)"]
    settings = {"permissions": {"allow": tools, "deny": ["command(*)", "write_file(*)"]}}
    prompt = ("Call only gr-fixture/run_role with the following exact arguments. If status is running, "
              "call gr-fixture/wait_run until terminal. Final answer must copy the run result. "
              "Use no other tools. Arguments: " + json.dumps(args))
    command = ["agy", "--input-format", "stream-json", "--output-format", "stream-json", "--sandbox",
               "--settings", json.dumps(settings), "--print-timeout", "180s"]
    if conversation:
        command += ["--conversation", conversation]
    line = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    proc = subprocess.run(command, input=line, cwd=root, text=True, capture_output=True, timeout=210, check=True)
    frames = [json.loads(x) for x in proc.stdout.splitlines() if x.strip()]
    results = [frame["result"] for frame in frames if frame.get("event") == "result"]
    if len(results) != 1 or results[0].get("status") != "SUCCESS":
        raise RuntimeError("AGY did not complete the fixture turn")
    session = results[0].get("conversation_id")
    if not session or (conversation and session != conversation):
        raise RuntimeError("AGY did not preserve the host conversation")
    return session, results[0].get("response", "")


def handoff_fixture(config, repo, batch):
    command = [sys.executable, "-m", "gr_agent_gateway.cli", "--config", str(config), "handoff"]
    subprocess.run([*command, "begin", batch, "implementer"], check=True, capture_output=True)
    (repo / "manual.txt").write_text("MANUAL_THREE\n")
    # 仅确认本脚本刚刚写入的一次性夹具；此处没有人工 Codex 会话。
    confirm_fixture(config, "handoff", "end", batch)


def confirm_fixture(config, *args):
    command = [sys.executable, "-m", "gr_agent_gateway.cli", "--config", str(config), *args]
    master, slave = pty.openpty()
    try:
        os.write(master, b"yes\n")
        subprocess.run(command, stdin=slave, check=True, capture_output=True, timeout=30)
    finally:
        os.close(master)
        os.close(slave)


async def verify(config, root, agy):
    params = StdioServerParameters(command=sys.executable, args=[
        "-m", "gr_agent_gateway.cli", "--config", str(config), "serve",
    ], env=dict(os.environ))
    async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
        await client.initialize()

        async def call(tool, **args):
            reply = await client.call_tool(tool, args)
            if reply.isError:
                raise RuntimeError(reply.content[0].text)
            return reply.structuredContent

        batch = (await call("open_batch", project="probe", name="disposable-live-check"))["id"]
        saved = await call("save_material", batch_id=batch, key="spec", title="Two fixture files",
                           body="Create alpha.txt and beta.txt in separate turns, preserving dirty.txt.",
                           expected_version=0)

        async def run(role, task, request):
            row = await call("run_role", batch_id=batch, role_id=role, task=task,
                             request_id=request, material_version=saved["material_version"])
            while row["status"] in {"running", "stopping"}:
                row = await call("wait_run", run_id=row["run_id"], after_cursor=row["next_cursor"])
            if row["status"] != "succeeded":
                raise RuntimeError(f'{role}: {row["status"]}, {row.get("reason")}')
            print(f'{request} {row["status"]}', flush=True)
            return row

        conversation = None

        async def hosted(role, task, request):
            nonlocal conversation
            if not agy:
                return await run(role, task, request)
            args = {"batch_id": batch, "role_id": role, "task": task, "request_id": request,
                    "material_version": saved["material_version"]}
            conversation, answer = await asyncio.to_thread(agy_turn, root, args, conversation)
            row = (await call("get_batch", batch_id=batch))["latest"]
            if not row or (row["request_id"], row["role"], row["status"]) != (request, role, "succeeded"):
                raise RuntimeError(f"AGY dispatch did not complete {role}")
            if role == "code_reviewer" and not all(x in answer for x in ("ALPHA_ONE", "BETA_TWO", "MANUAL_THREE")):
                raise RuntimeError("AGY summary did not identify the three fixture edits")
            print(f"{request} agy_host=true {row['status']}", flush=True)
            return row

        await hosted("design_reviewer", "Review the two-file fixture plan in one sentence. Use no tools.", "design")
        # 仅为本脚本创建的临时定稿提供一次测试确认。正式使用由用户在本地终端批准。
        await asyncio.to_thread(confirm_fixture, config, "approve", batch, str(saved["spec_version"]))
        first = await hosted("implementer", "Only create alpha.txt with exactly ALPHA_ONE and a newline. "
                          "Leave all other files alone.", "develop")
        second = await hosted("implementer", "Now create only beta.txt with exactly BETA_TWO and a newline. "
                           "Leave all other files alone.", "continue")
        if not first["session"] or first["session"] != second["session"]:
            raise RuntimeError("implementer session changed")
        for name, value in (("alpha.txt", "ALPHA_ONE\n"), ("beta.txt", "BETA_TWO\n"),
                            ("dirty.txt", "user edits\n")):
            if (root / name).read_text() != value:
                raise RuntimeError(f"unexpected file contents in {name}")
        await asyncio.to_thread(handoff_fixture, config, root, batch)
        review = await hosted("code_reviewer", "Read only the inline cumulative diff supplied by the gateway. "
                           "Do not use tools. List each new file and its added line verbatim.", "review")
        expected = ("alpha.txt", "ALPHA_ONE", "beta.txt", "BETA_TWO", "manual.txt", "MANUAL_THREE")
        if not all(value in review["result"] for value in expected):
            raise RuntimeError("review did not identify all accumulated edits")
        print("same_implementer_session=true dirty_file_preserved=true handoff_recorded=true cumulative_review=true")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-parent", type=Path, required=True,
                        help="允许创建并清理夹具的目录，需位于系统临时目录及被测工作树之外")
    parser.add_argument("--agy", action="store_true", help="从同一真实 AGY 对话派发全部角色并返回总结")
    args = parser.parse_args()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="gr-live-", dir=args.private_parent) as location:
        base = Path(location).resolve()
        repo = base / ".worktrees" / "my.repo"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "dirty.txt").write_text("user edits\n")
        config = base / "config.toml"
        exe = shutil.which("codex")
        if not exe:
            raise RuntimeError("codex unavailable")
        config.write_text(f'''state_dir = {json.dumps(str(base / "state"))}
local_boundary_verified = true
approval_mode = "local"
soft_wait_seconds = 30
detached_grace_seconds = 45
[projects]
probe = {json.dumps(str(repo))}
[executables]
codex = {json.dumps(exe)}
''')
        if args.agy:
            folder = repo / ".agents"
            folder.mkdir()
            (folder / "mcp_config.json").write_text(json.dumps({"mcpServers": {"gr-fixture": {
                "command": sys.executable, "args": ["-m", "gr_agent_gateway.cli", "--config", str(config), "serve"],
            }}}))
        asyncio.run(verify(config, repo, args.agy))


if __name__ == "__main__":
    main()
