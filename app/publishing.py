import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from urllib.parse import quote
from uuid import UUID

import sqlalchemy as s

from app.database import articles, companies, notion_creates, sources, summaries
from app.network import RemoteError, request

log = logging.getLogger(__name__)

DAILY = "Щоденні дайджести"
WEEKLY = "Щотижнева аналітика"
NEWS = "Новини галузі"
COMPANIES = "Каталог компаній"
SOURCES = "Джерела"
SECTIONS = (DAILY, NEWS, COMPANIES, SOURCES, WEEKLY)


def plain(value):
    value = " ".join(value.split())
    return re.sub(r"([\\`*_{}\[\]<>#!~|&])", r"\\\1", value)


def link(url):
    return quote(url, safe=":/?%=&+;,._~-@")


def item(row, zone):
    timestamp = row["published_at"]
    date = (
        (timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC))
        .astimezone(zone)
        .date()
    )
    return (
        f"### {plain(row['title_uk'])}\n\n{plain(row['summary_uk'])}\n\n"
        f"{date} · [Оригінальне джерело]({link(row['original_url'])})\n"
    )


def digest(title, rows: list[Mapping], zone, *, weekly=False):
    sections = ["# NexFerrum Intelligence", f"# {title}", "## TL;DR"]
    if rows:
        sections.extend(f"- {plain(row['title_uk'])}" for row in rows[:3])
    else:
        sections.append("За цей період немає новин із підтвердженим джерелом.")
    sections.append("## Головні новини")
    sections.extend(item(row, zone) for row in rows)
    regions = [
        ("Європа", {"EU", "UA"}),
        ("США", {"US"}),
        ("Китай", {"CN"}),
        ("Інші ринки", {"other"}),
    ]
    for name, codes in regions:
        matching = [row for row in rows if row["region"] in codes]
        if matching:
            sections.append(f"## {name}")
            sections.extend(
                f"- [{plain(row['title_uk'])}]({link(row['original_url'])})"
                for row in matching
            )
    trends = list(
        dict.fromkeys(
            row["trend_uk"].strip() for row in rows if row["trend_uk"].strip()
        )
    )
    if trends:
        sections.append("## Тенденції галузі")
        sections.extend(f"- {plain(trend)}" for trend in trends[: (7 if weekly else 3)])
    sections.append("## Джерела")
    source_links = dict.fromkeys(
        (row["publisher"], row["original_url"]) for row in rows
    )
    sections.extend(
        f"- [{plain(publisher)}]({link(url)})" for publisher, url in source_links
    )
    return "\n\n".join(sections) + "\n"


def load_articles(engine, start: datetime, end: datetime, limit, *, weekly=False):
    timestamp = articles.c.published_at if weekly else articles.c.discovered_at
    with engine.connect() as conn:
        return (
            conn.execute(
                s.select(articles, summaries, sources.c.publisher)
                .join_from(articles, summaries)
                .join_from(articles, sources)
                .where(
                    articles.c.verification == "source_attributed",
                    timestamp >= start.astimezone(UTC),
                    timestamp < end.astimezone(UTC),
                )
                .order_by(
                    s.case((sources.c.quality == "primary", 0), else_=1),
                    articles.c.published_at.desc(),
                    articles.c.id.desc(),
                )
                .limit(limit)
            )
            .mappings()
            .all()
        )


def reference_pages(engine, rows, zone):
    with engine.connect() as conn:
        catalog = conn.execute(
            s.select(companies).order_by(companies.c.verified_at.desc()).limit(50)
        ).mappings()
        company_items = [
            f"- **{plain(row['name'])}** · {plain(row['civilian_description'])} "
            f"· [Джерело]({link(row['source_url'])})"
            for row in catalog
        ]
        source_items = [
            f"- [{plain(host)}](https://{host})"
            for host in conn.scalars(
                s.select(sources.c.host).order_by(sources.c.host).limit(100)
            )
        ]
    return {
        NEWS: "# Новини галузі\n\n" + "\n\n".join(item(row, zone) for row in rows),
        COMPANIES: "# Каталог компаній\n\n" + "\n".join(company_items),
        SOURCES: "# Джерела\n\n" + "\n".join(source_items),
    }


class NotionPageResolutionError(RuntimeError):
    pass


class Notion:
    def __init__(self, client, engine):
        self.client = client
        self.engine = engine

    def request(self, method, path, **kwargs):
        return request(self.client, method, path, provider="Notion", **kwargs)

    def find(self, parent, title):
        params = {"page_size": 100}
        matches = []
        while True:
            result = self.request("GET", f"/v1/blocks/{parent}/children", params=params)
            matches.extend(
                str(UUID(block["id"]))
                for block in result["results"]
                if block["type"] == "child_page"
                and block["child_page"]["title"] == title
            )
            if not result["has_more"]:
                break
            params["start_cursor"] = result["next_cursor"]
        if len(matches) > 1:
            raise NotionPageResolutionError(
                "Multiple Notion pages have the same managed title"
            )
        if matches:
            return self.request("GET", f"/v1/pages/{matches[0]}")

    def get_or_create(self, parent, title):
        log.info("Resolving Notion page title=%s", title)
        parent = str(UUID(str(parent)))
        with self.engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(s.text("SELECT pg_advisory_xact_lock(731121919)"))
            page = self.find(parent, title)
            pending = s.and_(
                notion_creates.c.parent == parent, notion_creates.c.title == title
            )
            if page:
                conn.execute(notion_creates.delete().where(pending))
                return page
            if conn.scalar(s.select(notion_creates.c.id).where(pending)):
                raise NotionPageResolutionError(
                    "Unresolved Notion page creation. See the recovery runbook."
                )
            conn.execute(notion_creates.insert().values(parent=parent, title=title))
        try:
            page = self.request(
                "POST",
                "/v1/pages",
                retries=0,
                json={
                    "parent": {"type": "page_id", "page_id": parent},
                    "properties": {
                        "title": {
                            "type": "title",
                            "title": [
                                {"type": "text", "text": {"content": title}},
                            ],
                        }
                    },
                },
            )
        except RemoteError as error:
            if error.status in {400, 401, 403, 404, 429}:
                with self.engine.begin() as conn:
                    conn.execute(notion_creates.delete().where(pending))
            raise
        # Keep the intent until a later listing independently confirms the page is visible.
        return page

    def replace(self, page_id, markdown):
        return self.request(
            "PATCH",
            f"/v1/pages/{UUID(str(page_id))}/markdown",
            json={
                "type": "replace_content",
                "replace_content": {"new_str": markdown},
                "markdown_version": "v2",
            },
        )
