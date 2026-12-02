import json
import os
from pathlib import Path
import sys
import time
import uuid


def send(kind, **parts):
    print(json.dumps({"type": kind, **parts}), flush=True)


args = sys.argv[1:]
prompt = sys.stdin.read()
if "--input-format" in args:
    data = json.loads(prompt)
    assert data["event"] == "user" and "--output-format" in args
    assert "VIRTUAL_ENV" not in os.environ
    settings = json.loads(args[args.index("--settings") + 1])
    denied = settings["permissions"]["deny"]
    assert isinstance(denied, list) and denied and all(isinstance(rule, str) and rule.strip() for rule in denied)
    session = args[args.index("--conversation") + 1] if "--conversation" in args else str(uuid.uuid4())
    assert "--disable-slash-commands" in args
    if "carbon-error" in data["message"]["content"]:
        print(json.dumps({"event": "init", "conversation_id": session}))
        print(json.dumps({"event": "error", "message": "fixture error"}))
        sys.exit(0)
    for row in [
        {"event": "init", "conversation_id": session},
        {"event": "result", "result": {"conversation_id": session, "status": "SUCCESS", "response": "Carbon"}},
    ]:
        print(json.dumps(row), flush=True)
    sys.exit()
assert args[0] == "exec" and args[-1] == "-"
session = args[-2] if args[1] == "resume" else str(uuid.uuid4())
if prompt.startswith("wrong-session"):
    session = str(uuid.uuid4())
send("thread.started", thread_id=session)
assert "--ignore-rules" in args and "mcp_servers={}" in args
if prompt.startswith("big-event"):
    send("item.completed", item={"type": "file_change", "text": "x" * 2_200_000})
if prompt.startswith("old-turn"):
    send("turn.completed")
send("turn.started")
if prompt.startswith("write") and 'sandbox_mode="workspace-write"' in args:
    with Path("agent.txt").open("a") as stream:
        stream.write("write\n")
if prompt.startswith(("slow", "write-slow")):
    send("item.started", item={"type": "command_execution", "command": "fixture wait"})
    time.sleep(0.35)
if prompt.startswith("progress-test"):
    send("item.started", item={"type": "command_execution", "command": "fixture activity"})
    time.sleep(2.4)
if prompt.startswith(("forever", "write-forever")):
    time.sleep(60)
if prompt.startswith("spam"):
    for _ in range(10_000):
        send("item.completed", item={"type": "file_change"})
    print("x" * (5 * 1024 * 1024), file=sys.stderr)
if prompt.startswith("write-fail"):
    Path("partial.txt").write_text("partial from failed run\n")
    send("turn.failed")
    sys.exit(3)
if prompt.startswith("failed"):
    send("turn.failed")
    sys.exit(3)
if prompt.startswith(("old-turn", "broken")):
    print('{"type":', end="")
    sys.exit()
if prompt.startswith("long-answer"):
    prompt = "opening" + ("x" * 32000) + os.getenv("DEMO_TEST_SECRET", "") + "validation tail"
output = Path(args[args.index("-o") + 1])
output.write_text(prompt)
if prompt.startswith("missing-output"):
    output.unlink()
send("item.completed", item={"type": "agent_message", "text": prompt})
send("turn.completed")
