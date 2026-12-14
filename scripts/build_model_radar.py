# -*- coding: utf-8 -*-
"""Hugging Face 模型雷达：发现时序领域与全站的模型发布。

数据源（HF 公共 API，无需鉴权）：
  1. 机构新发布      author=<机构>&sort=createdAt（筛选时序相关模型）
  2. 近期新建时序模型  filter=time-series-forecasting&sort=createdAt
  3. 时序模型·最热门  filter=time-series-forecasting&sort=likes
  4. 全站趋势模型    sort=trendingScore

输出：
  00_inbox_临时收件箱/模型雷达_YYYY-WW.md
  00_inbox_临时收件箱/模型雷达摘要_YYYY-WW.md（给 GitHub Issue）
状态：
  .state/model_radar_seen.json（标记首次出现的模型，用于 🆕 标注）
"""

import json
import os
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_ROOT = Path(os.environ.get("RESEARCH_OUTPUT_ROOT", str(ROOT)))
INBOX = OUTPUT_ROOT / "00_inbox_临时收件箱"
STATE_DIR = OUTPUT_ROOT / ".state"
STATE_FILE = STATE_DIR / "model_radar_seen.json"

HF_API = "https://huggingface.co/api/models"
HEADERS = {"User-Agent": "LaylaResearchWorkflow/1.0 (mailto:livachiao@gmail.com)"}
TIMEOUT = 60

# 重点监测的模型发布机构（Amazon 是 Chronos 系列发布方）
ORGS = ["amazon", "google", "salesforce", "microsoft", "ibm-granite", "nvidia", "apple"]
TS_KEYWORDS = ("chronos", "timesfm", "tsfm", "forecast", "time-series", "time series", "timeseries")

QUERY_NEW_TS = "filter=time-series-forecasting&sort=createdAt&direction=-1&limit=100"
QUERY_TOP_TS = "filter=time-series-forecasting&sort=likes&direction=-1&limit=50"
QUERY_TRENDING = "sort=trendingScore&direction=-1&limit=30"


def _get(url: str):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def _save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )


def _created(model: dict) -> str:
    return (model.get("createdAt") or "")[:10]


def _is_ts_related(model: dict) -> bool:
    """机构发布里筛选时序相关的模型。"""
    if model.get("pipeline_tag") == "time-series-forecasting":
        return True
    blob = (
        (model.get("id") or "")
        + " "
        + " ".join(model.get("tags") or [])
    ).lower()
    return any(k in blob for k in TS_KEYWORDS)


def _row(model: dict, new_ids: set) -> str:
    mid = model.get("id", "")
    likes = model.get("likes", 0)
    downloads = model.get("downloads", 0)
    flag = " 🆕" if mid in new_ids else ""
    return (
        f"| [{mid}](https://huggingface.co/{mid}){flag} | {_created(model)} | "
        f"{likes} | {downloads} |"
    )


def build():
    today = date.today()
    iso = today.isocalendar()
    week = f"{iso[0]}-W{iso[1]:02d}"
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    recent_cutoff_60 = (today - timedelta(days=60)).isoformat()
    recent_cutoff_90 = (today - timedelta(days=90)).isoformat()

    errors = []

    def try_get(query: str):
        try:
            return _get(f"{HF_API}?{query}")
        except Exception as exc:  # 单个源失败不影响其他
            print(f"HF 请求失败（{query[:60]}）：{exc}")
            errors.append(f"{query[:60]}: {exc}")
            return []

    new_ts_raw = try_get(QUERY_NEW_TS)
    top_ts = try_get(QUERY_TOP_TS)
    trending = try_get(QUERY_TRENDING)

    # 机构发布：只看最近 90 天、且与时序相关的模型
    org_models = []
    for org in ORGS:
        items = try_get(
            f"author={org}&sort=createdAt&direction=-1&limit=20&full=true"
        )
        for m in items:
            if _created(m) >= recent_cutoff_90 and _is_ts_related(m):
                org_models.append(m)
    org_models.sort(key=lambda m: _created(m), reverse=True)

    # 近期新建时序模型：最近 60 天，按 likes 降序（避免低质量新仓库淹没官方发布）
    recent_ts = [
        m for m in new_ts_raw if _created(m) >= recent_cutoff_60
    ]
    recent_ts.sort(key=lambda m: (m.get("likes", 0), _created(m)), reverse=True)

    if not (new_ts_raw or top_ts or trending):
        INBOX.mkdir(parents=True, exist_ok=True)
        msg = "Hugging Face API 全部请求失败：" + "; ".join(errors[:3])
        (INBOX / f"模型雷达_{week}.md").write_text(
            f"# HF 模型雷达 {week}\n\n> 抓取时间：{now}\n\n## 抓取失败\n\n- {msg}\n",
            encoding="utf-8",
        )
        (INBOX / f"模型雷达摘要_{week}.md").write_text(
            f"# HF 模型雷达 {week}\n\n抓取失败：{msg}\n", encoding="utf-8"
        )
        print(msg)
        return

    state = _load_state()
    all_models = list(org_models) + list(new_ts_raw) + list(top_ts) + list(trending)
    all_ids = {m.get("id") for m in all_models if m.get("id")}
    new_ids = {mid for mid in all_ids if mid not in state}
    for mid in all_ids:
        state.setdefault(mid, today.isoformat())
    _save_state(state)

    INBOX.mkdir(parents=True, exist_ok=True)
    header = "| 模型 | 创建日期 | likes | 下载 |\n| --- | --- | --- | --- |"
    lines = [
        f"# HF 模型雷达 {week}",
        "",
        f"> 抓取时间：{now}；数据源：Hugging Face API",
        "> 🆕 = 本雷达第一次见到该模型（不一定是本周发布）",
        "",
        f"## 1. 机构发布 · 时序相关（最近 90 天，机构：{', '.join(ORGS)}）",
        "",
        header,
    ]
    lines += [_row(m, new_ids) for m in org_models] or ["| （无） | | | |"]
    lines += [
        "",
        "## 2. 近期新建时序模型（最近 60 天，按 likes 降序，Top 30）",
        "",
        header,
    ]
    lines += [_row(m, new_ids) for m in recent_ts[:30]] or ["| （无） | | | |"]
    lines += ["", "## 3. 时序模型 · 最热门（Top 30，按 likes）", "", header]
    lines += [_row(m, new_ids) for m in top_ts[:30]] or ["| （无） | | | |"]
    lines += [
        "",
        "## 4. 全站趋势模型（Top 30，按 trendingScore）",
        "",
        "> 全站趋势含通用大模型，用于观察整体生态；时序领域请看上面几节。",
        "",
        header,
    ]
    lines += [_row(m, new_ids) for m in trending[:30]] or ["| （无） | | | |"]
    lines.append("")
    radar_file = INBOX / f"模型雷达_{week}.md"
    radar_file.write_text("\n".join(lines), encoding="utf-8")

    summary = [
        f"# HF 模型雷达 {week}",
        "",
        f"> 抓取时间：{now}",
        "",
        f"## 机构新发布的时序模型（最近 90 天，{len(org_models)} 个）",
        "",
    ]
    for m in org_models[:15]:
        summary.append(
            f"- [{m.get('id')}](https://huggingface.co/{m.get('id')})"
            f" — 创建 {_created(m)}，likes {m.get('likes', 0)}，下载 {m.get('downloads', 0)}"
        )
    if not org_models:
        summary.append("- （近期没有监测到）")
    summary += ["", "## 近期新建时序模型（最近 60 天，按 likes Top 10）", ""]
    for m in recent_ts[:10]:
        summary.append(
            f"- [{m.get('id')}](https://huggingface.co/{m.get('id')})"
            f" — 创建 {_created(m)}，likes {m.get('likes', 0)}"
        )
    if not recent_ts:
        summary.append("- （无）")
    summary += ["", "## 全站趋势 Top 10", ""]
    for m in trending[:10]:
        summary.append(
            f"- [{m.get('id')}](https://huggingface.co/{m.get('id')})"
            f" — likes {m.get('likes', 0)}，trendingScore {m.get('trendingScore', '?')}"
        )
    summary.append("")
    summary.append(f"完整列表见 `00_inbox_临时收件箱/{radar_file.name}`")
    summary_file = INBOX / f"模型雷达摘要_{week}.md"
    summary_file.write_text("\n".join(summary) + "\n", encoding="utf-8")

    print(
        f"模型雷达完成：机构发布 {len(org_models)}、近期新建时序 {len(recent_ts)}、"
        f"时序热门 {len(top_ts)}、全站趋势 {len(trending)}"
    )
    print(f"雷达文件：{radar_file}")


if __name__ == "__main__":
    build()
