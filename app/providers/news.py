from datetime import date
from email.utils import parsedate_to_datetime
import html
import re
from xml.etree import ElementTree

import httpx

from app.config import get_settings
from app.providers.base import NewsProvider, RawEvent


TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def serialize_news_request(method, route, params, *, headers=None):
    """One ordered query encoder for the plan and the actual provider wire."""
    return httpx.Request(method, route, params=params, headers=headers)


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    text = html.unescape(value)
    text = TAG_RE.sub(" ", text)
    return WHITESPACE_RE.sub(" ", text).strip()


def normalize_title(value: str) -> str:
    cleaned = clean_text(value).lower()
    cleaned = re.sub(r"\s+-\s+[^-]+$", "", cleaned)
    return re.sub(r"[^a-z0-9가-힣]+", " ", cleaned).strip()


def _parse_rss_date(value: str | None) -> date:
    if not value:
        return date.today()
    try:
        return parsedate_to_datetime(value).date()
    except (TypeError, ValueError, IndexError):
        return date.today()


def publication_instant(value):
    try:
        stamp = parsedate_to_datetime(value)
        return stamp if stamp.utcoffset() is not None else None
    except (AttributeError, TypeError, ValueError, IndexError, OverflowError):
        return None


def _valid_article_link(url):
    try:
        parsed = httpx.URL(url)
        return parsed.scheme in {'http', 'https'} and bool(parsed.host) and not parsed.userinfo
    except (TypeError, ValueError, httpx.InvalidURL):
        return False


def exact_publication_time(records, title, url):
    if not _valid_article_link(url):
        return None
    matches = [publication_instant(r['published']) for r in records
               if (r['title'], r['url']) == (title, url)]
    return matches[0] if matches and None not in matches and len(set(matches)) == 1 else None


def search_coverage(publications, *, cutoff, lower, capped, allow_older_boundary=False):
    """Diagnostic bounded search coverage; never certify the entire news universe.

    publications: (clean title, URL, timezone-aware datetime or None).
    Old/empty responses are not affirmative evidence of no material event.
    """
    if cutoff.utcoffset() is None or lower.utcoffset() is None or lower > cutoff:
        raise ValueError('news_coverage_aware_ordered_window_required')
    items = list(publications)
    valid = [at for _, url, at in items if _valid_article_link(url) and at is not None
             and at.utcoffset() is not None]
    observed = [at for at in valid if at <= cutoff]
    gaps = []
    if not items:
        gaps.append('NEWS_EMPTY_SEARCH_UNVERIFIED')
    if len(valid) != len(items):
        gaps.append('NEWS_TIMESTAMP_OR_LINK_MISSING')
    if any(at > cutoff for at in valid):
        gaps.append('NEWS_AFTER_QUERY_CUTOFF')
    if items and not any(lower <= at <= cutoff for at in observed):
        gaps.append('NEWS_NO_IN_WINDOW_RESULT_UNVERIFIED')
    if capped and (not allow_older_boundary or not observed or min(observed) > lower):
        gaps.append('NEWS_RESULTS_CAPPED')
    return dict(status='LIMITED' if gaps else 'BOUNDED_SEARCH_OBSERVED',
                gaps=gaps, returned_count=len(items),
                in_window_count=sum(lower <= at <= cutoff for at in observed),
                earliest_publication=min(observed).isoformat() if observed else None,
                latest_publication=max(observed).isoformat() if observed else None)


class GoogleNewsRSSProvider(NewsProvider):
    name = "google_news_rss"

    def __init__(self, timeout_seconds: float = 5.0, max_items: int = 10, *, transport=None, as_of=None) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_items = max_items
        self.transport, self.as_of = transport, as_of

    async def fetch_events(
        self,
        ticker: str,
        lookback_days: int,
        *,
        search_aliases: list[str] | None = None,
    ) -> list[RawEvent]:
        url = self.request_url(ticker, lookback_days, search_aliases=search_aliases)
        async with httpx.AsyncClient(timeout=self.timeout_seconds, follow_redirects=self.as_of is None,
                                     transport=self.transport) as client:
            response = await client.get(url)
            response.raise_for_status()
        return self.parse_response(response, ticker=ticker, source_url=url)

    @staticmethod
    def request_url(ticker, lookback_days, *, search_aliases=None):
        terms = search_aliases or [ticker]
        query_text = " OR ".join(f'"{term}"' for term in terms[:4])
        return str(serialize_news_request("GET", "https://news.google.com/rss/search",
            [("q", f"({query_text}) company stock when:{lookback_days}d"),
             ("hl", "en-US"), ("gl", "US"), ("ceid", "US:en")]).url)

    def parse_response(self, response, *, ticker, source_url=None):
        url = source_url or str(response.url)
        seen: set[tuple[str, str]] = set()
        self.last_publications = []
        self.last_results_capped = False
        try:
            root = ElementTree.fromstring(response.text)
        except ElementTree.ParseError:
            return []
        items = root.findall(".//item")
        self.last_publications = [dict(title=clean_text(item.findtext("title")) or "Untitled news item",
            url=item.findtext("link"), published=item.findtext("pubDate")) for item in items]
        self.last_results_capped = len(items) > self.max_items
        events: list[RawEvent] = []
        for item in items:
            if len(events) >= self.max_items:
                break
            title = clean_text(item.findtext("title")) or "Untitled news item"
            link = item.findtext("link") or url
            dedupe_key = (link, normalize_title(title))
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            published = _parse_rss_date(item.findtext("pubDate"))
            if self.as_of is not None:
                try:
                    published = parsedate_to_datetime(item.findtext("pubDate")).date()
                except (TypeError, ValueError, IndexError):
                    continue
            source_node = item.find("source")
            source = source_node.text if source_node is not None and source_node.text else "Google News RSS"
            summary = clean_text(item.findtext("description")) or title
            events.append(
                RawEvent(
                    ticker=ticker.upper(),
                    company_name=None,
                    date=published,
                    source=source,
                    provider=self.name,
                    title=title,
                    url=link,
                    summary=summary,
                    keywords=[ticker.upper(), "news"],
                    confirmed_facts=[
                        f"News headline published by {source}",
                        "Google News RSS returned the linked source item",
                    ],
                    inferred_implications=[],
                    unknowns=[
                        "Customer names are not confirmed unless disclosed in the source text",
                        "Order size is unknown",
                        "Revenue impact is unknown",
                        "Margin impact is unknown",
                    ],
                )
            )
        return events


class NewsAPIProvider(NewsProvider):
    name = "newsapi"

    async def fetch_events(
        self,
        ticker: str,
        lookback_days: int,
        *,
        search_aliases: list[str] | None = None,
    ) -> list[RawEvent]:
        settings = get_settings()
        if not settings.newsapi_api_key:
            return []
        # TODO: Implement /v2/everything mapping to RawEvent when NEWSAPI_API_KEY is configured.
        return []


class NaverNewsProvider(NewsProvider):
    name = "naver_news"
    endpoint = "https://openapi.naver.com/v1/search/news.json"

    def __init__(self, timeout_seconds: float = 5.0, display: int = 100, *, transport=None, as_of=None, settings=None) -> None:
        self.timeout_seconds = timeout_seconds
        self.display = min(max(display, 1), 100)
        self.transport, self.as_of = transport, as_of
        self.settings = settings if settings is not None else get_settings()

    async def fetch_events(
        self,
        ticker: str,
        lookback_days: int,
        *,
        search_aliases: list[str] | None = None,
    ) -> list[RawEvent]:
        settings = self.settings
        if not settings.naver_client_id or not settings.naver_client_secret:
            if self.transport is not None and hasattr(self.transport, "record_pre_dispatch_denial"):
                self.transport.record_pre_dispatch_denial("naver_credentials_missing", "settings")
                raise ValueError("naver_credentials_missing")
            return []

        params = self.request_params(ticker, search_aliases=search_aliases)
        headers = {
            "X-Naver-Client-Id": settings.naver_client_id,
            "X-Naver-Client-Secret": settings.naver_client_secret,
        }
        async with httpx.AsyncClient(timeout=self.timeout_seconds, transport=self.transport) as client:
            request = serialize_news_request("GET", self.endpoint, params, headers=headers)
            request.extensions["timeout"] = httpx.Timeout(self.timeout_seconds).as_dict()
            response = await client.send(request, follow_redirects=False)
            response.raise_for_status()
        return self.parse_response(response, ticker=ticker)

    def request_params(self, ticker, *, search_aliases=None):
        terms = search_aliases or [ticker]
        # Naver search does not document Google-style OR syntax. The exact
        # identity's primary name is first; aliases remain relevance evidence.
        query = terms[0].strip()
        return {"query": query, "display": self.display, "start": 1, "sort": "date"}

    def parse_response(self, response, *, ticker):
        payload = response.json()
        items = payload.get("items", [])
        self.last_publications = [dict(title=clean_text(item.get("title")) or "Untitled Naver news item",
            url=item.get("originallink") or item.get("link"),
            published=item.get("pubDate")) for item in items]
        # Unknown total is conservatively capped. Response data is never a new grant.
        total = payload.get("total")
        self.last_results_capped = type(total) is not int or total > len(items)
        events: list[RawEvent] = []
        seen: set[tuple[str, str]] = set()
        for item in items:
            if self.as_of is not None:
                try:
                    parsedate_to_datetime(item.get("pubDate"))
                except (TypeError, ValueError, IndexError):
                    continue
            title = clean_text(item.get("title")) or "Untitled Naver news item"
            link = item.get("originallink") or item.get("link") or self.endpoint
            dedupe_key = (link, normalize_title(title))
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            summary = clean_text(item.get("description")) or title
            events.append(
                RawEvent(
                    ticker=ticker.upper(),
                    company_name=None,
                    date=_parse_rss_date(item.get("pubDate")),
                    source="Naver News",
                    provider=self.name,
                    title=title,
                    url=link,
                    summary=summary,
                    keywords=[ticker.upper(), "naver_news"],
                    confirmed_facts=[
                        "Naver News search returned the linked source item",
                        "The item contains a published news headline",
                    ],
                    inferred_implications=[],
                    unknowns=[
                        "Customer names are not confirmed unless disclosed in the source text",
                        "Order size is unknown",
                        "Revenue impact is unknown",
                        "Margin impact is unknown",
                        "FCF impact is unknown",
                    ],
                )
            )
        return events
