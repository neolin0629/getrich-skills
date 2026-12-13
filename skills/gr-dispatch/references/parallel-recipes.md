# 并行调度配方

## AGY 并行扇出

每个分支只接收核查所需、已获准使用的输入。`schema` 绑定到单个 `agent(..., schema=...)`，由子 Agent 调 `finish` 交付。将 `await agent(...)` 放在 `run_branch` 内，避免一个分支超时、漏调 `finish` 或交付不合 schema 时取消整组。模板使用 AGY `run_workflow` 提供的 `agent` 和 `parallel`。

```python
import asyncio
import json

schema = {
    "type": "object",
    "properties": {"findings": {"type": "array", "items": {"type": "string"}}},
    "required": ["findings"],
    "additionalProperties": False,
}

items = [
    {"branch": "hypothesis", "prompt": "还原假说、算子与样本外衰减。"},
    {"branch": "market", "prompt": "核对国内市场微观结构与失效条件。"},
    {"branch": "operator", "prompt": "用最小样本验证算子口径。"},
]

def summarize_error(exc):
    message = str(exc).casefold()
    if isinstance(exc, TimeoutError) or any(word in message for word in ("timeout", "timed out", "超时")):
        reason = "timeout"
    elif "schema" in message:
        reason = "schema_mismatch"
    elif "finish" in message and any(
        word in message for word in ("missing", "without", "did not", "not called", "漏调", "未调用")
    ):
        reason = "missing_finish"
    else:
        reason = "execution_failed"
    return f"{type(exc).__name__}: {reason}"


async def run_branch(item):
    # 续接时可从 item 带入此前已经验证的结果。
    results = list(item.get("results", []))
    status = "ok"
    error = None
    try:
        result = await agent(prompt=item["prompt"], schema=schema)
    except (asyncio.CancelledError, KeyboardInterrupt, PermissionError):
        raise
    except Exception as exc:
        if getattr(exc, "denied", False) or getattr(exc, "cancelled", False):
            raise
        status = "failed"
        error = summarize_error(exc)
    else:
        results.append(result)
    return {"branch": item["branch"], "status": status, "error": error, "results": results}

results = await parallel(items, run_branch)
print(json.dumps(results, ensure_ascii=False))
```

替换示例 `prompt`，明确要求各子 Agent `finish`。主会话读取 stdout 的 JSON，保留已验证结果。失败摘要只包含异常类名和固定原因分类。用户主动取消或权限拒绝原样上抛。

Claude Code / Codex 等无 `run_workflow` 的宿主优先使用可用的原生只读子 Agent 并行。若仅当前会话逐项执行，明确写「单会话顺序核查」，报告实际完成的独立通道数。

## E2 无状态只读二审

主 Agent 在标准沙盒完成准备和本地测试。给两路审查相同的批准材料、目标范围与可复现检查点，彼此独立出具结果。`prompt.txt` 写明读取目标、只读要求和输出格式（文件位置、触发条件、影响），仅纳入已获准提交给审查提供方的材料。从实际目标工作树根目录运行。`-C` 直接使用当前目录绝对路径，`projects` 的键由 Python 按 JSON 双引号字符串编码，再通过双引号变量传给 shell，保留路径中的单引号等字符。沿用 Gateway `adapter.py` 的隔离配置，`--ephemeral` 禁止持久化该次会话。

```bash
dispatch_target_root="$PWD"
dispatch_projects_key=$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1], ensure_ascii=False))' "$dispatch_target_root") &&
codex exec --ephemeral --ignore-user-config --ignore-rules --strict-config \
  --disable plugins --disable apps --disable skill_mcp_dependency_install \
  -C "$dispatch_target_root" \
  -c 'mcp_servers={}' \
  -c "projects={${dispatch_projects_key}={trust_level=\"untrusted\"}}" \
  -c 'sandbox_mode="read-only"' \
  -c 'approval_policy="never"' \
  -c 'web_search="disabled"' \
  -c 'model_reasoning_effort="high"' \
  -c 'service_tier="fast"' \
  -m gpt-6.3-astra - < prompt.txt
```

外层沙盒阻止执行或禁止提权、禁网导致模型不可用、CLI 不支持所需参数时，停止该分支并报告实际完成的独立审查通道数。仅内置 `code-review` 完成为一路。仅主会话顺序核查时为零路，标明「单会话自查」。

## 批量冗余抽卡

先按账号规则定版式和审核标准，给每个候选单独的任务 ID 与输出路径，生成到 `assets/scratch/`。高密度中文信息卡或封面用 `openai`，连续人物或淡彩插图用 `google`。人物图等参考素材须符合路由卡中的外发授权。

将下列批次保存为 `assets/prompts/batch.json`，备齐 `assets/refs/role-sheet.png`，可按需替换提示词和比例。`image`、本地 `ref` 和可选的 `promptFiles` 都相对批次文件解析。`--batchfile` 模式忽略顶层 CLI `--ref`，参考图放在各任务自己的 `ref` 数组。

```json
{
  "tasks": [
    {
      "id": "cover-1",
      "provider": "openai",
      "prompt": "中文封面，标题「波动与回撤」，大字居左，留白背景。",
      "image": "../scratch/cover-cand-1.png",
      "ref": []
    },
    {
      "id": "cover-2",
      "provider": "openai",
      "prompt": "中文封面，标题「波动与回撤」，上下分区，单一强调色。",
      "image": "../scratch/cover-cand-2.png",
      "ref": []
    },
    {
      "id": "role-1",
      "provider": "google",
      "prompt": "保留角色特征，淡彩桌面侧视，右侧留白。",
      "image": "../scratch/role-cand-1.png",
      "ref": ["../refs/role-sheet.png"]
    },
    {
      "id": "role-2",
      "provider": "google",
      "prompt": "保留角色特征，淡彩桌面俯视，上方留白。",
      "image": "../scratch/role-cand-2.png",
      "ref": ["../refs/role-sheet.png"]
    }
  ]
}
```

从内容工作区运行，将 `BAOYU_SKILL` 指向当前已安装的 `baoyu-image-gen` 目录，并按该 Skill 选择 Bun 启动方式。以下用已安装的 `bun`。

```bash
bun "$BAOYU_SKILL/scripts/main.ts" --batchfile assets/prompts/batch.json --jobs 4
```

按版式、字形、数据准确性或角色一致性核验候选，交作者选择。作者确认后才将选中的候选迁入 `assets/final/`。

## 二期按需备忘

日常默认休眠。用户显式要求录产品 Demo 或衍生视频时，先用 `DogSC` 做 macOS 原生录屏与运镜，`BaoCut` 仅用 `baocut skill install` 按需安装 Skill，通过 CLI 剪辑，常驻 MCP 保持关闭。只有需要动态金融图表片段时才加载 `remotion-dev/skills`，以核验过的数据制作片段后拼入成片。

积累 12 篇及以上已验证的深稿母本且用户显式要求组装量化课程时，先盘点母本的证据、可复现案例与适用边界。按学习目标和先修关系整理模块，标出重复内容与证据缺口，交作者确认大纲后再组装讲义和练习，用已验证的母本与算例逐节复核。
