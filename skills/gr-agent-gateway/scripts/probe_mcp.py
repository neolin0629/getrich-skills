"""用临时工作区在真实 AGY 验证 stdio 的单次时限和取消。"""

import asyncio
import os
from pathlib import Path
import time

from mcp.server.fastmcp import Context, FastMCP

server = FastMCP("gr-gateway-probe")
record = Path(os.environ["GR_GATEWAY_PROBE_RECORD"])


def log(message):
    with record.open("a") as stream:
        stream.write(f"{time.time():.3f} {os.getpid()} {message}\n")


@server.tool()
async def wait_probe(seconds: int, progress: bool, ctx: Context) -> str:
    """不使用模型或工作树。等待指定秒数，可选发进度通知。"""
    if not 1 <= seconds <= 1800:
        raise ValueError("seconds 必须为 1–1800")
    meta = ctx.request_context.meta
    log(f"start length={seconds} token={bool(meta and meta.progressToken is not None)}")
    try:
        for elapsed in range(1, seconds + 1):
            await asyncio.sleep(1)
            if progress and elapsed % 5 == 0:
                await ctx.report_progress(elapsed, message="探针仍在等待")
        log("completed")
        return f"probe completed via PID {os.getpid()}"
    finally:
        log("request ended")


@server.tool()
def show_pid() -> int:
    """读取 stdio 服务 PID，比较等待前后服务是否相同。"""
    log("pid called")
    return os.getpid()


if __name__ == "__main__":
    try:
        log("server start")
        server.run()
    finally:
        log("server shutdown")
