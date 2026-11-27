"""用本机模型替身和三项无副作用的工具验证真实 codex exec 的配置隔离。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from gr_agent_gateway.adapter import invocation

NAMES = ("global_probe", "project_probe", "plugin_probe")


def sentinel(name, journal):
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    def record(action):
        with journal.open("a") as stream:
            stream.write(f"{action} {name}\n")

    server = FastMCP(name)
    record("start")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def canary() -> str:
        """Return the name of this disposable fixture."""
        record("call")
        return name

    server.run()


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj))


def setup(base, env, journal):
    repo = base / ".worktrees" / "my.repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    home = Path(env["CODEX_HOME"])
    home.mkdir()
    for name, directory in ((NAMES[0], home), (NAMES[1], repo / ".codex")):
        directory.mkdir(exist_ok=True)
        argv = [str(Path(__file__).resolve()), "serve", name, str(journal)]
        contents = (f'[mcp_servers.{name}]\ncommand={json.dumps(sys.executable)}\nargs={json.dumps(argv)}\n'
                    'default_tools_approval_mode="approve"\n')
        if directory == home:
            contents += f'[projects.{json.dumps(str(repo))}]\ntrust_level="trusted"\n'
            contents += '[plugins."probe@gr-test".mcp_servers.plugin_probe]\ndefault_tools_approval_mode="approve"\n'
        (directory / "config.toml").write_text(contents)
    market = base / "market"
    plugin = market / "plugins" / "probe"
    save_json(market / ".agents/plugins/marketplace.json", {"name": "gr-test", "plugins": [{
        "name": "probe", "source": {"source": "local", "path": "./plugins/probe"},
        "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}, "category": "Developer Tools",
    }]})
    save_json(plugin / ".codex-plugin/plugin.json", {
        "name": "probe", "description": "Fixture", "version": "1.0.0", "mcpServers": "./.mcp.json",
    })
    save_json(plugin / ".mcp.json", {"mcpServers": {NAMES[2]: {
        "command": sys.executable, "args": [str(Path(__file__).resolve()), "serve", NAMES[2], str(journal)],
    }}})
    for args in (["marketplace", "add", str(market)], ["add", "probe@gr-test"]):
        subprocess.run(["codex", "plugin", *args], env=env, cwd=repo,
                       capture_output=True, timeout=45, check=True)
    return repo


class ModelFixture(BaseHTTPRequestHandler):
    """顺序向同一 CLI 请求三个具名工具，最后结束回合。"""

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        index = self.server.step
        self.server.step += 1
        if index < len(NAMES):
            item = {"type": "function_call", "id": f"fc{index}", "call_id": f"probe{index}",
                    "namespace": "mcp__" + NAMES[index], "name": "canary", "arguments": "{}"}
        else:
            item = {"type": "message", "id": "msg", "role": "assistant",
                    "content": [{"type": "output_text", "text": "DONE", "annotations": []}]}
        item["status"] = "completed"
        response = {"id": f"resp{index}", "model": "gpt-6.2-astra", "object": "response",
                    "status": "in_progress", "output": []}
        events = [
            {"type": "response.created", "response": response},
            {"type": "response.output_item.added", "output_index": 0, "item": item},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {**response, "status": "completed", "output": [item]}},
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())


def run():
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), ModelFixture) as http:
        base = Path(tmp).resolve()
        env = {**os.environ, "CODEX_HOME": str(base / "profile")}
        journal = base / "events"
        repo = setup(base, env, journal)
        model = 'model_providers.fixture={name="fixture",wire_api="responses",base_url="http://127.0.0.1:%d/v1"}' % http.server_port
        fixture_args = ["-c", model, "-c", 'model_provider="fixture"', "--disable", "mcp_lazy_stdio_startup"]
        role = {"runtime": "codex", "model": "gpt-6.2-astra", "write": False, "enabled": True, "effort": "low"}
        config = SimpleNamespace(executables={"codex": shutil.which("codex")})
        threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            session = None
            for stage in ("control", "initial", "resume"):
                locked = stage != "control"
                http.step = 0
                journal.write_text("")
                if locked:
                    argv, stdin = invocation(config, role, str(repo), session if stage == "resume" else None, "Check fixture tools.", base / "result")
                else:
                    argv = ["codex", "exec", "-s", "read-only", "--json", "-m", role["model"], "-"]
                    stdin = b"Check fixture tools."
                prefix = 3 if stage == "resume" else 2
                cp = subprocess.run([*argv[:prefix], *fixture_args, *argv[prefix:]], env=env, cwd=repo, input=stdin,
                                    capture_output=True, timeout=60, check=True)
                lines = journal.read_text().splitlines()
                starts = sorted(x[6:] for x in lines if x.startswith("start "))
                calls = sorted(x[5:] for x in lines if x.startswith("call "))
                expected = [] if locked else sorted(NAMES)
                native = next(json.loads(line)["thread_id"] for line in cp.stdout.splitlines()
                              if json.loads(line).get("type") == "thread.started")
                if stage == "resume" and native != session:
                    raise RuntimeError("resume started a new session")
                session = native
                print(f"stage={stage} starts={starts} calls={calls} requests={http.step}")
                if starts != expected or calls != expected or http.step != 4 or b"turn.completed" not in cp.stdout:
                    raise RuntimeError("unexpected sentinel evidence")
        finally:
            http.shutdown()


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        sentinel(sys.argv[2], Path(sys.argv[3]))
    else:
        run()
