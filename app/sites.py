import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from app.extraction import fresh
from app.network import read_body
from app.search import FetchedPage, SearchHit, canonical_url

log = logging.getLogger(__name__)
USER_AGENT = "NexFerrum-Intelligence/1.0"


@dataclass(frozen=True)
class Site:
    index: str
    article_path: str
    title_selector: str
    date_selector: str
    body_selector: str
    date_format: str = "%Y-%m-%d"


SITES = {
    "Bonsai Robotics": Site(
        "https://bonsairobotics.ai/news/",
        r"/news/[a-z0-9][a-z0-9-]+/",
        "main .cover__title",
        "main .cover__date",
        "main .html__inner",
        "%B %d, %Y",
    ),
    "DEEP Robotics": Site(
        "https://www.deeprobotics.cn/en/news.html",
        r"/en/news/detail/[0-9]+\.html",
        ".news-article__title",
        ".news-article__date",
        ".news-article__body",
    ),
    "Livox": Site(
        "https://www.livoxtech.com/news",
        r"/news/[a-zA-Z0-9_-]+",
        'h1[class*="style__title___"]',
        '[class*="style__date___"]',
        '[class*="style__content___"]',
    ),
}


def get_robots(client, index):
    url = urljoin(index, "/robots.txt")
    rules = RobotFileParser(url)
    try:
        data = read_body(client, url, 512_000)
    except httpx.HTTPStatusError as error:
        if error.response.status_code not in {404, 410}:
            raise
        rules.parse([])
    else:
        rules.parse(data.decode("utf-8-sig", errors="replace").splitlines())
    return rules


def article_links(html, site):
    soup = BeautifulSoup(html, "html.parser")
    origin = urlsplit(site.index).netloc
    links = {}
    for anchor in soup.select("a[href]"):
        try:
            url = canonical_url(urljoin(site.index, anchor["href"]))
        except ValueError:
            continue
        parsed = urlsplit(url)
        if (
            parsed.scheme == "https"
            and parsed.netloc == origin
            and re.fullmatch(site.article_path, parsed.path)
        ):
            links.setdefault(f"https://{origin}{parsed.path}", None)
    return links


def parse_article(html, site, url):
    soup = BeautifulSoup(html, "html.parser")
    title = soup.select_one(site.title_selector)
    date = soup.select_one(site.date_selector)
    bodies = soup.select(site.body_selector)
    if title is None or date is None or not bodies:
        return None
    headline = " ".join(title.stripped_strings)
    raw_date = date.get("datetime") or date.get_text(" ", strip=True)
    try:
        published = datetime.strptime(raw_date.strip(), site.date_format).replace(
            tzinfo=UTC
        )
    except ValueError:
        return None
    for node in soup.select("script, style, noscript"):
        node.decompose()
    content = "\n\n".join(
        text for body in bodies if (text := body.get_text(" ", strip=True))
    )
    if not headline or len(content) < 80:
        return None
    return (
        SearchHit(title=headline[:1000], url=url, date=published),
        FetchedPage(title=headline[:1000], content=content[:100000]),
    )


def read_sites(client, now, freshness_days, *, skip_url=lambda url: False):
    gathered = []
    for name, site in SITES.items():
        try:
            rules = get_robots(client, site.index)
            if not rules.can_fetch(USER_AGENT, site.index):
                log.info("Publisher site skipped source=%s reason=robots", name)
                continue
            index = read_body(client, site.index, 2_000_000)
        except (httpx.HTTPError, ValueError) as error:
            log.warning(
                "Publisher site failed source=%s type=%s", name, type(error).__name__
            )
            continue
        links = [
            url
            for url in article_links(index, site)
            if rules.can_fetch(USER_AGENT, url) and not skip_url(url)
        ]
        fresh_entries = 0
        for url in links[:4]:
            try:
                result = parse_article(read_body(client, url, 2_000_000), site, url)
            except (httpx.HTTPError, ValueError) as error:
                log.warning(
                    "Publisher article failed source=%s type=%s",
                    name,
                    type(error).__name__,
                )
                continue
            if result and fresh(result[0].date, now, freshness_days):
                gathered.append(result)
                fresh_entries += 1
        log.info(
            "Publisher site checked source=%s discovered=%d fresh_entries=%d",
            name,
            len(links),
            fresh_entries,
        )
    return gathered
