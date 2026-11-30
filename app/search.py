import ipaddress
import re
from datetime import datetime
from typing import Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, Field

from app.network import request

QUERIES = {
    "en": "robotics autonomous industrial mobile robots company funding regulation research US",
    "uk": "цивільна наземна робототехніка автоматизація компанії дослідження Україна",
    "cs": "mobilní robotika výrobní automatizace autonomní vozidla firmy Česko Evropa",
    "de": "Industrieautomation mobile Roboter autonome Fahrzeuge Unternehmen Deutschland EU",
    "fr": "robotique mobile automatisation véhicules autonomes entreprises France Canada",
    "pl": "roboty mobilne automatyzacja pojazdy autonomiczne firmy Polska Europa",
    "zh": "中国 工业自动化 自主移动机器人 无人驾驶 民用 公司 投资 研究",
}
TRACKERS = {"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid"}


class SearchHit(BaseModel):
    title: str = Field(min_length=1, max_length=1000)
    url: str = Field(max_length=2000)
    date: datetime | None = None
    score: float = 0


class SearchResults(BaseModel):
    results: list[SearchHit] = Field(max_length=50)


class FetchedPage(BaseModel):
    title: str = Field(min_length=1)
    content: str = Field(min_length=1)


class SearchProvider(Protocol):
    def search(self, query: str) -> list[SearchHit]: ...
    def fetch(self, url: str) -> FetchedPage: ...


def canonical_url(value: str) -> str:
    if len(value) > 2000 or re.search(r"[\s\\\x00-\x1f\x7f<>]", value):
        raise ValueError("Unsafe article URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.username is not None
        or parsed.password
    ):
        raise ValueError("Unsupported article URL")
    host = (parsed.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    port = parsed.port
    if port not in (None, {"http": 80, "https": 443}[parsed.scheme]):
        raise ValueError("Nonstandard article port")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("IP literals are disallowed")
    if not re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", host
    ):
        raise ValueError("Invalid article host")
    if host.rsplit(".", 1)[-1] in {
        "local",
        "localhost",
        "internal",
        "test",
        "invalid",
        "onion",
        "arpa",
        "example",
    }:
        raise ValueError("Non-public article host")
    query = [
        (key, item)
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if not (key.lower().startswith("utm_") or key.lower() in TRACKERS)
    ]
    return urlunsplit((parsed.scheme, host, parsed.path or "/", urlencode(query), ""))


class DeepSeekSearch:
    def __init__(self, client, reserve):
        self.client = client
        self.reserve = reserve

    def search(self, query):
        payload = request(
            self.client,
            "POST",
            "/v1/tools/search",
            provider="DeepSeek Search",
            before=lambda: self.reserve("search"),
            json={"query": query, "count": 10},
        )
        return SearchResults.model_validate(payload).results

    def fetch(self, url):
        payload = request(
            self.client,
            "POST",
            "/v1/tools/fetch",
            provider="DeepSeek Fetch",
            before=lambda: self.reserve("fetch"),
            json={"url": canonical_url(url)},
        )
        return FetchedPage.model_validate(payload)
