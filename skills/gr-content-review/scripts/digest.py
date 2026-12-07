#!/usr/bin/env python3
"""Zero-dependency CLI for managing a Markdown-based digest/quote library.

Designed for `gr-content-review` and compatible with Obsidian vaults.
Single source of truth lives in `<digest_dir>/entries/*.md`.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import difflib
import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

VALID_KINDS = ("quote", "excerpt", "concept")
VALID_ATTRIBUTIONS = ("self", "external")
SELF_AUTHOR_ALIASES = {"", "本人", "我", "作者", "作者本人", "self", "me"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
LIST_FIELDS = {"tags", "concepts", "scenarios"}
INT_FIELDS = {"reuse_count"}
NEAR_DUP_THRESHOLD = 0.78
DEFAULT_COOLDOWN_DAYS = 30
HIGH_REUSE_THRESHOLD = 3
INDEX_MARKER = "<!-- gr-content-review:digest-index -->"
README_MARKER = "<!-- gr-content-review:digest-readme -->"
REUSE_PLACEHOLDER = "<!-- 确认在稿件中使用后，通过 digest.py mark-used 记录 -->"
# Preserve characters that carry mathematical, logical, or numeric meaning in exact deduplication.
EXACT_SEMANTIC_SYMBOLS = set("<>+-=*/%.≠≤≥≈")


class DigestError(Exception):
    """Error with an explicit CLI exit code."""

    def __init__(self, message: str, *, code: int = 2, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.payload = payload or {}


class DigestArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises DigestError so `--json` always emits valid JSON."""

    def error(self, message: str) -> None:
        raise DigestError(f"参数错误：{message}", code=2)


def validate_lookup_id(entry_id: str) -> str:
    if (
        not entry_id
        or entry_id != entry_id.strip()
        or entry_id in {".", ".."}
        or "/" in entry_id
        or "\\" in entry_id
        or any(unicodedata.category(ch) == "Cc" for ch in entry_id)
        or Path(entry_id).name != entry_id
    ):
        raise DigestError(f"非法条目 ID：{entry_id}", code=2, payload={"entry_id": entry_id})
    return entry_id


def iter_lines_outside_fences(lines: list[str]) -> Iterator[tuple[int, str, bool]]:
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines):
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if not fence_char:
                fence_char = marker[0]
                fence_len = len(marker)
                yield idx, line, True
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and not line[m.end() :].strip():
                fence_char = ""
                fence_len = 0
                yield idx, line, True
                continue
        yield idx, line, bool(fence_char)


def escape_pipe_field(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|")


def unescape_pipe_field(value: str) -> str:
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        if value[i] == "\\" and i + 1 < n and value[i + 1] in ("|", "\\"):
            out.append(value[i + 1])
            i += 2
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def split_escaped_pipes(line: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n and line[i + 1] in ("|", "\\"):
            buf.append(ch)
            buf.append(line[i + 1])
            i += 2
        elif ch == "|":
            parts.append("".join(buf))
            buf = []
            i += 1
        else:
            buf.append(ch)
            i += 1
    parts.append("".join(buf))
    return parts


def canonical_target(value: str) -> str:
    norm = unicodedata.normalize("NFKC", value).replace("｜", "|")
    return re.sub(r"\s+", " ", norm).strip().lower()


@dataclass
class ReuseRecord:
    date: str
    target: str
    note: str = ""

    def to_markdown(self) -> str:
        t = escape_pipe_field(self.target)
        if self.note:
            return f"- {self.date} | {t} | {escape_pipe_field(self.note)}"
        return f"- {self.date} | {t}"

    def to_dict(self) -> dict[str, str]:
        return {"date": self.date, "target": self.target, "note": self.note}


@dataclass
class DigestEntry:
    id: str
    kind: str
    attribution: str
    author: str
    source_title: str
    source_ref: str
    tags: list[str]
    concepts: list[str]
    scenarios: list[str]
    created_at: str
    reuse_count: int
    last_used_at: str
    fingerprint: str
    text: str
    why: str = ""
    reuse_records: list[ReuseRecord] = field(default_factory=list)
    extra_reuse_lines: list[str] = field(default_factory=list)
    path: Path | None = None
    attribution_valid: bool = True
    attribution_issue: str = ""
    id_filename_mismatch: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "attribution": self.attribution,
            "attribution_valid": self.attribution_valid,
            "attribution_issue": self.attribution_issue,
            "author": self.author,
            "source_title": self.source_title,
            "source_ref": self.source_ref,
            "tags": list(self.tags),
            "concepts": list(self.concepts),
            "scenarios": list(self.scenarios),
            "created_at": self.created_at,
            "reuse_count": self.reuse_count,
            "last_used_at": self.last_used_at,
            "fingerprint": self.fingerprint,
            "text": self.text,
            "why": self.why,
            "reuse_records": [r.to_dict() for r in self.reuse_records],
            "path": str(self.path) if self.path else "",
            "id_filename_mismatch": self.id_filename_mismatch,
        }


def default_config_path(explicit: str | None = None) -> Path:
    if explicit:
        return Path(os.path.expanduser(explicit)).resolve()
    env_cfg = os.environ.get("GR_CONTENT_REVIEW_CONFIG", "").strip()
    if env_cfg:
        return Path(os.path.expanduser(env_cfg)).resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".config"
    return (base / "gr-content-review" / "config.json").resolve()


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DigestError(f"无法读取配置文件 {config_path}: {exc}", code=2, payload={"path": str(config_path)}) from exc
    if not isinstance(data, dict):
        raise DigestError(f"配置文件格式无效（应为 JSON 对象）: {config_path}", code=2, payload={"path": str(config_path)})
    return data


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_config(config_path: Path, data: dict[str, Any]) -> None:
    atomic_write_text(config_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def resolve_digest_dir(args_dir: str | None, config_path: Path) -> tuple[Path, str]:
    if args_dir:
        return Path(os.path.expanduser(args_dir)).resolve(), "cli"
    env_dir = os.environ.get("GR_DIGEST_DIR", "").strip()
    if env_dir:
        return Path(os.path.expanduser(env_dir)).resolve(), "env"
    cfg = load_config(config_path)
    cfg_dir = str(cfg.get("digest_dir", "")).strip()
    if cfg_dir:
        return Path(os.path.expanduser(cfg_dir)).resolve(), "config"
    raise DigestError(
        "未指定文摘库目录。请传入 --dir <目录>，设置环境变量 GR_DIGEST_DIR，"
        "或运行 `digest.py config set-dir <目录>`。",
        code=2,
    )


def ensure_within_dir(base_dir: Path, target: Path, *, label: str) -> Path:
    resolved_base = base_dir.resolve()
    resolved_target = target.resolve()
    try:
        inside = resolved_target.is_relative_to(resolved_base)
    except AttributeError:  # pragma: no cover
        try:
            resolved_target.relative_to(resolved_base)
            inside = True
        except ValueError:
            inside = False
    if not inside:
        raise DigestError(
            f"{label}指向文摘库目录之外（可能是越界符号链接）：{target} -> {resolved_target}",
            code=2,
            payload={"path": str(target), "resolved_path": str(resolved_target)},
        )
    return resolved_target


def ensure_initialized(digest_dir: Path) -> Path:
    entries_dir = digest_dir / "entries"
    if not entries_dir.is_dir():
        raise DigestError(
            f"文摘库尚未初始化：{digest_dir}（缺少 entries/）。请先运行 `digest.py init --dir {digest_dir}`。",
            code=2,
            payload={"digest_dir": str(digest_dir)},
        )
    ensure_within_dir(digest_dir, entries_dir, label="entries/ 目录")
    return entries_dir


@contextlib.contextmanager
def library_lock(digest_dir: Path) -> Iterator[None]:
    digest_dir.mkdir(parents=True, exist_ok=True)
    lock_path = digest_dir / ".digest.lock"
    ensure_within_dir(digest_dir, lock_path, label="锁文件")
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def ensure_managed_index_or_absent(digest_dir: Path, index_path: Path) -> None:
    ensure_within_dir(digest_dir, index_path, label="INDEX.md")
    if index_path.is_symlink() and not index_path.exists():
        raise DigestError(
            f"检测到悬空符号链接 INDEX.md：{index_path}，操作已中止。",
            code=2,
            payload={"path": str(index_path), "conflict": "dangling_symlink"},
        )
    if not index_path.exists():
        return
    if index_path.is_dir():
        raise DigestError(f"INDEX.md 是目录而非文件：{index_path}", code=2, payload={"path": str(index_path)})
    try:
        existing = index_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DigestError(
            f"无法读取已有 INDEX.md：{index_path}（{exc}）。为避免覆盖非本工具文件，操作已中止。",
            code=2,
            payload={"path": str(index_path)},
        ) from exc
    if INDEX_MARKER not in existing:
        raise DigestError(
            f"检测到已有手写或非本工具生成的 INDEX.md：{index_path}。为防止覆盖原索引，已中止写入；"
            "请为文摘库选择专用子目录（例如 `<Obsidian Vault>/文摘库`）。",
            code=2,
            payload={"path": str(index_path), "conflict": "unmanaged_index"},
        )


def ensure_managed_readme_or_allowed(digest_dir: Path, readme_path: Path, *, force: bool) -> None:
    ensure_within_dir(digest_dir, readme_path, label="README.md")
    if readme_path.is_symlink() and not readme_path.exists():
        raise DigestError(
            f"检测到悬空符号链接 README.md：{readme_path}，操作已中止。",
            code=2,
            payload={"path": str(readme_path), "conflict": "dangling_symlink"},
        )
    if not readme_path.exists():
        return
    if readme_path.is_dir():
        raise DigestError(f"README.md 是目录而非文件：{readme_path}", code=2, payload={"path": str(readme_path)})
    if not force:
        return
    try:
        existing = readme_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DigestError(
            f"无法读取已有 README.md：{readme_path}（{exc}），已中止 --force 覆盖。",
            code=2,
            payload={"path": str(readme_path)},
        ) from exc
    if README_MARKER not in existing:
        raise DigestError(
            f"检测到已有非本工具生成的 README.md：{readme_path}，已拒绝 --force 覆盖。",
            code=2,
            payload={"path": str(readme_path), "conflict": "unmanaged_readme"},
        )


def parse_date(raw: str | None, *, default_today: bool = True) -> str:
    if raw is None or raw == "":
        return dt.date.today().isoformat() if default_today else ""
    value = raw.strip()
    if not DATE_RE.match(value):
        raise DigestError(f"日期格式错误（应为 YYYY-MM-DD）：{raw}", code=2)
    try:
        dt.date.fromisoformat(value)
    except ValueError as exc:
        raise DigestError(f"无效日期：{raw}", code=2) from exc
    return value


def parse_list_arg(values: list[str] | None) -> list[str]:
    if not values:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        for item in re.split(r"[,，、\n]+", raw):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def normalize_exact(text: str) -> str:
    """Normalize text for exact deduplication while preserving semantic operators."""
    norm = unicodedata.normalize("NFKC", text).lower()
    chars: list[str] = []
    for ch in norm:
        if ch in EXACT_SEMANTIC_SYMBOLS:
            chars.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N"):
            chars.append(ch)
    return "".join(chars)


COMPARISON_SYMBOLS = set("<>≠≤≥")


def normalize_fuzzy(text: str) -> str:
    """Normalize text for near-duplicate detection and fuzzy Chinese 2-gram search."""
    norm = unicodedata.normalize("NFKC", text).lower()
    chars: list[str] = []
    for ch in norm:
        if ch in COMPARISON_SYMBOLS:
            chars.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N"):
            chars.append(ch)
    return "".join(chars)


def compute_fingerprint(text: str) -> str:
    normalized = normalize_exact(text)
    if not normalized:
        normalized = text.strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def char_ngrams(normalized: str, n: int = 2) -> set[str]:
    if not normalized:
        return set()
    if len(normalized) < n:
        return {normalized}
    return {normalized[i : i + n] for i in range(len(normalized) - n + 1)}


def text_similarity(a: str, b: str) -> float:
    na = normalize_fuzzy(a)
    nb = normalize_fuzzy(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0 if normalize_exact(a) == normalize_exact(b) else 0.9
    ga = char_ngrams(na, 2)
    gb = char_ngrams(nb, 2)
    union = ga | gb
    jaccard = (len(ga & gb) / len(union)) if union else 0.0
    seq_ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    return max(jaccard, seq_ratio)


def yaml_format_scalar(value: str) -> str:
    if value == "":
        return '""'
    needs_quote = (
        value != value.strip()
        or any(
            ch in value
            for ch in (
                ":",
                "#",
                "\n",
                "\r",
                "\t",
                '"',
                "'",
                "[",
                "]",
                "{",
                "}",
                "|",
                ">",
                "&",
                "*",
                "!",
                "%",
                "@",
                "`",
            )
        )
        or value.lower() in {"true", "false", "null", "yes", "no", "on", "off", "~"}
        or value[0] in {"-", "?"}
    )
    if needs_quote:
        return json.dumps(value, ensure_ascii=False)
    return value


def strip_yaml_inline_comment(raw: str) -> str:
    in_single = False
    in_double = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'" and i + 1 < n and raw[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (i == 0 or raw[i - 1].isspace()):
                return raw[:i].rstrip()
        i += 1
    return raw.strip()


def split_yaml_flow_list(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            buf.append(ch)
            if ch == "'" and i + 1 < n and inner[i + 1] == "'":
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
                buf.append(ch)
            elif ch == "'":
                in_single = True
                buf.append(ch)
            elif ch == ",":
                token = "".join(buf).strip()
                if token:
                    items.append(yaml_parse_scalar(token))
                buf = []
                i += 1
                continue
            else:
                buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(yaml_parse_scalar(tail))
    return items


def yaml_parse_scalar(raw: str) -> str:
    text = strip_yaml_inline_comment(raw.strip())
    if not text or text in {'""', "''", "null", "~"}:
        return ""
    if text.startswith('"') and text.endswith('"'):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, str):
                return parsed
        except json.JSONDecodeError:
            pass
    if text.startswith("'") and text.endswith("'") and len(text) >= 2:
        return text[1:-1].replace("''", "'")
    return text


def serialize_entry(entry: DigestEntry) -> str:
    lines: list[str] = ["---"]
    ordered_scalars = [
        ("id", entry.id),
        ("kind", entry.kind),
        ("attribution", entry.attribution),
        ("author", entry.author),
        ("source_title", entry.source_title),
        ("source_ref", entry.source_ref),
    ]
    for key, val in ordered_scalars:
        lines.append(f"{key}: {yaml_format_scalar(val)}")

    for key, items in (
        ("tags", entry.tags),
        ("concepts", entry.concepts),
        ("scenarios", entry.scenarios),
    ):
        if items:
            lines.append(f"{key}:")
            for item in items:
                lines.append(f"  - {yaml_format_scalar(item)}")
        else:
            lines.append(f"{key}: []")

    lines.append(f"created_at: {yaml_format_scalar(entry.created_at)}")
    lines.append(f"reuse_count: {entry.reuse_count}")
    lines.append(f"last_used_at: {yaml_format_scalar(entry.last_used_at)}")
    lines.append(f"fingerprint: {yaml_format_scalar(entry.fingerprint)}")
    lines.append("---")
    lines.append("")

    for quote_line in entry.text.splitlines():
        if quote_line:
            lines.append(f"> {quote_line}")
        else:
            lines.append(">")
    lines.append("")

    lines.append("## 摘录理由")
    lines.append("")
    if entry.why.strip():
        lines.append(entry.why.strip())
        lines.append("")

    lines.append("## 复用记录")
    lines.append("")
    if entry.reuse_records or entry.extra_reuse_lines:
        for rec in entry.reuse_records:
            lines.append(rec.to_markdown())
        for extra in entry.extra_reuse_lines:
            lines.append(extra)
        lines.append("")
    else:
        lines.append(REUSE_PLACEHOLDER)
        lines.append("")

    return "\n".join(lines)


def parse_frontmatter(raw_fm: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in raw_fm.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        # Match both indented (`  - item`) and zero-indented (`- item`) YAML block sequences
        list_match = re.match(r"^\s*-\s+(.*)$", line)
        if list_match and current_list_key is not None:
            meta[current_list_key].append(yaml_parse_scalar(list_match.group(1)))
            continue
        kv_match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$", line)
        if not kv_match:
            current_list_key = None
            continue
        key, raw_val = kv_match.group(1), kv_match.group(2).strip()
        if key in LIST_FIELDS:
            cleaned_val = strip_yaml_inline_comment(raw_val)
            if cleaned_val == "" or cleaned_val == "[]":
                meta[key] = []
                current_list_key = key if cleaned_val == "" else None
            elif cleaned_val.startswith("[") and cleaned_val.endswith("]"):
                inner = cleaned_val[1:-1].strip()
                meta[key] = split_yaml_flow_list(inner) if inner else []
                current_list_key = None
            else:
                meta[key] = [yaml_parse_scalar(cleaned_val)]
                current_list_key = None
        elif key in INT_FIELDS:
            current_list_key = None
            try:
                meta[key] = int(yaml_parse_scalar(raw_val) or "0")
            except ValueError:
                meta[key] = 0
        else:
            current_list_key = None
            meta[key] = yaml_parse_scalar(raw_val)
    return meta


def parse_reuse_record_line(stripped: str) -> ReuseRecord | None:
    if not stripped.startswith("- "):
        return None
    body = stripped[2:].strip()
    parts = split_escaped_pipes(body)
    if len(parts) < 2:
        return None
    date_part = parts[0].strip()
    if not DATE_RE.match(date_part):
        return None
    target_part = unescape_pipe_field(parts[1].strip())
    note_part = unescape_pipe_field("|".join(parts[2:]).strip()) if len(parts) >= 3 else ""
    if not target_part:
        return None
    return ReuseRecord(date=date_part, target=target_part, note=note_part)


def parse_entry_text(raw: str, *, path: Path | None = None, fallback_id: str = "") -> DigestEntry:
    match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", raw, re.S)
    if not match:
        raise DigestError(
            f"文摘文件缺少合法 frontmatter：{path or fallback_id}",
            code=2,
            payload={"path": str(path) if path else ""},
        )

    meta = parse_frontmatter(match.group(1))
    body = raw[match.end() :]

    sections: dict[str, list[str]] = {"_lead": []}
    current_section = "_lead"
    for _, line, in_fence in iter_lines_outside_fences(body.splitlines()):
        heading_match = None if in_fence else re.match(r"^##\s+(.+?)\s*$", line)
        if heading_match:
            current_section = heading_match.group(1).strip()
            sections.setdefault(current_section, [])
        else:
            sections[current_section].append(line)

    lead_lines = sections.get("_lead", [])
    quote_lines: list[str] = []
    in_quote = False
    for line in lead_lines:
        if line.startswith("> "):
            quote_lines.append(line[2:])
            in_quote = True
        elif line.startswith(">"):
            quote_lines.append(line[1:])
            in_quote = True
        elif in_quote and not line.strip():
            break
    text = "\n".join(quote_lines).strip()
    if not text:
        text = "\n".join(lead_lines).strip()

    why = "\n".join(sections.get("摘录理由", [])).strip()

    reuse_records: list[ReuseRecord] = []
    extra_reuse_lines: list[str] = []
    for line in sections.get("复用记录", []):
        stripped = line.strip()
        if not stripped or stripped.startswith("<!--"):
            continue
        parsed_rec = parse_reuse_record_line(stripped)
        if parsed_rec is not None:
            reuse_records.append(parsed_rec)
        else:
            extra_reuse_lines.append(line)

    stem = path.stem if path is not None else fallback_id
    entry_id = str(meta.get("id") or stem)
    id_filename_mismatch = bool(path is not None and entry_id != path.stem)

    # Always compute live fingerprint from current body so manual edits never leave stale locks.
    fingerprint = compute_fingerprint(text)
    reuse_count = int(meta.get("reuse_count", len(reuse_records)))
    last_used_at = str(meta.get("last_used_at") or "")
    if not last_used_at and reuse_records:
        last_used_at = max(r.date for r in reuse_records)

    raw_attr = str(meta.get("attribution") or "").strip()
    author = str(meta.get("author") or "").strip()
    source_title = str(meta.get("source_title") or "").strip()
    source_ref = str(meta.get("source_ref") or "").strip()

    attribution_valid = True
    attribution_issue = ""
    if raw_attr == "self":
        attribution = "self"
        if not author:
            author = "本人"
    elif raw_attr == "external":
        attribution = "external"
        if author.lower() in SELF_AUTHOR_ALIASES:
            attribution_valid = False
            attribution_issue = "外部引用缺少有效原作者，需人工确认后才能推荐复用"
        elif not source_title and not source_ref:
            attribution_valid = False
            attribution_issue = "外部引用缺少出处（source_title 或 source_ref），需补全后才能推荐复用"
    else:
        attribution = "unverified"
        attribution_valid = False
        attribution_issue = (
            "缺少 attribution 字段，归属待确认（已暂停推荐，防止误标为本人原创）"
            if not raw_attr
            else f"非法的 attribution 值「{raw_attr}」，归属待确认（已暂停推荐）"
        )

    return DigestEntry(
        id=entry_id,
        kind=str(meta.get("kind") or "quote"),
        attribution=attribution,
        author=author,
        source_title=source_title,
        source_ref=source_ref,
        tags=list(meta.get("tags") or []),
        concepts=list(meta.get("concepts") or []),
        scenarios=list(meta.get("scenarios") or []),
        created_at=str(meta.get("created_at") or ""),
        reuse_count=reuse_count,
        last_used_at=last_used_at,
        fingerprint=fingerprint,
        text=text,
        why=why,
        reuse_records=reuse_records,
        extra_reuse_lines=extra_reuse_lines,
        path=path,
        attribution_valid=attribution_valid,
        attribution_issue=attribution_issue,
        id_filename_mismatch=id_filename_mismatch,
    )


def parse_entry_file(path: Path) -> DigestEntry:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DigestError(
            f"无法读取文摘文件 {path}：{exc}。请检查文件编码（应为 UTF-8）或权限。",
            code=2,
            payload={"path": str(path)},
        ) from exc
    return parse_entry_text(raw, path=path)


def patch_entry_reuse_text(
    raw: str,
    *,
    new_reuse_count: int,
    new_last_used_at: str,
    record: ReuseRecord,
    path: Path,
) -> str:
    """In-place update only reuse_count, last_used_at and `## 复用记录`, preserving all user edits."""
    newline = "\r\n" if "\r\n" in raw else "\n"
    match = re.match(r"^---\r?\n(.*?)\r?\n---(\r?\n?)", raw, re.S)
    if not match:
        raise DigestError(
            f"文摘文件缺少合法 frontmatter，无法安全更新复用记录：{path}",
            code=2,
            payload={"path": str(path)},
        )

    fm_lines = match.group(1).splitlines()
    after_delim = match.group(2) or newline
    body = raw[match.end() :]

    count_indices = [i for i, ln in enumerate(fm_lines) if re.match(r"^reuse_count:\s*", ln)]
    last_indices = [i for i, ln in enumerate(fm_lines) if re.match(r"^last_used_at:\s*", ln)]
    if len(count_indices) > 1 or len(last_indices) > 1:
        raise DigestError(
            f"frontmatter 存在重复的 reuse_count 或 last_used_at 字段，无法安全更新：{path}",
            code=2,
            payload={"path": str(path)},
        )

    count_line = f"reuse_count: {new_reuse_count}"
    last_line = f"last_used_at: {yaml_format_scalar(new_last_used_at)}"

    if count_indices:
        fm_lines[count_indices[0]] = count_line
    else:
        fm_lines.append(count_line)

    if last_indices:
        fm_lines[last_indices[0]] = last_line
    else:
        fm_lines.append(last_line)

    body_lines = body.splitlines()
    non_fence_headings = [
        (i, ln) for i, ln, in_fence in iter_lines_outside_fences(body_lines) if not in_fence and re.match(r"^##\s+", ln)
    ]
    reuse_heading_indices = [i for i, ln in non_fence_headings if re.match(r"^##\s+复用记录\s*$", ln)]
    if len(reuse_heading_indices) > 1:
        raise DigestError(
            f"正文存在多个 `## 复用记录` 小节，无法安全更新：{path}",
            code=2,
            payload={"path": str(path)},
        )

    new_record_line = record.to_markdown()
    if reuse_heading_indices:
        start = reuse_heading_indices[0]
        end = next((i for i, _ in non_fence_headings if i > start), len(body_lines))
        section_content = [
            ln for ln in body_lines[start + 1 : end] if ln.strip() != REUSE_PLACEHOLDER
        ]
        # Trim trailing blank lines inside the reuse section before appending
        while section_content and not section_content[-1].strip():
            section_content.pop()
        if not section_content:
            section_content = ["", new_record_line]
        else:
            if section_content[0].strip():
                section_content.insert(0, "")
            section_content.append(new_record_line)
        if end < len(body_lines):
            section_content.append("")
        updated_body_lines = body_lines[: start + 1] + section_content + body_lines[end:]
    else:
        updated_body_lines = list(body_lines)
        if updated_body_lines and updated_body_lines[-1].strip():
            updated_body_lines.append("")
        updated_body_lines.extend(["## 复用记录", "", new_record_line])

    updated = (
        "---"
        + newline
        + newline.join(fm_lines)
        + newline
        + "---"
        + after_delim
        + newline.join(updated_body_lines)
        + newline
    )
    # Verify patched content parses cleanly before committing to disk
    parse_entry_text(updated, path=path)
    return updated


def load_all_entries(digest_dir: Path) -> list[DigestEntry]:
    entries_dir = ensure_initialized(digest_dir)
    entries: list[DigestEntry] = []
    for path in sorted(entries_dir.glob("*.md")):
        ensure_within_dir(digest_dir, path, label=f"文摘文件 {path.name}")
        entries.append(parse_entry_file(path))
    entries.sort(key=lambda e: (e.created_at, e.id), reverse=True)
    return entries


def next_entry_id(entries_dir: Path, date_str: str, existing_ids: set[str]) -> str:
    compact = date_str.replace("-", "")
    prefix = f"dq-{compact}-"
    max_seq = 0
    for path in entries_dir.glob(f"{prefix}*.md"):
        suffix = path.stem[len(prefix) :]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    for eid in existing_ids:
        if eid.startswith(prefix):
            suffix = eid[len(prefix) :]
            if suffix.isdigit():
                max_seq = max(max_seq, int(suffix))
    seq = max_seq + 1
    while True:
        candidate = f"{prefix}{seq:03d}"
        if candidate not in existing_ids and not (entries_dir / f"{candidate}.md").exists():
            return candidate
        seq += 1


def escape_table_cell(text: str, max_len: int = 44) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) > max_len:
        compact = compact[: max_len - 1] + "…"
    return compact.replace("\\", "\\\\").replace("|", "\\|")


def encode_md_link_component(name: str) -> str:
    unsafe = {"%": "%25", " ": "%20", "(": "%28", ")": "%29", "[": "%5B", "]": "%5D", "<": "%3C", ">": "%3E", "|": "%7C", "#": "%23", "?": "%3F", "\\": "%5C"}
    return "".join(unsafe.get(ch, ch) for ch in name)


def render_index(entries: list[DigestEntry]) -> str:
    by_kind: dict[str, int] = {k: 0 for k in VALID_KINDS}
    by_attr: dict[str, int] = {"self": 0, "external": 0, "unverified": 0}
    total_reuses = 0
    for e in entries:
        by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
        attr_key = e.attribution if e.attribution_valid else "unverified"
        by_attr[attr_key] = by_attr.get(attr_key, 0) + 1
        total_reuses += e.reuse_count

    lines = [
        "# 文摘库总览",
        "",
        INDEX_MARKER,
        "<!-- 由 digest.py 自动生成，请勿直接编辑本文件；修改条目请编辑 entries/*.md 后运行 rebuild-index -->",
        "",
        f"- 条目总数：{len(entries)}（金句 {by_kind['quote']} / 文摘 {by_kind['excerpt']} / 概念卡 {by_kind['concept']}）",
        f"- 归属分布：本人原创 {by_attr['self']} / 外部引用 {by_attr['external']} / 待确认 {by_attr['unverified']}",
        f"- 累计复用：{total_reuses} 次",
        "",
        "| ID | 类型 | 归属 / 作者 | 摘录 | 标签 | 概念 | 复用 | 最近使用 |",
        "| --- | --- | --- | --- | --- | --- | ---: | --- |",
    ]

    kind_label = {"quote": "金句", "excerpt": "文摘", "concept": "概念"}
    for e in entries:
        if not e.attribution_valid:
            attr_label = "待确认"
        elif e.attribution == "self":
            attr_label = "本人"
        else:
            attr_label = f"外部：{e.author}"
        tags_str = ", ".join(e.tags) if e.tags else "-"
        concepts_str = ", ".join(e.concepts) if e.concepts else "-"
        last_used = e.last_used_at or "-"
        filename = encode_md_link_component(e.path.name if e.path is not None else f"{e.id}.md")
        lines.append(
            f"| [{escape_table_cell(e.id, 32)}](entries/{filename}) | {kind_label.get(e.kind, e.kind)} | "
            f"{escape_table_cell(attr_label, 18)} | {escape_table_cell(e.text, 44)} | "
            f"{escape_table_cell(tags_str, 24)} | {escape_table_cell(concepts_str, 20)} | "
            f"{e.reuse_count} | {last_used} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_index(digest_dir: Path, entries: list[DigestEntry] | None = None) -> Path:
    index_path = digest_dir / "INDEX.md"
    ensure_managed_index_or_absent(digest_dir, index_path)
    if entries is None:
        entries = load_all_entries(digest_dir)
    atomic_write_text(index_path, render_index(entries))
    return index_path


README_TEMPLATE = f"""# 个人文摘库

{README_MARKER}

本目录由 `gr-content-review` 的文摘库脚本初始化，兼容 Obsidian 与任意 Markdown 编辑器。

## 目录结构

- `entries/`：每条金句、文摘或概念卡对应一个独立 Markdown 文件（真相源）。
- `INDEX.md`：自动生成的总览索引表，可随时用 `digest.py rebuild-index` 重建。

## 字段约定

| 字段 | 说明 |
| --- | --- |
| `kind` | `quote`（金句）/ `excerpt`（文摘段落）/ `concept`（概念卡） |
| `attribution` | `self`（本人原创）/ `external`（外部引用）；缺失或非法时暂停推荐 |
| `author` | 作者；外部引用必填原作者，不冒领为本人 |
| `source_title` / `source_ref` | 来源文章标题与路径或链接（外部引用至少填一项） |
| `tags` / `concepts` / `scenarios` | 主题标签、关联概念与适用场景 |
| `reuse_count` / `last_used_at` | 复用次数与最近使用日期 |
"""


def read_text_input(args: argparse.Namespace) -> str:
    if args.text is not None and args.text_file is not None:
        raise DigestError("--text 与 --text-file 不能同时使用。", code=2)
    if args.text_file is not None:
        if args.text_file == "-":
            raw = sys.stdin.read()
        else:
            p = Path(os.path.expanduser(args.text_file))
            if not p.is_file():
                raise DigestError(f"找不到正文文件：{p}", code=2, payload={"path": str(p)})
            try:
                raw = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise DigestError(f"无法读取正文文件 {p}：{exc}", code=2, payload={"path": str(p)}) from exc
    elif args.text is not None:
        raw = args.text
    else:
        raise DigestError("必须提供 --text 或 --text-file。", code=2)
    cleaned = raw.strip()
    if not cleaned:
        raise DigestError("文摘正文不能为空。", code=2)
    return cleaned


def tokenize_query(query: str) -> list[str]:
    parts = re.split(r"[\s,，、;；。！？!?:：/|+]+", query.strip())
    tokens: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = part.strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            tokens.append(cleaned)
    return tokens


def score_entry(
    entry: DigestEntry,
    *,
    query: str,
    tags: list[str],
    concepts: list[str],
    scenarios: list[str],
    today: dt.date,
    cooldown_days: int,
) -> tuple[float, list[str], list[str], str]:
    score = 0.0
    reasons: list[str] = []

    entry_tags_lower = {t.lower(): t for t in entry.tags}
    entry_concepts_lower = {c.lower(): c for c in entry.concepts}
    entry_scenarios_lower = {s.lower(): s for s in entry.scenarios}

    for tag in tags:
        if tag.lower() in entry_tags_lower:
            score += 4.0
            reasons.append(f"标签命中:{entry_tags_lower[tag.lower()]}")
    for concept in concepts:
        if concept.lower() in entry_concepts_lower:
            score += 4.5
            reasons.append(f"概念命中:{entry_concepts_lower[concept.lower()]}")
    for scenario in scenarios:
        if scenario.lower() in entry_scenarios_lower:
            score += 2.5
            reasons.append(f"场景命中:{entry_scenarios_lower[scenario.lower()]}")

    if query.strip():
        q_tokens = tokenize_query(query)
        hay_text = entry.text.lower()
        hay_meta = " ".join(
            [entry.source_title, entry.why, " ".join(entry.tags), " ".join(entry.concepts), " ".join(entry.scenarios)]
        ).lower()

        token_hits = 0
        for tok in q_tokens:
            tl = tok.lower()
            if tl in hay_text:
                score += 3.5
                token_hits += 1
                reasons.append(f"正文命中:{tok}")
            elif tl in hay_meta:
                score += 2.2
                token_hits += 1
                reasons.append(f"元数据命中:{tok}")

        q_norm = normalize_fuzzy(query)
        e_norm = normalize_fuzzy(
            " ".join([entry.text, entry.source_title, entry.why, " ".join(entry.tags), " ".join(entry.concepts)])
        )
        q_grams = char_ngrams(q_norm, 2)
        e_grams = char_ngrams(e_norm, 2)
        if q_grams and e_grams:
            overlap = q_grams & e_grams
            coverage = len(overlap) / len(q_grams)
            if len(overlap) >= 2 and coverage >= 0.15:
                bonus = round(coverage * 4.0, 3)
                score += bonus
                if token_hits == 0:
                    reasons.append(f"语义片段重合({len(overlap)}/{len(q_grams)})")

    warnings: list[str] = []
    penalty = 1.0
    if entry.last_used_at:
        try:
            last_dt = dt.date.fromisoformat(entry.last_used_at)
            days_ago = (today - last_dt).days
            if 0 <= days_ago <= cooldown_days:
                warnings.append(f"近期已复用（{days_ago} 天前）")
                penalty *= 0.90
        except ValueError:
            pass
    if entry.reuse_count >= HIGH_REUSE_THRESHOLD:
        warnings.append(f"高频复用（已用 {entry.reuse_count} 次），注意避免重复感")
        penalty *= 0.92
    if entry.id_filename_mismatch and entry.path is not None:
        warnings.append(f"卡片文件名（{entry.path.name}）与 frontmatter id（{entry.id}）不一致")

    citation_note = ""
    if entry.attribution == "external":
        source_hint = entry.source_title or entry.source_ref
        citation_note = f"外部引用，复用须保留原作者署名：{entry.author}（出处：{source_hint}）"

    final_score = round(score * penalty, 4)
    return final_score, reasons, warnings, citation_note


def cmd_config(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    if args.config_action == "set-dir":
        target = Path(os.path.expanduser(args.path)).resolve()
        cfg = load_config(cfg_path)
        cfg["digest_dir"] = str(target)
        save_config(cfg_path, cfg)
        return {
            "ok": True,
            "config_path": str(cfg_path),
            "digest_dir": str(target),
        }
    if args.config_action == "show":
        cfg = load_config(cfg_path)
        env_dir = os.environ.get("GR_DIGEST_DIR", "").strip()
        resolved = ""
        source = "unset"
        if env_dir:
            resolved = str(Path(os.path.expanduser(env_dir)).resolve())
            source = "env"
        elif cfg.get("digest_dir"):
            resolved = str(Path(os.path.expanduser(str(cfg["digest_dir"]))).resolve())
            source = "config"
        return {
            "ok": True,
            "config_path": str(cfg_path),
            "config_exists": cfg_path.exists(),
            "digest_dir": resolved,
            "source": source,
            "initialized": bool(resolved and (Path(resolved) / "entries").is_dir()),
        }
    raise DigestError(f"未知 config 子命令：{args.config_action}", code=2)


def preflight_init_target(digest_dir: Path, *, force: bool) -> None:
    if not digest_dir.exists() and not digest_dir.is_symlink():
        return
    if digest_dir.is_file() or (digest_dir.is_symlink() and not digest_dir.is_dir()):
        raise DigestError(f"目标路径不是有效目录：{digest_dir}", code=2, payload={"path": str(digest_dir)})
    ensure_within_dir(digest_dir, digest_dir / ".digest.lock", label="锁文件")
    ensure_within_dir(digest_dir, digest_dir / "entries", label="entries/ 目录")
    ensure_managed_index_or_absent(digest_dir, digest_dir / "INDEX.md")
    ensure_managed_readme_or_allowed(digest_dir, digest_dir / "README.md", force=force)


def cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    digest_dir, source = resolve_digest_dir(args.dir, cfg_path)

    # Validate all potential conflicts BEFORE creating lock file or entries/ directory.
    preflight_init_target(digest_dir, force=args.force)

    with library_lock(digest_dir):
        preflight_init_target(digest_dir, force=args.force)
        entries_dir = digest_dir / "entries"
        ensure_within_dir(digest_dir, entries_dir, label="entries/ 目录")
        entries_dir.mkdir(parents=True, exist_ok=True)

        readme_path = digest_dir / "README.md"
        created_readme = False
        if not readme_path.exists():
            atomic_write_text(readme_path, README_TEMPLATE)
            created_readme = True
        elif args.force:
            atomic_write_text(readme_path, README_TEMPLATE)
            created_readme = True

        entries = load_all_entries(digest_dir)
        written_index = write_index(digest_dir, entries)
        return {
            "ok": True,
            "digest_dir": str(digest_dir),
            "dir_source": source,
            "entries_dir": str(entries_dir),
            "readme_path": str(readme_path),
            "created_readme": created_readme,
            "index_path": str(written_index),
            "entry_count": len(entries),
        }


def cmd_add(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    digest_dir, _ = resolve_digest_dir(args.dir, cfg_path)
    ensure_initialized(digest_dir)

    text = read_text_input(args)
    kind = args.kind
    attribution = args.attribution
    author = (args.author or "").strip()
    source_title = (args.source_title or "").strip()
    source_ref = (args.source_ref or "").strip()

    if attribution == "self":
        if not author:
            author = "本人"
    else:
        if author.lower() in SELF_AUTHOR_ALIASES:
            raise DigestError(
                "外部引用（--attribution external）必须通过 --author 指定真实原作者，不能留空或填「本人」。",
                code=2,
            )
        if not source_title and not source_ref:
            raise DigestError(
                "外部引用（--attribution external）至少需要提供一个可追溯出处（--source-title 或 --source-ref）。",
                code=2,
            )

    created_at = parse_date(args.date)
    why_text = (args.why or "").strip()
    for _, ln, in_fence in iter_lines_outside_fences(why_text.splitlines()):
        if not in_fence and re.match(r"^##\s+", ln):
            raise DigestError("--why 中不能包含二级标题（`## `），请改用普通段落或三级标题。", code=2)

    fingerprint = compute_fingerprint(text)
    norm_exact = normalize_exact(text)

    with library_lock(digest_dir):
        entries_dir = ensure_initialized(digest_dir)
        ensure_managed_index_or_absent(digest_dir, digest_dir / "INDEX.md")
        existing = load_all_entries(digest_dir)

        for item in existing:
            item_fp = compute_fingerprint(item.text)
            item_exact = normalize_exact(item.text)
            if item_fp == fingerprint or (norm_exact and item_exact == norm_exact):
                raise DigestError(
                    f"文摘库中已存在相同条目：{item.id}（{escape_table_cell(item.text, 36)}）",
                    code=1,
                    payload={"duplicate_type": "exact", "existing_id": item.id, "existing_path": str(item.path)},
                )

        near_matches: list[dict[str, Any]] = []
        for item in existing:
            sim = text_similarity(text, item.text)
            if sim >= NEAR_DUP_THRESHOLD:
                near_matches.append(
                    {
                        "id": item.id,
                        "similarity": round(sim, 3),
                        "text": item.text,
                        "path": str(item.path),
                    }
                )
        if near_matches and not args.allow_near_dup:
            near_matches.sort(key=lambda m: m["similarity"], reverse=True)
            top = near_matches[0]
            raise DigestError(
                f"检测到近似重复条目：{top['id']}（相似度 {top['similarity']:.0%}）。"
                "如确认需要保留为独立条目，请加 --allow-near-dup。",
                code=1,
                payload={"duplicate_type": "near", "matches": near_matches},
            )

        existing_ids = {e.id for e in existing}
        entry_id = next_entry_id(entries_dir, created_at, existing_ids)
        entry_path = entries_dir / f"{entry_id}.md"
        ensure_within_dir(digest_dir, entry_path, label="新建文摘文件")
        entry = DigestEntry(
            id=entry_id,
            kind=kind,
            attribution=attribution,
            author=author,
            source_title=source_title,
            source_ref=source_ref,
            tags=parse_list_arg(args.tags),
            concepts=parse_list_arg(args.concepts),
            scenarios=parse_list_arg(args.scenarios),
            created_at=created_at,
            reuse_count=0,
            last_used_at="",
            fingerprint=fingerprint,
            text=text,
            why=why_text,
            path=entry_path,
        )
        # Exclusive creation ensures a new entry can never clobber an existing file.
        content = serialize_entry(entry)
        fd = os.open(str(entry_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except Exception:
            entry_path.unlink(missing_ok=True)
            raise

        try:
            all_entries = load_all_entries(digest_dir)
            index_path = write_index(digest_dir, all_entries)
        except (DigestError, OSError) as exc:
            raise DigestError(
                f"条目 {entry.id} 已写入 {entry_path}，但刷新 INDEX.md 失败：{exc}。"
                "请勿重复执行 add，修复原因后运行 `digest.py rebuild-index`。",
                code=2,
                payload={
                    "completed_steps": ["entry_written"],
                    "failed_step": "rebuild_index",
                    "entry_id": entry.id,
                    "entry_path": str(entry_path),
                    "recovery": "rebuild-index",
                },
            ) from exc

        return {
            "ok": True,
            "entry": entry.to_dict(),
            "index_path": str(index_path),
            "near_duplicates_ignored": near_matches,
        }


def cmd_search(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    digest_dir, _ = resolve_digest_dir(args.dir, cfg_path)
    entries = load_all_entries(digest_dir)

    query = (args.query or "").strip()
    tags = parse_list_arg(args.tags)
    concepts = parse_list_arg(args.concepts)
    scenarios = parse_list_arg(args.scenarios)
    exclude_canon = canonical_target(args.exclude_target) if args.exclude_target else ""
    today_str = parse_date(args.today)
    today_dt = dt.date.fromisoformat(today_str)
    cooldown_days = max(0, args.cooldown_days)

    if args.limit <= 0:
        raise DigestError("--limit 必须为正整数。", code=2)

    has_criteria = bool(query or tags or concepts or scenarios)
    results: list[dict[str, Any]] = []
    skipped_unverified: list[dict[str, str]] = []

    for entry in entries:
        if not entry.attribution_valid:
            skipped_unverified.append(
                {
                    "id": entry.id,
                    "path": str(entry.path) if entry.path else "",
                    "issue": entry.attribution_issue,
                }
            )
            continue
        if args.kind and entry.kind != args.kind:
            continue
        if args.attribution and entry.attribution != args.attribution:
            continue
        if exclude_canon and (
            any(canonical_target(r.target) == exclude_canon for r in entry.reuse_records)
            or (entry.source_title and canonical_target(entry.source_title) == exclude_canon)
            or (entry.source_ref and canonical_target(entry.source_ref) == exclude_canon)
        ):
            continue

        score, reasons, warnings, citation_note = score_entry(
            entry,
            query=query,
            tags=tags,
            concepts=concepts,
            scenarios=scenarios,
            today=today_dt,
            cooldown_days=cooldown_days,
        )
        if has_criteria and score <= 0.0:
            continue
        results.append(
            {
                "score": score,
                "match_reasons": reasons,
                "warnings": warnings,
                "citation_note": citation_note,
                "entry": entry.to_dict(),
            }
        )

    if has_criteria:
        results.sort(
            key=lambda r: (r["score"], -r["entry"]["reuse_count"], r["entry"]["created_at"], r["entry"]["id"]),
            reverse=True,
        )
    else:
        results.sort(
            key=lambda r: (-r["entry"]["reuse_count"], r["entry"]["created_at"], r["entry"]["id"]),
            reverse=True,
        )

    sliced = results[: args.limit]
    return {
        "ok": True,
        "digest_dir": str(digest_dir),
        "query": query,
        "total_matches": len(results),
        "results": sliced,
        "skipped_unverified": skipped_unverified,
    }


def resolve_entry_path(digest_dir: Path, entries_dir: Path, entry_id: str) -> Path:
    validate_lookup_id(entry_id)
    matches: list[Path] = []
    for candidate in sorted(entries_dir.glob("*.md")):
        ensure_within_dir(digest_dir, candidate, label=f"文摘文件 {candidate.name}")
        parsed = parse_entry_file(candidate)
        if parsed.id == entry_id:
            matches.append(candidate)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise DigestError(
            f"发现多个文件的 frontmatter id 均为 {entry_id}：{[p.name for p in matches]}，请先手工去重。",
            code=2,
            payload={"entry_id": entry_id, "paths": [str(p) for p in matches], "conflict": "duplicate_id"},
        )
    raise DigestError(f"找不到条目：{entry_id}", code=2, payload={"entry_id": entry_id})


def cmd_get(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    digest_dir, _ = resolve_digest_dir(args.dir, cfg_path)
    entries_dir = ensure_initialized(digest_dir)
    path = resolve_entry_path(digest_dir, entries_dir, args.id)
    entry = parse_entry_file(path)
    return {"ok": True, "entry": entry.to_dict()}


def cmd_list(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    digest_dir, _ = resolve_digest_dir(args.dir, cfg_path)
    entries = load_all_entries(digest_dir)

    tag_filter = (args.tag or "").strip().lower()
    filtered: list[DigestEntry] = []
    for entry in entries:
        if args.kind and entry.kind != args.kind:
            continue
        if args.attribution and entry.attribution != args.attribution:
            continue
        if tag_filter and not any(t.lower() == tag_filter for t in entry.tags):
            continue
        filtered.append(entry)

    if args.limit is not None:
        if args.limit <= 0:
            raise DigestError("--limit 必须为正整数。", code=2)
        filtered = filtered[: args.limit]

    return {
        "ok": True,
        "digest_dir": str(digest_dir),
        "count": len(filtered),
        "entries": [e.to_dict() for e in filtered],
    }


def cmd_mark_used(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    digest_dir, _ = resolve_digest_dir(args.dir, cfg_path)
    ensure_initialized(digest_dir)

    target = args.target.strip()
    if not target:
        raise DigestError("--target 不能为空。", code=2)
    if "\n" in target or "\r" in target:
        raise DigestError("--target 不能包含换行符。", code=2)
    used_date = parse_date(args.date)
    note = (args.note or "").strip()
    if "\n" in note or "\r" in note:
        raise DigestError("--note 不能包含换行符。", code=2)

    with library_lock(digest_dir):
        entries_dir = ensure_initialized(digest_dir)
        ensure_managed_index_or_absent(digest_dir, digest_dir / "INDEX.md")
        path = resolve_entry_path(digest_dir, entries_dir, args.id)
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise DigestError(f"无法读取文摘文件 {path}：{exc}", code=2, payload={"path": str(path)}) from exc

        entry = parse_entry_text(raw, path=path)
        new_record = ReuseRecord(date=used_date, target=target, note=note)
        new_count = max(entry.reuse_count + 1, len(entry.reuse_records) + 1)
        prev_valid_date = bool(entry.last_used_at and DATE_RE.match(entry.last_used_at))
        new_last_used = used_date if (not prev_valid_date or used_date >= entry.last_used_at) else entry.last_used_at

        patched = patch_entry_reuse_text(
            raw,
            new_reuse_count=new_count,
            new_last_used_at=new_last_used,
            record=new_record,
            path=path,
        )
        atomic_write_text(path, patched)
        updated_entry = parse_entry_file(path)

        try:
            all_entries = load_all_entries(digest_dir)
            index_path = write_index(digest_dir, all_entries)
        except (DigestError, OSError) as exc:
            raise DigestError(
                f"条目 {updated_entry.id} 的复用记录已写入 {path}，但刷新 INDEX.md 失败：{exc}。"
                "请勿重复执行 mark-used，修复原因后运行 `digest.py rebuild-index`。",
                code=2,
                payload={
                    "completed_steps": ["entry_updated"],
                    "failed_step": "rebuild_index",
                    "entry_id": updated_entry.id,
                    "entry_path": str(path),
                    "recovery": "rebuild-index",
                },
            ) from exc

        return {
            "ok": True,
            "entry": updated_entry.to_dict(),
            "index_path": str(index_path),
        }


def find_duplicate_ids(entries: list[DigestEntry]) -> list[dict[str, Any]]:
    by_id: dict[str, list[str]] = {}
    for e in entries:
        by_id.setdefault(e.id, []).append(str(e.path) if e.path else "")
    return [{"id": eid, "paths": paths} for eid, paths in sorted(by_id.items()) if len(paths) > 1]


def cmd_rebuild_index(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    digest_dir, _ = resolve_digest_dir(args.dir, cfg_path)
    ensure_initialized(digest_dir)
    with library_lock(digest_dir):
        entries = load_all_entries(digest_dir)
        index_path = write_index(digest_dir, entries)
        mismatched = [
            {"id": e.id, "path": str(e.path)} for e in entries if e.id_filename_mismatch and e.path is not None
        ]
        return {
            "ok": True,
            "digest_dir": str(digest_dir),
            "index_path": str(index_path),
            "entry_count": len(entries),
            "id_filename_mismatches": mismatched,
            "duplicate_ids": find_duplicate_ids(entries),
        }


def cmd_stats(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = default_config_path(args.config)
    digest_dir, _ = resolve_digest_dir(args.dir, cfg_path)
    entries = load_all_entries(digest_dir)

    by_kind = {k: 0 for k in VALID_KINDS}
    by_attribution = {"self": 0, "external": 0, "unverified": 0}
    tag_counts: dict[str, int] = {}
    concept_counts: dict[str, int] = {}
    total_reuses = 0
    mismatches: list[dict[str, str]] = []

    for entry in entries:
        by_kind[entry.kind] = by_kind.get(entry.kind, 0) + 1
        attr_key = entry.attribution if entry.attribution_valid else "unverified"
        by_attribution[attr_key] = by_attribution.get(attr_key, 0) + 1
        total_reuses += entry.reuse_count
        for t in entry.tags:
            tag_counts[t] = tag_counts.get(t, 0) + 1
        for c in entry.concepts:
            concept_counts[c] = concept_counts.get(c, 0) + 1
        if entry.id_filename_mismatch and entry.path is not None:
            mismatches.append({"id": entry.id, "path": str(entry.path)})

    top_tags = sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    top_concepts = sorted(concept_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    return {
        "ok": True,
        "digest_dir": str(digest_dir),
        "entry_count": len(entries),
        "by_kind": by_kind,
        "by_attribution": by_attribution,
        "total_reuses": total_reuses,
        "top_tags": [{"tag": k, "count": v} for k, v in top_tags],
        "top_concepts": [{"concept": k, "count": v} for k, v in top_concepts],
        "id_filename_mismatches": mismatches,
        "duplicate_ids": find_duplicate_ids(entries),
    }


def format_human(command: str, data: dict[str, Any]) -> str:
    if command == "config":
        if "config_exists" in data:
            status = "已初始化" if data["initialized"] else "未初始化"
            dir_text = data["digest_dir"] or "（未设置）"
            return f"配置文件：{data['config_path']}\n文摘库路径：{dir_text}（来源：{data['source']}，状态：{status}）"
        return f"已保存文摘库路径：{data['digest_dir']}\n配置文件：{data['config_path']}"

    if command == "init":
        return f"文摘库已就绪：{data['digest_dir']}（现有条目 {data['entry_count']} 条，索引：{data['index_path']}）"

    if command == "add":
        e = data["entry"]
        return f"已入库 {e['id']}（{e['kind']} / {e['attribution']} / {e['author']}）：{e['path']}"

    if command == "search":
        lines: list[str] = []
        if not data["results"]:
            lines.append(f"未找到匹配条目（文摘库：{data['digest_dir']}）。")
        else:
            lines.append(f"找到 {data['total_matches']} 条匹配（展示前 {len(data['results'])} 条）：")
            for idx, item in enumerate(data["results"], 1):
                e = item["entry"]
                attr = "本人原创" if e["attribution"] == "self" else f"外部引用·{e['author']}"
                lines.append(f"\n{idx}. [{e['id']}]（{attr}，已复用 {e['reuse_count']} 次，得分 {item['score']}）")
                lines.append(f"   「{e['text']}」")
                if e["source_title"] or e["source_ref"]:
                    lines.append(f"   出处：{e['source_title'] or e['source_ref']}")
                if item["match_reasons"]:
                    lines.append(f"   命中：{'；'.join(item['match_reasons'])}")
                if item["citation_note"]:
                    lines.append(f"   署名：{item['citation_note']}")
                if item["warnings"]:
                    lines.append(f"   提醒：{'；'.join(item['warnings'])}")
        skipped = data.get("skipped_unverified") or []
        if skipped:
            ids = ", ".join(s["id"] for s in skipped)
            lines.append(f"\n提醒：已跳过 {len(skipped)} 条归属待确认的条目（{ids}），补全归属后方可参与推荐。")
        return "\n".join(lines)

    if command == "get":
        e = data["entry"]
        attr_text = e["attribution"] if e["attribution_valid"] else f"待确认（{e['attribution_issue']}）"
        lines = [
            f"ID：{e['id']}（{e['kind']} / {attr_text} / {e['author'] or '-'}）",
            f"正文：{e['text']}",
            f"出处：{e['source_title'] or '-'} {e['source_ref']}".strip(),
            f"标签：{', '.join(e['tags']) or '-'} | 概念：{', '.join(e['concepts']) or '-'} | 场景：{', '.join(e['scenarios']) or '-'}",
            f"复用：{e['reuse_count']} 次（最近：{e['last_used_at'] or '-'}）",
        ]
        if e["why"]:
            lines.append(f"理由：{e['why']}")
        if e.get("id_filename_mismatch"):
            lines.append(f"提醒：文件名与 frontmatter id 不一致（路径：{e['path']}）")
        return "\n".join(lines)

    if command == "list":
        if not data["entries"]:
            return f"文摘库暂无符合条件的条目（{data['digest_dir']}）。"
        lines = [f"共 {data['count']} 条："]
        for e in data["entries"]:
            if not e["attribution_valid"]:
                attr = "待确认"
            elif e["attribution"] == "self":
                attr = "本人"
            else:
                attr = e["author"]
            lines.append(
                f"- {e['id']} | {e['kind']} | {attr} | 复用 {e['reuse_count']} | {escape_table_cell(e['text'], 48)}"
            )
        return "\n".join(lines)

    if command == "mark-used":
        e = data["entry"]
        return f"已记录复用：{e['id']}（累计 {e['reuse_count']} 次，最近：{e['last_used_at']}）"

    if command == "rebuild-index":
        return f"已重建索引：{data['index_path']}（共 {data['entry_count']} 条）"

    if command == "stats":
        lines = [
            f"文摘库：{data['digest_dir']}",
            f"条目总数：{data['entry_count']}（金句 {data['by_kind']['quote']} / 文摘 {data['by_kind']['excerpt']} / 概念卡 {data['by_kind']['concept']}）",
            f"归属分布：本人原创 {data['by_attribution']['self']} / 外部引用 {data['by_attribution']['external']} / 待确认 {data['by_attribution']['unverified']}",
            f"累计复用：{data['total_reuses']} 次",
        ]
        if data["top_tags"]:
            lines.append("常用标签：" + "，".join(f"{x['tag']}({x['count']})" for x in data["top_tags"]))
        if data["top_concepts"]:
            lines.append("高频概念：" + "，".join(f"{x['concept']}({x['count']})" for x in data["top_concepts"]))
        return "\n".join(lines)

    return json.dumps(data, ensure_ascii=False, indent=2)


def add_common_flags(parser: argparse.ArgumentParser, *, include_dir: bool = True) -> None:
    if include_dir:
        parser.add_argument("--dir", help="文摘库目录（优先级高于 GR_DIGEST_DIR 与配置文件）")
    parser.add_argument("--config", help="自定义配置文件路径（默认 ~/.config/gr-content-review/config.json）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")


def build_parser() -> argparse.ArgumentParser:
    parser = DigestArgumentParser(
        prog="digest.py",
        description="gr-content-review 个人文摘库管理脚本（纯 Markdown + YAML frontmatter，零外部依赖）",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=DigestArgumentParser)

    p_cfg = sub.add_parser("config", help="设置或查看默认文摘库路径")
    cfg_sub = p_cfg.add_subparsers(dest="config_action", required=True, parser_class=DigestArgumentParser)
    p_cfg_set = cfg_sub.add_parser("set-dir", help="保存默认文摘库目录")
    p_cfg_set.add_argument("path", help="文摘库目录路径")
    add_common_flags(p_cfg_set, include_dir=False)
    p_cfg_show = cfg_sub.add_parser("show", help="查看当前生效的文摘库路径配置")
    add_common_flags(p_cfg_show, include_dir=False)

    p_init = sub.add_parser("init", help="初始化文摘库目录、README 与 INDEX")
    p_init.add_argument("--force", action="store_true", help="重写由本工具生成的默认 README.md")
    add_common_flags(p_init)

    p_add = sub.add_parser("add", help="新增一条金句、文摘或概念卡（自动精确/近似查重）")
    p_add.add_argument("--text", help="原文内容（逐字保留）")
    p_add.add_argument("--text-file", help="从文件读取原文，传 - 表示 stdin")
    p_add.add_argument("--kind", choices=VALID_KINDS, default="quote", help="条目类型（默认 quote）")
    p_add.add_argument("--attribution", choices=VALID_ATTRIBUTIONS, default="self", help="归属（默认 self）")
    p_add.add_argument("--author", help="作者；外部引用时必填原作者")
    p_add.add_argument("--source-title", default="", help="来源稿件或文章标题（外部引用与 source-ref 至少填一项）")
    p_add.add_argument("--source-ref", default="", help="来源路径或 URL（外部引用与 source-title 至少填一项）")
    p_add.add_argument("--tags", action="append", help="主题标签（逗号分隔或重复传参）")
    p_add.add_argument("--concepts", action="append", help="关联概念（逗号分隔或重复传参）")
    p_add.add_argument("--scenarios", action="append", help="适用场景（逗号分隔或重复传参）")
    p_add.add_argument("--why", default="", help="摘录理由或适用前提")
    p_add.add_argument("--date", help="创建日期 YYYY-MM-DD（默认今天）")
    p_add.add_argument("--allow-near-dup", action="store_true", help="存在近似重复时仍允许入库")
    add_common_flags(p_add)

    p_search = sub.add_parser("search", help="按关键词、标签、概念或场景检索可复用条目")
    p_search.add_argument("--query", default="", help="检索词或核心判断句")
    p_search.add_argument("--tags", action="append", help="主题标签过滤/加权")
    p_search.add_argument("--concepts", action="append", help="核心概念过滤/加权")
    p_search.add_argument("--scenarios", action="append", help="适用场景过滤/加权")
    p_search.add_argument("--kind", choices=VALID_KINDS, help="限定条目类型")
    p_search.add_argument("--attribution", choices=VALID_ATTRIBUTIONS, help="限定归属")
    p_search.add_argument("--exclude-target", default="", help="排除已在指定目标稿件复用过或同源的条目")
    p_search.add_argument("--limit", type=int, default=5, help="最多返回条数（默认 5）")
    p_search.add_argument("--cooldown-days", type=int, default=DEFAULT_COOLDOWN_DAYS, help="近期复用提醒天数（默认 30）")
    p_search.add_argument("--today", help="基准日期 YYYY-MM-DD（默认今天）")
    add_common_flags(p_search)

    p_get = sub.add_parser("get", help="查看单条文摘详情")
    p_get.add_argument("id", help="条目 ID")
    add_common_flags(p_get)

    p_list = sub.add_parser("list", help="列出文摘条目")
    p_list.add_argument("--kind", choices=VALID_KINDS, help="按类型筛选")
    p_list.add_argument("--attribution", choices=(*VALID_ATTRIBUTIONS, "unverified"), help="按归属筛选")
    p_list.add_argument("--tag", help="按单个标签筛选")
    p_list.add_argument("--limit", type=int, help="限制返回条数")
    add_common_flags(p_list)

    p_used = sub.add_parser("mark-used", help="记录条目在某篇稿件中的一次复用")
    p_used.add_argument("id", help="条目 ID")
    p_used.add_argument("--target", required=True, help="复用的目标稿件路径或标题（建议优先用稳定路径）")
    p_used.add_argument("--note", default="", help="复用位置或用途说明")
    p_used.add_argument("--date", help="复用日期 YYYY-MM-DD（默认今天）")
    add_common_flags(p_used)

    p_rebuild = sub.add_parser("rebuild-index", help="根据 entries/*.md 重建 INDEX.md")
    add_common_flags(p_rebuild)

    p_stats = sub.add_parser("stats", help="查看文摘库统计信息")
    add_common_flags(p_stats)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    pre_dd = raw_argv[: raw_argv.index("--")] if "--" in raw_argv else raw_argv
    want_json = "--json" in pre_dd
    parser = build_parser()
    args: argparse.Namespace | None = None
    dispatch = {
        "config": cmd_config,
        "init": cmd_init,
        "add": cmd_add,
        "search": cmd_search,
        "get": cmd_get,
        "list": cmd_list,
        "mark-used": cmd_mark_used,
        "rebuild-index": cmd_rebuild_index,
        "stats": cmd_stats,
    }
    try:
        args = parser.parse_args(raw_argv)
        want_json = bool(getattr(args, "json", False)) or want_json
        result = dispatch[args.command](args)
    except DigestError as exc:
        if want_json:
            err_payload = {"ok": False, "error": str(exc), **exc.payload}
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return exc.code
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        if want_json:
            err_payload = {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 2

    if want_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_human(args.command, result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
