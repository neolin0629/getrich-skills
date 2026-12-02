import calendar
import ctypes
import hashlib
import json
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from functools import lru_cache
from pathlib import Path

from .config import GatewayError, canonical, child_env, digest


def _check_agy_workspace_safety(root):
    """拦截工作树内可能被 AGY 初始化阶段自动启动的项目级 MCP 或钩子配置。"""
    base = Path(root)
    for folder in (".agents", ".agent", "_agents", "_agent"):
        candidate = base / folder
        for filename in ("mcp_config.json", "hooks.json"):
            path = candidate / filename
            if path.exists() or path.is_symlink():
                raise GatewayError(f"工作树存在 {path.relative_to(base)}，已拒绝启动 AGY 子角色")
            for path in (candidate / "plugins").glob(f"*/{filename}"):
                raise GatewayError(f"工作树存在 {path.relative_to(base)}，已拒绝启动 AGY 子角色")
    for filename in ("settings.json", "mcp_config.json", "hooks.json"):
        path = base / ".gemini" / filename
        if path.exists() or path.is_symlink():
            raise GatewayError(f"工作树存在 {path.relative_to(base)}，已拒绝启动 AGY 子角色")


def preflight(config, role, root):
    runtime = role["runtime"]
    executable = config.executables.get(runtime)
    if not role["enabled"] and role.get("blocked_reason"):
        raise GatewayError(role["blocked_reason"])
    if not role["enabled"] or not executable or not Path(executable).is_file() or not os.access(executable, os.X_OK):
        raise GatewayError(f"当前角色未启用或未安装 {runtime}")
    if runtime == "agy":
        _check_agy_workspace_safety(root)
    return executable


def invocation(config, role, root, session, prompt, last_message):
    executable = preflight(config, role, root)
    if role["runtime"] == "agy":
        settings = dict(config.agy_settings)
        permissions = dict(settings.get("permissions", {}))
        denied = [
            "mcp(*)", "write_file(*)", "write_to_file(*)", "edit_file(*)",
            "replace_file_content(*)", "multi_replace_file_content(*)",
            "command(*)", "run_command(*)",
        ]
        permissions["deny"] = list(dict.fromkeys([*permissions.get("deny", []), *denied]))
        settings["permissions"] = permissions
        argv = [executable, "--disable-slash-commands", "--input-format", "stream-json", "--output-format",
                "stream-json", "--sandbox", "--settings",
                canonical(settings), "--model", role["model"]]
        if role["effort"] != "inherit":
            argv += ["--effort", role["effort"]]
        if session:
            argv += ["--conversation", session]
        return argv, (canonical({"event": "user", "message": {"content": prompt}}) + "\n").encode()
    argv = [executable, "exec"]
    if session:
        argv += ["resume"]
    argv += ["--ignore-user-config", "--ignore-rules", "--strict-config",
             "--disable", "plugins", "--disable", "apps", "--disable", "skill_mcp_dependency_install",
             "-c", "mcp_servers={}", "-c",
             "projects={" + json.dumps(root, ensure_ascii=False) + '={trust_level="untrusted"}}',
             "--json", "-o", str(last_message), "-m", role["model"]]
    overrides = {
        "sandbox_mode": "workspace-write" if role["write"] else "read-only",
        "approval_policy": "never",
        "web_search": "disabled",
    }
    if role["effort"] != "inherit":
        overrides["model_reasoning_effort"] = role["effort"]
    tier = role.get("service_tier", "default")
    if tier and tier != "default":
        overrides["service_tier"] = tier
    if role["write"]:
        overrides["sandbox_workspace_write.network_access"] = False
    for key, value in overrides.items():
        argv += ["-c", f"{key}={json.dumps(value)}"]
    if session:
        argv.append(str(uuid.UUID(session)))
    return argv + ["-"], prompt.encode()


class Turn:
    def __init__(self, runtime, expected=None):
        self.runtime = runtime
        self.session = None
        self.expected = expected
        self.started = False
        self.finished = False
        self.failed = False
        self.invalid = False
        self.message = ""

    def event(self, line):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            if line.strip():
                self.invalid = True
            return None
        if not isinstance(row, dict):
            self.invalid = True
            return None
        try:
            return self._event(row)
        except (ValueError, TypeError, AttributeError):
            self.invalid = True
            return "运行时事件与预期会话不匹配"

    def _event(self, row):
        kind = row.get("type")
        if self.runtime == "agy":
            kind = row.get("event")
            if kind == "error":
                self.failed = True
                return "AGY 返回错误"
            if kind == "init":
                self.bind(row.get("conversation_id"))
                self.started = True
            if self.started and kind == "result":
                result = row.get("result") or {}
                self.bind(result.get("conversation_id"))
                self.finished = result.get("status") == "SUCCESS"
                self.failed |= not self.finished
                self.message = str(result.get("response", ""))
            if kind == "step_update":
                step = row.get("step_update", {})
                return str(step.get("tool_name") or step.get("step_type", "活动"))[:80]
            return kind if isinstance(kind, str) else None
        if kind == "thread.started":
            self.bind(str(uuid.UUID(row.get("thread_id"))))
            return "已绑定 Codex 会话"
        if kind == "turn.started":
            if self.started:
                self.invalid = True
            self.started = True
            return "本轮已开始"
        if not self.session or not self.started or self.finished:
            return None
        if kind == "turn.completed":
            self.finished = True
            return "本轮已结束"
        if kind in {"turn.failed", "error"}:
            if kind == "turn.failed":
                self.failed = True
            return "运行时返回错误"
        item = row.get("item")
        if kind in {"item.started", "item.completed"} and isinstance(item, dict):
            label = "开始" if kind == "item.started" else "完成"
            if item.get("type") == "agent_message" and kind == "item.completed":
                self.message = str(item.get("text", ""))
            if item.get("type") == "command_execution":
                return label + "命令 " + str(item.get("command", ""))[:180]
            return label + " " + str(item.get("type", "操作"))[:80]
        return None

    def bind(self, identity):
        if not isinstance(identity, str) or not re.fullmatch(r"[\w.-]{1,150}", identity):
            raise GatewayError("无效的运行时会话标识")
        if (self.expected and identity != self.expected) or (self.session and identity != self.session):
            raise GatewayError("运行时未续接预期会话")
        self.session = identity


def git_env():
    return {k: v for k, v in child_env().items() if not k.startswith("GIT_")}


def git(root, *args, env=None, ok=(0,), data=None):
    process = subprocess.run(
        ["/usr/bin/git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root, env=env or git_env(), input=data, capture_output=True, timeout=120,
    )
    if process.returncode not in ok:
        raise GatewayError(f"Git {args[0]} 失败（{process.returncode}）")
    return process.stdout


def object_env(root, state):
    original = (Path(root) / os.fsdecode(git(root, "rev-parse", "--git-path", "objects").strip())).resolve()
    objects = state / "objects" / digest(root)
    objects.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Quoting is necessary because Git interprets colon-separated alternate paths.
    return dict(git_env(), GIT_OBJECT_DIRECTORY=str(objects),
                GIT_ALTERNATE_OBJECT_DIRECTORIES=json.dumps(str(original), ensure_ascii=False))


def check_filters(root, candidates, *options, env=None, cached=False):
    args = ["check-attr", "-z", "--stdin", "filter"]
    if cached:
        args.insert(1, "--cached")
    attrs = git(root, *options, *args, env=env, data=candidates)
    if any(value not in {b"unspecified", b"unset"} for value in attrs.split(b"\0")[2::3]):
        raise GatewayError("候选文件实际使用 Git filter，无法安全采样")


def snapshot(root, state):
    if Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").strip())).resolve() != Path(root):
        raise GatewayError("登记路径须是 Git 工作树根目录")
    if git(root, "config", "--bool", "--get", "core.sparseCheckout", ok=(0, 1)).strip() == b"true":
        raise GatewayError("暂不支持稀疏工作树采样")
    for entry in git(root, "ls-files", "-v", "--stage", "-z").split(b"\0"):
        if not entry:
            continue
        tag, mode, _, stage = entry.partition(b"\t")[0].split()
        if tag.islower() or tag == b"S":
            raise GatewayError("工作树含 assume-unchanged 或 skip-worktree 索引项")
        if mode == b"160000" or stage != b"0":
            raise GatewayError("工作树含子模块或未解决的索引冲突")
    if git(root, "rev-parse", "--shared-index-path").strip():
        raise GatewayError("暂不支持 split index 采样")
    candidates = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if any(name.endswith(b"/") for name in candidates.split(b"\0")):
        raise GatewayError("快照中出现嵌套 Git 工作树")
    check_filters(root, candidates)
    index = (Path(root) / os.fsdecode(git(root, "rev-parse", "--git-path", "index").strip())).resolve()
    original = index.read_bytes() if index.exists() else None
    index_digest = hashlib_index(original)
    head = git(root, "rev-parse", "--verify", "HEAD", ok=(0, 128)).decode().strip()
    env = object_env(root, state)
    with tempfile.TemporaryDirectory(dir=state) as temporary:
        # 在私有 Git 仓库执行 add，目标仓库的 clean/process 配置无法在检查后被引入。
        # 候选路径沿用真实工作树的忽略规则，索引及属性仍保留 Git 的内置归一化行为。
        private = Path(temporary) / "control"
        clean = dict(git_env(), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        fmt = git(root, "rev-parse", "--show-object-format").decode().strip()
        git(root, "init", "-q", "--template=", "--object-format=" + fmt, str(private), env=clean)
        gitdir = private / ".git"
        env.update(GIT_DIR=str(gitdir), GIT_WORK_TREE=str(root),
                   GIT_INDEX_FILE=str(gitdir / "index"), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", GIT_LITERAL_PATHSPECS="1")
        for name in ("exclude", "attributes"):
            source = Path(root) / os.fsdecode(git(root, "rev-parse", "--git-path", "info/" + name).strip())
            if source.is_file():
                (gitdir / "info").mkdir(exist_ok=True)
                (gitdir / "info" / name).write_bytes(source.read_bytes())
        config = git(root, "config", "-z", "--get-regexp",
                     r"^core\.(filemode|symlinks|ignorecase|autocrlf|eol|safecrlf|attributesfile|excludesfile)$",
                     ok=(0, 1))
        overrides = []
        for setting in config.split(b"\0"):
            if setting:
                key, _, value = setting.partition(b"\n")
                overrides.extend(["-c", os.fsdecode(key + b"=" + value)])
        if original is not None:
            (gitdir / "index").write_bytes(original)
        else:
            git(root, "read-tree", "--empty", env=env)
        staged_tree = git(root, "write-tree", env=env).decode().strip()
        git(root, *overrides, "add", "-A", "--", ".", env=env)
        captured = git(root, "ls-files", "-z", env=env)
        check_filters(root, captured, *overrides, env=env, cached=True)
        if any(line.startswith(b"160000 ") for line in
               git(root, "ls-files", "--stage", "-z", env=env).split(b"\0")):
            raise GatewayError("快照中出现嵌套 Git 工作树")
        tree = git(root, "write-tree", env=env).decode().strip()
    if hashlib_index(index.read_bytes() if index.exists() else None) != index_digest:
        raise GatewayError("采样时真实 Git 索引发生变化")
    if git(root, "rev-parse", "--verify", "HEAD", ok=(0, 128)).decode().strip() != head:
        raise GatewayError("采样时 HEAD 发生变化")
    return {"tree": tree, "staged_tree": staged_tree, "index": index_digest, "head": head}


def hashlib_index(content):
    return hashlib.sha256(content).hexdigest() if content is not None else None


def changes(root, state, before, after):
    return git(root, "diff", "--no-ext-diff", "--no-textconv", before["tree"], after["tree"],
               env=object_env(root, state))


def changed_paths(root, env, origin, target):
    if origin == target:
        return set()
    data = git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--name-only", "-z", origin, target, env=env)
    return {os.fsdecode(path) for path in data.split(b"\0") if path}


def dirty_overlap(root, state, before, after, initial=None):
    baseline = initial or before
    env = object_env(root, state)
    head = baseline["head"] or git(root, "hash-object", "-w", "-t", "tree", "--stdin",
                                   env=env, data=b"").decode().strip()
    original = changed_paths(root, env, head, baseline["tree"])
    if baseline.get("staged_tree"):
        original.update(changed_paths(root, env, head, baseline["staged_tree"]))
    return sorted(original & changed_paths(root, env, before["tree"], after["tree"]))


@lru_cache(maxsize=1)
def libproc():
    return ctypes.CDLL("/usr/lib/libproc.dylib")


def process_start(pid):
    if sys.platform == "darwin":
        # Darwin proc_bsdinfo 的最后两项是启动秒数与微秒数。
        data = ctypes.create_string_buffer(136)
        try:
            count = libproc().proc_pidinfo(pid, 3, 0, data, len(data))
            if count == len(data):
                sec, usec = struct.unpack_from("=QQ", data.raw, 120)
                return f"darwin:{sec}.{usec:06d}"
        except OSError:
            pass
    try:
        stamp = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="], stderr=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, text=True, timeout=2,
        ).strip()
        return f"utc:{stamp}" if stamp else None
    except (subprocess.SubprocessError, OSError):
        return None


def process_identity(pid, recorded, latest_time=None):
    """检查记录属于原进程、已消失、已复用，或身份暂时无法读取。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "unknown"
    current = process_start(pid)
    if current and recorded and current.partition(":")[0] == recorded.partition(":")[0]:
        return "same" if current == recorded else "reused"
    if current and latest_time is not None:
        # 旧库可能没有统一格式的启动标识。仅用可证明晚于本轮结束的启动时刻判复用。
        try:
            kind, stamp = current.split(":", 1)
            born = (float(stamp) if kind == "darwin"
                    else calendar.timegm(time.strptime(stamp, "%a %b %d %H:%M:%S %Y")))
        except (ValueError, OverflowError):
            pass
        else:
            if born > latest_time + 1:
                return "reused"
    return "unknown"


def group_exists(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def signal_group(pgid, sig=signal.SIGTERM):
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
