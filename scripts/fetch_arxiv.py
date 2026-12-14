# -*- coding: utf-8 -*-
"""从 arXiv 抓取最近论文元数据。仅依赖标准库。

抓取策略（针对 GitHub Actions 共享 IP 被限流 429 的情况）：
  1. 优先调用官方 API，分页小批量请求，页间间隔 3.5 秒；
  2. 遇到 429 / 5xx 按 20s → 60s → 120s 退避重试；
  3. API 彻底失败时退回 arXiv RSS 公告兜底；
  4. 两条路都失败则抛出 FetchError，由上层生成失败提示并通知。
"""

import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from config import CATEGORIES, DAYS_BACK, MAX_RESULTS

ATOM_NS = "http://www.w3.org/2005/Atom"
ARXIV_NS = "http://arxiv.org/schemas/atom"
API_BASE = "https://export.arxiv.org/api/query"
RSS_BASE = "https://rss.arxiv.org/rss"

# arXiv 建议带可联系的 User-Agent
USER_AGENT = "LaylaResearchWorkflow/1.0 (mailto:livachiao@gmail.com)"

PAGE_SIZE = 100              # 单次请求条数（小批量更不容易被限流）
RETRY_WAITS = (20, 60, 120)  # 429/5xx 退避等待秒数
REQUEST_INTERVAL = 3.5       # 页间间隔，遵循 arXiv ≥3 秒建议

# 最近一次成功抓取的数据来源："api" 或 "rss"
LAST_SOURCE = "api"


class FetchError(RuntimeError):
    """arXiv 抓取彻底失败。"""


def _clean(text):
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _get(url: str, timeout: int = 90) -> bytes:
    """带退避重试的 GET。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last_error = None
    for attempt, wait in enumerate((0,) + RETRY_WAITS):
        if wait:
            print(f"arXiv 请求失败（{last_error}），{wait} 秒后重试第 {attempt + 1} 次")
            time.sleep(wait)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
            if exc.code in (429, 500, 502, 503, 504):
                continue
            raise FetchError(f"arXiv 返回 HTTP {exc.code}：{url}") from exc
        except Exception as exc:  # URLError / timeout / 连接重置
            last_error = str(exc)
            continue
    raise FetchError(f"arXiv 请求失败：{last_error}")


def _cutoff():
    return datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)


def _atom_to_papers(xml_bytes: bytes):
    root = ET.fromstring(xml_bytes)
    papers = []
    for entry in root.findall(f"{{{ATOM_NS}}}entry"):
        id_url = entry.findtext(f"{{{ATOM_NS}}}id") or ""
        arxiv_id = re.sub(r"v\d+$", "", id_url.rstrip("/").rsplit("/", 1)[-1])
        if not arxiv_id:
            continue
        published_raw = entry.findtext(f"{{{ATOM_NS}}}published") or ""
        try:
            published = datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        pdf_link = ""
        for link in entry.findall(f"{{{ATOM_NS}}}link"):
            if link.get("title") == "pdf":
                pdf_link = link.get("href", "")
                break
        papers.append(
            {
                "arxiv_id": arxiv_id,
                "title": _clean(entry.findtext(f"{{{ATOM_NS}}}title")),
                "summary": _clean(entry.findtext(f"{{{ATOM_NS}}}summary")),
                "published": published.strftime("%Y-%m-%d"),
                "authors": [
                    _clean(a.findtext(f"{{{ATOM_NS}}}name"))
                    for a in entry.findall(f"{{{ATOM_NS}}}author")
                ],
                "pdf_link": pdf_link,
                "categories": [
                    c.get("term")
                    for c in entry.findall(f"{{{ATOM_NS}}}category")
                    if c.get("term")
                ],
            }
        )
    return papers


def _rss_to_papers(xml_bytes: bytes):
    """解析 arXiv RSS 公告（仅在当前公告批次内有条目）。"""
    root = ET.fromstring(xml_bytes)
    papers = []
    for item in root.findall("./channel/item"):
        link = (item.findtext("link") or "").strip()
        if not link:
            continue
        arxiv_id = re.sub(r"v\d+$", "", link.rstrip("/").rsplit("/", 1)[-1])
        if not arxiv_id:
            continue
        description = item.findtext("description") or ""
        summary = _clean(re.sub(r"<[^>]+>", " ", description))
        summary = re.sub(r"^arXiv:\S+\s*(Announce Type:\s*\w+)?\s*", "", summary)
        pub_raw = (item.findtext("pubDate") or "").strip()
        try:
            published = parsedate_to_datetime(pub_raw).astimezone(timezone.utc)
        except Exception:
            published = datetime.now(timezone.utc)
        papers.append(
            {
                "arxiv_id": arxiv_id,
                "title": _clean(item.findtext("title")),
                "summary": summary,
                "published": published.strftime("%Y-%m-%d"),
                "authors": [],
                "pdf_link": link.replace("/abs/", "/pdf/"),
                "categories": [],
            }
        )
    return papers


def _fetch_from_api():
    """按提交时间倒序翻页，直到覆盖 DAYS_BACK 天（或到安全上限）。

    不再按固定条数截断：只要最后一条还落在窗口内就继续翻页，
    保证「先抓全 → 再全部打分」，而不是只给最新一小部分打分。
    """
    search_query = " OR ".join(f"cat:{c}" for c in CATEGORIES)
    cutoff_date = _cutoff().strftime("%Y-%m-%d")
    papers = []
    start = 0
    while start < MAX_RESULTS:
        size = min(PAGE_SIZE, MAX_RESULTS - start)
        query = urllib.parse.urlencode(
            {
                "search_query": search_query,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
                "start": start,
                "max_results": size,
            }
        )
        xml_bytes = _get(API_BASE + "?" + query)
        batch = _atom_to_papers(xml_bytes)
        if not batch:
            break
        papers.extend(batch)
        # 本批最后一条（最旧）已经早于窗口起点 → 已覆盖整个窗口，可以停
        if batch[-1]["published"] < cutoff_date:
            break
        start += size
        if len(batch) < size:
            break
        time.sleep(REQUEST_INTERVAL)
    return papers


def _fetch_from_rss():
    papers = []
    for category in CATEGORIES:
        try:
            xml_bytes = _get(f"{RSS_BASE}/{category}", timeout=60)
        except FetchError as exc:
            print(f"RSS {category} 抓取失败：{exc}")
            continue
        papers.extend(_rss_to_papers(xml_bytes))
        time.sleep(1.0)
    return papers


def fetch_recent_papers():
    """返回最近 DAYS_BACK 天的论文列表，并更新 LAST_SOURCE。"""
    global LAST_SOURCE
    source = "api"
    try:
        raw = _fetch_from_api()
    except FetchError as exc:
        print(f"arXiv API 不可用（{exc}），改用 RSS 兜底")
        source = "rss"
        raw = _fetch_from_rss()
    if not raw:
        raise FetchError("arXiv API 与 RSS 均未返回数据")

    cutoff = _cutoff() - timedelta(days=1)  # 容忍 RSS 的日期粒度
    papers = []
    seen_ids = set()
    for paper in raw:
        if paper["arxiv_id"] in seen_ids:
            continue
        try:
            published = datetime.strptime(paper["published"], "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            published = datetime.now(timezone.utc)
        if published < cutoff:
            continue
        seen_ids.add(paper["arxiv_id"])
        papers.append(paper)

    LAST_SOURCE = source
    print(f"arXiv 数据来源：{source.upper()}，{DAYS_BACK} 天内 {len(papers)} 篇")
    return papers


if __name__ == "__main__":
    for p in fetch_recent_papers():
        print(p["published"], p["arxiv_id"], p["title"][:80])
