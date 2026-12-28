#!/usr/bin/env python3
"""
每日 X (Twitter) 热门 AI 教程与技术干货抓取与邮件推送脚本。

支持的数据源（按优先级自动选择）：
1. X API v2 (配置 X_BEARER_TOKEN)
2. X 登录态 Playwright 抓取 (配置 X_AUTH_TOKEN 和 X_CT0)
3. Tavily 搜索 site:x.com (配置 TAVILY_API_KEY)

可选增强：
- 配置 LLM_API_KEY（兼容 OpenAI / DeepSeek / Gemini 等接口）自动生成中文标题、分类与技术要点总结。

邮件推送：
- 通过 QQ 邮箱 / 163 邮箱 / 自定义 SMTP SSL 发送精美的 HTML 日报邮件。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import html
import io
import json
import os
import re
import smtplib
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from email.utils import formataddr
from typing import List, Optional
from urllib.parse import quote

import requests

BEIJING_TZ = timezone(timedelta(hours=8))

DEFAULT_SMTP_HOSTS = {
    "qq.com": ("smtp.qq.com", 587),
    "foxmail.com": ("smtp.qq.com", 587),
    "163.com": ("smtp.163.com", 465),
    "126.com": ("smtp.126.com", 465),
    "yeah.net": ("smtp.yeah.net", 465),
    "gmail.com": ("smtp.gmail.com", 465),
    "outlook.com": ("smtp.office365.com", 587),
    "hotmail.com": ("smtp.office365.com", 587),
}


@dataclass
class Post:
    author_name: str
    handle: str
    url: str
    created_at: str
    text: str
    likes: int = 0
    reposts: int = 0
    replies: int = 0
    bookmarks: int = 0
    views: int = 0
    category: str = "AI 教程 / 技术干货"
    title: str = ""
    summary: str = ""
    avatar_url: str = ""
    cover_image: str = ""
    images: List[str] = field(default_factory=list)
    video_url: str = ""
    video_thumb: str = ""
    quote_author: str = ""
    quote_handle: str = ""
    quote_text: str = ""

    @property
    def score(self) -> int:
        return self.likes * 3 + self.reposts * 4 + self.bookmarks * 4 + (self.views // 500)


def parse_compact_number(raw: str) -> int:
    """Parse numbers like '1.2K', '2.4万', '456' into integers."""
    if not raw:
        return 0
    s = raw.strip().upper().replace(",", "")
    if not s:
        return 0
    m = re.match(r"^([\d.]+)\s*([KMB万亿]?)$", s)
    if not m:
        digits = re.sub(r"[^\d]", "", s)
        return int(digits) if digits else 0
    val = float(m.group(1))
    unit = m.group(2)
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000, "万": 10_000, "亿": 100_000_000}.get(unit, 1)
    return int(val * mult)


def format_count(n: int) -> str:
    if n >= 10_000:
        return f"{n / 10_000:.1f}万"
    return f"{n:,}"


def now_beijing() -> datetime:
    return datetime.now(BEIJING_TZ)


def format_iso_to_beijing(iso_str: str) -> str:
    if not iso_str:
        return "近 24 小时"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.astimezone(BEIJING_TZ).strftime("%m-%d %H:%M")
    except ValueError:
        return iso_str


# ---------------------------------------------------------------------------
# Data Source 1: Official X API v2
# ---------------------------------------------------------------------------
def fetch_via_x_api(bearer_token: str, limit: int = 10) -> List[Post]:
    print("[INFO] 正在通过 X API v2 抓取近 24 小时 AI 教程与技术干货...")
    since_iso = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    queries = [
        '(AI OR LLM OR Agent OR "Claude Code" OR Cursor OR Gemini) (tutorial OR guide OR workflow OR "open source" OR architecture OR github) -is:retweet',
        '(AI OR Agent OR Claude OR Gemini OR LLM) (教程 OR 指南 OR 工作流 OR 开源 OR 实战 OR 源码) -is:retweet',
    ]
    headers = {"Authorization": f"Bearer {bearer_token}"}
    posts_by_url: dict[str, Post] = {}

    for q in queries:
        params = {
            "query": q,
            "start_time": since_iso,
            "max_results": 50,
            "sort_order": "relevancy",
            "tweet.fields": "created_at,public_metrics,author_id",
            "expansions": "author_id",
            "user.fields": "name,username",
        }
        resp = requests.get("https://api.twitter.com/2/tweets/search/recent", headers=headers, params=params, timeout=30)
        resp.raise_for_status()
        payload = resp.json()
        users = {u["id"]: u for u in payload.get("includes", {}).get("users", [])}
        for t in payload.get("data", []):
            user = users.get(t.get("author_id", ""), {})
            handle = user.get("username", "unknown")
            name = user.get("name", handle)
            metrics = t.get("public_metrics", {})
            url = f"https://x.com/{handle}/status/{t['id']}"
            posts_by_url[url] = Post(
                author_name=name,
                handle=f"@{handle}",
                url=url,
                created_at=format_iso_to_beijing(t.get("created_at", "")),
                text=t.get("text", "").strip(),
                likes=metrics.get("like_count", 0),
                reposts=metrics.get("retweet_count", 0),
                replies=metrics.get("reply_count", 0),
                bookmarks=metrics.get("bookmark_count", 0),
                views=metrics.get("impression_count", 0),
            )

    ranked = sorted(posts_by_url.values(), key=lambda p: p.score, reverse=True)
    return ranked[:limit]


# ---------------------------------------------------------------------------
# Data Source 2: Authenticated Playwright Browser (X_AUTH_TOKEN + X_CT0)
# ---------------------------------------------------------------------------
def fetch_via_playwright(auth_token: str, ct0: str, limit: int = 10) -> List[Post]:
    print("[INFO] 正在通过 Playwright（登录态 Cookie）抓取 X 近 24 小时 AI 教程与技术干货...")
    from playwright.sync_api import sync_playwright

    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    queries = [
        f'(AI OR LLM OR Agent OR "Claude Code" OR Cursor OR Gemini) (tutorial OR guide OR workflow OR architecture OR "open source" OR github) min_faves:150 since:{yesterday}',
        f'(AI OR Agent OR Claude OR Gemini OR LLM) (教程 OR 指南 OR 工作流 OR 开源 OR 实战 OR 源码) min_faves:100 since:{yesterday}',
    ]

    extract_js = """
    () => {
      const articles = Array.from(document.querySelectorAll('article[data-testid="tweet"]'));
      return articles.map(art => {
        const timeEl = art.querySelector('time');
        const linkEl = timeEl ? timeEl.closest('a') : null;
        const href = linkEl ? linkEl.getAttribute('href') : '';
        const datetime = timeEl ? timeEl.getAttribute('datetime') : '';
        const userBlock = art.querySelector('div[data-testid="User-Name"]');
        let authorName = '';
        let handle = '';
        if (userBlock) {
          const spans = Array.from(userBlock.querySelectorAll('span')).map(s => s.innerText.trim()).filter(Boolean);
          authorName = spans[0] || '';
          handle = spans.find(s => s.startsWith('@')) || '';
        }
        const textEl = art.querySelector('div[data-testid="tweetText"]');
        const text = textEl ? textEl.innerText.trim() : '';
        const getMetric = (testId) => {
          const btn = art.querySelector(`[data-testid="${testId}"]`);
          return btn ? (btn.innerText || '').trim() : '';
        };
        const analyticsLink = art.querySelector('a[href*="/analytics"]');
        const views = analyticsLink ? (analyticsLink.innerText || '').trim() : '';
        return {
          href,
          datetime,
          authorName,
          handle,
          text,
          replies: getMetric('reply'),
          reposts: getMetric('retweet'),
          likes: getMetric('like'),
          bookmarks: getMetric('bookmark'),
          views
        };
      });
    }
    """

    posts_by_url: dict[str, Post] = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1440, "height": 900},
        )
        context.add_cookies([
            {"name": "auth_token", "value": auth_token, "domain": ".x.com", "path": "/", "secure": True, "httpOnly": True},
            {"name": "ct0", "value": ct0, "domain": ".x.com", "path": "/", "secure": True},
        ])
        page = context.new_page()

        for q in queries:
            search_url = f"https://x.com/search?q={quote(q)}&src=typed_query&f=top"
            page.goto(search_url, wait_until="domcontentloaded", timeout=45_000)
            try:
                page.wait_for_selector('article[data-testid="tweet"]', timeout=15_000)
            except Exception:
                pass
            page.wait_for_timeout(2_500)

            cur_url = page.url
            cur_title = page.title()
            print(f"[DEBUG] 搜索页面已加载: url={cur_url} | title={cur_title}")

            if "login" in cur_url.lower() or "flow/login" in cur_url.lower():
                browser.close()
                raise RuntimeError("X 登录态已失效（Cookie 过期），请重新更新 GitHub Secrets 中的 X_AUTH_TOKEN 和 X_CT0。")

            for _ in range(3):
                items = page.evaluate(extract_js)
                for item in items:
                    href = item.get("href", "")
                    if "/status/" not in href or not item.get("text"):
                        continue
                    url = f"https://x.com{href}" if href.startswith("/") else href
                    if url in posts_by_url:
                        continue
                    posts_by_url[url] = Post(
                        author_name=item.get("authorName") or item.get("handle") or "Unknown",
                        handle=item.get("handle") or "",
                        url=url,
                        created_at=format_iso_to_beijing(item.get("datetime", "")),
                        text=item.get("text", ""),
                        likes=parse_compact_number(item.get("likes", "")),
                        reposts=parse_compact_number(item.get("reposts", "")),
                        replies=parse_compact_number(item.get("replies", "")),
                        bookmarks=parse_compact_number(item.get("bookmarks", "")),
                        views=parse_compact_number(item.get("views", "")),
                    )
                page.mouse.wheel(0, 2200)
                page.wait_for_timeout(2_000)

            print(f"[DEBUG] 当前累计抓取帖子数: {len(posts_by_url)}")

        if len(posts_by_url) == 0:
            body_preview = page.evaluate("() => (document.body ? document.body.innerText.slice(0, 300) : '')")
            print(f"[DEBUG] 页面文本片段: {body_preview!r}")

        browser.close()

    ranked = sorted(posts_by_url.values(), key=lambda p: p.score, reverse=True)
    return ranked[:limit]


# ---------------------------------------------------------------------------
# Data Source 3: Tavily Search Fallback (site:x.com)
# ---------------------------------------------------------------------------
def has_enough_chinese(text: str, min_chars: int = 12) -> bool:
    """Check whether text is genuinely Chinese (enough CJK chars and not Japanese)."""
    if not text:
        return False
    # Filter out Japanese posts containing hiragana/katakana
    if len(re.findall(r"[\u3040-\u30ff]", text)) >= 5:
        return False
    return len(re.findall(r"[\u4e00-\u9fff]", text)) >= min_chars


def _extract_article_text(article: dict) -> tuple[str, str]:
    """Extract title and full body text (including Draft.js entityMap markdown/code blocks) from fxtwitter X Article."""
    title = (article.get("title") or "").strip()
    paragraphs: List[str] = []

    content = article.get("content")
    if isinstance(content, dict) and isinstance(content.get("blocks"), list):
        # Build entityMap lookup (supports both dict and list-of-{key,value} shapes)
        raw_emap = content.get("entityMap") or {}
        entity_map: dict[str, dict] = {}
        if isinstance(raw_emap, dict):
            entity_map = {str(k): v for k, v in raw_emap.items() if isinstance(v, dict)}
        elif isinstance(raw_emap, list):
            for entry in raw_emap:
                if isinstance(entry, dict) and "key" in entry and isinstance(entry.get("value"), dict):
                    entity_map[str(entry["key"])] = entry["value"]

        for b in content["blocks"]:
            if not isinstance(b, dict):
                continue
            btype = (b.get("type") or "").lower()
            txt = (b.get("text") or "").strip()

            # Handle Draft.js atomic blocks (e.g. X Article Markdown / code / prompt blocks)
            if btype == "atomic" or not txt:
                ranges = b.get("entityRanges") or []
                for er in ranges:
                    if not isinstance(er, dict):
                        continue
                    ent = entity_map.get(str(er.get("key", "")))
                    if not isinstance(ent, dict):
                        continue
                    edata = ent.get("data") or {}
                    if isinstance(edata, dict):
                        md = (edata.get("markdown") or edata.get("code") or edata.get("text") or "").strip()
                        if md:
                            if not md.startswith("```"):
                                paragraphs.append(f"```\n{md}\n```")
                            else:
                                paragraphs.append(md)
                continue

            if "code-block" in btype:
                paragraphs.append(f"```\n{txt}\n```")
            elif "header" in btype:
                paragraphs.append(f"【{txt}】")
            elif "unordered-list" in btype:
                paragraphs.append(f"• {txt}")
            elif "ordered-list" in btype:
                paragraphs.append(f"- {txt}")
            else:
                paragraphs.append(txt)
    elif isinstance(content, str) and content.strip():
        paragraphs.append(content.strip())

    if not paragraphs and (article.get("preview_text") or "").strip():
        paragraphs.append(article["preview_text"].strip())

    body = "\n\n".join(paragraphs).strip()
    return title, body


def fetch_full_tweet_via_fxtwitter(url: str) -> Optional[dict]:
    """Fetch complete tweet/article text and real engagement metrics via public fxtwitter API."""
    m = re.search(r"x\.com/([^/]+)/status/(\d+)", url)
    if not m:
        return None
    handle, tweet_id = m.group(1), m.group(2)
    api_url = f"https://api.fxtwitter.com/{handle}/status/{tweet_id}"
    try:
        resp = requests.get(
            api_url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; XAIDailyDigest/1.0)"},
            timeout=12,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        tweet = data.get("tweet")
        if not isinstance(tweet, dict):
            return None

        parts: List[str] = []
        title = ""

        # 1) X Long-form Article + cover image + embedded article images
        cover_image = ""
        images: List[str] = []
        article = tweet.get("article")
        if isinstance(article, dict):
            title, article_body = _extract_article_text(article)
            if article_body:
                parts.append(article_body)
            cm = article.get("cover_media") or {}
            if isinstance(cm, dict):
                mi = cm.get("media_info") or {}
                cover_image = (mi.get("original_img_url") or cm.get("url") or "").strip()
            for ment in (article.get("media_entities") or []):
                if isinstance(ment, dict):
                    mi = ment.get("media_info") or {}
                    img_u = (mi.get("original_img_url") or ment.get("url") or "").strip()
                    if img_u and img_u != cover_image and img_u not in images:
                        images.append(img_u)

        # 2) Tweet photos & video
        media = tweet.get("media") or {}
        video_url = ""
        video_thumb = ""
        if isinstance(media, dict):
            for ph in (media.get("photos") or []):
                if isinstance(ph, dict) and ph.get("url"):
                    u = ph["url"].strip()
                    if u != cover_image and u not in images:
                        images.append(u)
            vids = media.get("videos") or []
            if vids and isinstance(vids[0], dict):
                video_url = (vids[0].get("url") or "").strip()
                video_thumb = (vids[0].get("thumbnail_url") or "").strip()

        # 3) Note Tweet / full raw_text vs text (pick the longer one)
        raw_text_obj = tweet.get("raw_text")
        raw_text = (raw_text_obj.get("text") if isinstance(raw_text_obj, dict) else "") or ""
        plain_text = (tweet.get("text") or "").strip()
        main_text = raw_text.strip() if len(raw_text.strip()) >= len(plain_text) else plain_text
        # If this is an X Article and main_text is only a bare x.com/i/article/... link, skip appending it
        if parts and re.fullmatch(r"https?://(?:x\.com|twitter\.com)/i/article/\d+\S*", main_text):
            main_text = ""
        if main_text and (not parts or main_text not in parts[0]):
            parts.insert(0, main_text) if not parts else parts.append(main_text)

        # 4) Quote tweet (structured for X-native nested card)
        quote_author = ""
        quote_handle = ""
        quote_text = ""
        quote_tweet = tweet.get("quote")
        if isinstance(quote_tweet, dict):
            q_raw = quote_tweet.get("raw_text")
            q_text = ((q_raw.get("text") if isinstance(q_raw, dict) else "") or quote_tweet.get("text") or "").strip()
            if q_text:
                q_auth = quote_tweet.get("author") or {}
                quote_author = (q_auth.get("name") or q_auth.get("screen_name") or "").strip()
                quote_handle = f"@{q_auth['screen_name']}" if q_auth.get("screen_name") else ""
                quote_text = clean_tweet_text(q_text)

        full_text = "\n\n".join(p for p in parts if p).strip()
        author = tweet.get("author") or {}
        avatar_url = (author.get("avatar_url") or "").strip()
        created_ts = tweet.get("created_timestamp")
        created_at = ""
        if created_ts:
            created_at = datetime.fromtimestamp(int(created_ts), tz=BEIJING_TZ).strftime("%m-%d %H:%M")

        return {
            "author_name": (author.get("name") or "").strip(),
            "handle": f"@{author['screen_name']}" if author.get("screen_name") else f"@{handle}",
            "avatar_url": avatar_url,
            "cover_image": cover_image,
            "images": images[:9],
            "video_url": video_url,
            "video_thumb": video_thumb,
            "quote_author": quote_author,
            "quote_handle": quote_handle,
            "quote_text": quote_text,
            "title": title,
            "text": full_text,
            "is_article": bool(isinstance(article, dict) and article),
            "created_at": created_at,
            "created_ts": int(created_ts) if created_ts else 0,
            "likes": int(tweet.get("likes") or 0),
            "reposts": int(tweet.get("retweets") or 0),
            "replies": int(tweet.get("replies") or 0),
            "bookmarks": int(tweet.get("bookmarks") or 0),
            "views": int(tweet.get("views") or 0),
        }
    except Exception:
        return None


MAJOR_MODEL_KEYWORDS = (
    "claude", "anthropic", "gemini", "openai", "chatgpt", "gpt-", "gpt4", "gpt5",
    "deepseek", "grok", "xai", "qwen", "通义", "llama", "mistral", "kimi",
    "minimax", "豆包", "sora", "veo", "cursor", "codex", "midjourney", "nano banana",
)


def is_major_model_news(text: str) -> bool:
    low = (text or "").lower()
    return any(kw in low for kw in MAJOR_MODEL_KEYWORDS)


def clean_tweet_text(raw: str) -> str:
    """Remove noisy trailing t.co / article shortlinks and excessive blank lines."""
    if not raw:
        return ""
    text = raw.strip()
    # Strip standalone t.co or x.com/i/article links at the very end of the post
    text = re.sub(r"(?:\s+https?://(?:t\.co/[A-Za-z0-9]+|(?:x\.com|twitter\.com)/i/article/\d+))+\s*$", "", text).strip()
    # Collapse 3+ consecutive newlines to 2
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def make_clean_title(p: Post) -> str:
    """Derive a clean, readable Chinese title from article title or post body."""
    if p.title and p.title.strip().lower() not in {"post", "x", "tweet"}:
        return p.title.strip()[:60]

    for line in p.text.splitlines():
        s = line.strip()
        if not s:
            continue
        # Strip leading markdown / list symbols / quotes
        s = re.sub(r"^[#>*\-•·\d.\s、]+", "", s).strip()
        # Remove inline URLs from title candidate
        s = re.sub(r"https?://\S+", "", s).strip()
        if not s:
            continue
        if s.lower() in {"post", "posts", "x", "tweet", "thread", "conversation"}:
            continue
        if s.startswith("@") or s.startswith("#"):
            continue
        if len(s) < 6:
            continue
        if len(s) > 54:
            # Prefer cutting at Chinese punctuation if available
            cut = re.split(r"[。！？!?]", s)[0].strip()
            if 10 <= len(cut) <= 54:
                return cut
            return s[:52] + "..."
        return s

    return f"{p.author_name} 的 AI 分享"


def extract_tweet_id(url: str) -> str:
    m = re.search(r"/status/(\d+)", url or "")
    return m.group(1) if m else ""


_TAVILY_EXHAUSTED = False


def _search_urls_via_free_engines(query: str, time_range: str = "day", max_results: int = 12) -> List[str]:
    """Zero-quota, API-key-free fallback URL discovery on x.com with strict recency filters."""
    found: List[str] = []
    seen: set[str] = set()
    ddg_query = query if "site:x.com" in query.lower() else f"site:x.com {query}"
    timelimit = "d" if time_range == "day" else "w"
    since_date = (datetime.now(timezone.utc) - timedelta(days=2 if time_range == "day" else 4)).strftime("%Y-%m-%d")

    # 1) DuckDuckGo Search via ddgs (explicitly using duckduckgo/bing backends to avoid mojeek timeouts)
    try:
        from ddgs import DDGS

        with DDGS() as ddgs:
            for r in ddgs.text(ddg_query, timelimit=timelimit, max_results=max_results, backend="duckduckgo") or []:
                href = (r.get("href") or r.get("url") or "").strip()
                if href and href not in seen:
                    seen.add(href)
                    found.append(href)
    except Exception as exc:
        print(f"[WARN] DuckDuckGo 检索异常（将尝试 Bing 24h RSS 兜底）：{exc}")

    # 2) Bing RSS with strict freshness filter (ez1 = past 24 hours, ez2 = past 7 days)
    if len(found) < 6:
        try:
            ez_filter = 'ex1:"ez1"' if time_range == "day" else 'ex1:"ez2"'
            rss_url = (
                f"https://www.bing.com/search?q={quote(ddg_query)}"
                f"&filters={quote(ez_filter)}&format=rss&count={max_results}"
            )
            resp = requests.get(
                rss_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                timeout=15,
            )
            if resp.status_code == 200 and resp.text.strip().startswith("<"):
                root = ET.fromstring(resp.text)
                for item in root.findall(".//item/link"):
                    href = (item.text or "").strip()
                    if href and href not in seen:
                        seen.add(href)
                        found.append(href)
        except Exception as exc:
            print(f"[WARN] Bing 时效 RSS 检索异常：{exc}")

    # 3) Google News RSS recent X status discovery as extra fresh source
    if len(found) < 6:
        try:
            gn_query = f"{ddg_query} after:{since_date}"
            gn_url = f"https://news.google.com/rss/search?q={quote(gn_query)}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
            resp = requests.get(
                gn_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                timeout=15,
            )
            if resp.status_code == 200 and resp.text.strip().startswith("<"):
                root = ET.fromstring(resp.text)
                for item in root.findall(".//item"):
                    desc = (item.findtext("description") or "") + " " + (item.findtext("link") or "")
                    for m in re.finditer(r"https?://(?:x\.com|twitter\.com)/[A-Za-z0-9_]+/status/\d+", desc):
                        href = m.group(0)
                        if href not in seen:
                            seen.add(href)
                            found.append(href)
        except Exception:
            pass

    return found


def fetch_recent_ids_via_syndication(handle: str) -> List[str]:
    """Fetch a user's latest tweet URLs directly from X's public timeline embed endpoint (zero API quota)."""
    url = f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{handle}"
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=12,
        )
        if resp.status_code != 200:
            return []
        ids: List[str] = []
        seen: set[str] = set()
        # Extract tweet IDs from __NEXT_DATA__ or status links
        for m in re.finditer(r'"id_str"\s*:\s*"(\d{15,22})"', resp.text):
            tid = m.group(1)
            if tid not in seen:
                seen.add(tid)
                ids.append(f"https://x.com/{handle}/status/{tid}")
            if len(ids) >= 12:
                break
        return ids
    except Exception:
        return []


def load_sent_ids(sent_ids_url: str) -> set[str]:
    """Load tweet IDs already sent in the past 14 days from GitHub Pages sent_ids.json."""
    if not sent_ids_url:
        return set()
    try:
        sep = "&" if "?" in sent_ids_url else "?"
        resp = requests.get(f"{sent_ids_url}{sep}t={int(time.time())}", timeout=10)
        if resp.status_code != 200:
            return set()
        data = resp.json()
        if isinstance(data, dict):
            # Format: {"YYYY-MM-DD": ["id1", "id2", ...]}
            ids: set[str] = set()
            for v in data.values():
                if isinstance(v, list):
                    ids.update(str(x) for x in v)
            print(f"[INFO] 已加载历史去重记录：{len(ids)} 条已推送推文 ID（将自动跳过，绝不重复发送）")
            return ids
        if isinstance(data, list):
            ids = {str(x) for x in data}
            print(f"[INFO] 已加载历史去重记录：{len(ids)} 条已推送推文 ID")
            return ids
    except Exception:
        pass
    return set()


def save_sent_ids(sent_ids_url: str, out_path: str, date_str: str, new_ids: List[str]) -> None:
    """Merge today's sent tweet IDs into sent_ids.json (retaining the latest 14 days)."""
    history: dict[str, List[str]] = {}
    if sent_ids_url:
        try:
            sep = "&" if "?" in sent_ids_url else "?"
            resp = requests.get(f"{sent_ids_url}{sep}t={int(time.time())}", timeout=10)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    history = {k: list(v) for k, v in data.items() if isinstance(v, list)}
        except Exception:
            pass
    existing_today = set(history.get(date_str, []))
    existing_today.update(new_ids)
    history[date_str] = sorted(existing_today)
    # Keep only the latest 14 dates
    recent_dates = sorted(history.keys(), reverse=True)[:14]
    trimmed = {d: history[d] for d in recent_dates}
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, ensure_ascii=False, indent=2)
    print(f"[INFO] 已更新跨天去重文件：{out_path}（今日新增 {len(new_ids)} 条，保留近 {len(trimmed)} 天记录）")


def _search_x_urls(api_key: str, query: str, time_range: str = "day", max_results: int = 10) -> List[str]:
    """Search x.com URLs via Tavily if quota available; seamlessly fall back to free engines on HTTP 432/429/402."""
    global _TAVILY_EXHAUSTED
    if api_key and not _TAVILY_EXHAUSTED:
        try:
            resp = requests.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": api_key,
                    "query": query,
                    "topic": "general",
                    "search_depth": "basic",
                    "time_range": time_range,
                    "include_domains": ["x.com", "twitter.com"],
                    "include_raw_content": False,
                    "max_results": max_results,
                },
                timeout=30,
            )
            if resp.status_code in (401, 402, 429, 432):
                _TAVILY_EXHAUSTED = True
                print(f"[WARN] Tavily 返回 HTTP {resp.status_code}（额度已用完或受限），自动切换至免费无限制引擎（DuckDuckGo + Bing RSS）...")
            else:
                resp.raise_for_status()
                results = resp.json().get("results", [])
                return [(r.get("url") or "").strip() for r in results if (r.get("url") or "").strip()]
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            if code in (401, 402, 429, 432):
                _TAVILY_EXHAUSTED = True
                print(f"[WARN] Tavily 返回 HTTP {code}，自动切换至免费无限制引擎（DuckDuckGo + Bing RSS）...")
            else:
                print(f"[WARN] Tavily 请求失败（{exc}），改用免费引擎兜底...")
        except Exception as exc:
            print(f"[WARN] Tavily 请求异常（{exc}），改用免费引擎兜底...")

    return _search_urls_via_free_engines(query, time_range=time_range, max_results=max(max_results, 12))


def _fetch_tavily_category(
    api_key: str,
    queries: List[str],
    limit: int,
    category_label: str,
    exclude_ids: set[str],
    min_chinese_chars: int = 40,
    require_major_model: bool = False,
    max_age_hours: int = 48,
) -> List[Post]:
    candidate_urls: list[str] = []
    seen_ids_local: set[str] = set()
    now_ts = int(datetime.now(timezone.utc).timestamp())
    cutoff_ts = now_ts - max_age_hours * 3600

    def discover(time_range: str) -> None:
        for q in queries:
            if len(candidate_urls) >= max(limit * 4, 36):
                return
            urls = _search_x_urls(api_key, q, time_range=time_range, max_results=10)
            engine = "免费引擎" if _TAVILY_EXHAUSTED or not api_key else "Tavily"
            print(f"[DEBUG] [{category_label}] {engine} ({time_range}) 发现 {len(urls)} 条候选链接")
            for raw_url in urls:
                if not raw_url:
                    continue
                url = raw_url.replace("https://twitter.com/", "https://x.com/").split("?")[0]
                tid = extract_tweet_id(url)
                if not tid or tid in seen_ids_local or tid in exclude_ids:
                    continue
                seen_ids_local.add(tid)
                m = re.search(r"x\.com/([^/]+)/status/(\d+)", url)
                canonical_url = f"https://x.com/{m.group(1)}/status/{m.group(2)}" if m else url
                candidate_urls.append(canonical_url)

    # 先找近 24 小时，候选不足则扩展检索近一周（后续会按真实发布时间戳严格限制在今昨两天内）
    discover("day")
    if len(candidate_urls) < limit * 2:
        discover("week")

    # 严格只保留 48 小时内（今天或昨天）的帖子，绝不用老帖凑数导致每天重复！
    fresh_zh: List[Post] = []
    fresh_en: List[Post] = []
    for url in candidate_urls:
        fx = fetch_full_tweet_via_fxtwitter(url)
        if not fx:
            continue
        created_ts = int(fx.get("created_ts") or 0)
        if created_ts == 0 or created_ts < cutoff_ts:
            continue
        text = clean_tweet_text(fx.get("text") or "")
        if not text or len(text) < 25:
            continue
        raw_title = (fx.get("title") or "").strip()
        if require_major_model and not is_major_model_news(f"{raw_title} {text}"):
            continue

        is_zh = has_enough_chinese(text, min_chars=min_chinese_chars)
        p = Post(
            author_name=fx.get("author_name") or fx.get("handle") or "X 用户",
            handle=fx.get("handle") or "",
            url=url,
            created_at=fx.get("created_at") or "近期热门",
            text=text,
            likes=fx.get("likes", 0),
            reposts=fx.get("reposts", 0),
            replies=fx.get("replies", 0),
            bookmarks=fx.get("bookmarks", 0),
            views=fx.get("views", 0),
            category=category_label,
            title=raw_title,
            avatar_url=fx.get("avatar_url") or "",
            cover_image=fx.get("cover_image") or "",
            images=fx.get("images") or [],
            video_url=fx.get("video_url") or "",
            video_thumb=fx.get("video_thumb") or "",
            quote_author=fx.get("quote_author") or "",
            quote_handle=fx.get("quote_handle") or "",
            quote_text=fx.get("quote_text") or "",
        )
        p.title = make_clean_title(p)
        if is_zh:
            fresh_zh.append(p)
        else:
            fresh_en.append(p)

    # 优先选 48 小时内中文高热新帖；不足 limit 时用 48 小时内外文高热新帖自动译为中文补足
    fresh_zh.sort(key=lambda p: (p.score, p.likes, p.views), reverse=True)
    fresh_en.sort(key=lambda p: (p.score, p.likes, p.views), reverse=True)
    selected = fresh_zh[:limit]
    if len(selected) < limit and fresh_en:
        need = limit - len(selected)
        for p in fresh_en[:need]:
            zh_text = translate_to_chinese(p.text)
            if zh_text and has_enough_chinese(zh_text, min_chars=5):
                p.text = zh_text + "\n\n（注：原帖为外文，已自动翻译为中文）"
                if needs_chinese_translation(p.title):
                    p.title = f"[译] {translate_to_chinese(p.title)}"
                else:
                    p.title = f"[译] {make_clean_title(p)}"
            selected.append(p)

    selected.sort(key=lambda p: (p.score, p.likes, p.views), reverse=True)
    avg_len = int(sum(len(p.text) for p in selected) / max(len(selected), 1))
    print(
        f"[INFO] [{category_label}] 候选 {len(candidate_urls)} 条 -> 48小时内中文 {len(fresh_zh)} 条 / 外文 {len(fresh_en)} 条 -> 选出 {len(selected)} 条"
        f"（严格今昨两天高热帖，平均字数 {avg_len}）"
    )
    for i, p in enumerate(selected, 1):
        print(f"[AUDIT] {category_label} #{i}: {p.title} | {p.created_at} | {len(p.text)}字 | 👍{p.likes} 👀{p.views}")
    return selected


def needs_chinese_translation(text: str) -> bool:
    """Return True if the text is predominantly non-Chinese (e.g., English/Japanese/Korean)."""
    if not text or not text.strip():
        return False
    # Ignore URLs and @handles when measuring language ratio
    cleaned = re.sub(r"https?://\S+|@\w+", "", text)
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", cleaned))
    non_cjk_letters = len(re.findall(r"[A-Za-z\u3040-\u30ff\uac00-\ud7af]", cleaned))
    if non_cjk_letters < 15:
        return False
    if cjk_count < 12:
        return True
    # Rough char-weight comparison (1 Chinese char ~ 3 English letters)
    return (cjk_count * 3) < non_cjk_letters


def _translate_chunk_google(chunk: str) -> str:
    """Translate a single text chunk to Simplified Chinese via Google Translate public endpoint."""
    resp = requests.get(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": chunk},
        headers={"User-Agent": "Mozilla/5.0 (compatible; XAIDailyDigest/1.0)"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list) and data and isinstance(data[0], list):
        return "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0])
    return chunk


def translate_to_chinese(text: str) -> str:
    """Translate non-Chinese text (including long multi-paragraph articles) to Simplified Chinese."""
    if not text or not text.strip():
        return text

    # Split by paragraphs into ~1600-char chunks so long articles translate completely
    paragraphs = text.split("\n\n")
    chunks: List[str] = []
    buf: List[str] = []
    buf_len = 0
    for para in paragraphs:
        p = para.strip()
        if not p:
            continue
        if buf and buf_len + len(p) + 2 > 1600:
            chunks.append("\n\n".join(buf))
            buf = [p]
            buf_len = len(p)
        else:
            buf.append(p)
            buf_len += len(p) + 2
    if buf:
        chunks.append("\n\n".join(buf))

    translated_chunks: List[str] = []
    for idx_ch, ch in enumerate(chunks):
        if idx_ch > 0:
            time.sleep(0.6)
        try:
            translated_chunks.append(_translate_chunk_google(ch))
        except Exception as exc:
            print(f"[WARN] 分块翻译失败，保留原文：{exc}")
            translated_chunks.append(ch)
    return "\n\n".join(translated_chunks).strip()


def fetch_watched_accounts(
    api_key: str,
    handles: List[str],
    exclude_ids: set[str],
    per_handle_limit: int = 2,
    max_age_hours: int = 48,
) -> List[Post]:
    """Fetch top-N hottest recent posts (within 48h) per user-specified X blogger."""
    cleaned_handles = [h.strip().lstrip("@") for h in handles if h.strip()]
    if not cleaned_handles:
        return []

    print(f"[INFO] 正在检索 {len(cleaned_handles)} 位特别关注博主的最新更新（每位按热度取前 {per_handle_limit} 篇）：{', '.join('@' + h for h in cleaned_handles)}")
    now_ts = int(datetime.now(timezone.utc).timestamp())
    cutoff_ts = now_ts - max_age_hours * 3600
    all_selected: List[Post] = []
    seen_ids: set[str] = set(exclude_ids)

    for handle in cleaned_handles:
        handle_posts: List[Post] = []
        candidate_urls: List[str] = []

        # 1) 优先用 X 官方公开时间线接口拉取该博主最新推文（零 API 额度消耗、100% 实时）
        for syn_url in fetch_recent_ids_via_syndication(handle):
            tid = extract_tweet_id(syn_url)
            if tid and tid not in seen_ids:
                seen_ids.add(tid)
                candidate_urls.append(syn_url)

        # 2) 若时间线接口未返回，再回退到 Tavily / 免费时效搜索引擎
        if not candidate_urls:
            for time_range in ("day", "week"):
                if len(candidate_urls) >= 5:
                    break
                q_handle = f"site:x.com/{handle}/status" if (_TAVILY_EXHAUSTED or not api_key) else f"x.com/{handle}/status"
                urls = _search_x_urls(api_key, q_handle, time_range=time_range, max_results=8)

                for raw_url in urls:
                    url = raw_url.replace("https://twitter.com/", "https://x.com/").split("?")[0]
                    m = re.search(r"x\.com/([^/]+)/status/(\d+)", url, flags=re.IGNORECASE)
                    if not m or m.group(1).lower() != handle.lower():
                        continue
                    tid = m.group(2)
                    if tid in seen_ids:
                        continue
                    seen_ids.add(tid)
                    candidate_urls.append(f"https://x.com/{m.group(1)}/status/{tid}")

                if candidate_urls and time_range == "day":
                    break

        for url in candidate_urls:
            fx = fetch_full_tweet_via_fxtwitter(url)
            if not fx:
                continue
            created_ts = int(fx.get("created_ts") or 0)
            # 严格只保留今昨两天（48 小时内）的新更新
            if created_ts == 0 or created_ts < cutoff_ts:
                continue
            text = clean_tweet_text(fx.get("text") or "")
            if not text or len(text) < 20:
                continue
            raw_title = (fx.get("title") or "").strip()
            translated = False
            if needs_chinese_translation(f"{raw_title} {text}"):
                zh_text = translate_to_chinese(text)
                if zh_text and has_enough_chinese(zh_text, min_chars=5):
                    text = zh_text + "\n\n（注：原帖为外文，已自动翻译为中文）"
                    translated = True
                if raw_title and needs_chinese_translation(raw_title):
                    raw_title = translate_to_chinese(raw_title)

            q_text = fx.get("quote_text") or ""
            if q_text and needs_chinese_translation(q_text):
                zh_q = translate_to_chinese(q_text)
                if zh_q:
                    q_text = zh_q

            p = Post(
                author_name=fx.get("author_name") or f"@{handle}",
                handle=fx.get("handle") or f"@{handle}",
                url=url,
                created_at=fx.get("created_at") or "近期更新",
                text=text,
                likes=fx.get("likes", 0),
                reposts=fx.get("reposts", 0),
                replies=fx.get("replies", 0),
                bookmarks=fx.get("bookmarks", 0),
                views=fx.get("views", 0),
                category="特别关注博主",
                title=raw_title,
                avatar_url=fx.get("avatar_url") or "",
                cover_image=fx.get("cover_image") or "",
                images=fx.get("images") or [],
                video_url=fx.get("video_url") or "",
                video_thumb=fx.get("video_thumb") or "",
                quote_author=fx.get("quote_author") or "",
                quote_handle=fx.get("quote_handle") or "",
                quote_text=q_text,
            )
            p.title = make_clean_title(p)
            if translated and not p.title.startswith("[译]"):
                p.title = f"[译] {p.title}"

            handle_posts.append(p)

        handle_posts.sort(key=lambda p: (p.score, p.likes, p.views), reverse=True)
        chosen = handle_posts[:per_handle_limit]
        print(f"[DEBUG]   @{handle}: 候选 {len(candidate_urls)} 条 -> 48小时内全新 {len(handle_posts)} 条 -> 选出 {len(chosen)} 条")
        all_selected.extend(chosen)

    all_selected.sort(key=lambda p: (p.score, p.likes, p.views), reverse=True)
    print(f"[INFO] [特别关注博主] 合计选出 {len(all_selected)} 条近 {max_age_hours} 小时内的高热更新")
    for i, p in enumerate(all_selected, 1):
        print(f"[AUDIT] 特别关注 #{i}: [{p.handle}] {p.title} | {p.created_at} | {len(p.text)}字 | 👍{p.likes} 👀{p.views}")
    return all_selected


def fetch_via_tavily(
    api_key: str,
    tutorial_limit: int = 0,
    news_limit: int = 15,
    watch_handles: Optional[List[str]] = None,
    already_sent_ids: Optional[set[str]] = None,
) -> List[Post]:
    print(f"[INFO] 正在检索今昨两天（48小时内）高热内容：{news_limit} 条 AI 前沿资讯 + 特别关注博主 Top 2（已取消教程板块）...")
    news_queries = [
        "Claude Anthropic 发布 更新 新模型",
        "Gemini Google AI 发布 更新 新模型",
        "OpenAI ChatGPT GPT 发布 更新 新模型",
        "DeepSeek Qwen Kimi 大模型 发布 开源",
        "Grok xAI AI 模型 发布 最新",
        "AI 大模型 今日 资讯 重磅 发布",
    ]
    tutorial_queries = [
        "AI 教程 保姆级 手把手 实战 工作流",
        "Claude Cursor Agent MCP Skill 教程 指南 开源",
    ]

    seen_ids: set[str] = set(already_sent_ids or set())
    watched = fetch_watched_accounts(api_key, watch_handles or [], exclude_ids=seen_ids, per_handle_limit=2, max_age_hours=48)
    seen_ids.update(extract_tweet_id(p.url) for p in watched if extract_tweet_id(p.url))

    news: List[Post] = []
    if news_limit > 0:
        news = _fetch_tavily_category(
            api_key=api_key,
            queries=news_queries,
            limit=news_limit,
            category_label="AI 前沿资讯",
            exclude_ids=seen_ids,
            min_chinese_chars=20,
            require_major_model=True,
            max_age_hours=48,
        )
        seen_ids.update(extract_tweet_id(p.url) for p in news if extract_tweet_id(p.url))

    tutorials: List[Post] = []
    if tutorial_limit > 0:
        tutorials = _fetch_tavily_category(
            api_key=api_key,
            queries=tutorial_queries,
            limit=tutorial_limit,
            category_label="AI 教程与干货",
            exclude_ids=seen_ids,
            min_chinese_chars=45,
            require_major_model=False,
            max_age_hours=48,
        )
    return watched + news + tutorials


# ---------------------------------------------------------------------------
# Optional LLM Summarization (OpenAI-compatible API)
# ---------------------------------------------------------------------------
def _default_title_and_fulltext(posts: List[Post]) -> None:
    for p in posts:
        p.title = make_clean_title(p)
        # 完整展示正文，保留高达 25,000 字
        p.summary = p.text[:25000] + ("\n\n（原文超长，完整内容请点击下方链接查看）" if len(p.text) > 25000 else "")


def enrich_with_llm(posts: List[Post]) -> List[Post]:
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not api_key or not posts:
        _default_title_and_fulltext(posts)
        return posts

    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("LLM_MODEL", "gpt-4o-mini")
    print(f"[INFO] 正在调用大模型 ({model}) 生成中文标题与技术要点摘要...")

    payload_items = [
        {"index": i, "author": f"{p.author_name} ({p.handle})", "text": p.text[:1000]}
        for i, p in enumerate(posts)
    ]
    prompt = (
        "请将以下来自 X (Twitter) 的 AI 教程/技术帖子整理为中文 JSON 数组。"
        "每个元素包含字段：index (整数), category ('AI 教程' 或 '技术干货'), "
        "title (15-28字中文标题), summary (50-100字中文核心技术/实操要点总结)。"
        "只输出合法 JSON 数组，不要包含额外解释。\n\n"
        + json.dumps(payload_items, ensure_ascii=False)
    )

    try:
        resp = requests.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
            },
            timeout=60,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"].strip()
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.MULTILINE)
        enriched = json.loads(content)
        by_idx = {int(item["index"]): item for item in enriched if "index" in item}
        for i, p in enumerate(posts):
            info = by_idx.get(i, {})
            p.category = info.get("category") or p.category
            p.title = info.get("title") or (p.text.splitlines()[0][:45] if p.text else "AI 技术分享")
            p.summary = info.get("summary") or p.text[:220]
    except Exception as exc:
        print(f"[WARN] 大模型摘要生成失败，将直接展示完整正文：{exc}")
        _default_title_and_fulltext(posts)
    return posts


# ---------------------------------------------------------------------------
# Email Rendering & SMTP Delivery
# ---------------------------------------------------------------------------
def format_html_body_text(raw: str, enable_code_blocks: bool = False) -> str:
    """Escape HTML, preserve line breaks, linkify URLs, and optionally render copyable code/prompt blocks."""
    text = (raw or "").strip()
    if not enable_code_blocks:
        escaped = html.escape(text)
        linked = re.sub(
            r"(https?://[^\s<>&\"']+)",
            r'<a href="\1" style="color:#2563eb;word-break:break-all;">\1</a>',
            escaped,
        )
        return linked.replace("\n", "<br>")

    # Split out fenced code blocks ```lang?\n...\n```
    parts = re.split(r"```([^\n`]*)\n([\s\S]*?)```", text)
    rendered: List[str] = []
    i = 0
    while i < len(parts):
        normal = parts[i]
        if normal:
            escaped = html.escape(normal)
            escaped = re.sub(
                r"(^|\n)(【[^】\n]{2,60}】)",
                r'\1<strong class="subhead">\2</strong>',
                escaped,
            )
            linked = re.sub(
                r"(https?://[^\s<>&\"']+)",
                r'<a href="\1" target="_blank" rel="noopener noreferrer" class="inline-link">\1</a>',
                escaped,
            )
            rendered.append(linked.replace("\n", "<br>"))
        if i + 2 < len(parts):
            lang = html.escape((parts[i + 1] or "").strip() or "代码 / 提示词")
            code_body = html.escape(parts[i + 2].strip("\n"))
            rendered.append(
                f'<div class="code-wrap">'
                f'<div class="code-head"><span>{lang}</span><button type="button" class="copy-btn">📋 一键复制</button></div>'
                f'<pre class="code-pre"><code>{code_body}</code></pre>'
                f'</div>'
            )
        i += 3
    return "".join(rendered)


def _render_digest_card_html(idx: int, p: Post, reader_url: str = "") -> str:
    """Compact title-only item for the email body with direct link to online full-text reader."""
    stats_parts = []
    if p.likes:
        stats_parts.append(f"👍 {format_count(p.likes)}")
    if p.views:
        stats_parts.append(f"👀 {format_count(p.views)}")
    if p.reposts:
        stats_parts.append(f"🔁 {format_count(p.reposts)}")
    stats_line = " · ".join(stats_parts) if stats_parts else "热门精选"

    is_news = "资讯" in (p.category or "")
    is_watched = "关注" in (p.category or "")
    badge_bg = "#fef3c7" if is_watched else ("#f3e8ff" if is_news else "#eff6ff")
    badge_fg = "#b45309" if is_watched else ("#7e22ce" if is_news else "#1d4ed8")

    tid = extract_tweet_id(p.url) or str(idx)
    article_href = f"{reader_url}?post={tid}#post-{tid}" if reader_url else p.url

    return f"""
        <div style="background:#ffffff;border:1px solid #e5e7eb;border-radius:10px;padding:11px 14px;margin-bottom:8px;">
          <div style="font-size:15px;font-weight:600;line-height:1.45;color:#111827;margin-bottom:4px;">
            <span style="display:inline-block;background:#111827;color:#ffffff;font-size:11px;font-weight:700;padding:1px 6px;border-radius:4px;margin-right:6px;vertical-align:middle;">#{idx}</span>
            <span style="display:inline-block;background:{badge_bg};color:{badge_fg};font-size:11px;font-weight:600;padding:1px 6px;border-radius:4px;margin-right:6px;vertical-align:middle;">{html.escape(p.category)}</span>
            <a href="{html.escape(article_href)}" style="color:#111827;text-decoration:none;vertical-align:middle;">{html.escape(p.title)}</a>
          </div>
          <div style="font-size:12px;color:#6b7280;">
            {html.escape(p.author_name)} ({html.escape(p.handle)}) · {len(p.text):,} 字 · {stats_line}
            &nbsp;|&nbsp; <a href="{html.escape(article_href)}" style="color:#2563eb;text-decoration:none;font-weight:600;">阅读全文 →</a>
            &nbsp;|&nbsp; <a href="{html.escape(p.url)}" style="color:#9ca3af;text-decoration:none;">X 原文</a>
          </div>
        </div>
        """


def build_email_html(posts: List[Post], date_str: str, reader_url: str = "") -> str:
    """Lightweight email body with direct click-to-read links to the online GitHub Pages reader."""
    watched = [p for p in posts if "关注" in (p.category or "")]
    news = [p for p in posts if "资讯" in (p.category or "")]
    tutorials = [p for p in posts if p not in watched and p not in news]

    sections_html: List[str] = []
    idx = 1
    sec_num = 1
    cn_nums = {1: "一", 2: "二", 3: "三"}

    if news:
        n_cards = "".join(_render_digest_card_html(idx + i, p, reader_url=reader_url) for i, p in enumerate(news))
        idx += len(news)
        sections_html.append(
            f'<h2 style="margin:18px 0 10px 2px;font-size:16px;color:#0f172a;border-left:4px solid #7e22ce;padding-left:10px;">{cn_nums[sec_num]}、今日 AI 最新前沿资讯（{len(news)} 条）</h2>'
            + n_cards
        )
        sec_num += 1

    if tutorials:
        t_cards = "".join(_render_digest_card_html(idx + i, p, reader_url=reader_url) for i, p in enumerate(tutorials))
        idx += len(tutorials)
        sections_html.append(
            f'<h2 style="margin:24px 0 10px 2px;font-size:16px;color:#0f172a;border-left:4px solid #2563eb;padding-left:10px;">{cn_nums[sec_num]}、今日热门中文 AI 教程与实战干货（{len(tutorials)} 条）</h2>'
            + t_cards
        )
        sec_num += 1

    if watched:
        w_cards = "".join(_render_digest_card_html(idx + i, p, reader_url=reader_url) for i, p in enumerate(watched))
        idx += len(watched)
        sections_html.append(
            f'<h2 style="margin:24px 0 10px 2px;font-size:16px;color:#0f172a;border-left:4px solid #d97706;padding-left:10px;">{cn_nums[sec_num]}、⭐ 特别关注博主今日更新（{len(watched)} 条）</h2>'
            + w_cards
        )
        sec_num += 1

    online_banner = ""
    if reader_url:
        online_banner = f"""
    <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:10px;padding:14px 16px;margin-bottom:16px;text-align:center;">
      <div style="font-size:13px;color:#1e40af;margin-bottom:10px;">
        点击下方按钮（或点击任意一条标题），无需下载即可直接在线折叠阅读全部 {len(posts)} 篇完整万字长文：
      </div>
      <a href="{html.escape(reader_url)}" style="display:inline-block;background:#2563eb;color:#ffffff;text-decoration:none;font-size:14px;font-weight:600;padding:10px 22px;border-radius:8px;">
        🌐 打开今日在线完整阅读页（含折叠/搜索） →
      </a>
    </div>"""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>每日 X 热门中文 AI 教程与前沿资讯</title></head>
<body style="margin:0;padding:20px 12px;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:680px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,#0f172a,#1e3a8a);color:#ffffff;border-radius:14px;padding:20px 22px;margin-bottom:16px;">
      <h1 style="margin:0 0 6px 0;font-size:22px;">每日X推送</h1>
      <div style="font-size:13px;opacity:0.9;">{html.escape(date_str)}（北京时间）</div>
    </div>
    {online_banner}
    {''.join(sections_html)}
    <div style="text-align:center;color:#9ca3af;font-size:12px;margin-top:20px;">
      本邮件由 GitHub Actions 定时任务自动生成并发送，无需打开本机或 Antigravity。
    </div>
  </div>
</body>
</html>"""


def build_attachment_reader_html(posts: List[Post], date_str: str) -> str:
    """Standalone interactive offline HTML reader with collapsible cards, search, filter, and 100% full text."""
    watched = [p for p in posts if "关注" in (p.category or "")]
    news = [p for p in posts if "资讯" in (p.category or "")]
    tutorials = [p for p in posts if p not in watched and p not in news]

    def render_full_card(idx: int, p: Post, group: str) -> str:
        badge_cls = "badge-watched" if group == "watched" else ("badge-news" if group == "news" else "badge-tutorial")
        body_html = format_html_body_text(p.summary or p.text, enable_code_blocks=True)
        tid = extract_tweet_id(p.url) or str(idx)

        initial = html.escape((p.author_name or p.handle or "X").lstrip("@")[:1].upper())
        if p.avatar_url:
            avatar_html = (
                f'<img class="avatar lazy-avatar" data-src="{html.escape(p.avatar_url)}" alt="{html.escape(p.author_name)}" '
                f'decoding="async" referrerpolicy="no-referrer" '
                f'onerror="this.style.display=\'none\';this.nextElementSibling.style.display=\'flex\';">'
                f'<div class="avatar-fallback" style="display:none;">{initial}</div>'
            )
        else:
            avatar_html = f'<div class="avatar-fallback">{initial}</div>'

        media_blocks: List[str] = []
        if p.cover_image:
            media_blocks.append(
                f'<div class="cover-wrap"><img class="cover-img zoomable lazy-media" data-src="{html.escape(p.cover_image)}" '
                f'alt="长文封面" decoding="async" referrerpolicy="no-referrer"></div>'
            )
        if p.images:
            grid_cls = "media-grid single" if len(p.images) == 1 else "media-grid multi"
            imgs_html = "".join(
                f'<img class="media-img zoomable lazy-media" data-src="{html.escape(u)}" alt="配图" decoding="async" referrerpolicy="no-referrer">'
                for u in p.images
            )
            media_blocks.append(f'<div class="{grid_cls}">{imgs_html}</div>')
        if p.video_url:
            poster_attr = f' data-poster="{html.escape(p.video_thumb)}"' if p.video_thumb else ""
            media_blocks.append(
                f'<div class="video-wrap"><video class="media-video lazy-video" controls preload="none"{poster_attr}>'
                f'<source data-src="{html.escape(p.video_url)}" type="video/mp4">您的浏览器不支持视频播放</video></div>'
            )
        elif p.video_thumb:
            media_blocks.append(
                f'<div class="cover-wrap"><img class="cover-img zoomable lazy-media" data-src="{html.escape(p.video_thumb)}" '
                f'alt="视频封面" decoding="async" referrerpolicy="no-referrer"></div>'
            )

        quote_html = ""
        if p.quote_text:
            q_body = format_html_body_text(p.quote_text, enable_code_blocks=False)
            quote_html = f"""
          <div class="quote-card">
            <div class="quote-author"><strong>{html.escape(p.quote_author or p.quote_handle)}</strong> <span>{html.escape(p.quote_handle)}</span></div>
            <div class="quote-text">{q_body}</div>
          </div>"""

        stats_summary_parts = []
        if p.likes:
            stats_summary_parts.append(f"❤️ {format_count(p.likes)}")
        if p.views:
            stats_summary_parts.append(f"👀 {format_count(p.views)}")
        if p.reposts:
            stats_summary_parts.append(f"🔁 {format_count(p.reposts)}")
        stats_compact = " · ".join(stats_summary_parts) if stats_summary_parts else "热门精选"

        return f"""
      <details id="post-{tid}" class="card" data-group="{group}">
        <summary class="card-summary">
          <div class="x-header">
            <div class="avatar-box">{avatar_html}</div>
            <div class="x-header-main">
              <div class="card-meta-top">
                <span class="rank">#{idx}</span>
                <span class="badge {badge_cls}">{html.escape(p.category)}</span>
                <span class="author-name">{html.escape(p.author_name)}</span>
                <span class="author-handle">{html.escape(p.handle)}</span>
                <span class="time">· {html.escape(p.created_at)} · {len(p.text):,} 字</span>
                <span class="toggle-hint">展开全文 ▾</span>
              </div>
              <div class="card-title">{html.escape(p.title)}</div>
              <div class="card-stats-mini">{stats_compact}</div>
            </div>
          </div>
        </summary>
        <div class="card-body">
          {''.join(media_blocks[:1]) if p.cover_image else ''}
          <div class="article-text">{body_html}</div>
          {''.join(media_blocks[1:] if p.cover_image else media_blocks)}
          {quote_html}
          <div class="x-action-bar">
            <span>💬 {format_count(p.replies)}</span>
            <span>🔁 {format_count(p.reposts)}</span>
            <span>❤️ {format_count(p.likes)}</span>
            <span>🔖 {format_count(p.bookmarks)}</span>
            <span>📊 {format_count(p.views)}</span>
            <div class="x-action-right">
              <button type="button" class="collapse-self-btn">🔼 收起本文</button>
              <a class="x-origin-link" href="{html.escape(p.url)}" target="_blank" rel="noopener noreferrer">查看 X 原文 →</a>
            </div>
          </div>
        </div>
      </details>"""

    cards_html: List[str] = []
    idx = 1
    sec_num = 1
    cn_nums = {1: "一", 2: "二", 3: "三"}
    if news:
        n_items = "".join(render_full_card(idx + i, p, "news") for i, p in enumerate(news))
        idx += len(news)
        cards_html.append(f"""
    <details class="section-group" data-section="news">
      <summary class="section-summary news">
        <span class="section-label">{cn_nums[sec_num]}、今日 AI 最新前沿资讯（{len(news)} 条）</span>
        <span class="section-hint">点击展开今日内容 ▾</span>
      </summary>
      <div class="section-content">
        {n_items}
      </div>
    </details>""")
        sec_num += 1
    if tutorials:
        t_items = "".join(render_full_card(idx + i, p, "tutorial") for i, p in enumerate(tutorials))
        idx += len(tutorials)
        cards_html.append(f"""
    <details class="section-group" data-section="tutorial">
      <summary class="section-summary tutorial">
        <span class="section-label">{cn_nums[sec_num]}、今日热门中文 AI 教程与实战干货（{len(tutorials)} 条）</span>
        <span class="section-hint">点击展开今日内容 ▾</span>
      </summary>
      <div class="section-content">
        {t_items}
      </div>
    </details>""")
        sec_num += 1
    if watched:
        w_items = "".join(render_full_card(idx + i, p, "watched") for i, p in enumerate(watched))
        idx += len(watched)
        cards_html.append(f"""
    <details class="section-group" data-section="watched">
      <summary class="section-summary watched">
        <span class="section-label">{cn_nums[sec_num]}、⭐ 特别关注博主今日更新（{len(watched)} 条）</span>
        <span class="section-hint">点击展开今日内容 ▾</span>
      </summary>
      <div class="section-content">
        {w_items}
      </div>
    </details>""")
        sec_num += 1

    tutorial_filter_btn = f'<button class="btn" data-filter="tutorial">教程干货 ({len(tutorials)})</button>' if tutorials else ""
    watched_filter_btn = f'<button class="btn" data-filter="watched">关注博主 ({len(watched)})</button>' if watched else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>每日X推送（{html.escape(date_str)}）</title>
<style>
  :root {{
    --bg: #f3f4f6;
    --surface: #ffffff;
    --surface-sub: #f8fafc;
    --body-bg: #fafafa;
    --border: #e5e7eb;
    --border-soft: #f1f5f9;
    --text: #0f1419;
    --text-body: #1f2937;
    --muted: #536471;
    --accent: #1d9bf0;
    --code-bg: #0f172a;
    --code-head: #1e293b;
    --code-text: #e2e8f0;
    --toolbar-bg: rgba(255,255,255,0.92);
  }}
  body.dark {{
    --bg: #000000;
    --surface: #16181c;
    --surface-sub: #0d1014;
    --body-bg: #101318;
    --border: #2f3336;
    --border-soft: #22262a;
    --text: #e7e9ea;
    --text-body: #d6d9db;
    --muted: #71767b;
    --accent: #1d9bf0;
    --code-bg: #0b0f17;
    --code-head: #1c2230;
    --code-text: #e2e8f0;
    --toolbar-bg: rgba(22,24,28,0.92);
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 18px 14px 70px; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; transition: background 0.2s, color 0.2s; }}
  .container {{ max-width: 820px; margin: 0 auto; }}
  .hero {{ background: linear-gradient(135deg, #0f172a, #1e3a8a); color: #fff; border-radius: 16px; padding: 20px 24px; margin-bottom: 14px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }}
  .hero h1 {{ margin: 0 0 4px; font-size: 22px; line-height: 1.3; }}
  .hero-desc {{ font-size: 13px; opacity: 0.9; }}
  .hero-right {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
  .date-select {{ background: rgba(255,255,255,0.16); color: #fff; border: 1px solid rgba(255,255,255,0.3); border-radius: 8px; padding: 6px 10px; font-size: 12px; font-weight: 600; outline: none; cursor: pointer; }}
  .date-select option {{ color: #111827; background: #fff; }}
  .theme-btn {{ background: rgba(255,255,255,0.16); color: #fff; border: 1px solid rgba(255,255,255,0.3); border-radius: 8px; padding: 6px 11px; font-size: 12px; font-weight: 600; cursor: pointer; }}
  .theme-btn:hover {{ background: rgba(255,255,255,0.26); }}
  .toolbar {{ position: sticky; top: 8px; z-index: 20; background: var(--toolbar-bg); backdrop-filter: blur(10px); border: 1px solid var(--border); border-radius: 12px; padding: 10px 12px; margin-bottom: 16px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; box-shadow: 0 4px 14px rgba(0,0,0,0.06); }}
  .toolbar input {{ flex: 1 1 180px; padding: 7px 12px; border: 1px solid var(--border); background: var(--surface); color: var(--text); border-radius: 8px; font-size: 13px; outline: none; }}
  .toolbar input:focus {{ border-color: var(--accent); }}
  .btn {{ border: 1px solid var(--border); background: var(--surface); color: var(--text); border-radius: 8px; padding: 6px 11px; font-size: 12px; font-weight: 600; cursor: pointer; }}
  .btn:hover {{ border-color: var(--accent); }}
  .btn.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .section-group {{ background: var(--surface); border: 1px solid var(--border); border-radius: 14px; margin-bottom: 16px; }}
  .section-summary {{ cursor: pointer; padding: 15px 18px; list-style: none; outline: none; display: flex; align-items: center; justify-content: space-between; gap: 12px; font-size: 16px; font-weight: 700; color: var(--text); border-left: 5px solid #2563eb; border-radius: 14px; }}
  .section-summary::-webkit-details-marker {{ display: none; }}
  .section-summary.news {{ border-left-color: #7e22ce; }}
  .section-summary.watched {{ border-left-color: #d97706; }}
  .section-hint {{ font-size: 12px; font-weight: 600; color: var(--accent); white-space: nowrap; }}
  .section-content {{ padding: 12px 12px 4px; border-top: 1px solid var(--border-soft); background: var(--surface-sub); border-radius: 0 0 14px 14px; }}
  .card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 14px; margin-bottom: 12px; }}
  .card.focused {{ border-color: var(--accent); box-shadow: 0 0 0 3px rgba(29, 155, 240, 0.25); }}
  .card-summary {{ cursor: pointer; padding: 14px 16px; list-style: none; outline: none; }}
  .card-summary::-webkit-details-marker {{ display: none; }}
  .x-header {{ display: flex; gap: 12px; align-items: flex-start; }}
  .avatar-box {{ flex: 0 0 42px; }}
  .avatar, .avatar-fallback {{ width: 42px; height: 42px; border-radius: 50%; object-fit: cover; display: block; border: 1px solid var(--border); }}
  .avatar-fallback {{ background: linear-gradient(135deg, #1d9bf0, #7e22ce); color: #fff; font-weight: 700; font-size: 16px; display: flex; align-items: center; justify-content: center; }}
  .x-header-main {{ flex: 1; min-width: 0; }}
  .card-meta-top {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 4px; }}
  .rank {{ background: #111827; color: #fff; font-size: 11px; font-weight: 700; padding: 1px 6px; border-radius: 5px; }}
  body.dark .rank {{ background: #2f3336; }}
  .badge {{ font-size: 11px; font-weight: 600; padding: 1px 7px; border-radius: 5px; }}
  .badge-tutorial {{ background: rgba(29, 155, 240, 0.14); color: #1d9bf0; }}
  .badge-news {{ background: rgba(168, 85, 247, 0.16); color: #a855f7; }}
  .badge-watched {{ background: rgba(245, 158, 11, 0.16); color: #d97706; }}
  .author-name {{ font-weight: 700; font-size: 13px; color: var(--text); }}
  .author-handle, .time {{ color: var(--muted); font-size: 12px; }}
  .toggle-hint {{ margin-left: auto; color: var(--accent); font-size: 12px; font-weight: 600; }}
  details[open] .toggle-hint {{ color: var(--muted); }}
  .card-title {{ font-size: 16px; font-weight: 600; line-height: 1.45; color: var(--text); margin: 4px 0 5px; }}
  .card-stats-mini {{ font-size: 12px; color: var(--muted); }}
  .card-body {{ padding: 16px 18px 14px; border-top: 1px solid var(--border-soft); background: var(--body-bg); border-radius: 0 0 14px 14px; }}
  .article-text {{ font-size: 15px; line-height: 1.85; color: var(--text-body); word-break: break-word; }}
  .subhead {{ display: inline-block; margin-top: 8px; color: var(--text); font-size: 16px; }}
  .inline-link {{ color: var(--accent); word-break: break-all; text-decoration: none; }}
  .inline-link:hover {{ text-decoration: underline; }}
  .cover-wrap {{ margin: 0 0 14px; }}
  .cover-img {{ width: 100%; max-height: 440px; object-fit: cover; border-radius: 12px; border: 1px solid var(--border); cursor: zoom-in; display: block; }}
  .media-grid {{ display: grid; gap: 8px; margin-top: 14px; }}
  .media-grid.single {{ grid-template-columns: 1fr; }}
  .media-grid.multi {{ grid-template-columns: repeat(2, 1fr); }}
  .media-img {{ width: 100%; max-height: 360px; object-fit: cover; border-radius: 12px; border: 1px solid var(--border); cursor: zoom-in; display: block; }}
  .video-wrap {{ margin-top: 14px; }}
  .media-video {{ width: 100%; max-height: 460px; border-radius: 12px; background: #000; border: 1px solid var(--border); }}
  .quote-card {{ margin-top: 14px; padding: 12px 14px; border: 1px solid var(--border); border-radius: 12px; background: var(--surface); }}
  .quote-author {{ font-size: 13px; margin-bottom: 6px; color: var(--text); }}
  .quote-author span {{ color: var(--muted); font-weight: 400; margin-left: 4px; }}
  .quote-text {{ font-size: 14px; line-height: 1.65; color: var(--text-body); }}
  .code-wrap {{ margin: 14px 0; border-radius: 10px; overflow: hidden; border: 1px solid #334155; background: var(--code-bg); }}
  .code-head {{ display: flex; align-items: center; justify-content: space-between; padding: 7px 12px; background: var(--code-head); color: #94a3b8; font-size: 12px; }}
  .copy-btn {{ background: rgba(255,255,255,0.1); color: #e2e8f0; border: 1px solid rgba(255,255,255,0.2); border-radius: 6px; padding: 3px 9px; font-size: 11px; cursor: pointer; }}
  .copy-btn:hover {{ background: rgba(255,255,255,0.2); }}
  .code-pre {{ margin: 0; padding: 12px 14px; overflow-x: auto; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 13px; line-height: 1.6; color: var(--code-text); white-space: pre-wrap; word-break: break-word; }}
  .x-action-bar {{ margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--border); display: flex; flex-wrap: wrap; align-items: center; gap: 14px; font-size: 13px; color: var(--muted); }}
  .x-action-right {{ margin-left: auto; display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }}
  .collapse-self-btn {{ border: 1px solid var(--border); background: var(--surface); color: var(--text); border-radius: 8px; padding: 5px 12px; font-size: 12px; font-weight: 600; cursor: pointer; }}
  .collapse-self-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  .x-origin-link {{ color: var(--accent); text-decoration: none; font-weight: 600; }}
  .x-origin-link:hover {{ text-decoration: underline; }}
  .fab-bar {{ position: fixed; right: 18px; bottom: 22px; z-index: 60; display: flex; flex-direction: column; gap: 8px; opacity: 0; pointer-events: none; transform: translateY(10px); transition: opacity 0.2s, transform 0.2s; }}
  .fab-bar.show {{ opacity: 1; pointer-events: auto; transform: translateY(0); }}
  .fab-btn {{ border: 1px solid var(--border); background: var(--surface); color: var(--text); border-radius: 999px; padding: 9px 14px; font-size: 12px; font-weight: 700; cursor: pointer; box-shadow: 0 6px 20px rgba(0,0,0,0.16); }}
  .fab-btn.primary {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .fab-btn:hover {{ filter: brightness(1.06); }}
  .lightbox {{ position: fixed; inset: 0; z-index: 999; background: rgba(0,0,0,0.88); display: none; align-items: center; justify-content: center; padding: 20px; cursor: zoom-out; }}
  .lightbox.open {{ display: flex; }}
  .lightbox img {{ max-width: 95vw; max-height: 92vh; border-radius: 10px; box-shadow: 0 12px 40px rgba(0,0,0,0.6); }}
  .hidden {{ display: none !important; }}
  @media (max-width: 600px) {{
    .media-grid.multi {{ grid-template-columns: 1fr; }}
    .x-action-bar {{ gap: 10px; }}
  }}
</style>
</head>
<body>
  <div class="container">
    <div class="hero">
      <div>
        <h1>每日X推送</h1>
        <div class="hero-desc">{html.escape(date_str)}（北京时间） · 点击任意标题展开/收起完整图文</div>
      </div>
      <div class="hero-right">
        <select id="dateSelect" class="date-select" title="切换历史日报">
          <option value="{html.escape(date_str)}">📅 {html.escape(date_str)}（当前）</option>
        </select>
        <button type="button" id="themeToggle" class="theme-btn">🌙 暗黑模式</button>
      </div>
    </div>
    <div class="toolbar">
      <input id="searchBox" type="search" placeholder="搜索标题或正文关键词...">
      <button class="btn active" data-filter="all">全部 ({len(posts)})</button>
      <button class="btn" data-filter="news">前沿资讯 ({len(news)})</button>
      {tutorial_filter_btn}
      {watched_filter_btn}
      <button class="btn active" id="singleModeBtn" title="开启后点开新文章会自动收起上一篇">📌 单篇模式</button>
      <button class="btn" id="expandAll">全部展开</button>
      <button class="btn" id="collapseAll">全部收起</button>
    </div>
    {''.join(cards_html)}
  </div>
  <div id="fabBar" class="fab-bar">
    <button type="button" id="fabCollapseCurrent" class="fab-btn primary">🔼 收起当前</button>
    <button type="button" id="fabTop" class="fab-btn">⬆️ 回顶部</button>
  </div>
  <div id="lightbox" class="lightbox"><img id="lightboxImg" src="" alt="原图预览"></div>
  <script>
    const currentDate = "{html.escape(date_str)}";
    const cards = Array.from(document.querySelectorAll('details.card'));
    const sections = Array.from(document.querySelectorAll('details.section-group'));
    const searchBox = document.getElementById('searchBox');
    let currentFilter = 'all';

    const themeBtn = document.getElementById('themeToggle');
    function applyTheme(dark) {{
      document.body.classList.toggle('dark', dark);
      themeBtn.textContent = dark ? '☀️ 浅色模式' : '🌙 暗黑模式';
      try {{ localStorage.setItem('x_digest_theme', dark ? 'dark' : 'light'); }} catch (e) {{}}
    }}
    try {{
      if (localStorage.getItem('x_digest_theme') === 'dark') applyTheme(true);
    }} catch (e) {{}}
    themeBtn.addEventListener('click', () => applyTheme(!document.body.classList.contains('dark')));

    const dateSelect = document.getElementById('dateSelect');
    fetch('./dates.json?t=' + Date.now())
      .then(r => r.ok ? r.json() : [])
      .then(dates => {{
        if (!Array.isArray(dates) || !dates.length) return;
        const set = Array.from(new Set([currentDate, ...dates])).sort().reverse();
        dateSelect.innerHTML = set.map(d => `<option value="${{d}}" ${{d === currentDate ? 'selected' : ''}}>📅 ${{d}}${{d === currentDate ? '（当前）' : ''}}</option>`).join('');
      }})
      .catch(() => {{}});
    dateSelect.addEventListener('change', () => {{
      const d = dateSelect.value;
      if (d && d !== currentDate) location.href = './' + d + '.html';
    }});

    document.querySelectorAll('.copy-btn').forEach(btn => {{
      btn.addEventListener('click', (e) => {{
        e.stopPropagation();
        const code = btn.closest('.code-wrap')?.querySelector('code')?.innerText || '';
        if (!code) return;
        navigator.clipboard.writeText(code).then(() => {{
          btn.textContent = '✅ 已复制';
          setTimeout(() => btn.textContent = '📋 一键复制', 1600);
        }}).catch(() => {{}});
      }});
    }});

    // True on-demand media hydration (only loads images when section/card actually opens)
    function hydrateAvatars(sectionEl) {{
      sectionEl.querySelectorAll('img.lazy-avatar[data-src]').forEach(img => {{
        img.src = img.dataset.src;
        img.removeAttribute('data-src');
      }});
    }}
    function hydrateCardMedia(cardEl) {{
      cardEl.querySelectorAll('img.lazy-media[data-src]').forEach(img => {{
        img.src = img.dataset.src;
        img.removeAttribute('data-src');
      }});
      cardEl.querySelectorAll('video.lazy-video').forEach(vid => {{
        if (vid.dataset.poster) {{
          vid.poster = vid.dataset.poster;
          vid.removeAttribute('data-poster');
        }}
        const srcEl = vid.querySelector('source[data-src]');
        if (srcEl) {{
          srcEl.src = srcEl.dataset.src;
          srcEl.removeAttribute('data-src');
          vid.load();
        }}
      }});
    }}

    // Single-article (accordion) mode toggle (default ON)
    let singleMode = true;
    const singleModeBtn = document.getElementById('singleModeBtn');
    try {{
      const savedSingle = localStorage.getItem('x_digest_single_mode');
      if (savedSingle === '0') singleMode = false;
    }} catch (e) {{}}
    function syncSingleModeUI() {{
      singleModeBtn.classList.toggle('active', singleMode);
      singleModeBtn.textContent = singleMode ? '📌 单篇模式：开' : '📌 单篇模式：关';
    }}
    syncSingleModeUI();
    singleModeBtn.addEventListener('click', () => {{
      singleMode = !singleMode;
      syncSingleModeUI();
      try {{ localStorage.setItem('x_digest_single_mode', singleMode ? '1' : '0'); }} catch (e) {{}}
    }});

    sections.forEach(s => {{
      s.addEventListener('toggle', () => {{
        if (s.open) hydrateAvatars(s);
      }});
    }});

    cards.forEach(c => {{
      c.addEventListener('toggle', () => {{
        if (c.open) {{
          hydrateCardMedia(c);
          if (singleMode) {{
            cards.forEach(other => {{ if (other !== c && other.open) other.open = false; }});
          }}
        }}
        updateFabVisibility();
      }});
    }});

    // Bottom "🔼 收起本文" button inside each article
    document.querySelectorAll('.collapse-self-btn').forEach(btn => {{
      btn.addEventListener('click', (e) => {{
        e.stopPropagation();
        const card = btn.closest('details.card');
        if (!card) return;
        card.open = false;
        card.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
      }});
    }});

    // Floating quick bar ("🔼 收起当前" & "⬆️ 回顶部")
    const fabBar = document.getElementById('fabBar');
    const fabCollapseBtn = document.getElementById('fabCollapseCurrent');
    function findActiveOpenCard() {{
      const openCards = cards.filter(c => c.open && !c.classList.contains('hidden'));
      if (!openCards.length) return null;
      const midY = window.innerHeight * 0.4;
      let best = openCards[0];
      let bestDist = Infinity;
      openCards.forEach(c => {{
        const rect = c.getBoundingClientRect();
        if (rect.top <= midY && rect.bottom >= 0) {{
          best = c;
          bestDist = 0;
        }} else {{
          const dist = Math.min(Math.abs(rect.top - midY), Math.abs(rect.bottom - midY));
          if (dist < bestDist) {{
            bestDist = dist;
            best = c;
          }}
        }}
      }});
      return best;
    }}
    function updateFabVisibility() {{
      const hasOpen = cards.some(c => c.open && !c.classList.contains('hidden'));
      fabBar.classList.toggle('show', window.scrollY > 240 || hasOpen);
      fabCollapseBtn.style.display = hasOpen ? 'block' : 'none';
    }}
    window.addEventListener('scroll', updateFabVisibility, {{ passive: true }});
    fabCollapseBtn.addEventListener('click', () => {{
      const active = findActiveOpenCard();
      if (!active) return;
      active.open = false;
      active.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
      updateFabVisibility();
    }});
    document.getElementById('fabTop').addEventListener('click', () => {{
      window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }});

    const lb = document.getElementById('lightbox');
    const lbImg = document.getElementById('lightboxImg');
    document.querySelectorAll('.zoomable').forEach(img => {{
      img.addEventListener('click', (e) => {{
        e.stopPropagation();
        lbImg.src = img.src;
        lb.classList.add('open');
      }});
    }});
    lb.addEventListener('click', () => lb.classList.remove('open'));
    document.addEventListener('keydown', (e) => {{ if (e.key === 'Escape') lb.classList.remove('open'); }});

    function applyFilter() {{
      const kw = (searchBox.value || '').trim().toLowerCase();
      cards.forEach(c => {{
        const matchGroup = currentFilter === 'all' || c.dataset.group === currentFilter;
        const matchKw = !kw || c.textContent.toLowerCase().includes(kw);
        c.classList.toggle('hidden', !(matchGroup && matchKw));
      }});
      sections.forEach(s => {{
        const grp = s.dataset.section;
        const hasVisible = cards.some(c => c.dataset.group === grp && !c.classList.contains('hidden'));
        s.classList.toggle('hidden', !hasVisible);
        if (hasVisible && (kw || currentFilter !== 'all')) {{
          s.open = true;
        }}
      }});
    }}

    document.querySelectorAll('[data-filter]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        document.querySelectorAll('[data-filter]').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        currentFilter = btn.dataset.filter;
        applyFilter();
      }});
    }});
    searchBox.addEventListener('input', applyFilter);
    document.getElementById('expandAll').addEventListener('click', () => {{
      singleMode = false;
      syncSingleModeUI();
      sections.forEach(s => {{ if (!s.classList.contains('hidden')) {{ s.open = true; hydrateAvatars(s); }} }});
      cards.forEach(c => {{ if (!c.classList.contains('hidden')) {{ c.open = true; hydrateCardMedia(c); }} }});
    }});
    document.getElementById('collapseAll').addEventListener('click', () => {{
      cards.forEach(c => c.open = false);
      sections.forEach(s => s.open = false);
    }});

    function openTargetPost() {{
      const params = new URLSearchParams(location.search);
      const qPost = params.get('post');
      let targetId = '';
      if (qPost) {{
        targetId = qPost.startsWith('post-') ? qPost : ('post-' + qPost);
      }} else if (location.hash && location.hash.startsWith('#post-')) {{
        targetId = location.hash.slice(1);
      }}
      if (!targetId) return;
      const target = document.getElementById(targetId);
      if (target && target.tagName === 'DETAILS') {{
        const parentSection = target.closest('details.section-group');
        if (parentSection) {{
          parentSection.open = true;
          hydrateAvatars(parentSection);
        }}
        target.open = true;
        hydrateCardMedia(target);
        cards.forEach(c => c.classList.remove('focused'));
        target.classList.add('focused');
        updateFabVisibility();
        setTimeout(() => {{
          target.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
        }}, 120);
      }}
    }}
    window.addEventListener('hashchange', openTargetPost);
    openTargetPost();
  </script>
</body>
</html>"""


def build_email_text(posts: List[Post], date_str: str) -> str:
    """Compact plain-text fallback index to keep total MIME email size small and fast in QQ Mail."""
    lines = [f"每日 X 热门中文 AI 教程与前沿资讯 Top {len(posts)}（{date_str}）", "请使用支持 HTML 的邮箱客户端查看折叠展开的完整长文。", "=" * 48, ""]
    for idx, p in enumerate(posts, 1):
        lines.append(f"{idx}. [{p.category}] {p.title} ({len(p.text)}字)")
        lines.append(f"   作者：{p.author_name} ({p.handle}) | 赞 {p.likes} · 转 {p.reposts} · 藏 {p.bookmarks}")
        lines.append(f"   原文：{p.url}")
    return "\n".join(lines)


def send_email(
    subject: str,
    html_body: str,
    text_body: str,
    attachment_name: str = "",
    attachment_html: str = "",
) -> None:
    smtp_user = os.environ["SMTP_USER"].strip()
    smtp_pass = os.environ["SMTP_PASSWORD"].strip()
    email_to = os.getenv("EMAIL_TO", smtp_user).strip()

    domain = smtp_user.split("@")[-1].lower() if "@" in smtp_user else ""
    default_host, default_port = DEFAULT_SMTP_HOSTS.get(domain, ("smtp.qq.com", 587))
    smtp_host = os.getenv("SMTP_HOST", "").strip() or default_host
    smtp_port = int(os.getenv("SMTP_PORT", "").strip() or default_port)

    msg = MIMEMultipart("mixed")
    msg["From"] = formataddr((str(Header("X AI 每日技术日报", "utf-8")), smtp_user))
    msg["To"] = email_to
    msg["Subject"] = Header(subject, "utf-8")

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(text_body, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    if attachment_name and attachment_html:
        part = MIMEBase("text", "html", charset="utf-8")
        part.set_payload(attachment_html.encode("utf-8"))
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=("utf-8", "", attachment_name))
        msg.attach(part)

    body_kb = len(html_body.encode("utf-8")) / 1024
    att_kb = len(attachment_html.encode("utf-8")) / 1024 if attachment_html else 0.0
    mime_kb = len(msg.as_string().encode("utf-8")) / 1024
    print(f"[AUDIT] 邮件体积统计: 轻量正文HTML={body_kb:.1f} KB | 完整全文附件HTML={att_kb:.1f} KB | 总MIME={mime_kb:.1f} KB")

    recipients = [addr.strip() for addr in email_to.split(",") if addr.strip()]
    ports_to_try = [smtp_port] + ([465] if smtp_port == 587 else [587] if smtp_port == 465 else [])
    last_exc: Optional[Exception] = None

    for port in ports_to_try:
        try:
            print(f"[INFO] 正在通过 {smtp_host}:{port} 发送邮件至 {recipients}...")
            if port == 465:
                with smtplib.SMTP_SSL(smtp_host, port, timeout=30) as server:
                    server.login(smtp_user, smtp_pass)
                    server.sendmail(smtp_user, recipients, msg.as_string())
            else:
                with smtplib.SMTP(smtp_host, port, timeout=30) as server:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                    server.login(smtp_user, smtp_pass)
                    server.sendmail(smtp_user, recipients, msg.as_string())
            print("[INFO] 邮件发送成功！")
            return
        except Exception as exc:
            last_exc = exc
            print(f"[WARN] 通过端口 {port} 发送失败：{exc}")

    if last_exc is not None:
        raise last_exc


def send_error_alert(error_msg: str) -> None:
    if not (os.getenv("SMTP_USER") and os.getenv("SMTP_PASSWORD")):
        return
    date_str = now_beijing().strftime("%Y-%m-%d")
    subject = f"[提醒] 每日 X AI 教程日报抓取失败 ({date_str})"
    text = f"今日定时任务运行失败，原因如下：\n\n{error_msg}\n\n请检查 GitHub Actions Secrets 配置或刷新 X Cookie。"
    html_body = f"<p>今日定时任务运行失败，原因如下：</p><pre>{html.escape(error_msg)}</pre><p>请检查 GitHub Actions Secrets 配置或刷新 X Cookie。</p>"
    try:
        send_email(subject, html_body, text)
    except Exception as exc:
        print(f"[WARN] 发送告警邮件也失败了：{exc}")


def _compress_image_bytes(raw: bytes, orig_ext: str, is_avatar: bool) -> tuple[bytes, str]:
    """Compress image with Pillow into lightweight WebP (96px max for avatars, 960px max width for photos)."""
    if orig_ext == ".gif":
        return raw, ".gif"
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            if getattr(img, "is_animated", False):
                return raw, orig_ext
            max_dim = 96 if is_avatar else 960
            w, h = img.size
            if w > max_dim or (is_avatar and h > max_dim):
                if is_avatar:
                    img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                else:
                    new_h = max(1, int(h * (max_dim / float(w))))
                    img = img.resize((max_dim, new_h), Image.Resampling.LANCZOS)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            out = io.BytesIO()
            img.save(out, format="WEBP", quality=76 if not is_avatar else 72, method=4)
            compressed = out.getvalue()
            if compressed and len(compressed) < len(raw):
                return compressed, ".webp"
    except Exception:
        pass
    return raw, orig_ext


def mirror_media_to_site(posts: List[Post], site_dir: str, date_str: str) -> None:
    """Concurrently download & WebP-compress avatars, covers, photos, and video thumbnails into site_dir/media/<date>/."""
    media_rel_dir = f"media/{date_str}"
    media_abs_dir = os.path.join(site_dir, "media", date_str)
    os.makedirs(media_abs_dir, exist_ok=True)

    url_is_avatar: dict[str, bool] = {}
    for p in posts:
        if p.avatar_url and p.avatar_url.startswith("http"):
            url_is_avatar.setdefault(p.avatar_url, True)
        if p.cover_image and p.cover_image.startswith("http"):
            url_is_avatar[p.cover_image] = False
        if p.video_thumb and p.video_thumb.startswith("http"):
            url_is_avatar[p.video_thumb] = False
        for u in p.images:
            if u and u.startswith("http"):
                url_is_avatar[u] = False

    if not url_is_avatar:
        return

    max_bytes = 5 * 1024 * 1024  # 5 MB raw download cap per image

    def download_one(url: str, is_avatar: bool) -> tuple[str, Optional[str], int, int]:
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; XAIDailyDigest/1.0)"},
                timeout=8,
                stream=True,
            )
            if resp.status_code != 200:
                return url, None, 0, 0
            ctype = (resp.headers.get("Content-Type") or "").lower()
            orig_ext = ".jpg"
            if "png" in ctype or ".png" in url.lower():
                orig_ext = ".png"
            elif "webp" in ctype or ".webp" in url.lower():
                orig_ext = ".webp"
            elif "gif" in ctype or ".gif" in url.lower():
                orig_ext = ".gif"

            chunks = []
            raw_len = 0
            for chunk in resp.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                raw_len += len(chunk)
                if raw_len > max_bytes:
                    return url, None, 0, 0
                chunks.append(chunk)
            if raw_len == 0:
                return url, None, 0, 0

            raw_bytes = b"".join(chunks)
            final_bytes, final_ext = _compress_image_bytes(raw_bytes, orig_ext, is_avatar=is_avatar)
            fname = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12] + final_ext
            fpath = os.path.join(media_abs_dir, fname)
            with open(fpath, "wb") as f:
                f.write(final_bytes)
            return url, f"./{media_rel_dir}/{fname}", raw_len, len(final_bytes)
        except Exception:
            return url, None, 0, 0

    url_map: dict[str, str] = {}
    total_raw = 0
    total_final = 0
    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(download_one, u, is_av) for u, is_av in url_is_avatar.items()]
        for fut in as_completed(futs):
            orig, local_rel, rbytes, fbytes = fut.result()
            if local_rel:
                url_map[orig] = local_rel
                total_raw += rbytes
                total_final += fbytes

    for p in posts:
        if p.avatar_url in url_map:
            p.avatar_url = url_map[p.avatar_url]
        if p.cover_image in url_map:
            p.cover_image = url_map[p.cover_image]
        if p.video_thumb in url_map:
            p.video_thumb = url_map[p.video_thumb]
        p.images = [url_map.get(u, u) for u in p.images]

    saved_pct = int((1 - total_final / max(total_raw, 1)) * 100) if total_raw else 0
    print(
        f"[INFO] 云端图片转存与压缩完成：成功 {len(url_map)} / {len(url_is_avatar)} 张"
        f"（原 {total_raw / (1024 * 1024):.2f} MB -> 压缩后 {total_final / (1024 * 1024):.2f} MB，节省 {saved_pct}%）"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="每日 X 热门 AI 前沿资讯与关注博主邮件推送")
    parser.add_argument("--tutorials", type=int, default=0, help="AI 教程/干货条数，默认 0（已取消）")
    parser.add_argument("--news", type=int, default=15, help="AI 前沿资讯条数，默认 15")
    parser.add_argument("--watch", type=str, default="", help="逗号分隔的特别关注 X 博主 @handle")
    parser.add_argument("--limit", type=int, default=0, help="兼容旧参数：若指定则按总数抓取")
    parser.add_argument("--site-dir", type=str, default="", help="输出 GitHub Pages 静态网页目录（如 site）")
    parser.add_argument("--site-url", type=str, default="", help="GitHub Pages 在线访问根 URL")
    parser.add_argument("--sent-ids-url", type=str, default="", help="历史已推送推文 ID JSON URL（跨天去重）")
    parser.add_argument("--sent-ids-out", type=str, default="", help="保存更新后的 sent_ids.json 路径")
    parser.add_argument("--payload-out", type=str, default="", help="将待发邮件内容写入 JSON 文件，供 Pages 发布后再发送")
    parser.add_argument("--send-payload", type=str, default="", help="直接从 JSON 文件发送已生成的邮件")
    parser.add_argument("--no-email", action="store_true", help="仅生成页面/payload，暂不发邮件")
    parser.add_argument("--dry-run", action="store_true", help="仅生成本地 preview.html，不发送真实邮件")
    parser.add_argument("--demo", action="store_true", help="使用示例数据测试 HTML 渲染与邮件格式")
    args = parser.parse_args()

    if args.send_payload:
        with open(args.send_payload, "r", encoding="utf-8") as f:
            payload = json.load(f)
        send_email(payload["subject"], payload["html_body"], payload["text_body"])
        return 0

    tutorial_limit = args.tutorials
    news_limit = args.news
    total_limit = args.limit if args.limit > 0 else (tutorial_limit + news_limit)

    date_str = now_beijing().strftime("%Y-%m-%d")

    try:
        if args.demo:
            posts = [
                Post(
                    author_name="Demo Author",
                    handle="@demo_ai",
                    url="https://x.com/demo_ai/status/1234567890",
                    created_at="12-10 10:00",
                    text="Complete guide to building an automated AI coding agent workflow with MCP servers.",
                    likes=1280,
                    reposts=230,
                    bookmarks=980,
                    views=85000,
                    category="AI 教程与干货",
                    title="使用 MCP Server 搭建全自动 AI 编程 Agent 工作流完整指南",
                    summary="这是一条演示教程数据，用于验证折叠卡片与完整长文渲染效果。",
                ),
                Post(
                    author_name="Demo News",
                    handle="@demo_news",
                    url="https://x.com/demo_news/status/1234567891",
                    created_at="12-10 11:00",
                    text="AI frontier news demo.",
                    likes=960,
                    reposts=180,
                    bookmarks=410,
                    views=62000,
                    category="AI 前沿资讯",
                    title="新一代开源大模型正式发布，长上下文推理效率翻倍",
                    summary="这是一条演示前沿资讯数据，用于验证第二板块展示效果。",
                ),
            ]
        elif os.getenv("X_BEARER_TOKEN", "").strip():
            posts = fetch_via_x_api(os.environ["X_BEARER_TOKEN"].strip(), limit=total_limit)
        elif os.getenv("TAVILY_API_KEY", "").strip() or os.getenv("WATCH_ACCOUNTS", "").strip():
            watch_raw = args.watch.strip() or os.getenv("WATCH_ACCOUNTS", "").strip()
            watch_handles = [h.strip() for h in re.split(r"[,，\s]+", watch_raw) if h.strip()] if watch_raw else []
            already_sent = load_sent_ids(args.sent_ids_url.strip())
            posts = fetch_via_tavily(
                os.getenv("TAVILY_API_KEY", "").strip(),
                tutorial_limit=tutorial_limit,
                news_limit=news_limit,
                watch_handles=watch_handles,
                already_sent_ids=already_sent,
            )
        elif os.getenv("X_AUTH_TOKEN", "").strip() and os.getenv("X_CT0", "").strip():
            posts = fetch_via_playwright(
                os.environ["X_AUTH_TOKEN"].strip(),
                os.environ["X_CT0"].strip(),
                limit=total_limit,
            )
        else:
            raise RuntimeError(
                "未检测到任何数据源凭证。请在环境变量或 GitHub Secrets 中配置以下任一项：\n"
                "1) X_AUTH_TOKEN + X_CT0（推荐，复用 X 登录 Cookie）\n"
                "2) X_BEARER_TOKEN（官方 X API v2）\n"
                "3) TAVILY_API_KEY（Tavily 搜索 API）"
            )

        if not posts:
            raise RuntimeError("未抓取到符合条件的帖子，请稍后重试或放宽搜索条件。")

        if not args.demo:
            posts = enrich_with_llm(posts)

        if args.site_dir:
            os.makedirs(args.site_dir, exist_ok=True)
            if not args.demo:
                mirror_media_to_site(posts, args.site_dir, date_str)

        site_url = args.site_url.rstrip("/")
        reader_url = f"{site_url}/{date_str}.html" if site_url else ""
        subject = f"每日 X 热门中文 AI 教程与前沿资讯 Top {len(posts)}（{date_str}）"
        reader_html = build_attachment_reader_html(posts, date_str)
        html_body = build_email_html(posts, date_str, reader_url=reader_url)
        text_body = build_email_text(posts, date_str)
        if reader_url:
            text_body = f"在线完整阅读页：{reader_url}\n\n" + text_body

        if args.site_dir:
            with open(os.path.join(args.site_dir, "index.html"), "w", encoding="utf-8") as f:
                f.write(reader_html)
            with open(os.path.join(args.site_dir, f"{date_str}.html"), "w", encoding="utf-8") as f:
                f.write(reader_html)
            print(f"[INFO] 已生成在线阅读页：{args.site_dir}/index.html 与 {args.site_dir}/{date_str}.html")

        if args.sent_ids_out and not args.demo:
            new_ids = [extract_tweet_id(p.url) for p in posts if extract_tweet_id(p.url)]
            save_sent_ids(args.sent_ids_url.strip(), args.sent_ids_out.strip(), date_str, new_ids)

        if args.payload_out:
            with open(args.payload_out, "w", encoding="utf-8") as f:
                json.dump({"subject": subject, "html_body": html_body, "text_body": text_body}, f, ensure_ascii=False)
            print(f"[INFO] 已保存待发邮件载荷：{args.payload_out}")

        if args.dry_run:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            preview_path = os.path.join(base_dir, "preview.html")
            with open(preview_path, "w", encoding="utf-8") as f:
                f.write(html_body)
            print(f"[INFO] Dry-run 完成，已生成邮件正文预览：{preview_path}")
            return 0

        if args.no_email:
            return 0

        send_email(subject, html_body, text_body)
        return 0
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        if not args.dry_run:
            send_error_alert(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
