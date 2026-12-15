import hashlib
import json
import os
import shutil
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path


class GatewayError(ValueError):
    pass


ROLES = {
    "design_reviewer": ("codex", "gpt-6.3-astra", "high"),
    "implementer": ("codex", "gpt-6.3-astra", "high"),
    "code_reviewer": ("codex", "gpt-6.3-astra", "high"),
    "independent_reviewer": ("agy", "claude-opus-5-5-high", "inherit"),
}
EFFORTS = {"inherit", "low", "medium", "high", "xhigh", "max"}
SERVICE_TIERS = {"default", "fast"}
ROLE_POLICY_FIELDS = {"enabled", "blocked_reason", "service_tier"}
USER_STATE = Path.home() / "Library/Application Support/gr-agent-gateway"


def role_preferences(role):
    return {key: role[key] for key in ("runtime", "model", "effort", "write")}


def effective_role(preferences, policy):
    role = {key: value for key, value in preferences.items() if key not in ROLE_POLICY_FIELDS}
    role.update(enabled=False, service_tier="default")
    role.update({key: policy[key] for key in ROLE_POLICY_FIELDS if key in policy})
    return role


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def private_file(path, data):
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
    ) as stream:
        stream.write(data)


def atomic_private_file(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def child_env():
    env = dict(os.environ)
    prefix = Path(sys.prefix).resolve()
    if sys.prefix != sys.base_prefix:
        if env.get("VIRTUAL_ENV") and Path(env["VIRTUAL_ENV"]).resolve() == prefix:
            env.pop("VIRTUAL_ENV")
    for key in ("PATH", "PYTHONPATH"):
        if key in env:
            entries = [entry for entry in env[key].split(os.pathsep) if entry and
                       (sys.prefix == sys.base_prefix or not Path(entry).resolve().is_relative_to(prefix))]
            if entries:
                env[key] = os.pathsep.join(entries)
            elif key == "PATH":
                env[key] = os.defpath
            else:
                env.pop(key)
    env.pop("AGENT_GATEWAY_CONFIG", None)
    env["AGENT_GATEWAY_SPAWNED"] = "1"
    return env


def within(path, root):
    """用已存在祖先的文件标识识别大小写、卷别名以及尚未创建的子目录。"""
    path = Path(path).absolute()
    root = Path(root).resolve()
    if path.is_relative_to(root):
        return True
    if not root.exists():
        return False
    resolved = path.resolve()
    for ancestor in (path, *path.parents, resolved, *resolved.parents):
        try:
            if ancestor.samefile(root):
                return True
        except FileNotFoundError:
            continue
    return False


@dataclass
class Config:
    state: Path
    projects: dict
    roles: dict
    soft_wait: float
    detached_grace: float
    local_boundary_verified: bool
    approval_mode: str
    executables: dict
    agy_settings: dict

    @classmethod
    def load(cls, path):
        config_path = Path(path).expanduser().absolute()
        path = config_path.resolve(strict=True)
        if path.stat().st_mode & 0o022:
            raise GatewayError("配置文件允许其他用户修改")
        with path.open("rb") as stream:
            data = tomllib.load(stream)
        state_path = Path(data.get("state_dir", USER_STATE)).expanduser().absolute()
        state = state_path.resolve()
        projects = {k: str(Path(v).expanduser().resolve(strict=True))
                    for k, v in data.get("projects", {}).items()}
        registered = tuple(map(Path, projects.values()))
        for i, root in enumerate(registered):
            if not root.is_dir():
                raise GatewayError("项目根目录必须是已有目录")
            if any(within(root, other) for j, other in enumerate(registered) if i != j):
                raise GatewayError("请登记互不包含的工作树根目录")
        temp_roots = [Path("/tmp"), Path("/var/tmp"), Path("/private/var/tmp"), Path(tempfile.gettempdir())]
        for item in (config_path, state_path):
            if any(within(item, root) for root in temp_roots):
                raise GatewayError("配置和状态目录须位于系统临时目录之外")
            if any(within(item, root) for root in registered):
                raise GatewayError("配置和状态目录须位于所有授权项目之外")
        if any(within(root, state) for root in registered):
            raise GatewayError("状态目录与授权项目须互不包含")
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state.stat().st_mode & 0o077:
            raise GatewayError("状态目录须仅对当前用户可访问（0700）")
        executables = {}
        env = child_env()
        for runtime in ("codex", "agy"):
            exe = shutil.which(data.get("executables", {}).get(runtime, runtime), path=env.get("PATH"))
            if exe:
                executables[runtime] = str(Path(exe).absolute())
        allow_agy = data.get("allow_agy_subagent") is True
        roles = {}
        for name, (runtime, model, effort) in ROLES.items():
            given = data.get("roles", {}).get(name, {})
            model = given.get("model", model)
            astra = runtime == "codex" and model == "gpt-6.3-astra"
            tier = given.get("service_tier", "fast" if astra else "default")
            if tier not in SERVICE_TIERS:
                raise GatewayError(f"角色速度档位不支持：{name}")
            if runtime != "codex" and tier != "default":
                raise GatewayError(f"仅 Codex 角色支持 service_tier：{name}")
            roles[name] = {
                "runtime": runtime, "model": model,
                "effort": given.get("effort", "high" if astra else effort),
                "service_tier": tier,
                "write": name == "implementer",
                "enabled": given.get("enabled", runtime == "codex"),
            }
            if runtime == "agy" and not allow_agy:
                roles[name].update(
                    enabled=False,
                    blocked_reason="AGY 子进程默认关闭（需确认本机全局 MCP 可信后在配置中显式设 allow_agy_subagent = true）",
                )
            if roles[name]["effort"] not in EFFORTS:
                raise GatewayError(f"角色推理强度不支持：{name}")
        soft_wait = float(data.get("soft_wait_seconds", 20))
        grace = float(data.get("detached_grace_seconds", 45))
        if not 0 < soft_wait <= 86400 or not 0 < grace <= 3600:
            raise GatewayError("等待时长超出范围")
        boundary = data.get("local_boundary_verified") is True
        if boundary:
            deployment = [Path(__file__).resolve(), Path(sys.executable).absolute(),
                          *(Path(exe) for exe in executables.values())]
            if any(within(item, root) for item in deployment for root in registered):
                raise GatewayError("开启写角色前需将 Gateway 及执行入口安装在工作树之外")
        mode = data.get("approval_mode", "local")
        if mode not in {"local", "agy_ask"}:
            raise GatewayError("approval_mode 须为 local 或 agy_ask")
        return cls(state, projects, roles, soft_wait, grace,
                   boundary, "local",
                   executables, data.get("agy_settings", {}))
