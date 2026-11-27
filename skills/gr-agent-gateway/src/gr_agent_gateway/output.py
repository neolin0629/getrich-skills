import os
import re
import tempfile
from contextlib import ExitStack
from pathlib import Path

from .config import atomic_private_file


def secrets(env):
    return [value for key, value in env.items()
            if len(value) >= 8 and re.search(r"TOKEN|PASSWORD|SECRET|API_KEY", key, re.I)]


def redact(value, protected):
    for secret in protected:
        value = value.replace(secret, "[redacted]")
    return value


def finish_reply(path, fallback, protected):
    """保留整篇私有回复，返回包含开头与验证结尾的有界摘要。"""
    if not path.stat().st_size:
        atomic_private_file(path, redact(fallback, protected).encode())
    needles = sorted((value.encode() for value in protected), key=len, reverse=True)
    pattern = re.compile(b"|".join(map(re.escape, needles))) if needles else None
    keep = len(needles[0]) - 1 if needles else 0
    head = bytearray()
    tail = bytearray()
    size = 0
    changed = False
    with ExitStack() as stack:
        stream = stack.enter_context(path.open("rb"))
        output = None
        if pattern:
            output = stack.enter_context(tempfile.NamedTemporaryFile(dir=path.parent, delete=False))
            temporary = Path(output.name)
            stack.callback(temporary.unlink, missing_ok=True)
        pending = b""
        while True:
            chunk = stream.read(64 * 1024)
            data = pending + chunk
            boundary = len(data) if not chunk else max(0, len(data) - keep)
            offset = 0
            parts = []
            if pattern:
                for match in pattern.finditer(data):
                    if match.start() >= boundary:
                        break
                    parts.extend([data[offset:match.start()], b"[redacted]"])
                    offset = match.end()
                    changed = True
            boundary = max(offset, boundary)
            parts.append(data[offset:boundary])
            clean = b"".join(parts)
            pending = data[boundary:]
            if output:
                output.write(clean)
            size += len(clean)
            head.extend(clean[:16384 - len(head)])
            tail.extend(clean)
            del tail[:-8000]
            if not chunk:
                break
        if changed:
            output.flush()
            os.replace(temporary, path)
    if size <= 16384:
        return head.decode(errors="replace")
    return head[:8000].decode(errors="ignore") + "\n[完整回复见 last-message]\n" + tail.decode(errors="ignore")
