import hashlib
import re
import unicodedata
from datetime import UTC, datetime, timedelta

from app.search import FetchedPage, SearchHit

DATE = re.compile(
    r"(?im)^\s*(?:published(?:\s+on)?|publication date|опубліковано|publikováno|"
    r"veröffentlicht|publié le|opublikowano|发布日期)\s*[:：]?\s*(\d{4}-\d{2}-\d{2})\b"
)


def publication_date(hit: SearchHit, page: FetchedPage, *, from_publisher=False):
    publisher_date = DATE.search(page.content[:4000])
    search_date = hit.date if hit.date and hit.date.utcoffset() is not None else None
    fallback_evidence = "publisher" if from_publisher else "search_only"
    if publisher_date:
        try:
            date = datetime.fromisoformat(publisher_date[1]).replace(tzinfo=UTC)
        except ValueError:
            return search_date, fallback_evidence if search_date else "missing"
        if search_date and abs(date.date() - search_date.date()).days > 1:
            return date, "conflicting"
        return date, "publisher"
    return search_date, fallback_evidence if search_date else "missing"


def fresh(published, now, days):
    return published is not None and now - timedelta(days=days) <= published <= now


def content_hash(content):
    normalized = unicodedata.normalize("NFKC", content)
    return hashlib.sha256(" ".join(normalized.casefold().split()).encode()).hexdigest()
