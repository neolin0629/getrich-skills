import asyncio
import errno
import os
import signal
import select
import subprocess
import threading

from .adapter import group_exists, signal_group


class RoleProcess:
    """保留未回收的组长 PID，确保清理信号始终发给本轮拥有的进程组。"""

    def __init__(self, argv, root, env):
        self.child = subprocess.Popen(
            argv, cwd=root, env=env, start_new_session=True, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        self.pid = self.child.pid
        self.transports = []
        loop = asyncio.get_running_loop()
        self.exited = loop.create_future()
        # stdin 写入可能依赖线程池；等待退出的线程不能占用同一个池。
        threading.Thread(target=self._observe_exit, args=(loop,), daemon=True).start()
        self.settled = False

    def _observe_exit(self, loop):
        try:
            if hasattr(os, "waitid"):
                os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
            else:
                # 较早的 macOS Python 提供 kqueue，尚未暴露 waitid。
                queue = select.kqueue()
                try:
                    change = select.kevent(self.pid, filter=select.KQ_FILTER_PROC,
                                           flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                           fflags=select.KQ_NOTE_EXIT)
                    event, = queue.control([change], 1, None)
                    if event.flags & select.KQ_EV_ERROR and event.data != errno.ESRCH:
                        raise OSError(event.data, os.strerror(event.data))
                finally:
                    queue.close()
        except OSError as exc:
            notify, value = self.exited.set_exception, exc
        else:
            notify, value = self.exited.set_result, None
        try:
            loop.call_soon_threadsafe(notify, value)
        except RuntimeError:
            # 核实流程已接管且事件循环已结束时，原所有者只回收自己的子进程。
            self.child.wait()

    async def reader(self, pipe):
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), pipe)
        self.transports.append(transport)
        return reader

    def feed(self, data):
        with self.child.stdin as stream:
            try:
                pending = memoryview(data)
                while pending:
                    pending = pending[stream.write(pending):]
            except (BrokenPipeError, ConnectionResetError):
                pass

    async def release(self):
        if self.child.returncode is not None:
            return
        try:
            try:
                signal_group(self.pid)
            except PermissionError:
                # Darwin 可能对仅剩僵尸组长的组返回 EPERM，回收后再确认组已消失。
                pass
            if not self.exited.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self.exited), timeout=1)
                except TimeoutError:
                    pass
            # 组长仍由本进程持有；包含已关闭输出管道的子孙进程。
            try:
                signal_group(self.pid, signal.SIGKILL)
            except PermissionError:
                pass
            await asyncio.wait_for(asyncio.shield(self.exited), timeout=2)
            self.child.wait()
            for _ in range(20):
                if not group_exists(self.pid):
                    self.settled = True
                    break
                await asyncio.sleep(0.05)
        finally:
            if self.child.returncode is not None:
                self.child.stdin.close()

    def close_pipes(self):
        for transport in self.transports:
            transport.close()
        self.child.stdout.close()
        self.child.stderr.close()
