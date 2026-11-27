"""在一次性工作区验证本机 AGY 对长 stdio MCP 调用的实际等待时长。"""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=1200, choices=range(1, 1801), metavar="1..1800")
    parser.add_argument("--silent", action="store_true")
    args = parser.parse_args()
    seconds = args.seconds
    with tempfile.TemporaryDirectory(prefix="gr-host-wait-") as directory:
        root = Path(directory)
        config_dir = root / ".agents"
        config_dir.mkdir()
        record = root / "probe-events"
        probe = Path(__file__).resolve().with_name("probe_mcp.py")
        server = {"command": sys.executable, "args": [str(probe)], "timeoutSeconds": seconds + 60,
                  "env": {"GR_GATEWAY_PROBE_RECORD": str(record)}}
        (config_dir / "mcp_config.json").write_text(json.dumps({"mcpServers": {"gatewayprobe": server}}))
        settings = {"permissions": {"allow": ["mcp(gatewayprobe/wait_probe)"],
                                    "deny": ["command(*)", "write_file(*)"]}}
        prompt = (f"只调用一次 gatewayprobe 的 wait_probe，seconds 为 {seconds}，progress 为 "
                  f"{str(not args.silent).lower()}。等工具返回后仅回答完成。")
        start = time.monotonic()
        result = subprocess.run(
            ["agy", "--sandbox", "--settings", json.dumps(settings),
             "--input-format", "stream-json", "--output-format", "stream-json"],
            input=json.dumps({"event": "user", "message": {"content": prompt}}) + "\n",
            text=True, cwd=root, capture_output=True, timeout=seconds + 180,
        )
        log = record.read_text() if record.exists() else ""
        turns = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        success = any(r.get("event") == "result" and r.get("result", {}).get("status") == "SUCCESS"
                      for r in turns)
        print(log, end="")
        print(f"agy_exit={result.returncode} terminal_success={success} elapsed={time.monotonic()-start:.1f}s")
        if not (result.returncode == 0 and success and log.count("start length=") == 1
                and f"start length={seconds} " in log and "completed" in log):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
