import json

from .adapter import changed_paths, changes, dirty_overlap, object_env
from .config import GatewayError, canonical


def write_metadata(store, run, before, after):
    """将原始脏文件重叠与相邻写回合间的变化分开记录。"""
    sql = "FROM runs WHERE batch=? AND id!=? AND writable=1 AND before IS NOT NULL"
    args = (run["batch"], run["id"])
    first = store.one("SELECT before " + sql + " ORDER BY started, rowid LIMIT 1", args)
    previous = store.one("SELECT before, after " + sql + " ORDER BY started DESC, rowid DESC LIMIT 1", args)
    state, root = store.config.state, run["root"]
    overlap = dirty_overlap(root, state, before, after, json.loads(first["before"]) if first else before)
    drift = {}
    if previous:
        prior = json.loads(previous["after"] or previous["before"])
        if not previous["after"]:
            drift["missing_previous_after"] = True
        for key in ("index", "head"):
            if before[key] != prior[key]:
                drift[key + "_changed"] = True
        if prior["tree"] != before["tree"]:
            env = object_env(root, state)
            drift["paths"] = sorted(changed_paths(root, env, prior["tree"], before["tree"]))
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
        if row["drift"] and json.loads(row["drift"]):
            parts.append("\n轮间变化，来源待核实：" + row["drift"])
        if row["overlap"] and json.loads(row["overlap"]):
            parts.append("\n本回合改动与批次初始脏文件重叠：" + row["overlap"])
        if row["owner"] == "manual" and row["diff_path"]:
            path = store.config.state / row["diff_path"]
            manual_bytes += path.stat().st_size
            if manual_bytes > 128_000:
                raise GatewayError("人工差异合计超过 128 KB，请人工核对各次接手记录")
            parts.append(f'\n人工接手 {row["id"]} 的独立差异：\n' + path.read_bytes().decode(errors="replace"))
    return "".join(parts)
