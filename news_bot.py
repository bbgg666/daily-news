import html
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from time import struct_time
from urllib.parse import urlparse

import feedparser
import requests

REQUEST_TIMEOUT = 20
DEEPSEEK_TIMEOUT = 60
TELEGRAM_TIMEOUT = 20
TELEGRAM_MAX_LENGTH = 4096
ENTRIES_PER_SOURCE = 8
DIGEST_SIZE = 10
MAX_ITEM_AGE = timedelta(hours=48)
FETCH_RETRIES = 3
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

USER_AGENT = (
    "Mozilla/5.0 (compatible; DailyGlobalNewsBot/1.1; "
    "+https://github.com/daily-news)"
)
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
}

# Verified live on 2026-12-31. Official Reuters/AP/Xinhua feeds were dead or stale.
RSS_SOURCES = [
    {"name": "BBC World", "url": "https://feeds.bbci.co.uk/news/world/rss.xml"},
    {"name": "Al Jazeera", "url": "https://www.aljazeera.com/xml/rss/all.xml"},
    {"name": "NPR World", "url": "https://feeds.npr.org/1004/rss.xml"},
    {"name": "UN News", "url": "https://news.un.org/feed/subscribe/en/news/all/rss.xml"},
    {"name": "France 24", "url": "https://www.france24.com/en/rss"},
    {"name": "CGTN World", "url": "https://www.cgtn.com/subscribe/rss/section/world.xml"},
    {
        "name": "Reuters",
        "url": "https://news.google.com/rss/search?q=site:reuters.com/world+when:1d&hl=en-US&gl=US&ceid=US:en",
    },
    {"name": "BBC 中文", "url": "https://feeds.bbci.co.uk/zhongwen/simp/rss.xml"},
    {"name": "联合国新闻", "url": "https://news.un.org/feed/subscribe/zh/news/all/rss.xml"},
    {"name": "德国之声中文", "url": "https://rss.dw.com/xml/rss-chi-all"},
    {"name": "法广中文", "url": "https://www.rfi.fr/cn/rss"},
    {
        "name": "Google 新闻",
        "url": "https://news.google.com/rss/headlines/section/topic/WORLD?hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
    },
]


def get_env(name):
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def strip_html(text):
    if not text:
        return ""
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?is)</?[a-zA-Z][^>]*>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_entry_datetime(entry):
    for key in ("published", "updated", "created"):
        value = getattr(entry, key, None)
        if not value:
            continue
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            pass
    for key in ("published_parsed", "updated_parsed"):
        value = getattr(entry, key, None)
        if isinstance(value, struct_time):
            try:
                return datetime(*value[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                pass
    return None


def is_http_url(url):
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def normalize_title(title):
    title = strip_html(title).lower()
    title = re.sub(r"\s+[-–—|]\s+[^-–—|]{1,40}$", "", title)
    title = re.sub(r"[^\w\u4e00-\u9fff]+", "", title, flags=re.UNICODE)
    return title


def fetch_url(url):
    last_error = None
    for attempt in range(1, FETCH_RETRIES + 1):
        try:
            response = requests.get(
                url,
                headers=REQUEST_HEADERS,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code in RETRYABLE_STATUS and attempt < FETCH_RETRIES:
                wait_seconds = attempt * 2
                print(f"请求 {url} 返回 HTTP {response.status_code}，{wait_seconds}s 后重试")
                time.sleep(wait_seconds)
                continue
            response.raise_for_status()
            return response
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = exc
            if attempt >= FETCH_RETRIES:
                raise
            wait_seconds = attempt * 2
            print(f"请求 {url} 失败 ({exc})，{wait_seconds}s 后重试")
            time.sleep(wait_seconds)
    if last_error:
        raise last_error
    raise RuntimeError(f"请求失败: {url}")


def fetch_source(source):
    response = fetch_url(source["url"])
    feed = feedparser.parse(response.content)
    now = datetime.now(timezone.utc)
    items = []
    for entry in feed.entries:
        title = strip_html(getattr(entry, "title", "") or "")
        link = (getattr(entry, "link", "") or "").strip()
        if not title or not is_http_url(link):
            continue
        published = parse_entry_datetime(entry)
        if published and now - published > MAX_ITEM_AGE:
            continue
        summary = strip_html(
            getattr(entry, "summary", "")
            or getattr(entry, "description", "")
            or title
        )
        items.append(
            {
                "title": title,
                "summary": summary,
                "link": link,
                "source": source["name"],
                "published": published,
            }
        )
        if len(items) >= ENTRIES_PER_SOURCE:
            break
    return items


def get_global_news():
    buckets = []
    for source in RSS_SOURCES:
        try:
            items = fetch_source(source)
            if items:
                print(f"抓取成功 {source['name']}: {len(items)} 条")
                buckets.append(items)
            else:
                print(f"抓取源无有效条目 {source['name']}: {source['url']}")
        except Exception as exc:
            print(f"抓取源失败 {source['name']} ({source['url']}): {exc}")
    return interleave_items(buckets)


def interleave_items(buckets):
    merged = []
    index = 0
    while True:
        added = False
        for bucket in buckets:
            if index < len(bucket):
                merged.append(bucket[index])
                added = True
        if not added:
            break
        index += 1
    return merged


def dedupe_news(items):
    seen = set()
    unique = []
    for item in items:
        key = normalize_title(item["title"])
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def format_raw_news(items):
    blocks = []
    for item in items:
        blocks.append(
            f"标题：{item['title']}\n"
            f"摘要：{item['summary']}\n"
            f"来源：{item['source']}\n"
            f"链接：{item['link']}"
        )
    return "\n\n".join(blocks)


def escape_html(text):
    return html.escape(text or "", quote=True)


def format_digest_html(items):
    lines = [
        "──────────",
        "<b>📰 全球早报</b>",
        "──────────",
        "",
    ]
    for index, item in enumerate(items[:DIGEST_SIZE], start=1):
        title = escape_html(item["title"])
        summary = item.get("summary") or item["title"]
        summary = escape_html(truncate_text(strip_html(summary), 120))
        source = escape_html(item["source"])
        link = escape_html(item["link"])
        lines.append(f"<b>{index}. {title}</b>")
        lines.append(summary)
        lines.append(f'来源：<a href="{link}">{source}</a>')
        lines.append("")
    return "\n".join(lines).strip()


def truncate_text(text, limit):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def format_fallback_digest(items):
    unique = dedupe_news(items)
    if not unique:
        raise RuntimeError("没有可用于回退摘要的新闻条目")
    return format_digest_html(unique[:DIGEST_SIZE])


def summarize_news(raw_news):
    api_key = get_env("DEEPSEEK_KEY")
    if not api_key:
        raise RuntimeError("DEEPSEEK_KEY 未配置")

    prompt = f"""
基于下面的真实新闻素材，精选10条过去24小时全球重要新闻，按重要性排序。
严格按照以下格式输出，不要任何额外说明：
1. 开头固定三行：
──────────
<b>📰 全球早报</b>
──────────
2. 每条新闻固定格式：
<b>序号. 新闻核心标题</b>
一句话核心事实内容
来源：<a href="原文链接">查看原文</a>
3. 序号从1开始连续编号，每条新闻之间空一行
4. 所有信息完全来自素材，严禁编造内容，原文链接必须对应每条新闻的真实链接

新闻素材：
{raw_news}
"""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    data = {
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "stream": False,
    }
    response = requests.post(
        "https://api.deepseek.com/v1/chat/completions",
        headers=headers,
        json=data,
        timeout=DEEPSEEK_TIMEOUT,
    )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(
            f"DeepSeek 返回非 JSON 响应: HTTP {response.status_code}"
        ) from exc

    if response.status_code >= 400:
        raise RuntimeError(f"DeepSeek HTTP {response.status_code}: {payload}")
    if "choices" not in payload:
        raise RuntimeError(f"API调用失败: {payload}")

    content = (
        payload.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
        .strip()
    )
    if not content:
        raise RuntimeError("DeepSeek 返回空内容")
    return content


def build_digest(items):
    unique = dedupe_news(items)
    if not unique:
        raise RuntimeError("所有 RSS 源均未返回可用新闻")

    raw_news = format_raw_news(unique)
    try:
        print("开始AI总结...")
        return summarize_news(raw_news)
    except Exception as exc:
        print(f"DeepSeek 不可用，改用 RSS 标题回退: {exc}")
        return format_fallback_digest(unique)


def clip_telegram_html(content):
    content = (content or "").strip()
    if len(content) <= TELEGRAM_MAX_LENGTH:
        return content
    clipped = content[: TELEGRAM_MAX_LENGTH - 1]
    last_break = clipped.rfind("\n")
    if last_break > 0:
        clipped = clipped[:last_break]
    return clipped.rstrip() + "…"


def push_telegram(content):
    token = get_env("TG_BOT_TOKEN")
    chat_id = get_env("TG_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TG_BOT_TOKEN 或 TG_CHAT_ID 未配置")

    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": clip_telegram_html(content),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    response = requests.post(api_url, json=payload, timeout=TELEGRAM_TIMEOUT)
    response.raise_for_status()
    body = response.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram 推送失败: {body}")


def main():
    print("开始抓取新闻...")
    items = get_global_news()
    print(f"共收集 {len(items)} 条原始新闻，去重后 {len(dedupe_news(items))} 条")
    result = build_digest(items)
    print("总结完成，开始推送...")
    push_telegram(result)
    print("全球早报推送完成")


if __name__ == "__main__":
    main()
