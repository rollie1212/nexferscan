import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import sqlalchemy as s

from app.config import Settings
from app.database import metadata
from app.jobs.runtime import client_for, publish, run_collect


class Fixtures:
    def __init__(self):
        self.now = datetime(2026, 11, 30, 7, tzinfo=UTC)
        self.pages = {}
        self.markdown = {}
        self.lost_create_response = False
        self.article_url = "https://robotics.example.com/press/robot"
        self.evidence = (
            "The research team demonstrated a civilian mobile robot for warehouses."
        )

    def __call__(self, request):
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/v1/tools/search":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Warehouse robotics demonstration",
                            "url": self.article_url,
                            "date": (self.now - timedelta(hours=12)).isoformat(),
                            "score": 2,
                        }
                    ]
                },
            )
        if path == "/v1/tools/fetch":
            return httpx.Response(
                200,
                json={
                    "title": "Warehouse robotics demonstration",
                    "content": "Published: 2026-11-29\n" + self.evidence,
                },
            )
        if path == "/chat/completions":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "relevant": True,
                                        "supported": True,
                                        "title_uk": "Демонстрація складського робота",
                                        "summary_uk": "Дослідники продемонстрували мобільного робота для складів.",
                                        "evidence": self.evidence,
                                        "language": "en",
                                        "region": "EU",
                                        "category": "robotics",
                                        "source_quality": "primary",
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 60},
                },
            )
        parts = path.split("/")
        if parts[2] == "blocks":
            return httpx.Response(
                200,
                json={
                    "has_more": False,
                    "results": [
                        {
                            "id": key,
                            "type": "child_page",
                            "child_page": {"title": page["title"]},
                        }
                        for key, page in self.pages.items()
                        if page["parent"] == parts[3]
                    ],
                },
            )
        if request.method == "POST":
            page_id = str(uuid4())
            page = {
                "id": page_id,
                "url": f"https://www.notion.so/{page_id.replace('-', '')}",
                "parent": body["parent"]["page_id"],
                "title": body["properties"]["title"]["title"][0]["text"]["content"],
            }
            self.pages[page_id] = page
            if self.lost_create_response:
                self.lost_create_response = False
                raise httpx.ReadTimeout("Lost fixture response")
            return httpx.Response(200, json=page)
        if request.method == "PATCH":
            self.markdown[parts[3]] = body["replace_content"]["new_str"]
            return httpx.Response(200, json={"id": parts[3]})
        return httpx.Response(200, json=self.pages[parts[3]])


def dry_run():
    fixtures = Fixtures()
    settings = Settings(_env_file=None, notion_parent_page_id=UUID(int=1))
    engine = s.create_engine("sqlite://")
    try:
        metadata.create_all(engine)
        transport = httpx.MockTransport(fixtures)
        with client_for("deepseek", "fixture", transport) as client:
            if (
                run_collect(engine, settings, client, fixtures.now - timedelta(hours=3))
                != 1
            ):
                raise RuntimeError("Expected one fixture article")
            if (
                run_collect(engine, settings, client, fixtures.now - timedelta(hours=3))
                != 0
            ):
                raise RuntimeError("Duplicate fixture article")
        with client_for("notion", "fixture", transport) as client:
            period = fixtures.now.date()
            first = publish(engine, settings, client, period)
            if publish(engine, settings, client, period) != first:
                raise RuntimeError("Duplicate fixture page")
            publish(engine, settings, client, period, weekly=True)
            page_id = next(
                key for key, page in fixtures.pages.items() if page["url"] == first
            )
            return fixtures.markdown[page_id] + f"\nFixture Notion URL: {first}"
    finally:
        engine.dispose()
