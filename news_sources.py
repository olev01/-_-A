"""Find recent AI news in publisher feeds and Google News search."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from threading import Lock
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree
import logging
import re
import unicodedata


logger = logging.getLogger(__name__)


class NewsSourceError(RuntimeError):
    """The news feeds are temporarily unavailable."""


@dataclass(frozen=True)
class Feed:
    name: str
    url: str
    ai_section: bool = True
    search_results: bool = False


_PUBLISHER_FEEDS = (
    Feed("TechCrunch", "https://techcrunch.com/category/artificial-intelligence/feed/"),
    Feed("The Verge", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    Feed("Ars Technica", "https://arstechnica.com/ai/feed/"),
    Feed("MIT Technology Review", "https://www.technologyreview.com/topic/artificial-intelligence/feed"),
    Feed("OpenAI", "https://openai.com/news/rss.xml"),
    Feed("Google AI", "https://blog.google/innovation-and-ai/technology/ai/rss/"),
    Feed("Hugging Face", "https://huggingface.co/blog/feed.xml"),
    Feed("IT之家", "https://www.ithome.com/rss/", ai_section=False),
)

_AI_HINTS = re.compile(
    r"(?<![a-z0-9])(?:ai|llms?|chatgpt|openai|anthropic|claude|gemini|deepseek|qwen|kimi)(?![a-z0-9])"
    r"|人工智能|大模型|语言模型|生成式|智能体|智谱|通义千问|豆包|文心一言",
    re.IGNORECASE,
)
_BROAD_QUERIES = {
    "ai", "ai news", "artificial intelligence", "artificial intelligence news",
    "人工智能", "人工智能新闻", "人工智能资讯", "ai新闻", "ai资讯",
}
_QUERY_WORDS = re.compile(r"[a-z0-9][a-z0-9+.-]*|[\u3400-\u9fff]+", re.IGNORECASE)
_GENERIC_WORDS = {"ai", "artificial", "intelligence", "news", "资讯", "新闻", "人工智能", "or", "and", "the"}
_TRACKERS = {"fbclid", "gclid", "mc_cid", "mc_eid", "oc", "ref_src"}
_CACHE: OrderedDict[str, tuple[float, list[dict] | None]] = OrderedDict()
_CACHE_LOCK = Lock()
_MAX_XML_BYTES = 4_000_000


class _FeedText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"br", "div", "li", "p"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        if tag in {"div", "li", "p"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _plain_text(value: str, max_length: int) -> str:
    parser = _FeedText()
    parser.feed(value)
    parser.close()
    value = " ".join("".join(parser.parts).split())
    value = "".join(char for char in value if unicodedata.category(char) not in {"Cc", "Cf"})
    if len(value) > max_length:
        return value[:max_length - 1].rstrip() + "…"
    return value


def normalize_url(url: str) -> str:
    """Return a comparable web URL, or an empty string if the link is invalid."""
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if len(url) > 4096 or any(char.isspace() or ord(char) < 32 for char in url) or "\\" in url:
        return ""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None:
        return ""
    if not re.fullmatch(r"[\w.\-]+", host) or "." not in host:
        return ""
    default_port = 443 if parsed.scheme == "https" else 80
    network = f"{host}:{port}" if port is not None and port != default_port else host
    parameters = sorted(
        ((key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
         if not key.casefold().startswith("utm_") and key.casefold() not in _TRACKERS),
        key=lambda pair: pair[0],
    )
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit((parsed.scheme, network, path, urlencode(parameters), ""))


def _date(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if not parsed.tzinfo:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _entry_text(entry: ElementTree.Element, *names: str) -> str:
    for name in names:
        node = entry.find(f"{{*}}{name}")
        if node is not None:
            text = " ".join(node.itertext()).strip()
            if text:
                return text
    return ""


def _entry_link(entry: ElementTree.Element) -> str:
    for link in entry.findall("{*}link"):
        if link.get("rel", "alternate") == "alternate":
            url = (link.get("href") or link.text or "").strip()
            if normalize_url(url):
                return url
    return ""


def _parse_feed(xml: bytes, feed: Feed) -> list[dict]:
    if re.search(br"<!\s*(?:doctype|entity)", xml.replace(b"\x00", b""), re.IGNORECASE):
        raise ValueError("RSS XML must not declare entities or a DTD")
    root = ElementTree.fromstring(xml)
    tag = root.tag.rsplit("}", 1)[-1]
    if tag == "rss":
        entries = root.findall("./{*}channel/{*}item")
    elif tag == "feed":
        entries = root.findall("./{*}entry")
    else:
        raise ValueError("Expected an RSS or Atom feed")

    articles = []
    for entry in entries:
        url = _entry_link(entry)
        published = _date(_entry_text(entry, "pubDate", "published", "date", "updated"))
        title = _plain_text(_entry_text(entry, "title"), 240)
        if not (url and published and title):
            continue
        source = feed.name
        if feed.search_results:
            source = _plain_text(_entry_text(entry, "source"), 80) or source
            title = title.removesuffix(" - " + source).strip() or title
        summary = "" if feed.search_results else _plain_text(_entry_text(entry, "description", "summary"), 500)
        articles.append({"title": title, "url": url, "source": source,
                         "published_at": published.isoformat(), "summary": summary})
    return articles


def _load_feed(feed: Feed) -> list[dict] | None:
    with _CACHE_LOCK:
        cached = _CACHE.get(feed.url)
        if cached and cached[0] > monotonic():
            _CACHE.move_to_end(feed.url)
            return cached[1]
    try:
        request = Request(feed.url, headers={"User-Agent": "AI-News-Briefing/1.0",
                                              "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"})
        with urlopen(request, timeout=6) as response:
            xml = response.read(_MAX_XML_BYTES + 1)
        if len(xml) > _MAX_XML_BYTES:
            raise ValueError("RSS response exceeded the size limit")
        articles = _parse_feed(xml, feed)
    except (OSError, HTTPException, ElementTree.ParseError, LookupError, ValueError) as error:
        logger.debug("News feed %s unavailable: %s", feed.name, error)
        articles = None
    with _CACHE_LOCK:
        _CACHE[feed.url] = (monotonic() + (60 if articles is None else 600), articles)
        _CACHE.move_to_end(feed.url)
        while len(_CACHE) > 96:
            _CACHE.popitem(last=False)
    return articles


def _google_news(query: str, broad: bool, lookback_days: int) -> Feed:
    chinese = bool(re.search(r"[\u3400-\u9fff]", query))
    language, region, edition = ("zh-CN", "CN", "CN:zh-Hans") if chinese else ("en-US", "US", "US:en")
    ai_context = '("人工智能" OR AI)' if chinese else '("artificial intelligence" OR AI)'
    search_query = query if not broad else ("人工智能" if chinese else "artificial intelligence")
    if not broad and not _AI_HINTS.search(query):
        search_query += " " + ai_context
    parameters = urlencode({"q": f"{search_query} when:{lookback_days}d", "hl": language,
                            "gl": region, "ceid": edition})
    return Feed("Google News", f"https://news.google.com/rss/search?{parameters}", search_results=True)


def _term_pattern(term: str) -> re.Pattern:
    if term.isascii() and term.isalnum():
        return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", re.IGNORECASE)
    return re.compile(re.escape(term), re.IGNORECASE)


def discover_news(query: str, *, limit: int = 12, lookback_days: int = 3) -> list[dict]:
    """Return recent feed entries ranked by relevance and publication time."""
    query = " ".join(unicodedata.normalize("NFKC", query).split())[:160] or "AI"
    limit = max(1, min(limit, 30))
    lookback_days = max(1, min(lookback_days, 14))
    normalized_query = query.casefold()
    broad = normalized_query in _BROAD_QUERIES
    words = set(_QUERY_WORDS.findall(normalized_query)) - _GENERIC_WORDS
    terms = tuple(_term_pattern(word) for word in sorted(words or {normalized_query}))
    feeds = (*_PUBLISHER_FEEDS, _google_news(query, broad, lookback_days))
    with ThreadPoolExecutor(max_workers=len(feeds)) as pool:
        feed_results = list(pool.map(_load_feed, feeds))
    if all(articles is None for articles in feed_results):
        raise NewsSourceError("新闻来源暂时无法访问，请稍后重试。")

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=lookback_days)
    latest = now + timedelta(minutes=15)
    seen_urls = set()
    seen_titles = set()
    ranked = []
    for feed, articles in zip(feeds, feed_results):
        for article in articles or ():
            published = datetime.fromisoformat(article["published_at"])
            if not cutoff <= published <= latest:
                continue
            title = article["title"]
            summary = article["summary"]
            body = f"{title} {summary}"
            if not feed.ai_section and not _AI_HINTS.search(title):
                continue
            score = sum(3 if term.search(title) else int(bool(term.search(body))) for term in terms)
            if not (broad or feed.search_results or score):
                continue
            url_key = normalize_url(article["url"])
            title_key = re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", title).casefold())
            if url_key in seen_urls or (title_key and title_key in seen_titles):
                continue
            seen_urls.add(url_key)
            seen_titles.add(title_key)
            relevance = 0 if broad else max(score, 1 if feed.search_results else 0)
            age_band = max(now - published, timedelta()) // timedelta(days=1)
            dedicated_publisher = feed.ai_section and not feed.search_results
            rank = (relevance, -age_band, dedicated_publisher, published)
            ranked.append((rank, article))

    ranked.sort(key=lambda candidate: candidate[0], reverse=True)
    articles = [article for _, article in ranked]
    if broad:
        # Keep a high-volume publisher from filling the general news search.
        per_publisher = max(1, limit // 4)
        counts: dict[str, int] = {}
        diverse, remaining = [], []
        for article in articles:
            source = article["source"]
            count = counts.get(source, 0)
            counts[source] = count + 1
            (diverse if count < per_publisher else remaining).append(article)
        articles = diverse + remaining
    return [article.copy() for article in articles[:limit]]
