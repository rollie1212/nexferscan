import logging
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import httpx

from app.extraction import fresh
from app.search import SearchHit, canonical_url

log = logging.getLogger(__name__)

# First-party editorial feeds verified to return dated entries.
FEEDS = {
    "Boston Dynamics News": "https://bostondynamics.com/feed/?post_type=news",
    "Boston Dynamics Blog": "https://bostondynamics.com/feed/?post_type=blog",
    "Autonomous Solutions": "https://asirobots.com/feed/",
    "Robotnik": "https://robotnik.eu/feed/",
    "Shark Robotics": "https://www.shark-robotics.com/feed/",
    "FarmDroid": "https://farmdroid.com/feed/",
    "NVIDIA Robotics": "https://developer.nvidia.com/blog/category/robotics/feed/",
    "Hesai Technology": "https://www.hesaitech.com/feed/",
}
MAX_FEED_BYTES = 2_000_000


def feed_hits(data, feed_url, now, freshness_days):
    root = ElementTree.fromstring(data)
    if root.tag == "rss":
        entries = root.findall("./channel/item")
    elif root.tag == "{http://www.w3.org/2005/Atom}feed":
        entries = root.findall("{*}entry")
    else:
        raise ValueError("Unsupported feed format")

    publisher = urlsplit(feed_url).hostname.removeprefix("www.")
    for entry in entries:
        title = (entry.findtext("{*}title") or "").strip()
        if root.tag == "rss":
            link = entry.findtext("link")
            raw_date = entry.findtext("pubDate")
            parse_date = parsedate_to_datetime
        else:
            link = next(
                (
                    element.get("href")
                    for element in entry.findall("{*}link")
                    if element.get("rel", "alternate") == "alternate"
                    and element.get("href")
                ),
                None,
            )
            raw_date = entry.findtext("{*}published")
            parse_date = datetime.fromisoformat

        if not (title and link and raw_date):
            continue
        try:
            published = parse_date(raw_date.strip())
            url = canonical_url(urljoin(feed_url, link.strip()))
        except (ValueError, OverflowError):
            continue
        if (
            urlsplit(url).hostname.removeprefix("www.") == publisher
            and published.utcoffset() is not None
            and fresh(published, now, freshness_days)
        ):
            yield SearchHit(title=title[:1000], url=url, date=published)


def read_feeds(client, now, freshness_days):
    hits = []
    for name, url in FEEDS.items():
        try:
            payload = bytearray()
            with client.stream("GET", url) as response:
                response.raise_for_status()
                for chunk in response.iter_bytes(chunk_size=65536):
                    payload.extend(chunk)
                    if len(payload) > MAX_FEED_BYTES:
                        raise ValueError("Feed exceeds size limit")
            items = list(feed_hits(payload, url, now, freshness_days))
        except (httpx.HTTPError, ElementTree.ParseError, ValueError) as error:
            log.warning(
                "Publisher feed failed source=%s type=%s", name, type(error).__name__
            )
            continue
        hits.extend(items)
        log.info("Publisher feed checked source=%s fresh_entries=%d", name, len(items))
    return sorted(hits, key=lambda hit: hit.date, reverse=True)
