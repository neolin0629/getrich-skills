import ast
import asyncio
import json
import re
import shlex
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / "skills/gr-dispatch"
SKILL = SKILL_DIR / "SKILL.md"
RECIPES = SKILL_DIR / "references/parallel-recipes.md"
README = ROOT / "README.md"
MARKETPLACE = ROOT / ".claude-plugin/marketplace.json"
SKILL_NAME = SKILL_DIR.name
REGISTRATION = f"./skills/{SKILL_NAME}"
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*#*\s*$")


def frontmatter(content):
    # 只接受三字段契约所需的 YAML 子集，不解析隐式类型或任意 YAML 对象。
    lines = content.split("\n")
    assert lines[0] == "---" and "---" in lines[1:]
    header = lines[1:lines.index("---", 1)]
    assert not any(ord(char) < 32 for line in header for char in line)
    fields = {}
    block = None
    block_indent = None
    for line in header:
        if block is not None:
            if not line.strip(" "):
                if block_indent is None:
                    leading_blank_indent = max(leading_blank_indent, len(line))
                fields[block] += "\n"
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent:
                if block_indent is None:
                    assert indent >= 2, "多行块须至少缩进两格"
                    block_indent = indent
                    assert leading_blank_indent <= block_indent, "多行块前导空行缩进过深"
                assert indent >= block_indent, "多行块缩进不足"
                fields[block] += line[block_indent:] + "\n"
                continue
        block = None
        if not line:
            continue
        match = re.fullmatch(r"([a-z][a-z0-9_-]*): +(.+)", line)
        assert match, "非法 frontmatter 键值或缩进"
        key, value = match.groups()
        assert key not in fields, "frontmatter 存在重复键"
        if value == "|":
            block = key
            block_indent = None
            leading_blank_indent = 0
            value = ""
        elif value.startswith('"'):
            value = json.loads(value)
        elif value.startswith("'"):
            assert re.fullmatch(r"'(?:[^']|'')*'", value), "非法单引号标量"
            value = value[1:-1].replace("''", "'")
        else:
            assert re.fullmatch(r"[\w.-]+(?: +[\w.-]+)*", value), "非法普通标量"
        fields[key] = value
    return fields


def section(path, title):
    body = []
    level = None
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        heading = HEADING.fullmatch(line)
        if level is None:
            if heading and re.fullmatch(title, heading[2]):
                level = len(heading[1])
                body.append((number, line))
        elif heading and len(heading[1]) <= level:
            break
        else:
            body.append((number, line))
    assert body, f"缺少章节 {title}"
    return body


def readme_dispatch_rows():
    listing = section(README, "Skill 一览")
    features = section(README, "各 Skill 的特点")
    details = section(README, rf"{SKILL_NAME}：.+")
    assert details[0] in features and details[0][1].startswith(f"### {SKILL_NAME}：")
    tree = section(README, "目录结构")
    list_rows = [(number, line) for number, line in listing if line.startswith(f"| `{SKILL_NAME}` |")]
    tree_rows = {"skills": [], "tests": []}
    parent = None
    for number, line in tree:
        root_entry = re.match(r"^[├└]── (\S+)/", line)
        if root_entry:
            parent = root_entry[1]
        if parent in tree_rows and re.match(rf"^│   [├└]── {SKILL_NAME}/(?:\s|$)", line):
            tree_rows[parent].append((number, line))
    return list_rows, details, tree_rows


QUOTE_PREFIX = re.compile(r"^ {0,3}>[ \t]?")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def quote_content(line, limit=None):
    depth = 0
    while depth != limit and (prefix := QUOTE_PREFIX.match(line)):
        line = line[prefix.end():]
        depth += 1
    return line, depth


def markdown_blocks(path):
    prose = []
    blocks = []
    marker = None
    quote_depth = 0
    language = ""
    code = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line, depth = quote_content(line, quote_depth if marker else None)
        fence = FENCE.fullmatch(line)
        if marker:
            assert depth == quote_depth, f"{path.name}:{number} 引用块内围栏未闭合"
            if fence and fence[1][0] == marker[0] and len(fence[1]) >= len(marker) and not fence[2].strip():
                blocks.append((language, "\n".join(code)))
                marker = None
            else:
                code.append(line)
        elif fence and (fence[1][0] == "~" or "`" not in fence[2]):
            marker, language = fence[1], fence[2].strip()
            quote_depth = depth
            code = []
        else:
            prose.append((number, line))
    assert marker is None, f"{path.name} 存在未闭合围栏"
    return prose, blocks


def heading_anchors(prose):
    anchors = set()
    for _, line in prose:
        heading = HEADING.fullmatch(line)
        if not heading:
            continue
        title = re.sub(r"!?\[([^\]]+)\]\([^)]*\)|<[^>]*>", r"\1", heading[2])
        # 星号与波浪号由 slug 过滤。下划线只在构成强调时剥离。
        title = re.sub(
            r"(`+)(.*?)\1|(?<!\w)(_+)(?=\S)(.+?)(?<=\S)\3(?!\w)",
            lambda match: match[0] if match[1] else match[4], title,
        )
        slug = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        anchor = slug
        suffix = 0
        while anchor in anchors:
            suffix += 1
            anchor = f"{slug}-{suffix}"
        anchors.add(anchor)
    return anchors


def test_frontmatter_strict_and_matches_directory():
    fields = frontmatter(SKILL.read_text(encoding="utf-8"))
    assert fields.keys() == {"name", "description", "version"}
    assert fields["name"] == SKILL_NAME == "gr-dispatch"
    assert re.fullmatch(r"\d+\.\d+\.\d+", fields["version"])
    description = fields["description"]
    chinese, separator, english = description.partition("English trigger:")
    assert re.search(r"[\u4e00-\u9fff]", chinese)
    assert separator and re.search(r"[A-Za-z]{3,}", english)

    assert frontmatter("---\ndescription: |\n    \n    一行\n      缩进内容\n    English trigger: review.\n---\n") == {
        "description": "\n一行\n  缩进内容\nEnglish trigger: review.\n",
    }
    with pytest.raises(AssertionError, match="多行块前导空行缩进过深"):
        frontmatter("---\ndescription: |\n    \n  text\n---\n")
    with pytest.raises(AssertionError, match="多行块缩进不足"):
        frontmatter("---\ndescription: |\n    一行\n  English trigger: review.\n---\n")


def test_registered_once_in_marketplace_and_readme_sections():
    manifest = json.loads(MARKETPLACE.read_text(encoding="utf-8"))
    plugins = [plugin for plugin in manifest["plugins"] if plugin["name"] == "getrich-skills"]
    assert len(plugins) == 1
    assert plugins[0]["skills"].count(REGISTRATION) == 1

    list_rows, details, tree_rows = readme_dispatch_rows()
    assert len(list_rows) == 1
    assert any(line.strip() for _, line in details[1:])
    assert list(map(len, tree_rows.values())) == [1, 1]


def link_destinations(prose):
    destinations = re.compile(
        r"(?:\]\(\s*|^ {0,3}\[[^\]]+\]:\s*)(?:<([^>]+)>|([^\s)]+))"
    )
    for index, (number, line) in enumerate(prose):
        line = re.sub(r"(`+)(?:(?!\1).)*\1", "", line)
        if re.fullmatch(r" {0,3}\[[^\]]+\]:[ \t]*", line) and index + 1 < len(prose):
            next_number, target = prose[index + 1]
            if next_number == number + 1:
                line += " " + target.lstrip()
        for match in destinations.finditer(line):
            yield number, match[1] or match[2]


def test_fences_and_in_closure_links_with_anchors(tmp_path):
    example = tmp_path / "example.md"
    example.write_text(
        "## **独立** _审查_ ~~流程~~ data_feed `_id_`\n\n"
        "> > ```md\n> > [ignore]:\n> >   ../missing.md\n> > ```\n\n"
        "[使用][ref]\n\n[ref]:\n  target.md#独立-审查-流程-data_feed-_id_\n",
        encoding="utf-8",
    )
    prose, quoted_blocks = markdown_blocks(example)
    assert quoted_blocks == [("md", "[ignore]:\n  ../missing.md")]
    assert heading_anchors(prose) == {"独立-审查-流程-data_feed-_id_"}
    assert list(link_destinations(prose)) == [(10, "target.md#独立-审查-流程-data_feed-_id_")]

    prose_by_file = {path: markdown_blocks(path)[0] for path in SKILL_DIR.rglob("*.md")}
    checked = set()
    for path, prose in prose_by_file.items():
        for number, destination in link_destinations(prose):
            link = urlsplit(destination)
            if link.scheme in {"http", "https"}:
                continue
            location = f"{path.relative_to(ROOT)}:{number}"
            relative = Path(unquote(link.path))
            assert not (link.scheme or link.netloc or relative.is_absolute()), location
            target = (path.parent / relative).resolve() if link.path else path.resolve()
            assert target.is_relative_to(SKILL_DIR) and target.exists(), location
            if link.fragment:
                assert target in prose_by_file, location
                assert unquote(link.fragment) in heading_anchors(prose_by_file[target]), location
            checked.add(target)
    assert RECIPES in checked, "入口必须链接到并行配方"


def test_workflows_triggers_gates_and_recipes(capsys, tmp_path):
    requirements = {
        "E1": ("公开 API", "show-spec", "approve", "get_batch", "才派 `implementer`"),
        "E2": ("单模块", "完整隔离", "停止该分支", "实际完成的独立审查通道数"),
        "R1": ("因子", "用户确认口径后", "`E1` 代码批准不放行交易", "模拟盘", "小资金实盘", "单独明确授权"),
        "R2": ("论文 PDF", "用户明确批准路径与双链清单后", "才写入正式目录"),
        "C1": ("策略深度文章", "作者明确选定核心投资判断与主切口", "assets/final/"),
        "C2": ("产品开发连载", "待补真实素材清单", "作者补齐后", "路由确认不代替选图与发布确认"),
    }
    headings = re.findall(r"^### ([ERC][12]) ", SKILL.read_text(encoding="utf-8"), re.MULTILINE)
    assert headings == list(requirements)
    for workflow, (trigger, *release) in requirements.items():
        body = section(SKILL, rf"{workflow} .+")
        trigger_line = next(line for _, line in body if line.startswith("- **触发条件**"))
        gate_line = next(line for _, line in body if line.startswith("- **硬停顿与放行**"))
        assert trigger in trigger_line, workflow
        assert all(action in gate_line for action in release), workflow
        assert any(line.startswith("- **执行链路**") for _, line in body), workflow

    route = section(SKILL, "入口与 3 行路由卡")
    card = [line for _, line in route if re.match(r"^[1-3]\. ", line)]
    assert [line[0] for line in card] == list("123")
    assert "外发材料/用途/外部提供方" in card[2] and "放行条件" in card[2]
    explicit_route = next(line for _, line in route if "口令直接指定候选入口" in line)
    assert "实际落笔前仍须核查 `E1` 的高风险条件" in explicit_route
    assert "即便指定 `E2`，命中也立即停下" in explicit_route
    assert "待用户升级到 `E1` 或对具体风险明确豁免" in explicit_route
    external_sharing = next(line for _, line in route if line.startswith("私人日志"))
    assert "未公开报告、持仓数据、人物参考图" in external_sharing
    assert "须经用户明确授权所披露的材料、用途和提供方后才外发" in external_sharing
    assert "未授权时用已获准的公开或脱敏材料，或停在本地草案" in external_sharing
    common_checks = section(SKILL, "C1 与 C2 共用检查")
    handwritten = next(line for _, line in common_checks if "本人手写或写作方式不明" in line)
    assert "仅明确为非本人手写稿（Agent 起草）时跑 `gr-content-ai-avoid`" in handwritten
    assert "本人手写或写作方式不明时只跳过 AI 味检查" in handwritten
    assert "排版照常按请求选 `gr-chinese-typography-rules`" in handwritten
    assert "平台风险用 `dbs-content-risk-check`" in handwritten
    team = "\n".join(line for _, line in section(SKILL, "三人协作接口"))
    assert all(role in team for role in ("AI 产品经理", "量化研发", "投资与架构负责人"))
    guardrails = "\n".join(line for _, line in section(SKILL, "护栏资产迭代"))
    assert all(asset in guardrails for asset in ("quant-guardrails", "getrich-skills", "AGENTS.md"))

    _, blocks = markdown_blocks(RECIPES)
    agy = next(code for language, code in blocks if language == "python")
    check_agy_fanout(agy, capsys)
    review = next(code for language, code in blocks if language == "bash" and "codex exec " in code)
    check_codex_review_command(review, tmp_path)

    batch = json.loads(next(code for language, code in blocks if language == "json"))
    tasks = batch["tasks"]
    assert len(tasks) >= 2
    assert len({task["id"] for task in tasks if task["id"]}) == len(tasks)
    assert len({task["image"] for task in tasks}) == len(tasks)
    assert {task["provider"] for task in tasks} == {"openai", "google"}
    for task in tasks:
        assert task.get("prompt") or task.get("promptFiles")
        assert re.fullmatch(r"\.\./scratch/[^/]+\.png", task["image"])
        assert isinstance(task["ref"], list)
        assert all(re.fullmatch(r"\.\./refs/[^/]+", ref) for ref in task["ref"])
    assert any(task["ref"] for task in tasks if task["provider"] == "google")
    batch_command = next(code for language, code in blocks if "--batchfile" in code)
    args = shlex.split(batch_command)
    assert args[-4:] == ["--batchfile", "assets/prompts/batch.json", "--jobs", "4"]
    assert "--ref" not in args


def check_agy_fanout(source, capsys):
    class WorkflowError(Exception):
        pass

    path = "/work/Example Research/report.md"
    refresh_key, secret_key = "refresh" + "_token", "client" + "_secret"
    refresh_value, secret_value = "synthetic-refresh", "synthetic-secret"
    private_details = f"{path} {refresh_key}={refresh_value} {secret_key}={secret_value}"
    failure = WorkflowError(f"漏调 finish，{private_details}")

    async def agent(*, prompt, schema):
        assert schema["required"] == ["findings"]
        if "微观结构" in prompt:
            raise failure
        return {"findings": [f"已核验：{prompt}"]}

    async def parallel(items, handler):
        for item in items:
            if item["branch"] == "market":
                item["results"] = [{"findings": ["checkpoint"]}]
        return await asyncio.gather(*(handler(item) for item in items))

    compiled = compile(source, "<run_workflow 配方>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    def run():
        asyncio.run(eval(compiled, {"agent": agent, "parallel": parallel}))

    run()
    output = capsys.readouterr().out
    assert "已核验" in output
    results = {item["branch"]: item for item in json.loads(output)}
    assert results["market"]["status"] == "failed"
    assert results["market"]["error"] == "WorkflowError: missing_finish"
    assert all(raw not in output for raw in (path, refresh_key, secret_key, refresh_value, secret_value))
    assert results["market"]["results"] == [{"findings": ["checkpoint"]}]
    for branch, prompt in (
        ("hypothesis", "还原假说、算子与样本外衰减。"),
        ("operator", "用最小样本验证算子口径。"),
    ):
        assert results[branch]["status"] == "ok"
        assert results[branch]["results"] == [{"findings": [f"已核验：{prompt}"]}]

    for failure, expected in (
        (TimeoutError(private_details), "TimeoutError: timeout"),
        (WorkflowError(f"finish result does not match schema: {private_details}"), "WorkflowError: schema_mismatch"),
        (WorkflowError(private_details), "WorkflowError: execution_failed"),
    ):
        run()
        output = capsys.readouterr().out
        failed = next(item for item in json.loads(output) if item["branch"] == "market")
        assert failed["error"] == expected
        assert all(raw not in output for raw in (path, refresh_key, secret_key, refresh_value, secret_value))

    denied = WorkflowError("denied")
    denied.denied = True
    cancelled = WorkflowError("cancelled")
    cancelled.cancelled = True
    for failure in (denied, cancelled, asyncio.CancelledError(), PermissionError("denied")):
        with pytest.raises(type(failure)) as raised:
            run()
        assert raised.value is failure
        assert not capsys.readouterr().out


def check_codex_review_command(command, tmp_path):
    worktree = tmp_path.resolve() / "O'Brien \"策略\" $review \\ round"
    worktree.mkdir()
    (worktree / "prompt.txt").write_text("离线验证", encoding="utf-8")
    # 仅记录 shell 实际传入的参数，不启动 Codex。
    fake_codex = r"""codex() { printf '%s\0' "$@"; }"""
    completed = subprocess.run(
        ["bash", "-c", f"{fake_codex}\n{command}"],
        cwd=worktree, capture_output=True, check=True,
    )
    argv = completed.stdout.decode("utf-8").removesuffix("\0").split("\0")
    assert argv == [
        "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--strict-config",
        "--disable", "plugins", "--disable", "apps", "--disable", "skill_mcp_dependency_install",
        "-C", str(worktree),
        "-c", "mcp_servers={}",
        "-c", "projects={" + json.dumps(str(worktree), ensure_ascii=False) + '={trust_level="untrusted"}}',
        "-c", 'sandbox_mode="read-only"',
        "-c", 'approval_policy="never"',
        "-c", 'web_search="disabled"',
        "-c", 'model_reasoning_effort="high"',
        "-c", 'service_tier="fast"',
        "-m", "gpt-6.3-astra", "-",
    ]
    assert tomllib.loads(argv[argv.index("mcp_servers={}") + 2]) == {
        "projects": {str(worktree): {"trust_level": "untrusted"}},
    }


def test_no_private_paths_or_sensitive_leaks_in_batch_scope():
    mounts = ("Vol" + "umes", "Us" + "ers", "ho" + "me", "mn" + "t", "me" + "dia")
    token_prefixes = ("s" + "k-", "gh" + "p_", "gith" + "ub_pat_", "xo" + "xb-", "AI" + "za", "AK" + "IA")
    credential_labels = ("api" + "[_ -]?key", "access" + "[_ -]?token", "secret", "pass" + "word")
    credential = "|".join(credential_labels)
    account = "本账" + "户"
    patterns = {
        "私人挂载路径": r"(?:/" + "|/".join(mounts) + r")/|\b[A-Z]:[\\/]" + mounts[1] + r"[\\/]",
        "凭据": r"\b(?:" + "|".join(token_prefixes) + r")[\w-]{16,}\b"
        + r"|-----BEGIN (?:[A-Z0-9 ]+ )?" + "PRI" + "VATE KEY-----"
        + rf"""|\b(?:{credential})["']?\s*[:=]\s*["']?[a-z0-9_./+=-]{{16,}}\b""",
        "私人财务数值": rf"(?:个人|私人|{account})(?:\s*(?:今年|本月|年内|累计|净|的))*"
        r"\s*(?:持仓|收益率?|盈亏|本金)\s*(?:[:：=]|约为|达到|为|约|是|达)?\s*[￥¥$+−-]?\s*\d",
        "公司登记名称": r"[\u4e00-\u9fff]{2,24}(?:(?:股份)?有限公司|有限(?:责任公司|合伙))",
    }
    rules = {label: re.compile(pattern, re.IGNORECASE) for label, pattern in patterns.items()}
    samples = {
        "私人挂载路径": "/" + mounts[1] + "/example/work",
        "凭据": json.dumps({"api" + "_key": "synthetic" + "0" * 16}),
        "私人财务数值": account + "今年累计收益约为 " + str(12.34) + "%",
        "公司登记名称": "示例测试" + "有限公司",
    }
    for label, sample in samples.items():
        assert rules[label].search(sample), label
    assert rules["公司登记名称"].fullmatch(samples["公司登记名称"])

    scoped = [README, MARKETPLACE] + [
        path for directory in (SKILL_DIR, Path(__file__).parent) for path in directory.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    hits = [
        f"{path.relative_to(ROOT)}:{number} {label}"
        for path in scoped
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
        for label, rule in rules.items()
        if rule.search(line)
    ]
    if hits:
        pytest.fail("\n".join(hits), pytrace=False)
