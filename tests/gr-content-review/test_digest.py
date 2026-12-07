from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
DIGEST = ROOT / "skills" / "gr-content-review" / "scripts" / "digest.py"


def run_digest(
    *args: str,
    stdin_text: str | None = None,
    env_override: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess, dict]:
    env = os.environ.copy()
    env.pop("GR_DIGEST_DIR", None)
    env.pop("GR_CONTENT_REVIEW_CONFIG", None)
    if env_override:
        env.update(env_override)
    proc = subprocess.run(
        [sys.executable, str(DIGEST), *args, "--json"],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    payload = json.loads(proc.stdout)
    return proc, payload


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    digest_dir = tmp_path / "digest"
    proc, data = run_digest("init", "--dir", str(digest_dir))
    assert proc.returncode == 0
    assert data["ok"] is True
    return digest_dir


def test_config_set_dir_and_priority(tmp_path: Path):
    cfg = tmp_path / "cfg" / "config.json"
    dir_from_cfg = tmp_path / "vault-cfg"
    dir_from_env = tmp_path / "vault-env"

    proc, data = run_digest("config", "set-dir", str(dir_from_cfg), "--config", str(cfg))
    assert proc.returncode == 0
    assert Path(data["digest_dir"]) == dir_from_cfg.resolve()

    proc, show = run_digest("config", "show", "--config", str(cfg))
    assert proc.returncode == 0
    assert show["source"] == "config"
    assert show["initialized"] is False
    assert Path(show["digest_dir"]) == dir_from_cfg.resolve()

    # Env overrides config
    proc, show_env = run_digest(
        "config", "show", "--config", str(cfg), env_override={"GR_DIGEST_DIR": str(dir_from_env)}
    )
    assert proc.returncode == 0
    assert show_env["source"] == "env"
    assert Path(show_env["digest_dir"]) == dir_from_env.resolve()

    # Init picks up config path when --dir omitted
    proc, init_data = run_digest("init", "--config", str(cfg))
    assert proc.returncode == 0
    assert init_data["dir_source"] == "config"
    assert (dir_from_cfg / "entries").is_dir()
    assert (dir_from_cfg / "INDEX.md").is_file()

    proc, show_after = run_digest("config", "show", "--config", str(cfg))
    assert show_after["initialized"] is True


def test_init_protects_existing_user_index_and_readme(tmp_path: Path):
    # Case 1: existing hand-written INDEX.md must never be overwritten or leave partial files
    user_vault = tmp_path / "obsidian-vault"
    user_vault.mkdir()
    handwritten_index = user_vault / "INDEX.md"
    handwritten_index.write_text("# 我的 Obsidian 首页索引\n\n- [[日记]]\n", encoding="utf-8")

    proc, err = run_digest("init", "--dir", str(user_vault))
    assert proc.returncode == 2
    assert err["ok"] is False
    assert err["conflict"] == "unmanaged_index"
    assert handwritten_index.read_text(encoding="utf-8") == "# 我的 Obsidian 首页索引\n\n- [[日记]]\n"
    assert not (user_vault / "entries").exists()
    assert not (user_vault / ".digest.lock").exists()

    # Case 2: managed init preserves custom README unless managed marker is present
    digest_dir = tmp_path / "digest"
    proc, data = run_digest("init", "--dir", str(digest_dir))
    assert proc.returncode == 0
    assert data["created_readme"] is True

    readme = digest_dir / "README.md"
    readme.write_text("# 我的自定义说明\n", encoding="utf-8")

    proc, data2 = run_digest("init", "--dir", str(digest_dir))
    assert proc.returncode == 0
    assert data2["created_readme"] is False
    assert readme.read_text(encoding="utf-8") == "# 我的自定义说明\n"

    # Even --force refuses to overwrite a non-managed README
    proc, err_readme = run_digest("init", "--dir", str(digest_dir), "--force")
    assert proc.returncode == 2
    assert err_readme["conflict"] == "unmanaged_readme"
    assert readme.read_text(encoding="utf-8") == "# 我的自定义说明\n"


def test_add_get_roundtrip_multiline_and_special_chars(vault: Path):
    text = '概念不清时：论证越流畅，结论越危险。\n\n比如把 #标签 与 "引用" 混为一谈。'
    proc, added = run_digest(
        "add",
        "--dir", str(vault),
        "--text-file", "-",
        "--kind", "concept",
        "--attribution", "self",
        "--source-title", "审稿笔记: 概念边界",
        "--source-ref", "drafts/concept-notes.md",
        "--tags", "写作, 审稿",
        "--concepts", "概念漂移,逻辑边界",
        "--scenarios", "开头立论,结尾收束",
        "--why", "提醒自己先界定概念再推进论证",
        "--date", "2026-12-07",
        stdin_text=text,
    )
    assert proc.returncode == 0
    entry = added["entry"]
    assert entry["id"] == "dq-20261207-001"
    assert entry["kind"] == "concept"
    assert entry["author"] == "本人"
    assert entry["tags"] == ["写作", "审稿"]
    assert entry["concepts"] == ["概念漂移", "逻辑边界"]

    proc, fetched = run_digest("get", entry["id"], "--dir", str(vault))
    assert proc.returncode == 0
    got = fetched["entry"]
    assert got["text"] == text
    assert got["source_title"] == "审稿笔记: 概念边界"
    assert got["why"] == "提醒自己先界定概念再推进论证"
    assert got["reuse_count"] == 0

    index_text = (vault / "INDEX.md").read_text(encoding="utf-8")
    assert "dq-20261207-001" in index_text
    assert "概念" in index_text


def test_external_attribution_requires_author_and_traceable_source(vault: Path):
    for bad_author in ("", "本人", "self", "我"):
        args = [
            "add",
            "--dir", str(vault),
            "--text", "工具决定上限，习惯决定下限。",
            "--attribution", "external",
            "--source-title", "外部访谈",
        ]
        if bad_author:
            args.extend(["--author", bad_author])
        proc, payload = run_digest(*args)
        assert proc.returncode == 2
        assert payload["ok"] is False

    # Missing both source-title and source-ref rejected
    proc, no_source = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "工具决定上限，习惯决定下限。",
        "--attribution", "external",
        "--author", "张三",
    )
    assert proc.returncode == 2
    assert no_source["ok"] is False

    # Valid with author + source-title
    proc, ok = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "工具决定上限，习惯决定下限。",
        "--attribution", "external",
        "--author", "张三",
        "--source-title", "外部访谈",
        "--date", "2026-12-07",
    )
    assert proc.returncode == 0
    assert ok["entry"]["attribution"] == "external"
    assert ok["entry"]["author"] == "张三"


def test_missing_attribution_marked_unverified_and_paused_from_search(vault: Path):
    card = vault / "entries" / "dq-20261207-001.md"
    card.write_text(
        "---\n"
        "id: dq-20261207-001\n"
        "kind: quote\n"
        "tags:\n"
        "- 写作\n"
        "created_at: 2026-12-07\n"
        "reuse_count: 0\n"
        "last_used_at: \"\"\n"
        "---\n\n"
        "> 一条删掉了归属字段的手工卡片。\n",
        encoding="utf-8",
    )
    proc, fetched = run_digest("get", "dq-20261207-001", "--dir", str(vault))
    assert proc.returncode == 0
    assert fetched["entry"]["attribution"] == "unverified"
    assert fetched["entry"]["attribution_valid"] is False
    assert fetched["entry"]["tags"] == ["写作"]

    proc, searched = run_digest("search", "--dir", str(vault), "--tags", "写作", "--today", "2026-12-07")
    assert proc.returncode == 0
    assert searched["results"] == []
    assert len(searched["skipped_unverified"]) == 1
    assert searched["skipped_unverified"][0]["id"] == "dq-20261207-001"


def test_mark_used_preserves_obsidian_manual_edits(vault: Path):
    card = vault / "entries" / "dq-20261207-001.md"
    card.write_text(
        "---\n"
        "id: dq-20261207-001\n"
        "kind: quote\n"
        "attribution: self\n"
        "author: 本人\n"
        "aliases:\n"
        "- 审稿核心句\n"
        "tags:\n"
        "- 写作\n"
        "- 审稿\n"
        "created_at: 2026-12-07\n"
        "reuse_count: 0\n"
        "last_used_at: \"\"\n"
        "---\n\n"
        "> 好文章只打透一个判断。\n\n"
        "## 我的批注\n\n"
        "这是我在 Obsidian 里手工补充的思考，绝不能被脚本删掉。\n",
        encoding="utf-8",
    )

    proc, used = run_digest(
        "mark-used",
        "dq-20261207-001",
        "--dir", str(vault),
        "--target", "drafts/new-post.md",
        "--note", "用于开头立论",
        "--date", "2026-12-07",
    )
    assert proc.returncode == 0
    assert used["entry"]["reuse_count"] == 1
    assert used["entry"]["tags"] == ["写作", "审稿"]

    raw_after = card.read_text(encoding="utf-8")
    assert "aliases:\n- 审稿核心句\n" in raw_after
    assert "## 我的批注\n\n这是我在 Obsidian 里手工补充的思考，绝不能被脚本删掉。" in raw_after
    assert "- 2026-12-07 | drafts/new-post.md | 用于开头立论" in raw_after


def test_exact_near_duplicate_and_semantic_operators(vault: Path):
    proc, first = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "好文章不是观点越多越好，而是只把一个判断打透。",
        "--date", "2026-12-07",
    )
    assert proc.returncode == 0
    first_id = first["entry"]["id"]

    # Exact duplicate ignoring punctuation and whitespace
    proc, dup = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "好文章不是观点越多越好, 而是只把一个判断打透！",
        "--date", "2026-12-07",
    )
    assert proc.returncode == 1
    assert dup["duplicate_type"] == "exact"
    assert dup["existing_id"] == first_id

    # Near duplicate blocked by default
    proc, near = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "好文章不是观点越多越好，而是把一个核心判断打透。",
        "--date", "2026-12-07",
    )
    assert proc.returncode == 1
    assert near["duplicate_type"] == "near"
    assert near["matches"][0]["id"] == first_id

    # Explicitly allowed with --allow-near-dup
    proc, allowed = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "好文章不是观点越多越好，而是把一个核心判断打透。",
        "--date", "2026-12-07",
        "--allow-near-dup",
    )
    assert proc.returncode == 0
    assert allowed["entry"]["id"] == "dq-20261207-002"
    assert len(allowed["near_duplicates_ignored"]) == 1

    # Opposite comparison statements must NOT collide in exact or near dedup
    proc, pos = run_digest("add", "--dir", str(vault), "--text", "收益 > 0", "--kind", "concept", "--date", "2026-12-07")
    assert proc.returncode == 0
    proc, neg = run_digest("add", "--dir", str(vault), "--text", "收益 < 0", "--kind", "concept", "--date", "2026-12-07")
    assert proc.returncode == 0
    assert pos["entry"]["fingerprint"] != neg["entry"]["fingerprint"]

    # Live fingerprint recomputed after manual body edit (stale frontmatter fingerprint doesn't lock old text)
    pos_path = Path(pos["entry"]["path"])
    pos_path.write_text(pos_path.read_text(encoding="utf-8").replace("> 收益 > 0", "> 长期胜率 > 50%"), encoding="utf-8")
    proc, readded = run_digest("add", "--dir", str(vault), "--text", "收益 > 0", "--kind", "concept", "--date", "2026-12-07")
    assert proc.returncode == 0


def test_search_mark_used_warnings_and_pipe_target_exclusion(vault: Path):
    _, e1 = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "复利的前提不是时间长，而是中间不能发生清零式回撤。",
        "--attribution", "self",
        "--source-title", "投资复利旧稿",
        "--tags", "投资,风险",
        "--concepts", "复利,回撤",
        "--scenarios", "结尾收束",
        "--date", "2026-11-01",
    )
    _, e2 = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "真正拖慢写作的往往不是没素材，而是没想清这篇只回答哪一个问题。",
        "--attribution", "external",
        "--author", "李四",
        "--source-title", "写作对谈",
        "--tags", "写作,选题",
        "--concepts", "核心被稀释",
        "--scenarios", "开头立论",
        "--date", "2026-11-02",
    )
    id1 = e1["entry"]["id"]
    id2 = e2["entry"]["id"]

    # Chinese unspaced sentence query hits via 2-gram + concept
    proc, res = run_digest(
        "search",
        "--dir", str(vault),
        "--query", "长期复利投资里最怕清零式回撤",
        "--today", "2026-12-07",
    )
    assert proc.returncode == 0
    assert res["results"][0]["entry"]["id"] == id1

    # External quote includes citation note with author & source
    proc, res_ext = run_digest(
        "search",
        "--dir", str(vault),
        "--concepts", "核心被稀释",
        "--today", "2026-12-07",
    )
    assert proc.returncode == 0
    assert res_ext["results"][0]["entry"]["id"] == id2
    assert "李四" in res_ext["results"][0]["citation_note"]
    assert "写作对谈" in res_ext["results"][0]["citation_note"]

    # Mark e1 used 3 times, including a title containing ASCII `|`
    for date_str, target in [
        ("2026-11-10", "稿件A"),
        ("2026-11-20", "稿件B | 修订版"),
        ("2026-12-02", "稿件C"),
    ]:
        proc, used = run_digest(
            "mark-used",
            id1,
            "--dir", str(vault),
            "--target", target,
            "--note", "用于结尾 | 定调",
            "--date", date_str,
        )
        assert proc.returncode == 0
    assert used["entry"]["reuse_count"] == 3
    assert used["entry"]["last_used_at"] == "2026-12-02"
    # Original ASCII pipe preserved in display text and note
    assert used["entry"]["reuse_records"][1]["target"] == "稿件B | 修订版"
    assert used["entry"]["reuse_records"][1]["note"] == "用于结尾 | 定调"

    # Warnings triggered for cooldown and high reuse
    proc, res_warn = run_digest(
        "search",
        "--dir", str(vault),
        "--concepts", "复利",
        "--today", "2026-12-07",
        "--cooldown-days", "30",
    )
    assert proc.returncode == 0
    warnings = res_warn["results"][0]["warnings"]
    assert any("近期已复用（5 天前）" in w for w in warnings)
    assert any("高频复用（已用 3 次）" in w for w in warnings)

    # Exclude pipe-containing target using original ASCII pipe title
    proc, excl_pipe = run_digest(
        "search",
        "--dir", str(vault),
        "--concepts", "复利",
        "--exclude-target", "稿件B | 修订版",
        "--today", "2026-12-07",
    )
    assert proc.returncode == 0
    assert excl_pipe["results"] == []

    # Exclude same-source draft
    proc, excl_source = run_digest(
        "search",
        "--dir", str(vault),
        "--concepts", "复利",
        "--exclude-target", "投资复利旧稿",
        "--today", "2026-12-07",
    )
    assert proc.returncode == 0
    assert excl_source["results"] == []


def test_concurrent_add_and_mark_used_do_not_lose_updates(vault: Path):
    distinct_quotes = [
        "定价权来自不可替代，而不是成本比对手低一点。",
        "复盘如果不落到下一次动作清单，就只是自我安慰。",
        "写长文最难的不是扩写，而是敢删掉与主线无关的聪明话。",
        "流动性枯竭时，所有看起来分散的资产会同时下跌。",
        "组织规模扩大后，沟通成本增长速度永远快于产出增长。",
        "好工具应当隐藏机械细节，把判断留给人而不是替人做决定。",
    ]

    def add_one(quote: str) -> tuple[int, dict]:
        proc, data = run_digest(
            "add",
            "--dir", str(vault),
            "--text", quote,
            "--date", "2026-12-07",
        )
        return proc.returncode, data

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(add_one, distinct_quotes))

    assert all(code == 0 for code, _ in results), results
    ids = [data["entry"]["id"] for _, data in results]
    assert len(set(ids)) == 6

    target_id = ids[0]

    def mark_one(idx: int) -> int:
        proc, _ = run_digest(
            "mark-used",
            target_id,
            "--dir", str(vault),
            "--target", f"drafts/concurrent-{idx}.md",
            "--date", "2026-12-07",
        )
        return proc.returncode

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        codes = list(pool.map(mark_one, range(1, 6)))

    assert all(c == 0 for c in codes)
    proc, fetched = run_digest("get", target_id, "--dir", str(vault))
    assert proc.returncode == 0
    assert fetched["entry"]["reuse_count"] == 5
    assert len(fetched["entry"]["reuse_records"]) == 5


def test_index_failure_after_card_write_reports_recovery(vault: Path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("digest_mod", DIGEST)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    monkeypatch.setitem(sys.modules, "digest_mod", mod)
    spec.loader.exec_module(mod)

    def boom(*_args, **_kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(mod, "write_index", boom)
    args = mod.build_parser().parse_args(
        ["add", "--dir", str(vault), "--text", "索引失败恢复测试专用句子。", "--date", "2026-12-07"]
    )
    with pytest.raises(mod.DigestError) as exc_info:
        mod.cmd_add(args)
    assert exc_info.value.code == 2
    assert exc_info.value.payload["completed_steps"] == ["entry_written"]
    assert exc_info.value.payload["recovery"] == "rebuild-index"
    assert Path(exc_info.value.payload["entry_path"]).is_file()


def test_renamed_card_and_symlink_escape_guards(tmp_path: Path, vault: Path):
    proc, added = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "重命名后依然能按 ID 找回卡片。",
        "--date", "2026-12-07",
    )
    assert proc.returncode == 0
    entry_id = added["entry"]["id"]
    orig_path = Path(added["entry"]["path"])
    renamed_path = vault / "entries" / "我的重命名卡片.md"
    orig_path.rename(renamed_path)

    proc, rebuilt = run_digest("rebuild-index", "--dir", str(vault))
    assert proc.returncode == 0
    assert len(rebuilt["id_filename_mismatches"]) == 1
    index_text = (vault / "INDEX.md").read_text(encoding="utf-8")
    assert f"[{entry_id}](entries/我的重命名卡片.md)" in index_text

    proc, fetched = run_digest("get", entry_id, "--dir", str(vault))
    assert proc.returncode == 0
    assert fetched["entry"]["id_filename_mismatch"] is True

    proc, used = run_digest("mark-used", entry_id, "--dir", str(vault), "--target", "drafts/a.md", "--date", "2026-12-07")
    assert proc.returncode == 0
    assert used["entry"]["reuse_count"] == 1

    # Symlink escape for entries/ directory must be rejected
    outside = tmp_path / "outside-entries"
    outside.mkdir()
    bad_vault = tmp_path / "symlink-vault"
    bad_vault.mkdir()
    (bad_vault / "entries").symlink_to(outside)
    proc, err = run_digest("stats", "--dir", str(bad_vault))
    assert proc.returncode == 2
    assert err["ok"] is False


def test_list_stats_and_rebuild_index(vault: Path):
    run_digest(
        "add",
        "--dir", str(vault),
        "--text", "先界定范围，再给判断。",
        "--tags", "审稿,写作",
        "--concepts", "边界",
        "--date", "2026-12-05",
    )
    run_digest(
        "add",
        "--dir", str(vault),
        "--text", "没有反例边界的结论，只是口号。",
        "--kind", "excerpt",
        "--attribution", "external",
        "--author", "王五",
        "--source-title", "评论合集",
        "--tags", "审稿",
        "--date", "2026-12-06",
    )

    proc, listed = run_digest("list", "--dir", str(vault), "--tag", "审稿", "--kind", "excerpt")
    assert proc.returncode == 0
    assert listed["count"] == 1
    assert listed["entries"][0]["author"] == "王五"

    proc, stats = run_digest("stats", "--dir", str(vault))
    assert proc.returncode == 0
    assert stats["entry_count"] == 2
    assert stats["by_kind"] == {"quote": 1, "excerpt": 1, "concept": 0}
    assert stats["by_attribution"] == {"self": 1, "external": 1, "unverified": 0}
    assert stats["top_tags"][0] == {"tag": "审稿", "count": 2}

    # Managed INDEX.md can be rebuilt cleanly from entries/*.md
    (vault / "INDEX.md").write_text("<!-- gr-content-review:digest-index -->\nstale\n", encoding="utf-8")
    proc, rebuilt = run_digest("rebuild-index", "--dir", str(vault))
    assert proc.returncode == 0
    assert rebuilt["entry_count"] == 2
    idx = (vault / "INDEX.md").read_text(encoding="utf-8")
    assert "条目总数：2" in idx
    assert "王五" in idx


def test_error_exit_codes_and_json_contract(tmp_path: Path, vault: Path):
    empty_cfg = tmp_path / "missing-config.json"
    proc, _ = run_digest("stats", "--config", str(empty_cfg))
    assert proc.returncode == 2

    uninit = tmp_path / "not-initialized"
    proc, _ = run_digest("stats", "--dir", str(uninit))
    assert proc.returncode == 2

    # Path traversal ID rejected
    proc, _ = run_digest("get", "../README", "--dir", str(vault))
    assert proc.returncode == 2

    # Unknown ID rejected
    proc, _ = run_digest("get", "dq-20261207-999", "--dir", str(vault))
    assert proc.returncode == 2

    # Invalid date rejected
    proc, _ = run_digest("add", "--dir", str(vault), "--text", "测试", "--date", "2026/12/07")
    assert proc.returncode == 2

    # Empty text rejected
    proc, _ = run_digest("add", "--dir", str(vault), "--text", "   ")
    assert proc.returncode == 2

    # Corrupt UTF-8 card returns structured JSON error with path (no raw traceback)
    bad_card = vault / "entries" / "dq-20261207-777.md"
    bad_card.write_bytes(b"\xff\xfe\x00\x00invalid-utf8")
    proc, bad_err = run_digest("stats", "--dir", str(vault))
    assert proc.returncode == 2
    assert bad_err["ok"] is False
    assert str(bad_card) in bad_err.get("path", "") or str(bad_card) in bad_err["error"]


def test_init_force_refuses_unmanaged_readme_with_substring_and_leaves_no_partial_dirs(tmp_path: Path):
    project_dir = tmp_path / "some-repo"
    project_dir.mkdir()
    user_readme = project_dir / "README.md"
    original = "# 我的笔记仓库\n\n日常配合 gr-content-review 审稿使用。\n"
    user_readme.write_text(original, encoding="utf-8")

    proc, err = run_digest("init", "--dir", str(project_dir), "--force")
    assert proc.returncode == 2
    assert err["ok"] is False
    assert err["conflict"] == "unmanaged_readme"
    assert user_readme.read_text(encoding="utf-8") == original
    assert not (project_dir / "entries").exists()
    assert not (project_dir / ".digest.lock").exists()


def test_argparse_errors_emit_valid_json_when_json_flag_present(vault: Path):
    for bad_args in (
        ("add", "--dir", str(vault), "--kind", "invalid-kind"),
        ("mark-used", "dq-20261207-001", "--dir", str(vault)),  # missing required --target
        ("search", "--dir", str(vault), "--limit", "not-an-int"),
    ):
        proc, err = run_digest(*bad_args)
        assert proc.returncode == 2
        assert err["ok"] is False
        assert "参数错误" in err["error"]


def test_custom_obsidian_ids_duplicate_id_detection_and_fastpath_verification(vault: Path):
    # 1. Hand-created Obsidian card with Chinese/mixed-case/underscore ID works end-to-end
    custom_card = vault / "entries" / "复利_Definition 01 (草稿).md"
    custom_card.write_text(
        "---\n"
        "id: 复利_Def_01\n"
        "kind: concept\n"
        "attribution: self # 本人手写备注\n"
        "tags: [\"投资, 长期\", 复利]\n"
        "created_at: 2026-12-07\n"
        "reuse_count: 1 # 初始一次\n"
        "last_used_at: 昨天\n"
        "---\n\n"
        "> 复利要求收益可再投资。\n"
        ">没有再投资机制的只是线性累加。\n\n"
        "## 我的批注\n\n"
        "```markdown\n"
        "## 复用记录\n"
        "代码块里的伪标题不应干扰解析\n"
        "```\n",
        encoding="utf-8",
    )

    proc, searched = run_digest("search", "--dir", str(vault), "--query", "线性累加", "--today", "2026-12-07")
    assert proc.returncode == 0
    assert searched["total_matches"] == 1
    found = searched["results"][0]["entry"]
    assert found["id"] == "复利_Def_01"
    assert found["tags"] == ["投资, 长期", "复利"]
    assert "没有再投资机制的只是线性累加。" in found["text"]

    proc, got = run_digest("get", "复利_Def_01", "--dir", str(vault))
    assert proc.returncode == 0
    assert got["entry"]["reuse_count"] == 1

    proc, used = run_digest(
        "mark-used",
        "复利_Def_01",
        "--dir", str(vault),
        "--target", "drafts/post-2.md",
        "--date", "2026-12-07",
    )
    assert proc.returncode == 0
    assert used["entry"]["reuse_count"] == 2
    assert used["entry"]["last_used_at"] == "2026-12-07"

    # Encoded filename in INDEX.md so spaces & parentheses don't break Markdown links
    idx_text = (vault / "INDEX.md").read_text(encoding="utf-8")
    assert "(entries/复利_Definition%2001%20%28草稿%29.md)" in idx_text

    # 2. Fast-path filename matches `dq-20261207-001.md` while frontmatter.id was edited to something else
    mismatched_file = vault / "entries" / "dq-20261207-001.md"
    mismatched_file.write_text(
        "---\n"
        "id: dq-20261207-888\n"
        "kind: quote\n"
        "attribution: self\n"
        "created_at: 2026-12-07\n"
        "---\n\n"
        "> 文件名是 001 但内部 ID 已被改成 888。\n",
        encoding="utf-8",
    )
    proc_old, _ = run_digest("get", "dq-20261207-001", "--dir", str(vault))
    assert proc_old.returncode == 2
    proc_new, got_new = run_digest("get", "dq-20261207-888", "--dir", str(vault))
    assert proc_new.returncode == 0
    assert "内部 ID 已被改成 888" in got_new["entry"]["text"]

    # 3. Duplicate frontmatter.id across copied Obsidian file must be caught and blocked
    copy_file = vault / "entries" / "dq-20261207-888 副本.md"
    copy_file.write_text(mismatched_file.read_text(encoding="utf-8"), encoding="utf-8")
    proc_dup, dup_err = run_digest("mark-used", "dq-20261207-888", "--dir", str(vault), "--target", "drafts/x.md")
    assert proc_dup.returncode == 2
    assert dup_err["conflict"] == "duplicate_id"


def test_dangling_or_external_index_symlink_blocked_before_writing_card(tmp_path: Path, vault: Path):
    index_path = vault / "INDEX.md"
    index_path.unlink()
    outside_target = tmp_path / "nonexistent-outside-index.md"
    index_path.symlink_to(outside_target)

    entries_before = list((vault / "entries").glob("*.md"))
    proc, err = run_digest("add", "--dir", str(vault), "--text", "悬空越界索引软链下不应写入新卡。", "--date", "2026-12-07")
    assert proc.returncode == 2
    assert err["ok"] is False
    assert list((vault / "entries").glob("*.md")) == entries_before

    # `--why` containing level-2 heading rejected cleanly
    index_path.unlink()
    run_digest("rebuild-index", "--dir", str(vault))
    proc_why, err_why = run_digest(
        "add",
        "--dir", str(vault),
        "--text", "测试 why 二级标题校验。",
        "--why", "正常理由\n## 复用记录\n伪造行",
        "--date", "2026-12-07",
    )
    assert proc_why.returncode == 2
    assert err_why["ok"] is False

