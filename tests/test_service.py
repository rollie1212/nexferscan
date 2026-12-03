from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
import sqlalchemy as s
from pydantic import ValidationError

from app.budget import Budget, BudgetExceeded
from app.config import Settings
from app.database import articles, metadata, publishing_logs
from app.dry_run import Fixtures, dry_run
from app.extraction import content_hash, fresh, publication_date
from app.intelligence import Analysis
from app.jobs.runtime import client_for, publication_due, publish, run_collect
from app.network import RemoteError, request
from app.publishing import Notion, plain
from app.search import DeepSeekSearch, FetchedPage, SearchHit, canonical_url


@pytest.fixture
def engine():
    db = s.create_engine("sqlite://")
    metadata.create_all(db)
    yield db
    db.dispose()


@pytest.fixture
def settings():
    return Settings(_env_file=None, notion_parent_page_id=UUID(int=1))


def test_fixture_workflow():
    result = dry_run()
    assert "Демонстрація складського робота" in result
    assert "https://robotics.example.com/press/robot" in result
    assert "Fixture Notion URL" in result


def test_search_contract():
    def handle(req):
        assert req.url.path == "/v1/tools/search"
        assert req.method == "POST"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "New robot",
                        "url": "https://example.com/news",
                        "date": None,
                        "score": 2.8,
                    }
                ]
            },
        )

    reservations = []
    with client_for("deepseek", "fixture", httpx.MockTransport(handle)) as client:
        hits = DeepSeekSearch(client, reservations.append).search("robotics")
    assert hits[0].score == 2.8
    assert hits[0].date is None
    assert reservations == ["search"]


def test_url_and_hash_dedup(engine, settings):
    fixture = Fixtures()
    now = fixture.now - timedelta(hours=2)
    with client_for("deepseek", "fixture", httpx.MockTransport(fixture)) as client:
        assert run_collect(engine, settings, client, now) == 1
        fixture.article_url += "?utm_medium=test#main"
        assert run_collect(engine, settings, client, now) == 0
        fixture.article_url = "https://other.example.com/copy"
        assert run_collect(engine, settings, client, now) == 0
    with engine.connect() as conn:
        assert conn.scalar(s.select(s.func.count()).select_from(articles)) == 1
    assert content_hash("Robot   Test") == content_hash("robot test")


@pytest.mark.parametrize(
    "value",
    [
        "http://127.1/",
        "http://169.254.169.254/",
        "http://[::1]/",
        "file:///etc/hosts",
        "https://i.example.com@localhost/",
        "https://example.com:1337/",
        "https://a.internal/",
        "https://123.0.0.001/",
        "https://example.com/\nnext",
        "https://foo%2Ecom/",
    ],
)
def test_reject_unsafe_urls(value):
    with pytest.raises(ValueError):
        canonical_url(value)


def test_tracking_parameters():
    assert (
        canonical_url("https://Example.COM:443/?utm_source=x&id=3#page")
        == "https://example.com/?id=3"
    )


def test_publication_date():
    now = datetime(2026, 11, 30, tzinfo=UTC)
    hit = SearchHit(title="Test", url="https://example.com/news", date=now)
    page = FetchedPage(title="Test", content="Опубліковано: 2026-11-29\nNews")
    date, evidence = publication_date(hit, page)
    assert date == now - timedelta(days=1)
    assert evidence == "publisher"
    assert fresh(date, now, 7)
    assert not fresh(now - timedelta(days=8), now, 7)
    assert not fresh(now + timedelta(seconds=1), now, 7)
    assert (
        publication_date(
            hit, FetchedPage(title="Test", content="Published: 2026-11-10")
        )[1]
        == "conflicting"
    )


def test_invalid_ai_json():
    with pytest.raises(ValidationError):
        Analysis.model_validate_json('{"relevant": "true", "supported": true}')


def test_retries_charge_each_attempt(monkeypatch):
    sleeps = []
    monkeypatch.setattr("app.network.time.sleep", sleeps.append)
    replies = iter(
        [
            httpx.Response(429, headers={"Retry-After": "2"}),
            httpx.Response(200, json={}),
        ]
    )
    attempts = []
    with client_for(
        "deepseek", "fixture", httpx.MockTransport(lambda req: next(replies))
    ) as client:
        assert (
            request(
                client,
                "GET",
                "/test",
                provider="fixture",
                before=lambda: attempts.append(1),
            )
            == {}
        )
    assert len(attempts) == 2
    assert sleeps == [2]


def test_redirect_is_never_followed():
    def handle(req):
        assert req.url.host == "api.deepseek.com"
        return httpx.Response(302, headers={"Location": "http://localhost/test"})

    with client_for("deepseek", "fixture", httpx.MockTransport(handle)) as client:
        with pytest.raises(RemoteError) as error:
            request(client, "GET", "/test", provider="fixture")
    assert error.value.status == 302


def test_request_budget(engine, settings):
    settings.daily_search_limit = 1
    budget = Budget(engine, settings, Fixtures().now.date())
    budget.reserve("search")
    with pytest.raises(BudgetExceeded):
        budget.reserve("search")


@pytest.mark.parametrize("month,hour", [(1, 7), (7, 6)])
def test_prague_local_time(month, hour):
    zone = ZoneInfo("Europe/Prague")
    now = datetime(2026, month, 5 if month == 1 else 6, hour, 4, tzinfo=UTC)
    assert publication_due(now, zone, weekly=True)
    assert publication_due(now + timedelta(hours=1), zone)
    assert not publication_due(now - timedelta(hours=1), zone)
    assert not publication_due(now + timedelta(hours=1), zone, weekly=True)
    assert not publication_due(now + timedelta(days=1), zone, weekly=True)


def test_lost_create_response_is_reconciled(engine, settings):
    fixture = Fixtures()
    fixture.lost_create_response = True
    with client_for("notion", "fixture", httpx.MockTransport(fixture)) as client:
        notion = Notion(client, engine)
        with pytest.raises(RemoteError):
            notion.get_or_create(settings.notion_parent_page_id, "Мітка")
        page = notion.get_or_create(settings.notion_parent_page_id, "Мітка")
        assert (
            notion.get_or_create(settings.notion_parent_page_id, "Мітка")["id"]
            == page["id"]
        )
    assert len(fixture.pages) == 1


def test_notion_rerun_updates_original_page(engine, settings):
    fixture = Fixtures()
    with client_for("notion", "fixture", httpx.MockTransport(fixture)) as client:
        first = publish(engine, settings, client, fixture.now.date())
        assert publish(engine, settings, client, fixture.now.date()) == first
    assert len(fixture.pages) == 6
    with engine.connect() as conn:
        assert conn.scalar(s.select(s.func.count()).select_from(publishing_logs)) == 2


def test_markdown_input_is_escaped():
    assert (
        plain("# [click](https://bad.example/)\n<page>")
        == r"\# \[click\](https://bad.example/) \<page\>"
    )


def test_scan_progress_logs_hide_url_parameters(engine, settings, caplog):
    import logging

    fixture = Fixtures()
    fixture.article_url += "?token=private-query-value"
    with caplog.at_level(logging.INFO):
        with client_for(
            "deepseek", "private-api-key", httpx.MockTransport(fixture)
        ) as client:
            assert run_collect(engine, settings, client, fixture.now) == 1
    assert "Searching language=" in caplog.text
    assert "Search complete language=" in caplog.text
    assert "Fetching article source=robotics.example.com" in caplog.text
    assert "Classifying article" in caplog.text
    assert "Scan complete fetched=1 fetch_failures=0 saved=1" in caplog.text
    assert "private-query-value" not in caplog.text
    assert "private-api-key" not in caplog.text


def test_collect_publisher_feeds(engine, settings, monkeypatch):
    from app.feeds import FEEDS

    monkeypatch.setitem(FEEDS, "Outlet", "https://robotics.example.com/feed/")
    for name in set(FEEDS) - {"Outlet"}:
        monkeypatch.delitem(FEEDS, name)
    fixture = Fixtures()
    now = fixture.now
    fixture.article_url = "https://robotics.example.com/feed-story"
    publication = now - timedelta(hours=5)

    def serve_feed(req):
        assert req.headers.get("authorization") is None
        return httpx.Response(
            200,
            text=f"""
            <feed xmlns="http://www.w3.org/2005/Atom">
              <entry>
                <title>New field robotics system</title>
                <link rel="alternate" href="/feed-story"/>
                <published>{publication.isoformat()}</published>
              </entry>
              <entry>
                <title>Unrelated external link</title>
                <link href="https://elsewhere.com/article"/>
                <published>{publication.isoformat()}</published>
              </entry>
              <entry>
                <title>Old story</title>
                <link href="/old-story"/>
                <published>2020-01-01T10:00:00Z</published>
              </entry>
            </feed>
            """,
        )

    def serve_deepseek(req):
        if req.url.path == "/v1/tools/search":
            return httpx.Response(200, json={"results": []})
        if req.url.path == "/v1/tools/fetch":
            assert fixture.article_url.encode() in req.content
            return httpx.Response(
                200, json={"title": "Field robot", "content": fixture.evidence}
            )
        return fixture(req)

    with (
        client_for(
            "deepseek", "fixture", httpx.MockTransport(serve_deepseek)
        ) as client,
        httpx.Client(transport=httpx.MockTransport(serve_feed)) as feed_client,
    ):
        assert run_collect(engine, settings, client, now, feed_client=feed_client) == 1
        assert run_collect(engine, settings, client, now, feed_client=feed_client) == 0
    with engine.connect() as conn:
        row = conn.execute(s.select(articles)).one()
        assert row.canonical_url == fixture.article_url
        assert row.date_evidence == "publisher"


def test_daily_report_publishes_when_company_page_has_pending_create(engine, settings):
    from app.database import daily_briefs, notion_creates

    fixture = Fixtures()
    with engine.begin() as conn:
        conn.execute(
            notion_creates.insert().values(
                parent=str(settings.notion_parent_page_id), title="Каталог компаній"
            )
        )
    with client_for("notion", "fixture", httpx.MockTransport(fixture)) as client:
        url = publish(engine, settings, client, fixture.now.date())
    with engine.connect() as conn:
        assert conn.scalar(s.select(daily_briefs.c.notion_url)) == url
    assert any("Щоденний огляд" in item for item in fixture.markdown.values())


def test_collect_html_articles_from_publisher(engine, settings, monkeypatch):
    from app import sites

    site = sites.SITES["DEEP Robotics"]
    monkeypatch.setattr(sites, "SITES", {"Outlet": site})
    monkeypatch.setattr("app.jobs.runtime.read_feeds", lambda *args: [])
    fixture = Fixtures()
    seen = []

    def publisher(req):
        path = req.url.path
        seen.append(path)
        assert req.headers.get("authorization") is None
        if path == "/robots.txt":
            return httpx.Response(
                200, text="User-agent: *\nDisallow: /en/news/detail/2.html"
            )
        if path == "/en/news.html":
            return httpx.Response(
                200,
                text="""
                <a href="/en/news/detail/1.html?utm_source=index">Robotics</a>
                <a href="/en/news/detail/2.html">Blocked</a>
                <a href="https://elsewhere.com/en/news/detail/3.html">Elsewhere</a>
                """,
            )
        assert path == "/en/news/detail/1.html"
        return httpx.Response(
            200,
            text=f"""
            <h1 class="news-article__title">Mobile warehouse robot</h1>
            <time class="news-article__date" datetime="2026-11-29">November</time>
            <div class="news-article__body">
              <p>{fixture.evidence} The trial focused on moving packaged goods.</p>
            </div>
            """,
        )

    def deepseek(req):
        if req.url.path == "/v1/tools/search":
            return httpx.Response(200, json={"results": []})
        assert req.url.path == "/chat/completions"
        return fixture(req)

    with (
        client_for("deepseek", "fixture", httpx.MockTransport(deepseek)) as client,
        httpx.Client(transport=httpx.MockTransport(publisher)) as publisher_client,
    ):
        assert (
            run_collect(
                engine, settings, client, fixture.now, feed_client=publisher_client
            )
            == 1
        )
        assert (
            run_collect(
                engine, settings, client, fixture.now, feed_client=publisher_client
            )
            == 0
        )
    with engine.connect() as conn:
        row = conn.execute(s.select(articles)).one()
        assert row.date_evidence == "publisher"
        assert fixture.evidence in row.content
    assert seen == [
        "/robots.txt",
        "/en/news.html",
        "/en/news/detail/1.html",
        "/robots.txt",
        "/en/news.html",
    ]
