#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepSeek 源：query 语法拼装、响应映射、错误与重试、三源调度、fetch 兜底。

DeepSeek 没有站点/时间过滤字段，全靠写进 query 的语法，而语法与关键词共用 128 字符；
上游又忽略未知字段——拼错不报错，只能靠这里的用例守住。
"""

from __future__ import annotations

import argparse
import copy
import http.client
import io
import json
import socket
import time
import urllib.error
from datetime import date

import pytest

import config as cfgmod
import gr_search
import render
import sources

TODAY = date(2026, 10, 23)
# 模块导入早于 conftest 的 autouse 拦截，这里拿到的是真实实现，供测重试逻辑的用例恢复
REAL_DEEPSEEK_POST = sources._deepseek_post


@pytest.fixture
def cfg(tmp_path):
    conf = copy.deepcopy(cfgmod.DEFAULTS)
    conf["deepseek"]["api_key"] = "sk-deepseek-test-key-0123456789"
    conf["cache"]["enabled"] = False
    conf["cache"]["dir"] = str(tmp_path / "cache")
    conf["output"]["dump_dir"] = str(tmp_path / "runs")
    return conf


def _http_error(code, message="boom"):
    body = json.dumps({"error": {"message": message, "type": "x", "param": None, "code": "y"}})
    return urllib.error.HTTPError("https://api.deepseek.com", code, "err", {}, io.BytesIO(body.encode()))


def _result(url="https://a.example.com/1", **overrides):
    item = {"rerank_score": 2.1, "title": "标题", "url": url, "snippet": "短摘要",
            "summary": "长摘要" * 50, "content": "", "site_name": "示例站", "site_icon": None,
            "date": "2026-10-20T16:30:00Z", "authority": 3}
    item.update(overrides)
    return item


# ---------------------------------------------------------------- query 语法


def test_time_range_and_after_date_take_the_stricter_bound():
    query, warnings = sources.build_deepseek_query(
        "豆包 计费", {"time_range": "OneWeek", "after_date": "2026-10-20"}, today=TODAY)
    assert query == "豆包 计费 after:2026-10-20"
    assert not warnings


def test_explicit_span_keeps_before_even_when_end_is_in_the_future():
    past, _ = sources.build_deepseek_query("x", {"time_range": "2026-01-01..2026-03-31"}, today=TODAY)
    assert past == "x after:2026-01-01 before:2026-03-31"
    open_span, _ = sources.build_deepseek_query("x", {"time_range": "2026-10-01..2026-12-31"}, today=TODAY)
    assert open_span == "x after:2026-10-01 before:2026-12-31"


def test_future_span_conflicting_with_after_date_is_rejected():
    with pytest.raises(sources.DeepseekQueryError):
        sources.build_deepseek_query("x", {"time_range": "2026-10-01..2026-12-31",
                                          "after_date": "2027-01-01"}, today=TODAY)


def test_sites_are_or_joined_and_blocks_are_negated():
    query, _ = sources.build_deepseek_query(
        "x", {"sites": ["a.com", "b.com"], "block_hosts": ["c.net"]}, today=TODAY)
    assert query == "x site:a.com OR site:b.com -site:c.net"


def test_overflowing_exclusions_skip_source_instead_of_widening_search(cfg):
    """超长排除列表不能悄悄变成允许返回这些站点的搜索。"""
    opts = {"time_range": "2026-01-01..2026-03-31", "block_hosts": [
        "advertisements.example.com", "sponsored-results.example.org", "tracking-promotion.example.net"]}
    result = sources.deepseek_search(cfg, "x", "x", opts)
    assert result.error and "--block-hosts" in result.error
    assert not result.docs


def test_overflowing_sites_are_dropped_with_warning_and_query_stays_within_limit():
    sites = [f"very-long-subdomain-{i}.example.com" for i in range(20)]
    query, warnings = sources.build_deepseek_query("关键词" * 60, {"sites": sites}, today=TODAY)
    assert len(query) <= sources.DEEPSEEK_QUERY_MAX
    assert any("丢弃" in w for w in warnings)
    assert any("截断" in w for w in warnings)
    # 关键词至少保住最低额度，不会被语法挤光
    assert query.startswith("关键词" * 5)


def test_payload_omits_redundant_ori_question_and_clamps_count(cfg):
    payload, _ = sources.build_deepseek_payload("同一句", "同一句", {"count": 999}, cfg)
    assert payload == {"query": "同一句", "count": 50}
    payload, _ = sources.build_deepseek_payload("关键词", "原始问题？", {}, cfg)
    assert payload["ori_question"] == "原始问题？"
    assert "need_content" not in payload and "localization" not in payload


# ---------------------------------------------------------------- 响应映射


def test_map_prefers_content_then_summary_and_maps_authority():
    docs = sources._map_deepseek({"results": [
        _result(authority=4),
        _result(url="https://b.example.com", content="整页正文", authority=3),
        "垃圾项",
        _result(url="https://c.example.com", summary="", authority=-1, date=None),
    ]})
    assert [d.rank for d in docs] == [1, 2, 3]
    assert docs[0].body.startswith("长摘要") and docs[0].authority == 1
    assert docs[1].body == "整页正文" and docs[1].authority is None
    assert docs[2].body == "短摘要" and docs[2].publish is None
    assert {d.source for d in docs} == {"deepseek"}


def test_utc_date_is_converted_to_local_timezone():
    publish = sources._deepseek_publish("2026-10-20T16:30:00Z")
    assert publish and "T" in publish and not publish.endswith("Z")
    assert sources._deepseek_publish("不是日期") == "不是日期"


# ---------------------------------------------------------------- 调用、错误与重试


def test_missing_key_is_reported_without_network(cfg):
    cfg["deepseek"]["api_key"] = ""
    result = sources.deepseek_search(cfg, "x", "x", {})
    assert result.error and "DeepSeek API Key" in result.error


def test_retryable_status_is_retried_once(cfg, monkeypatch):
    calls = []

    def fake_post(url, payload, api_key, timeout):
        calls.append(url)
        if len(calls) == 1:
            raise _http_error(429)
        return {"results": [_result()]}

    monkeypatch.setattr(sources, "_deepseek_post", REAL_DEEPSEEK_POST)
    monkeypatch.setattr(sources, "_post_json", fake_post)
    monkeypatch.setattr(sources.time, "sleep", lambda _: None)
    result = sources.deepseek_search(cfg, "x", "x", {"no_cache": True})
    assert result.error is None and len(result.docs) == 1
    assert len(calls) == 2 and calls[0].endswith("/v1/tools/search")


def test_balance_error_is_not_retried_and_key_is_redacted(cfg, monkeypatch):
    secret = cfg["deepseek"]["api_key"]
    calls = []

    def fake_post(url, payload, api_key, timeout):
        calls.append(url)
        raise _http_error(402, f"insufficient balance for {secret}")

    monkeypatch.setattr(sources, "_deepseek_post", REAL_DEEPSEEK_POST)
    monkeypatch.setattr(sources, "_post_json", fake_post)
    result = sources.deepseek_search(cfg, "x", "x", {"no_cache": True})
    assert len(calls) == 1
    assert "HTTP 402" in result.error and "余额不足" in result.error
    assert secret not in result.error


def test_response_without_results_array_is_an_error(cfg, monkeypatch):
    monkeypatch.setattr(sources, "_deepseek_post", lambda *a, **k: {"oops": 1})
    assert "results" in sources.deepseek_search(cfg, "x", "x", {"no_cache": True}).error


# ---------------------------------------------------------------- 来源选择与三源调度


@pytest.mark.parametrize("value,expected", [
    ("all", ("doubao", "parallel", "deepseek")),
    ("both", ("doubao", "parallel")),
    ("deepseek,doubao", ("doubao", "deepseek")),
    ("parallel", ("parallel",)),
])
def test_parse_sources(value, expected):
    assert gr_search.parse_sources(value) == expected


@pytest.mark.parametrize("value", ["", "google", "doubao,bing"])
def test_parse_sources_rejects_unknown(value):
    assert gr_search.parse_sources(value) is None


def test_image_search_requires_doubao():
    args = argparse.Namespace(query="q", count=None, budget=None, source="deepseek", type="image",
                              time_range=None, after_date=None)
    assert "图片搜索只有豆包" in gr_search.validate_search_args(args)


def _stub_sources(monkeypatch, deepseek_docs=None):
    called = []

    def doubao(cfg, query, opts, dry_run=False):
        called.append("doubao")
        return sources.SourceResult("doubao", docs=[sources.Doc(
            url="https://shared.example.com/a", title="共同结果标题", body="豆包摘要", site="s",
            source="doubao", rank=1)])

    def parallel(cfg, objective, queries, opts, dry_run=False):
        called.append("parallel")
        return sources.SourceResult("parallel", docs=[sources.Doc(
            url="https://shared.example.com/a", title="共同结果标题", body="Parallel 摘录", site="",
            source="parallel", rank=1)])

    def deepseek(cfg, terms, ori_question, opts, dry_run=False):
        called.append(("deepseek", terms, ori_question))
        return sources.SourceResult("deepseek", docs=deepseek_docs or [])

    monkeypatch.setattr(sources, "doubao_search", doubao)
    monkeypatch.setattr(sources, "parallel_search", parallel)
    monkeypatch.setattr(sources, "deepseek_search", deepseek)
    return called


def _search(cfg, *argv):
    return gr_search.build_parser().parse_args(["search", *argv, "--json", "--no-cache"])


def test_default_is_doubao_plus_parallel_even_with_deepseek_key(cfg, monkeypatch, capsys):
    """DeepSeek 只能显式启用：配了密钥，默认搜索也不调它（32 题盲评里三源不优于两源）。"""
    called = _stub_sources(monkeypatch)
    args = _search(cfg, "问题")
    assert args.source == "both"
    gr_search.run_search(args, cfg)
    out = json.loads(capsys.readouterr().out)
    assert called == ["doubao", "parallel"]
    assert out["diagnostics"]["requested_sources"] == ["doubao", "parallel"]
    assert not out["errors"]


def test_source_all_without_key_reports_missing_key(cfg, monkeypatch, capsys):
    """all 是显式启用 DeepSeek，缺密钥要如实报出来，不能静默退回两源。"""
    cfg["deepseek"]["api_key"] = ""
    monkeypatch.setattr(sources, "_deepseek_post", lambda *a, **k: pytest.fail("不应发请求"))
    gr_search.run_search(_search(cfg, "问题", "--source", "all"), cfg)
    out = json.loads(capsys.readouterr().out)
    assert any("DeepSeek API Key" in e for e in out["errors"])


def test_explicit_deepseek_without_key_still_reports(cfg, monkeypatch, capsys):
    cfg["deepseek"]["api_key"] = ""
    monkeypatch.setattr(sources, "_deepseek_post", lambda *a, **k: pytest.fail("不应发请求"))
    gr_search.run_search(_search(cfg, "问题", "--source", "deepseek"), cfg)
    out = json.loads(capsys.readouterr().out)
    assert any("DeepSeek API Key" in e for e in out["errors"])


def test_three_sources_fuse_and_deepseek_gets_q_and_original_question(cfg, monkeypatch, capsys):
    shared = sources.Doc(url="https://shared.example.com/a", title="共同结果标题", body="DeepSeek 长摘要" * 10,
                         site="s", source="deepseek", rank=1)
    called = _stub_sources(monkeypatch, deepseek_docs=[shared])
    gr_search.run_search(_search(cfg, "原始问题？", "--q", "短 关键词", "--source", "all"), cfg)
    out = json.loads(capsys.readouterr().out)
    assert ("deepseek", "短 关键词", "原始问题？") in called
    assert out["docs"][0]["sources"] == {"doubao": 1, "parallel": 1, "deepseek": 1}
    assert out["diagnostics"]["fusion"]["weight_deepseek"] == 1.0


def test_three_source_hit_is_labelled(doc):
    item = doc(sources={"doubao": 1, "parallel": 2, "deepseek": 1})
    assert "三源" in render._meta_line(1, item)


# ---------------------------------------------------------------- fetch 兜底


def _fetch(cfg, capsys, urls, objective=None, max_chars=12000):
    args = argparse.Namespace(urls=urls, objective=objective, max_chars=max_chars, session_id=None)
    code = gr_search.run_fetch(args, cfg)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_fetch_fills_only_urls_parallel_missed_and_keeps_input_order(cfg, monkeypatch, capsys, page):
    monkeypatch.setattr(sources, "parallel_extract",
                        lambda *a, **k: ([page(2, url="https://example.com/2")], None,
                                         ["1 个 URL 抓取失败: https://example.com/1: fetch_error"]))
    asked = []

    def fake_fetch(cfg, urls, **kwargs):
        asked.extend(urls)
        return [{"url": u, "title": "补抓标题", "publish": None, "content": "补抓正文。" * 60,
                 "via": "deepseek"} for u in urls], []

    monkeypatch.setattr(sources, "deepseek_fetch", fake_fetch)
    code, out, _ = _fetch(cfg, capsys, ["https://example.com/1", "https://example.com/2"])
    assert code == 0 and asked == ["https://example.com/1"]
    assert out.index("补抓标题") < out.index("页面标题 2")
    assert "DeepSeek 补抓" in out and "由 DeepSeek Fetch 补抓" in out
    # 失败的 URL 已全部补上，Parallel 的失败告警不该再留着误导读者
    assert "个 URL 抓取失败" not in out


def test_fetch_recovers_from_total_parallel_failure(cfg, monkeypatch, capsys):
    monkeypatch.setattr(sources, "parallel_extract", lambda *a, **k: ([], "HTTP 402 no credit", []))
    monkeypatch.setattr(sources, "deepseek_fetch", lambda cfg, urls, **kwargs: (
        [{"url": urls[0], "title": "T", "publish": None, "content": "正文" * 200, "via": "deepseek"}], []))
    code, out, _ = _fetch(cfg, capsys, ["https://example.com/x"])
    assert code == 0 and "Parallel 抓取失败: HTTP 402" in out


def test_fetch_objective_selects_passages_from_full_page(cfg, monkeypatch, capsys):
    filler = "\n\n".join(f"无关段落 {i}。" + "填充文字" * 30 for i in range(40))
    content = filler + "\n\n## 计费说明\n\n每千次成功请求 5 元。\n\n" + filler
    monkeypatch.setattr(sources, "parallel_extract", lambda *a, **k: ([], "boom", []))
    monkeypatch.setattr(sources, "deepseek_fetch", lambda cfg, urls, **kwargs: (
        [{"url": urls[0], "title": "T", "publish": None, "content": content, "via": "deepseek"}], []))
    code, out, _ = _fetch(cfg, capsys, ["https://example.com/x"], objective="计费 每千次", max_chars=3000)
    assert code == 0 and "每千次成功请求 5 元" in out


def test_fetch_fallback_respects_switch_and_missing_key(cfg, monkeypatch, capsys):
    monkeypatch.setattr(sources, "parallel_extract", lambda *a, **k: ([], "boom", []))
    monkeypatch.setattr(sources, "deepseek_fetch", lambda *a, **k: pytest.fail("不应补抓"))
    cfg["deepseek"]["fetch_fallback"] = False
    assert _fetch(cfg, capsys, ["https://example.com/x"])[0] == 1
    cfg["deepseek"]["fetch_fallback"] = True
    cfg["deepseek"]["api_key"] = ""
    assert _fetch(cfg, capsys, ["https://example.com/x"])[0] == 1


def test_explicit_deepseek_fetch_skips_parallel_and_preserves_partial_success(cfg, monkeypatch, capsys):
    """直接抓取可替代单次 Parallel 请求，部分失败不能吞掉成功页或越过 URL 上限。"""
    monkeypatch.setattr(sources, "parallel_extract", lambda *a, **k: pytest.fail("不应调用 Parallel"))
    called = []

    def fake_fetch(conf, urls, deadline=None):
        called.extend(urls)
        return [{"url": urls[0], "title": "正文", "content": "有效正文。" * 100,
                 "via": "deepseek"}], [f"{u}: HTTP 404" for u in urls[1:]]

    monkeypatch.setattr(sources, "deepseek_fetch", fake_fetch)
    cfg["deepseek"]["fetch_fallback"] = False  # 只关闭自动补抓，不影响显式选择
    urls = [f"https://example.com/{i}" for i in range(21)]
    args = gr_search.build_parser().parse_args(["fetch", *urls, "--source", "deepseek", "--max-chars", "1200"])
    assert gr_search.run_fetch(args, cfg) == 0
    out = capsys.readouterr().out
    assert called == urls[:20]
    assert "有效正文" in out and "DeepSeek 抓取" in out and "HTTP 404" in out
    assert len(out) <= 1200 and "DeepSeek 补抓" not in out


@pytest.mark.parametrize("disabled", [True, False])
def test_explicit_deepseek_fetch_reports_unavailable_without_network(cfg, monkeypatch, capsys, disabled):
    if disabled:
        cfg["deepseek"]["enabled"] = False
    else:
        cfg["deepseek"]["api_key"] = ""
    monkeypatch.setattr(sources, "deepseek_fetch", lambda *a, **k: pytest.fail("不应发请求"))
    monkeypatch.setattr(sources, "parallel_extract", lambda *a, **k: pytest.fail("不应调用 Parallel"))
    args = gr_search.build_parser().parse_args(["fetch", "https://example.com/", "--source", "deepseek"])
    assert gr_search.run_fetch(args, cfg) == 1
    assert ("禁用" if disabled else "API Key") in capsys.readouterr().err


def test_explicit_parallel_fetch_never_falls_back(cfg, monkeypatch, capsys):
    monkeypatch.setattr(sources, "parallel_extract", lambda *a, **k: ([], "HTTP 404", []))
    monkeypatch.setattr(sources, "deepseek_fetch", lambda *a, **k: pytest.fail("显式单源不应补抓"))
    args = gr_search.build_parser().parse_args(["fetch", "https://example.com/", "--source", "parallel"])
    assert gr_search.run_fetch(args, cfg) == 1
    assert "HTTP 404" in capsys.readouterr().err


def test_fetch_one_rejects_bad_urls_locally_and_maps_404(cfg, monkeypatch):
    monkeypatch.setattr(sources, "_deepseek_post", lambda *a, **k: (_ for _ in ()).throw(_http_error(404)))
    pages, failures = sources.deepseek_fetch(cfg, ["ftp://x.com/a", "https://u:p@x.com", "https://x.com/missing"])
    assert pages == []
    assert "HTTP/HTTPS" in failures[0] and "用户名" in failures[1] and "无可用正文" in failures[2]


def test_redact_covers_deepseek_key(cfg):
    secret = cfg["deepseek"]["api_key"]
    assert secret not in sources.redact(f"echo {secret}", cfg)


# ---------------------------------------------------------------- 审查补充：边界与回归守卫


def test_query_exactly_at_limit_is_not_truncated():
    suffix = "after:2026-10-16"
    terms = "词" * (sources.DEEPSEEK_QUERY_MAX - len(suffix) - 1)
    query, warnings = sources.build_deepseek_query(terms, {"after_date": "2026-10-16"}, today=TODAY)
    assert len(query) == sources.DEEPSEEK_QUERY_MAX and not warnings


def test_truncation_does_not_leave_half_syntax_or_unpaired_quote():
    terms = '甲 乙 "精确 短语' + " 丙" * 80 + " site:"
    query, _ = sources.build_deepseek_query(terms, {}, today=TODAY)
    assert query.count('"') % 2 == 0
    assert not query.endswith((":", "-")) and len(query) <= sources.DEEPSEEK_QUERY_MAX


def test_contradictory_time_window_skips_deepseek(cfg):
    opts = {"time_range": "2026-10-01..2026-10-05", "after_date": "2026-10-10"}
    with pytest.raises(sources.DeepseekQueryError):
        sources.build_deepseek_query("x", opts, today=TODAY)
    assert "时间条件矛盾" in sources.deepseek_search(cfg, "x", "x", opts).error


def test_site_that_cannot_fit_skips_instead_of_searching_whole_web(cfg):
    result = sources.deepseek_search(cfg, "x", "x", {"sites": ["a" * 120 + ".com"]})
    assert result.error and "--sites" in result.error


def test_explicitly_named_but_disabled_deepseek_reports_disabled(cfg):
    cfg["deepseek"]["enabled"] = False
    assert "已在配置中禁用" in sources.deepseek_search(cfg, "x", "x", {}).error


def test_both_never_calls_deepseek_even_with_key(cfg, monkeypatch, capsys):
    called = _stub_sources(monkeypatch)
    gr_search.run_search(_search(cfg, "问题", "--source", "both"), cfg)
    capsys.readouterr()
    assert called == ["doubao", "parallel"]


@pytest.mark.parametrize("has_card", [True, False])
def test_card_shortcircuit_with_three_sources(cfg, monkeypatch, capsys, has_card):
    called = _stub_sources(monkeypatch)
    original = sources.doubao_search

    def doubao(cfg, query, opts, dry_run=False):
        result = original(cfg, query, opts)
        result.cards = [{"CardType": "weather"}] if has_card else []
        return result

    monkeypatch.setattr(sources, "doubao_search", doubao)
    gr_search.run_search(_search(cfg, "问题", "--card-shortcircuit", "--source", "all"), cfg)
    out = json.loads(capsys.readouterr().out)
    names = [c if isinstance(c, str) else c[0] for c in called]
    assert names == (["doubao"] if has_card else ["doubao", "parallel", "deepseek"])
    assert out["diagnostics"]["dispatch"] == "card_shortcircuit"


def test_one_unexpected_failure_does_not_drop_other_pages(cfg, monkeypatch):
    def fake_post(cfg, path, payload, timeout, retry=True):
        if payload["url"].endswith("/bad"):
            raise http.client.IncompleteRead(b"partial")
        return {"title": "好", "content": "正文" * 50}

    monkeypatch.setattr(sources, "_deepseek_post", fake_post)
    pages, failures = sources.deepseek_fetch(cfg, ["https://x.com/good", "https://x.com/bad"])
    assert [p["url"] for p in pages] == ["https://x.com/good"]
    assert len(failures) == 1 and "IncompleteRead" in failures[0]


def test_fetch_deadline_skips_unstarted_urls_and_caps_timeout(cfg, monkeypatch):
    seen = []

    def fake_post(cfg, path, payload, timeout, retry=True):
        seen.append((timeout, retry))
        return {"title": "t", "content": "正文" * 50}

    monkeypatch.setattr(sources, "_deepseek_post", fake_post)
    pages, failures = sources.deepseek_fetch(cfg, ["https://x.com/a"], deadline=time.monotonic() + 1)
    assert not pages and "未尝试" in failures[0] and not seen
    sources.deepseek_fetch(cfg, ["https://x.com/a"], deadline=time.monotonic() + 10)
    assert seen and seen[0][0] <= 10 and seen[0][1] is False


@pytest.mark.parametrize("reason,retried", [
    (ConnectionResetError("reset"), True),
    (socket.gaierror("dns"), False),
    (TimeoutError("read timed out"), False),
])
def test_only_transient_network_errors_are_retried(cfg, monkeypatch, reason, retried):
    calls = []

    def fake_post(url, payload, api_key, timeout):
        calls.append(url)
        raise urllib.error.URLError(reason)

    monkeypatch.setattr(sources, "_deepseek_post", REAL_DEEPSEEK_POST)
    monkeypatch.setattr(sources, "_post_json", fake_post)
    monkeypatch.setattr(sources.time, "sleep", lambda _: None)
    assert sources.deepseek_search(cfg, "x", "x", {"no_cache": True}).error
    assert len(calls) == (2 if retried else 1)


# ---------------------------------------------------------------- 实测后的校准


def test_fetch_content_markdown_escapes_are_removed_outside_code(cfg, monkeypatch):
    content = "\\# 标题\n\n2026\\-10\\-21 18\\:10 发布\n\n```\nC:\\\\dir \\# 原样\n```\n\n行内 `a\\_b` 保留"
    monkeypatch.setattr(sources, "_deepseek_post", lambda *a, **k: {"title": "t", "content": content})
    pages, _ = sources.deepseek_fetch(cfg, ["https://x.com/a"])
    text = pages[0]["content"]
    assert text.startswith("# 标题") and "2026-10-21 18:10" in text
    assert "C:\\\\dir \\# 原样" in text and "`a\\_b`" in text


@pytest.mark.parametrize("code", [
    "``a`b\\_c``", "```a``b\\_c```", "``a`b\nc\\_d``", "`a\\_b`",
])
def test_unescape_preserves_complete_inline_code_spans(code):
    """代码跨度使用等长定界符，内部较短反引号及换行不结束代码。"""
    text = "正文\\: " + code + " 尾部\\!"
    assert sources._unescape_markdown(text) == "正文: " + code + " 尾部!"


def test_longer_representative_without_date_keeps_existing_publish_only():
    import fusion
    doubao = sources.Doc(url="https://x.com/a", title="t", body="短", site="x", source="doubao", rank=1,
                         publish="2026-10-01T08:00:00+08:00", authority=1)
    deepseek = sources.Doc(url="https://x.com/a", title="t", body="长" * 50, site="x", source="deepseek", rank=1)
    merged = fusion.merge([doubao, deepseek])
    assert len(merged) == 1
    assert merged[0].body_source == "deepseek"
    assert merged[0].publish == "2026-10-01T08:00:00+08:00"
    # 权威度描述的是代表那一份结果，不跨源混搭
    assert merged[0].authority is None
