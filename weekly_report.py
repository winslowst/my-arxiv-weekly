#!/usr/bin/env python3
"""Weekly paper digest for my-arxiv-weekly.

Read-only aggregator: reads docs/cv-arxiv-daily.json (arXiv papers), queries
OpenAlex, Crossref (Elsevier/Wiley/OUP/UChicago/INFORMS/Springer/T&F + curated
core journals), NBER Working Papers, and optional Elsevier Scopus for the
previous complete week, merges/deduplicates, enriches abstracts, and exports an
Obsidian note (primary) or optional email digest. Never writes repository data
files and never creates a commit.

Only the Python standard library plus PyYAML / requests (already in
requirements.txt) and the local journal_sources module are used.

    python weekly_report.py                                 # dry-run preview
    python weekly_report.py --obsidian --vault-dir <dir>    # write Obsidian note
    python weekly_report.py --export-json out.json          # export structured JSON
    python weekly_report.py --now 2026-12-22                # target week ending 2026-12-21
    python weekly_report.py --send                          # send email (needs Secrets)
"""

import argparse
import datetime as dt
import html
import json
import logging
import os
import re
import smtplib
import time
from collections import defaultdict
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate

import yaml

from journal_sources import (
    SourceUnavailable,
    enrich_abstracts_arxiv,
    enrich_abstracts_openalex,
    fetch_crossref_journals_batch,
    fetch_crossref_keyword,
    fetch_elsevier,
    fetch_nber,
    fetch_openalex,
    make_record,
    normalize_title,
)

# China has no DST; a fixed +08:00 avoids zoneinfo/tzdata issues on Windows.
TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")

log = logging.getLogger("weekly_report")

ROW_RE = re.compile(
    r"\|\*\*(\d{4}-\d{2}-\d{2})\*\*\|\*\*(.*?)\*\*\|(.*?)\|"
    r"\[([^\]]+)\]\(([^)]+)\)\|(.*?)\|\s*$", re.S)
CODE_URL_RE = re.compile(r"https?://[^)\s]+")
SOURCE_LABELS = {
    "arxiv": "arXiv",
    "openalex": "OpenAlex",
    "crossref": "Crossref",
    "nber": "NBER",
    "elsevier": "Elsevier Scopus",
}
ALL_SOURCES = ("arxiv", "openalex", "crossref", "nber", "elsevier")


def load_dotenv(path=None):
    """Load KEY=VALUE from a local .env into os.environ without overwriting."""
    candidates = []
    if path:
        candidates.append(path)
    candidates.append(os.path.join(os.getcwd(), ".env"))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    for candidate in candidates:
        if not os.path.exists(candidate):
            continue
        with open(candidate, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
        return


def load_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def week_window(now=None, days=7):
    """Previous complete week: [Monday-7d, Monday) in UTC+8, left-closed."""
    now = now or dt.datetime.now(TZ)
    local_date = now.astimezone(TZ).date()
    end = local_date - dt.timedelta(days=local_date.weekday())
    start = end - dt.timedelta(days=int(days))
    return start, end


def parse_row(row):
    """Parse one markdown row stored in docs/cv-arxiv-daily.json."""
    match = ROW_RE.match(row or "")
    if not match:
        return None
    date_str, title, authors, arxiv_id, paper_url, code_cell = match.groups()
    code_url = None
    if code_cell and code_cell.strip() != "null":
        code_match = CODE_URL_RE.search(code_cell)
        code_url = code_match.group(0).rstrip(")") if code_match else None
    return {
        "date": date_str,
        "title": title.strip(),
        "authors": authors.strip(),
        "arxiv_id": re.sub(r"v\d+$", "", arxiv_id.strip()),
        "paper_url": paper_url.strip(),
        "code_url": code_url,
    }


def _passes_title_gate(title, gate):
    if not gate:
        return True
    title_l = (title or "").lower()
    return any(str(kw).lower() in title_l for kw in gate)


def _is_excluded(record, exclude_sources, exclude_title_patterns):
    journal_l = (record.get("journal") or "").lower()
    if journal_l and any(src in journal_l for src in exclude_sources):
        return "source"
    title_l = (record.get("title") or "").lower()
    if not title_l or any(pat in title_l for pat in exclude_title_patterns):
        return "title"
    return None


def collect_arxiv(path, whitelist, start, end, max_per_topic,
                  gates=None, gate_arxiv=True):
    """Read-only: pick whitelisted topics whose updated date is in the window."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        log.warning("arXiv json unavailable: %s", type(exc).__name__)
        return [], ["arXiv JSON 读取失败（%s）" % type(exc).__name__]

    by_topic = defaultdict(list)
    gated_out = 0
    for topic, papers in (data or {}).items():
        if topic not in whitelist:
            continue
        gate = (gates or {}).get(topic) if gate_arxiv else None
        for _, row in (papers or {}).items():
            parsed = parse_row(row)
            if not parsed:
                continue
            if not (start.isoformat() <= parsed["date"] < end.isoformat()):
                continue
            if gate and not _passes_title_gate(parsed["title"], gate):
                gated_out += 1
                continue
            by_topic[topic].append(make_record(
                "arxiv", topic, parsed["title"], parsed["authors"],
                parsed["date"], "updated", parsed["paper_url"],
                arxiv_id=parsed["arxiv_id"], code_url=parsed["code_url"]))

    records = []
    for topic, items in by_topic.items():
        items.sort(key=lambda r: r["date"], reverse=True)
        records.extend(items[:max_per_topic])

    notes = []
    if gated_out:
        notes.append("arXiv 相关性闸门剔除 %d 篇跨领域噪声" % gated_out)
    return records, notes


def collect_journals(wr, whitelist, start, end):
    """Query enabled journal & working-paper sources; one failing never aborts."""
    records, notes = [], []
    sources = wr.get("sources") or {}
    queries = wr.get("journal_queries") or {}
    gates = wr.get("journal_title_gate") or {}
    timeout = wr.get("request_timeout", 20)
    max_results = wr.get("max_results_per_source", 30)
    openalex_cfg = wr.get("openalex") or {}
    elsevier_cfg = wr.get("elsevier") or {}
    exclude_sources = [str(s).lower() for s in (wr.get("exclude_sources") or [])]
    exclude_titles = [str(p).lower() for p in (wr.get("exclude_title_patterns") or [])]

    dropped_noise = 0
    gated_out = 0

    def accept(record, topic, require_gate=True):
        nonlocal dropped_noise, gated_out
        if _is_excluded(record, exclude_sources, exclude_titles):
            dropped_noise += 1
            return False
        if require_gate and not _passes_title_gate(record.get("title"), gates.get(topic)):
            gated_out += 1
            return False
        return True

    # 1. OpenAlex (journal articles only by default)
    if sources.get("openalex"):
        try:
            only_journal = bool(openalex_cfg.get("only_journal_articles", True))
            for topic, query in queries.items():
                if topic not in whitelist:
                    continue
                found = fetch_openalex(
                    query, start, end, topic,
                    api_key=os.environ.get("OPENALEX_API_KEY") or None,
                    max_results=max_results, timeout=timeout,
                    only_journal_articles=only_journal)
                for rec in found:
                    if accept(rec, topic, require_gate=True):
                        records.append(rec)
                time.sleep(0.2)
        except SourceUnavailable as exc:
            notes.append("OpenAlex：%s" % exc)
            log.warning("source skipped: OpenAlex (%s)", exc)

    # 2. Crossref: curated core journals (Elsevier/Wiley/OUP/UChicago/INFORMS/SAGE)
    #    batched by direction + keyword discovery across journal articles
    if sources.get("crossref"):
        cr_journals = wr.get("crossref_journals") or {}
        failed_topics = []
        for topic, journal_list in cr_journals.items():
            if topic not in whitelist or not journal_list:
                continue
            try:
                found = fetch_crossref_journals_batch(
                    journal_list, start, end, topic,
                    max_results=100, timeout=timeout)
                for rec in found:
                    req_gate = bool(rec.pop("_require_gate", False))
                    if accept(rec, topic, require_gate=req_gate):
                        records.append(rec)
            except SourceUnavailable as exc:
                failed_topics.append(topic)
                log.warning("Crossref core journals skipped (%s): %s", topic, exc)
            time.sleep(0.2)
        if failed_topics:
            notes.append("Crossref 核心刊部分方向跳过（%s）" % "、".join(failed_topics))

        try:
            for topic, query in queries.items():
                if topic not in whitelist:
                    continue
                found = fetch_crossref_keyword(
                    query, start, end, topic,
                    max_results=max_results, timeout=timeout)
                for rec in found:
                    if accept(rec, topic, require_gate=True):
                        records.append(rec)
                time.sleep(0.2)
        except SourceUnavailable as exc:
            notes.append("Crossref 关键词检索：%s" % exc)
            log.warning("source skipped: Crossref keyword (%s)", exc)

    # 3. NBER Working Papers (Crossref prefix 10.3386 + RSS abstract supplement)
    if sources.get("nber"):
        try:
            active_gates = {t: gates.get(t, []) for t in whitelist if gates.get(t)}
            found = fetch_nber(start, end, active_gates, timeout=timeout)
            for rec in found:
                if accept(rec, rec["topic"], require_gate=False):
                    records.append(rec)
        except SourceUnavailable as exc:
            notes.append("NBER：%s" % exc)
            log.warning("source skipped: NBER (%s)", exc)

    # 4. Elsevier Scopus (official API; gracefully skipped without key)
    if sources.get("elsevier"):
        try:
            for topic, query in queries.items():
                if topic not in whitelist:
                    continue
                found = fetch_elsevier(
                    query, start, end, topic,
                    api_key=os.environ.get("ELSEVIER_API_KEY") or None,
                    max_results=elsevier_cfg.get("max_results", max_results),
                    timeout=timeout, view=elsevier_cfg.get("view", ""))
                for rec in found:
                    if accept(rec, topic, require_gate=True):
                        records.append(rec)
                time.sleep(0.2)
        except SourceUnavailable as exc:
            notes.append("Elsevier Scopus：%s" % exc)
            log.warning("source skipped: Elsevier Scopus (%s)", exc)

    if dropped_noise:
        notes.append("过滤非期刊/噪声条目 %d 篇" % dropped_noise)
    if gated_out:
        notes.append("标题相关性闸门剔除 %d 篇" % gated_out)
    return records, notes


def _merge_two(existing, incoming):
    """Merge richer metadata from duplicate records across sources."""
    if incoming.get("is_core_journal") and not existing.get("is_core_journal"):
        existing["is_core_journal"] = True
    if not existing.get("abstract") and incoming.get("abstract"):
        existing["abstract"] = incoming["abstract"]
    if not existing.get("journal") and incoming.get("journal"):
        existing["journal"] = incoming["journal"]
    if not existing.get("publisher") and incoming.get("publisher"):
        existing["publisher"] = incoming["publisher"]
    if not existing.get("doi") and incoming.get("doi"):
        existing["doi"] = incoming["doi"]
        if not existing.get("url"):
            existing["url"] = "https://doi.org/" + incoming["doi"]
    if not existing.get("code_url") and incoming.get("code_url"):
        existing["code_url"] = incoming["code_url"]
    return existing


def merge_dedup(records, max_per_topic, max_per_journal=None):
    """DOI -> arXiv id -> normalized title; prioritize core journals & newest.

    When ``max_per_journal`` is set, caps how many papers a single journal may
    occupy within a topic so one bulk issue never crowds out other sources.
    """
    unique = {}
    by_norm_title = {}
    ordered = sorted(
        records,
        key=lambda r: (bool(r.get("is_core_journal")), bool(r.get("abstract")), r["date"]),
        reverse=True,
    )
    for record in ordered:
        key = record["dedup_key"]
        ntitle = normalize_title(record.get("title"))
        if key in unique:
            _merge_two(unique[key], record)
            continue
        if ntitle and ntitle in by_norm_title:
            _merge_two(by_norm_title[ntitle], record)
            continue
        unique[key] = dict(record)
        if ntitle:
            by_norm_title[ntitle] = unique[key]

    groups = defaultdict(list)
    for record in unique.values():
        groups[record["topic"]].append(record)
    for topic in groups:
        groups[topic].sort(
            key=lambda r: (bool(r.get("is_core_journal")), r["date"]),
            reverse=True,
        )
        if max_per_journal and int(max_per_journal) > 0:
            cap = int(max_per_journal)
            picked, jcounts = [], defaultdict(int)
            for rec in groups[topic]:
                jkey = (rec.get("journal") or rec.get("source") or "").lower()
                if jkey and jcounts[jkey] >= cap:
                    continue
                jcounts[jkey] += 1
                picked.append(rec)
                if len(picked) >= max_per_topic:
                    break
            groups[topic] = picked
        else:
            groups[topic] = groups[topic][:max_per_topic]
    return groups


def render(groups, order, start, end, now, wr, notes, sources_enabled):
    all_records = [r for topic in order for r in groups.get(topic, [])]
    total = len(all_records)
    with_code = sum(1 for r in all_records if r.get("code_url"))
    with_abs = sum(1 for r in all_records if r.get("abstract"))
    by_source = defaultdict(int)
    for record in all_records:
        by_source[record["source"]] += 1

    iso_year, iso_week, _ = start.isocalendar()
    week_tag = "%s-W%02d" % (iso_year, iso_week)
    subject = str(wr.get("subject_template", "论文周报 {week}｜{start} ~ {end}")).format(
        week=week_tag, start=start.isoformat(), end=end.isoformat())
    generated = now.astimezone(TZ).strftime("%Y-%m-%d %H:%M")
    source_names = [SOURCE_LABELS.get(s, s) for s in sources_enabled]

    lines = [
        subject,
        "",
        "生成时间：%s（UTC+8）" % generated,
        "汇总范围：%s 00:00 ≤ 论文日期 < %s 00:00（Asia/Shanghai，%s 天，左闭右开）"
        % (start.isoformat(), end.isoformat(), wr.get("window_days", 7)),
        "数据源：%s" % "、".join(source_names),
    ]
    if notes:
        lines.append("本期数据说明：" + "；".join(notes))
    lines += [
        "",
        "本期共 %d 篇（含摘要 %d 篇）" % (total, with_abs),
        "按方向：" + (" / ".join("%s %d" % (t, len(groups.get(t, []))) for t in order)
                     or "无"),
        "按来源：" + (" / ".join("%s %d" % (SOURCE_LABELS.get(k, k), v)
                              for k, v in sorted(by_source.items())) or "无"),
        "含代码链接：%d 篇（%s）" % (
            with_code, ("%.1f%%" % (100.0 * with_code / total)) if total else "—"),
        "",
    ]

    if total == 0:
        lines += ["本周无新增论文。", ""]
    for topic in order:
        items = groups.get(topic, [])
        if not items:
            continue
        lines += ["─" * 34, "【%s】（%d 篇）" % (topic, len(items))]
        for idx, record in enumerate(items, 1):
            core_tag = "★" if record.get("is_core_journal") else ""
            lines.append(
                " %d. %s[%s] %s（%s）%s"
                % (idx, core_tag, SOURCE_LABELS.get(record["source"], record["source"]),
                   record["date"], record["date_basis"], record["title"]))
            detail = ["   作者：%s" % record["authors"]]
            if record.get("journal"):
                detail.append("期刊：%s" % record["journal"])
            if record.get("doi"):
                detail.append("DOI：%s" % record["doi"])
            elif record.get("arxiv_id"):
                detail.append("arXiv：%s" % record["arxiv_id"])
            detail.append("链接：%s" % (record["url"] or "—"))
            if record.get("code_url"):
                detail.append("代码：%s" % record["code_url"])
            lines.append("｜".join(detail))
        lines.append("")

    lines += [
        "─" * 34,
        "仓库：%s" % wr.get("repo_readme_url", ""),
        "口径说明：arXiv 按 updated，OpenAlex 按 publication_date，Crossref/NBER 按 created，"
        "Elsevier Scopus 按 coverDate 筛选；按 DOI → arXiv ID → 标题归一化去重。",
    ]
    body_text = "\n".join(lines)

    if str(wr.get("format", "text")).lower() == "html":
        esc = html.escape
        parts = [
            '<html><body style="font-family:-apple-system,Segoe UI,Arial,sans-serif;'
            'font-size:14px;line-height:1.7;color:#222;max-width:860px;margin:0 auto">',
            '<h2 style="border-bottom:2px solid #2563eb;padding-bottom:6px">%s</h2>' % esc(subject),
            '<p style="color:#555;font-size:13px">生成时间：%s（UTC+8）｜窗口：%s ~ %s｜数据源：%s</p>'
            % (esc(generated), esc(start.isoformat()), esc(end.isoformat()), esc("、".join(source_names))),
            '<p><b>本期共 %d 篇</b>（含摘要 %d 篇）｜按方向：%s｜按来源：%s</p>'
            % (
                total, with_abs,
                esc(" / ".join("%s %d" % (t, len(groups.get(t, []))) for t in order) or "无"),
                esc(" / ".join("%s %d" % (SOURCE_LABELS.get(k, k), v)
                               for k, v in sorted(by_source.items())) or "无"),
            ),
        ]
        if notes:
            parts.append('<p style="color:#666;font-size:12px">数据说明：%s</p>' % esc("；".join(notes)))
        for topic in order:
            items = groups.get(topic, [])
            if not items:
                continue
            parts.append('<h3 style="margin-top:20px;color:#1e3a8a">%s（%d 篇）</h3><ol>' % (esc(topic), len(items)))
            for rec in items:
                badge = "★ " if rec.get("is_core_journal") else ""
                url = rec.get("url") or ""
                title_html = ('<a href="%s">%s</a>' % (esc(url), esc(rec["title"]))
                              if url else esc(rec["title"]))
                meta = [SOURCE_LABELS.get(rec["source"], rec["source"]),
                        "%s (%s)" % (rec["date"], rec["date_basis"]),
                        rec["authors"]]
                if rec.get("journal"):
                    meta.append(rec["journal"])
                parts.append('<li style="margin-bottom:8px"><b>%s%s</b><br>'
                             '<span style="color:#555;font-size:12px">%s</span></li>'
                             % (badge, title_html, esc("｜".join(meta))))
            parts.append("</ol>")
        parts.append('<hr><p style="color:#777;font-size:12px">仓库：<a href="%s">%s</a></p></body></html>'
                     % (esc(wr.get("repo_readme_url", "")), esc(wr.get("repo_readme_url", ""))))
        return subject, "\n".join(parts), "html"
    return subject, body_text, "plain"


def render_obsidian(groups, order, start, end, now, wr, notes, sources_enabled):
    """Render an Obsidian-ready Markdown note aligned with 论文周报模板.md."""
    all_records = [r for topic in order for r in groups.get(topic, [])]
    total = len(all_records)
    with_code = sum(1 for r in all_records if r.get("code_url"))
    with_abs = sum(1 for r in all_records if r.get("abstract"))
    by_source = defaultdict(int)
    for record in all_records:
        by_source[record["source"]] += 1

    iso_year, iso_week, _ = start.isocalendar()
    week_tag = "%d-W%02d" % (iso_year, iso_week)
    source_names = [SOURCE_LABELS.get(s, s) for s in sources_enabled]

    def y(value):
        return str(value).replace('"', "'").replace("\n", " ")

    lines = [
        "---",
        'title: "论文周报 %s"' % y(week_tag),
        'aliases: ["%s 周报"]' % y(week_tag),
        "tags:",
        "  - paper-digest",
        "  - weekly-digest",
        'created: "%s"' % now.astimezone(TZ).strftime("%Y-%m-%d"),
        'period_start: "%s"' % start.isoformat(),
        'period_end: "%s"' % end.isoformat(),
        'source: "%s"' % y(" + ".join(source_names)),
        "total: %d" % total,
        "with_abstract: %d" % with_abs,
        "counts:",
    ]
    for topic in order:
        lines.append('  "%s": %d' % (y(topic), len(groups.get(topic, []))))
    lines += [
        "evidence_status: metadata_only",
        'brief_basis: "OpenAlex / Crossref / arXiv / NBER abstracts; title-level where unavailable"',
        "---",
        "",
        "# 论文周报 %s（%s ~ %s）" % (week_tag, start, end),
        "",
        "> 本笔记由 `weekly_report.py` 自动生成，仅含元数据（题名 / 作者 / 期刊 / DOI / 日期）与可得摘要。",
        "> `evidence_status: metadata_only`：未逐字核对全文，不可当作精读笔记引用。",
        "",
        "## 目录",
        "",
        "- [[#本期速览]]",
        "- [[#分方向清单]]",
    ]
    for topic in order:
        items = groups.get(topic, [])
        if items:
            lines.append("  - [[#%s（%d 篇）|%s（%d 篇）]]" % (topic, len(items), topic, len(items)))
    lines += [
        "- [[#全量清单]]",
        "- [[#口径与局限]]",
        "",
        "## 本期速览",
        "",
        "- 汇总范围：%s 00:00 ≤ 论文日期 < %s 00:00（Asia/Shanghai，%d 天，左闭右开）。"
        % (start, end, wr.get("window_days", 7)),
        "- 本期共 **%d 篇**（含摘要 %d 篇，仅题名 %d 篇）；按方向：%s。"
        % (total, with_abs, total - with_abs,
           " / ".join("%s %d" % (t, len(groups.get(t, []))) for t in order) or "无"),
        "- 按来源：%s；含代码链接 %d 篇。"
        % (" / ".join("%s %d" % (SOURCE_LABELS.get(k, k), v)
                      for k, v in sorted(by_source.items())) or "无", with_code),
    ]
    if notes:
        lines.append("- 数据说明：%s。" % "；".join(notes))
    lines += ["", "## 分方向清单", ""]

    if total == 0:
        lines += ["本周无新增论文。", ""]
    for topic in order:
        items = groups.get(topic, [])
        if not items:
            continue
        lines += ["### %s（%d 篇）" % (topic, len(items)), ""]
        for idx, record in enumerate(items, 1):
            core_mark = "★ " if record.get("is_core_journal") else ""
            title_zh = ("（中文：%s）" % record["title_zh"]) if record.get("title_zh") else ""
            abs_tag = "" if record.get("abstract") else "（无摘要）"
            lines.append(
                "%d. %s**%s**%s（%s，%s）%s"
                % (idx, core_mark, record["title"], title_zh,
                   record["date"], record["date_basis"], abs_tag))
            detail = [
                "来源：%s" % SOURCE_LABELS.get(record["source"], record["source"]),
                "作者：%s" % record["authors"],
            ]
            if record.get("journal"):
                detail.append("期刊：%s" % record["journal"])
            if record.get("doi"):
                detail.append("DOI：[%s](https://doi.org/%s)" % (record["doi"], record["doi"]))
            elif record.get("arxiv_id"):
                detail.append("arXiv：%s" % record["arxiv_id"])
            detail.append("链接：%s" % (record["url"] or "—"))
            if record.get("code_url"):
                detail.append("代码：%s" % record["code_url"])
            lines.append("   - " + "｜".join(detail))
            if record.get("brief_zh"):
                lines.append("   - 简介（中）：%s" % record["brief_zh"])
            if record.get("brief_en"):
                lines.append("   - Brief (EN): %s" % record["brief_en"])
        lines.append("")

    lines += [
        "## 全量清单",
        "",
        "| # | 方向 | 题名 | 来源 / 期刊 | 日期 | 摘要 | 链接 |",
        "|---|---|---|---|---|---|---|",
    ]
    seq = 0
    for topic in order:
        for record in groups.get(topic, []):
            seq += 1
            title_cell = record["title"].replace("|", "\\|")
            if record.get("title_zh"):
                title_cell += "（中文：%s）" % record["title_zh"].replace("|", "\\|")
            src_cell = (record.get("journal") or SOURCE_LABELS.get(record["source"], record["source"])).replace("|", "\\|")
            link_cell = ("[%s](%s)" % (record["doi"], record["url"]) if record.get("doi")
                         else ("[link](%s)" % record["url"] if record.get("url") else "—"))
            lines.append("| %d | %s | %s | %s | %s | %s | %s |" % (
                seq, topic, title_cell, src_cell, record["date"],
                "有" if record.get("abstract") else "无", link_cell))

    lines += [
        "",
        "## 口径与局限",
        "",
        "- 窗口：`%s` ~ `%s`（Asia/Shanghai，左闭右开）。" % (start, end),
        "- 筛选口径：arXiv 按 `updated`，OpenAlex 按 `publication_date`（仅期刊论文 `type:article`），"
        "Crossref / NBER 按 DOI 登记日 `created`，Elsevier Scopus 按 `coverDate`。",
        "- 去重：按 DOI → arXiv ID → 标题归一化去重，合并跨源摘要与核心期刊标记（★ 表示核心监测刊 / NBER）。",
        "- 只取元数据与公开摘要，不抓全文；无摘要条目仅作题名级提示，不推断结论。",
        "- 单源失败自动降级并在「数据说明」标注，不中断周报。",
        "",
    ]
    return "\n".join(lines) + "\n"


def append_obsidian_index(index_path, week_tag, start, end, note_name, total,
                          title_zh_status="待补", brief_status="待补"):
    """Insert or update one row in the Obsidian weekly-digest index note.

    Supports both the 6-column table (周次|窗口|收录|中文题名|简介|笔记) and the
    legacy 4-column table automatically.
    """
    wiki = note_name[:-3] if note_name.endswith(".md") else note_name
    wiki_token = "[[%s]]" % wiki
    header6 = [
        "# 周报索引", "",
        "> 由周报脚本维护；每条指向一篇 `metadata_only` 的周报笔记。", "",
        "| 周次 | 窗口 | 收录 | 中文题名 | 简介 | 笔记 |",
        "|---|---|---|---|---|---|",
    ]
    row6 = "| %s | %s ~ %s | %d | %s | %s | %s |" % (
        week_tag, start, end, total, title_zh_status, brief_status, wiki_token)
    row4 = "| %s | %s ~ %s | %d | %s |" % (week_tag, start, end, total, wiki_token)

    if os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8") as handle:
            content = handle.read()
        lines = content.rstrip().splitlines()
        use_6col = any(line.startswith("| 周次 |") and "中文题名" in line for line in lines)
        row = row6 if use_6col else row4
        # Update existing row for the same note in place if present
        for i, line in enumerate(lines):
            if wiki_token in line and line.lstrip().startswith("|"):
                lines[i] = row
                new_content = "\n".join(lines) + "\n"
                with open(index_path, "w", encoding="utf-8") as handle:
                    handle.write(new_content)
                return index_path
        insert_at = len(lines)
        for i, line in enumerate(lines):
            if line.startswith("| 周次 |"):
                insert_at = i + 2
                break
        lines.insert(insert_at, row)
        new_content = "\n".join(lines) + "\n"
    else:
        new_content = "\n".join(header6 + [row6]) + "\n"
    folder = os.path.dirname(index_path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(index_path, "w", encoding="utf-8") as handle:
        handle.write(new_content)
    return index_path


def send_mail(wr, subject, body, subtype):
    """Send via SMTP. Credentials come only from environment variables."""
    user = os.environ.get(wr.get("username_from_env", "MAIL_USERNAME"), "")
    password = os.environ.get(wr.get("password_from_env", "MAIL_PASSWORD"), "")
    to_secret = os.environ.get(wr.get("to_from_env", "MAIL_TO"), "")
    to_list = ([addr.strip() for addr in re.split(r"[,;]", to_secret) if addr.strip()]
               if to_secret else list(wr.get("to") or []))
    cc_list = list(wr.get("cc") or [])
    recipients = to_list + cc_list
    if not recipients:
        raise RuntimeError("没有收件人：请在 config.yaml 的 weekly_report.to 填写，或设置 MAIL_TO secret")
    if not user or not password:
        raise RuntimeError("缺少 MAIL_USERNAME / MAIL_PASSWORD（请在 Actions Secrets 中设置）")

    message = MIMEText(body, subtype, "utf-8")
    message["Subject"] = Header(subject, "utf-8").encode()
    message["From"] = formataddr((str(Header(wr.get("from_name", "paper-tracker"), "utf-8")), user))
    message["To"] = ", ".join(to_list)
    if cc_list:
        message["Cc"] = ", ".join(cc_list)
    message["Date"] = formatdate(localtime=True)

    host = wr["smtp_host"]
    port = int(wr["smtp_port"])
    if wr.get("smtp_ssl"):
        server = smtplib.SMTP_SSL(host, port, timeout=30)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
        server.ehlo()
        if wr.get("starttls"):
            server.starttls()
            server.ehlo()
    with server:
        server.login(user, password)
        server.sendmail(user, recipients, message.as_string())
    log.info("email sent to %d recipient(s) via %s:%s", len(recipients), host, port)


def main():
    parser = argparse.ArgumentParser(description="weekly paper digest")
    parser.add_argument("--config_path", default="config.yaml")
    parser.add_argument("--arxiv_json", default=None,
                        help="override the arXiv json path (for testing)")
    parser.add_argument("--now", default=None,
                        help="ISO date used as 'today' (for testing the window)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the digest, do not send (default)")
    parser.add_argument("--send", action="store_true",
                        help="really send the email (needs Secrets)")
    parser.add_argument("--obsidian", action="store_true",
                        help="write an Obsidian markdown note instead of sending email")
    parser.add_argument("--vault-dir", default=None,
                        help="vault directory for --obsidian (e.g. .../城市经济学/周报)")
    parser.add_argument("--index", default=None,
                        help="index note path for --obsidian (default: <vault-dir>/周报索引.md)")
    parser.add_argument("--export-json", default=None,
                        help="export cleaned structured weekly data (with abstracts) to JSON")
    parser.add_argument("--no-enrich", action="store_true",
                        help="skip OpenAlex/arXiv batch abstract enrichment")
    args = parser.parse_args()
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    if args.dry_run and args.send:
        parser.error("--dry-run 与 --send 不能同时使用")
    if args.obsidian and not args.vault_dir:
        parser.error("--obsidian 需要 --vault-dir 指定 vault 目录")

    config = load_config(args.config_path)
    wr = config.get("weekly_report") or {}
    if not wr.get("enabled", True):
        log.info("weekly report disabled in config")
        return 0

    now = (dt.datetime.fromisoformat(args.now).replace(tzinfo=TZ)
           if args.now else dt.datetime.now(TZ))
    start, end = week_window(now, wr.get("window_days", 7))
    max_per = int(wr.get("max_papers_per_keyword", 25))

    if wr.get("topic_whitelist_from_keywords", True):
        order = list((config.get("keywords") or {}).keys())
    else:
        order = list((wr.get("journal_queries") or {}).keys())
    whitelist = set(order)
    sources = wr.get("sources") or {}
    enabled = [s for s in ALL_SOURCES if sources.get(s)]

    records, notes = [], []
    if sources.get("arxiv"):
        found, arxiv_notes = collect_arxiv(
            args.arxiv_json or wr.get("arxiv_json_path", "./docs/cv-arxiv-daily.json"),
            whitelist, start, end, max_per,
            gates=wr.get("journal_title_gate") or {},
            gate_arxiv=bool(wr.get("gate_arxiv", True)))
        records.extend(found)
        notes.extend(arxiv_notes)

    found, journal_notes = collect_journals(wr, whitelist, start, end)
    records.extend(found)
    notes.extend(journal_notes)

    groups = merge_dedup(records, max_per, max_per_journal=wr.get("max_per_journal"))

    selected = [r for topic in order for r in groups.get(topic, [])]
    if wr.get("enrich_abstracts", True) and not args.no_enrich and selected:
        n_oa = enrich_abstracts_openalex(
            selected,
            api_key=os.environ.get("OPENALEX_API_KEY") or None,
            timeout=wr.get("request_timeout", 20))
        n_ax = enrich_abstracts_arxiv(selected, timeout=wr.get("request_timeout", 20))
        log.info("abstract enrichment: +%d via OpenAlex, +%d via arXiv", n_oa, n_ax)

    total = len(selected)
    iso_year, iso_week, _ = start.isocalendar()
    week_tag = "%d-W%02d" % (iso_year, iso_week)

    if args.export_json:
        out_dir = os.path.dirname(os.path.abspath(args.export_json))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        payload = {
            "week": week_tag,
            "generated_at": now.astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
            "range": {"start": start.isoformat(), "end": end.isoformat()},
            "sources_enabled": enabled,
            "notes": notes,
            "order": order,
            "total": total,
            "with_abstract": sum(1 for r in selected if r.get("abstract")),
            "groups": {t: groups.get(t, []) for t in order},
        }
        with open(args.export_json, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        log.info("exported JSON: %s (%d papers)", args.export_json, total)

    if total == 0 and not wr.get("send_when_empty", True):
        log.info("empty week and send_when_empty is false, nothing to do")
        return 0

    subject, body, subtype = render(groups, order, start, end, now, wr, notes, enabled)

    if args.obsidian:
        note_name = "论文周报 %s.md" % week_tag
        note_path = os.path.join(args.vault_dir, note_name)
        index_path = args.index or os.path.join(args.vault_dir, "周报索引.md")
        os.makedirs(args.vault_dir, exist_ok=True)
        md = render_obsidian(groups, order, start, end, now, wr, notes, enabled)
        with open(note_path, "w", encoding="utf-8") as handle:
            handle.write(md)
        append_obsidian_index(index_path, week_tag, start, end, note_name, total)
        log.info("Obsidian note written: %s (%d paper(s))", note_path, total)
        print("Obsidian 笔记：%s（%d 篇）" % (note_path, total))
        print("索引：%s" % index_path)
        return 0

    if args.send:
        send_mail(wr, subject, body, subtype)
    else:
        print(body)
        log.info("dry-run: %d paper(s), %d note(s)", total, len(notes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
