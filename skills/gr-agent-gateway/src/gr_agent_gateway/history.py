import json
import re

from .adapter import changed_paths, changes, dirty_overlap, object_env
from .config import GatewayError, canonical


def parse_allowed_paths(text, *, strict=False):
    text = text or ""
    if any((ord(char) < 0x20 and char not in "\n\r\t") or ord(char) == 0x7f for char in text):
        raise GatewayError("allowed_paths 含不支持的控制字符")
    patterns = []
    for raw in text.split("\n"):
        item = raw.strip()
        if not item or item.startswith("#"):
            continue
        item = re.split(r"\s+#", item, maxsplit=1)[0]
        item = re.sub(r"^(?:/+|\./)+", "", item)
        if ".." in item.split("/"):
            raise GatewayError("allowed_paths 不允许 .. 路径段")
        if item:
            patterns.append(item)
    if strict and not patterns:
        raise GatewayError("allowed_paths 至少需要一条有效规则")
    return patterns


def _glob_to_regex(pattern):
    if pattern.endswith("/"):
        pattern += "**"
    segments = pattern.split("/")
    parts = []
    wildcards = {"*": "[^/]*", "?": "[^/]"}
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            parts.append(".*" if last else "(?:[^/]+/)*")
        else:
            parts.extend(wildcards.get(char, re.escape(char)) for char in segment)
            if not last:
                parts.append("/")
    return "".join(parts)


def out_of_scope_paths(paths, patterns):
    if not patterns:
        return []
    regexes = [_glob_to_regex(pattern) for pattern in patterns]
    return sorted(path for path in paths
                  if not any(re.fullmatch(regex, path, flags=re.DOTALL) for regex in regexes))


def run_allowed_paths(store, run):
    text = store.latest_material(run["batch"], run["version"], "allowed_paths")
    if text is None:
        return []
    try:
        return parse_allowed_paths(text, strict=True)
    except GatewayError as exc:
        raise GatewayError(f"{exc}。请更新 allowed_paths 材料") from exc


def write_metadata(store, run, before, after, *, allowed_patterns):
    """将原始脏文件重叠、相邻写回合间变化与白名单越界路径分开记录。"""
    sql = "FROM runs WHERE batch=? AND id!=? AND writable=1 AND before IS NOT NULL"
    args = (run["batch"], run["id"])
    first = store.one("SELECT before " + sql + " ORDER BY started, rowid LIMIT 1", args)
    previous = store.one("SELECT before, after " + sql + " ORDER BY started DESC, rowid DESC LIMIT 1", args)
    state, root = store.config.state, run["root"]
    overlap = dirty_overlap(root, state, before, after, json.loads(first["before"]) if first else before)
    drift = {}
    env = object_env(root, state)
    if previous:
        prior = json.loads(previous["after"] or previous["before"])
        if not previous["after"]:
            drift["missing_previous_after"] = True
        for key in ("index", "head"):
            if before[key] != prior[key]:
                drift[key + "_changed"] = True
        if prior["tree"] != before["tree"]:
            drift["paths"] = sorted(changed_paths(root, env, prior["tree"], before["tree"]))
    if allowed_patterns and before["tree"] != after["tree"]:
        touched = changed_paths(root, env, before["tree"], after["tree"])
        exceeded = out_of_scope_paths(touched, allowed_patterns)
        if exceeded:
            drift["out_of_scope"] = exceeded
    return canonical(overlap), canonical(drift)


def write_history(store, batch):
    return store.db.execute(
        """SELECT id, root, owner, role, status, result, before, after, diff_path, overlap, drift
           FROM runs WHERE batch=? AND writable=1 AND before IS NOT NULL
           ORDER BY started, rowid""", (batch,),
    ).fetchall()


def cumulative_diff(store, rows):
    if not rows:
        raise GatewayError("批次尚无可查看的差异")
    if not rows[-1]["after"]:
        raise GatewayError("最近写回合缺少结束快照，需先结束或重新采样人工交接")
    if len(rows) == 1 and rows[0]["diff_path"]:
        return (store.config.state / rows[0]["diff_path"]).read_bytes()
    return changes(rows[-1]["root"], store.config.state, json.loads(rows[0]["before"]),
                   json.loads(rows[-1]["after"]))


def review_context(store, batch, root):
    rows = write_history(store, batch)
    if not rows:
        return ""
    if any(row["root"] != root for row in rows):
        raise GatewayError("历史快照属于不同工作树")
    patch = cumulative_diff(store, rows)
    # 沙盒内的角色不能读取 Gateway 私有目录，避免以缺页的 diff 宣告完成全量审核。
    if len(patch) > 128_000:
        raise GatewayError("累计差异超过 128 KB，请用 diff --cumulative 人工核对或拆分审核范围")
    parts = ["\n\n批次首次写入前至最近结束快照的累计 Git 差异：\n", patch.decode(errors="replace")]
    last_report = next((r for r in reversed(rows) if r["owner"] != "manual" and r["result"]), None)
    if last_report:
        parts += ["\n最近开发报告（" + last_report["status"] + "）：\n", last_report["result"]]

    manual_bytes = 0
    for row in rows:
        if row["status"] not in {"succeeded", "handed_off"}:
            parts.append(f'\n写回合 {row["id"]} 状态 {row["status"]}，累计差异含已采到的现场。')
        if row["drift"]:
            drift_data = json.loads(row["drift"])
            if drift_data.get("out_of_scope"):
                parts.append("\n本回合存在超出 allowed_paths 白名单的改动：" + canonical(drift_data["out_of_scope"]))
            other_drift = {k: v for k, v in drift_data.items() if k != "out_of_scope"}
            if other_drift:
                parts.append("\n轮间变化，来源待核实：" + canonical(other_drift))
        if row["overlap"] and json.loads(row["overlap"]):
            parts.append("\n本回合改动与批次初始脏文件重叠：" + row["overlap"])
        if row["owner"] == "manual" and row["diff_path"]:
            path = store.config.state / row["diff_path"]
            manual_bytes += path.stat().st_size
            if manual_bytes > 128_000:
                raise GatewayError("人工差异合计超过 128 KB，请人工核对各次接手记录")
            parts.append(f'\n人工接手 {row["id"]} 的独立差异：\n' + path.read_bytes().decode(errors="replace"))
    return "".join(parts)
