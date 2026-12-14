# -*- coding: utf-8 -*-
"""生成每周论文候选池：抓取 -> 打分 -> 去重 -> 摘要 -> 输出 Markdown。"""

import json
import os
import re
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

from config import (
    DOMAIN_KEYWORDS,
    MAX_POOL,
    METHOD_KEYWORDS,
    MIN_SCORE,
    NEGATIVE_KEYWORDS,
    STRONG_METHOD_SCORE,
    THEMES,
    TOP_READ,
)
import fetch_arxiv
from fetch_arxiv import FetchError, fetch_recent_papers

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_ROOT = Path(os.environ.get("RESEARCH_OUTPUT_ROOT", str(ROOT)))
INBOX = OUTPUT_ROOT / "00_inbox_临时收件箱"
STATE_DIR = OUTPUT_ROOT / ".state"

# 可选：配置后为入池论文生成中文一句话摘要与推荐理由（OpenAI 兼容接口）
LLM_API_KEY = os.environ.get("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
LLM_MODEL = os.environ.get("LLM_MODEL", "deepseek-chat")


def _lower(text):
    return (text or "").lower()


def _kw_pattern(keyword: str) -> re.Pattern:
    """词边界匹配，避免 wind 命中 window、solar 命中 solaris 这类误报。"""
    return re.compile(rf"\b{re.escape(keyword)}\b")


def _unique_keep_order(items):
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _clip(text, limit):
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def score_paper(paper: dict) -> None:
    title = _lower(paper["title"])
    abstract = _lower(paper["summary"])
    text = title + " " + abstract
    score = 0
    matched = []
    domain_hits = []

    for kw in DOMAIN_KEYWORDS:
        pattern = _kw_pattern(kw)
        if pattern.search(title):
            score += 3
            domain_hits.append(kw)
            matched.append(kw)
        elif pattern.search(abstract):
            score += 1
            domain_hits.append(kw)
            matched.append(kw)
    for kw in METHOD_KEYWORDS:
        pattern = _kw_pattern(kw)
        if pattern.search(title):
            score += 2
            matched.append(kw)
        elif pattern.search(abstract):
            score += 1
            matched.append(kw)
    for d_kw, m_kw in THEMES:
        if _kw_pattern(d_kw).search(text) and _kw_pattern(m_kw).search(text):
            score += 2
            matched.append(f"{d_kw}+{m_kw}")
    if not domain_hits:
        for kw in NEGATIVE_KEYWORDS:
            if _kw_pattern(kw).search(text):
                score -= 5
                matched.append(f"neg:{kw}")

    paper["score"] = score
    paper["matched"] = _unique_keep_order(matched)
    paper["domain_hits"] = domain_hits


def load_seen() -> set:
    state_file = STATE_DIR / "seen_ids.json"
    if state_file.exists():
        return set(json.loads(state_file.read_text(encoding="utf-8")))
    return set()


def save_seen(seen: set) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "seen_ids.json").write_text(
        json.dumps(sorted(seen), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def iso_week_str(d: date) -> str:
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _extract_json_array(text: str):
    """从模型输出中抽取 JSON 数组。"""
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def _llm_summaries(pool):
    """可选：调用 LLM 为候选池生成中文速读。未配置或失败返回 {}。"""
    if not LLM_API_KEY or not pool:
        return {}
    items = [
        {
            "id": p["arxiv_id"],
            "title": p["title"],
            "abstract": _clip(p["summary"], 1200),
        }
        for p in pool
    ]
    system = (
        "你是能源系统与机器学习交叉领域的研究助理。"
        "根据论文标题与摘要，用中文为每篇论文写两项内容：\n"
        "1) zh_summary：1-2 句，说明它解决什么问题、方法是什么、主要结论是什么，必须忠实原文，不得编造；\n"
        "2) why_read：1 句，说明它对「能源 + AI（预测 / 优化 / 电网 / 电力市场）」研究者的价值。\n"
        "只输出 JSON 数组，不要输出其他文字。格式："
        '[{"id":"...","zh_summary":"...","why_read":"..."}]'
    )
    payload = json.dumps(
        {
            "model": LLM_MODEL,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(items, ensure_ascii=False)},
            ],
            "temperature": 0.2,
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{LLM_BASE_URL}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {LLM_API_KEY}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
    except (urllib.error.URLError, urllib.error.HTTPError, KeyError, IndexError) as exc:
        print(f"LLM 摘要失败（跳过，不影响候选池）：{exc}")
        return {}
    result = {}
    for item in _extract_json_array(content):
        if isinstance(item, dict) and item.get("id"):
            result[item["id"]] = item
    print(f"LLM 中文摘要：{len(result)}/{len(pool)} 篇")
    return result


def _write_failure(week: str, today: date, message: str) -> None:
    """抓取失败时也留下记录，让工作流能提交并通知，而不是静默失败。"""
    INBOX.mkdir(parents=True, exist_ok=True)
    filename = INBOX / f"每周论文候选池_{week}.md"
    filename.write_text(
        "\n".join(
            [
                "# 每周论文候选池",
                "",
                f"> 周期：{week}",
                f"> 生成时间：{today.isoformat()}",
                "",
                "## 抓取失败",
                "",
                f"- 原因：{message}",
                "- 建议：到 GitHub Actions 页面手动重跑 workflow，或在本机运行",
                "  `python3 scripts/build_weekly_pool.py`。",
                "",
            ]
        ),
        encoding="utf-8",
    )
    summary_file = INBOX / f"候选池摘要_{week}.md"
    summary_file.write_text(
        "\n".join(
            [
                f"# 本周论文候选池 {week}",
                "",
                "抓取失败，本次没有候选论文。",
                "",
                f"- 原因：{message}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    print(f"抓取失败：{message}")


def build():
    today = date.today()
    week = iso_week_str(today)
    try:
        papers = fetch_recent_papers()
    except FetchError as exc:
        _write_failure(week, today, str(exc))
        return []
    seen = load_seen()

    new_papers = []
    for p in papers:
        if p["arxiv_id"] in seen:
            continue
        score_paper(p)
        new_papers.append(p)

    eligible = [
        p
        for p in new_papers
        if p["score"] >= MIN_SCORE
        and (p["domain_hits"] or p["score"] >= STRONG_METHOD_SCORE)
    ]
    pool = sorted(eligible, key=lambda p: p["score"], reverse=True)[:MAX_POOL]
    for i, p in enumerate(pool):
        p["status"] = "Read" if i < TOP_READ else "Maybe"

    # 只有进入候选池的论文才标记「已见」；
    # 未入池（低于门槛或被 Top 20 截掉）的下次仍在窗口内时会重新参与打分
    seen.update(p["arxiv_id"] for p in pool)
    save_seen(seen)

    llm = _llm_summaries(pool)

    # 本周关键词热榜（来自入池论文的命中词）
    kw_counts = {}
    for p in pool:
        for kw in p["matched"]:
            if kw.startswith("neg:"):
                continue
            kw_counts[kw] = kw_counts.get(kw, 0) + 1
    hot = sorted(kw_counts.items(), key=lambda kv: kv[1], reverse=True)[:10]
    hot_text = "、".join(f"{k}({v})" for k, v in hot) or "无"

    def one_liner(p):
        item = llm.get(p["arxiv_id"], {})
        return item.get("zh_summary") or _clip(p["summary"], 110) or "—"

    filename = INBOX / f"每周论文候选池_{week}.md"
    INBOX.mkdir(parents=True, exist_ok=True)

    lines = [
        "# 每周论文候选池",
        "",
        f"> 周期：{week}（最近 7 天 arXiv 新投稿，关键词自动打分）",
        f"> 生成时间：{today.isoformat()}",
        f"> 数据来源：{fetch_arxiv.LAST_SOURCE.upper()}"
        "（API=官方接口，RSS=被限流时的兜底公告）",
        "> 使用方式：每天扫读，每周选 2-3 篇进入 Gemini Notebook 精读。",
        "",
        "## 本周概览",
        "",
        f"- 抓取并打分：{len(papers)} 篇（7 天窗口）",
        f"- 其中新论文（未在往期候选池出现）：{len(new_papers)} 篇",
        f"- 通过门槛：{len(eligible)} 篇 → 取 Top {MAX_POOL} 入池（前 {min(TOP_READ, len(pool))} 篇标 Read）",
        f"- 关键词热榜：{hot_text}",
        "",
        "## 候选论文速览",
        "",
        "| # | 状态 | 标题 | 年份 | 得分 | 一句话摘要 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for i, p in enumerate(pool, 1):
        link = f"https://arxiv.org/abs/{p['arxiv_id']}"
        title_link = f"[{p['title']}]({link})"
        lines.append(
            f"| {i} | {p['status']} | {title_link} | {p['published'][:4]} | "
            f"{p['score']} | {one_liner(p)} |"
        )
    if not pool:
        lines.append("| - | - | 本周没有新命中关键词的论文 | - | - | - |")

    lines += ["", "## 候选论文详情", ""]
    if pool:
        for i, p in enumerate(pool, 1):
            link = f"https://arxiv.org/abs/{p['arxiv_id']}"
            pdf = p.get("pdf_link") or f"https://arxiv.org/pdf/{p['arxiv_id']}"
            authors = "、".join(p["authors"][:5]) + (
                " 等" if len(p["authors"]) > 5 else ""
            )
            cats = "、".join(p.get("categories") or [])
            matched = "、".join(p["matched"][:8]) or "无"
            item = llm.get(p["arxiv_id"], {})
            lines += [
                f"### {i}. [{p['status']}] {p['title']}",
                "",
                f"- **链接**：{link} ｜ **PDF**：{pdf}",
                f"- **发布时间**：{p['published']} ｜ **分类**：{cats or '—'}",
                f"- **作者**：{authors or '—'}",
                f"- **得分**：{p['score']}（命中：{matched}）",
            ]
            if item.get("zh_summary"):
                lines.append(f"- **中文速读**：{item['zh_summary']}")
            if item.get("why_read"):
                lines.append(f"- **为什么值得读**：{item['why_read']}")
            lines += [
                f"- **原文摘要**：{_clip(p['summary'], 900)}",
                "",
            ]
    else:
        lines += ["本周没有新命中关键词的论文。", ""]

    lines += [
        "## 本周不读但保留",
        "",
        "- （手动补充）",
        "",
        "## 本周放弃",
        "",
        "- （手动补充）",
        "",
    ]
    filename.write_text("\n".join(lines), encoding="utf-8")

    # 落盘一份 JSON 状态，方便后续脚本复用（本地 LLM、知识库等）
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    records = []
    for p in pool:
        item = llm.get(p["arxiv_id"], {})
        records.append(
            {
                "arxiv_id": p["arxiv_id"],
                "title": p["title"],
                "published": p["published"],
                "authors": p["authors"],
                "categories": p.get("categories") or [],
                "score": p["score"],
                "matched": p["matched"],
                "status": p["status"],
                "url": f"https://arxiv.org/abs/{p['arxiv_id']}",
                "pdf": p.get("pdf_link") or f"https://arxiv.org/pdf/{p['arxiv_id']}",
                "abstract": p["summary"],
                "zh_summary": item.get("zh_summary", ""),
                "why_read": item.get("why_read", ""),
            }
        )
    (STATE_DIR / "last_pool.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 摘要文件：给 GitHub Issue 用
    summary = [
        f"# 本周论文候选池 {week}",
        "",
        f"抓取并打分 {len(papers)} 篇，通过门槛 {len(eligible)} 篇，"
        f"取 Top {len(pool)}（前 {min(TOP_READ, len(pool))} 篇标 Read）。",
        "",
    ]
    for p in pool[:10]:
        summary.append(
            f"- **{p['status']}** [{p['title']}](https://arxiv.org/abs/{p['arxiv_id']})"
            f" — 得分 {p['score']}"
        )
        item = llm.get(p["arxiv_id"], {})
        if item.get("zh_summary"):
            summary.append(f"  - {item['zh_summary']}")
        else:
            summary.append(f"  - {_clip(p['summary'], 140)}")
    summary.append("")
    summary.append(f"完整列表见 `00_inbox_临时收件箱/{filename.name}`")
    summary_file = INBOX / f"候选池摘要_{week}.md"
    summary_file.write_text("\n".join(summary) + "\n", encoding="utf-8")

    print(
        f"抓取 {len(papers)} 篇，新论文 {len(new_papers)} 篇，"
        f"通过门槛 {len(eligible)} 篇，候选池 {len(pool)} 篇"
    )
    print(f"候选池文件：{filename}")
    return pool


if __name__ == "__main__":
    build()
