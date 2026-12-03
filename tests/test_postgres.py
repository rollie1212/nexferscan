import os

import pytest
import sqlalchemy as s

from app.database import engine_for, job_lock, job_runs


def test_postgres_migration_and_overlapping_jobs():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to test the migrated PostgreSQL database")
    engine = engine_for(url)
    try:
        assert "alembic_version" in s.inspect(engine).get_table_names()
        name = "integration-test"
        with job_lock(engine, name) as acquired:
            assert acquired
            with job_lock(engine, name) as concurrent:
                assert not concurrent
        with engine.connect() as conn:
            status = conn.scalar(
                s.select(job_runs.c.status)
                .where(job_runs.c.job == name)
                .order_by(job_runs.c.id.desc())
                .limit(1)
            )
            assert status == "succeeded"
    finally:
        engine.dispose()


def test_postgres_collect_and_publish():
    import httpx

    from app.config import Settings
    from app.dry_run import Fixtures
    from app.jobs.runtime import client_for, publish, run_collect

    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to test the migrated PostgreSQL database")

    from datetime import timedelta
    from uuid import uuid4

    fixture = Fixtures()
    fixture.article_url = f"https://robotics.example.com/{uuid4()}"
    fixture.evidence += f" Fixture reference {uuid4()}."
    settings = Settings(_env_file=None, notion_parent_page_id=uuid4())
    engine = engine_for(url)
    try:
        transport = httpx.MockTransport(fixture)
        with client_for("deepseek", "fixture", transport) as client:
            now = fixture.now - timedelta(hours=3)
            assert run_collect(engine, settings, client, now) == 1
            assert run_collect(engine, settings, client, now) == 0
        with client_for("notion", "fixture", transport) as client:
            assert publish(engine, settings, client, fixture.now.date())
        assert any(fixture.article_url in body for body in fixture.markdown.values())
    finally:
        engine.dispose()


def test_scheduled_daily_can_recover_late_without_duplicate(monkeypatch):
    from datetime import UTC, datetime
    from uuid import uuid4

    import httpx

    from app.config import Settings
    from app.database import daily_briefs, publishing_logs
    from app.dry_run import Fixtures
    from app.jobs import runtime
    from app.jobs.runtime import client_for

    class Evening(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 3, 17, tzinfo=UTC).astimezone(tz)

    fixture = Fixtures()
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to test the migrated PostgreSQL database")
    db = engine_for(url)
    period = Evening.now(UTC).date()
    settings = Settings(
        _env_file=None,
        database_url=url,
        notion_token="fixture",
        notion_parent_page_id=uuid4(),
    )
    monkeypatch.setattr(runtime, "datetime", Evening)
    monkeypatch.setattr(runtime, "Settings", lambda: settings)
    monkeypatch.setattr(
        runtime,
        "client_for",
        lambda provider, secret: client_for(
            provider, secret, httpx.MockTransport(fixture)
        ),
    )
    monkeypatch.setattr("sys.argv", ["daily_brief", "--scheduled"])
    try:
        assert runtime.main("daily_brief") == 0
        assert runtime.main("daily_brief") == 0
        with db.connect() as conn:
            assert (
                conn.scalar(
                    s.select(s.func.count())
                    .select_from(publishing_logs)
                    .where(
                        publishing_logs.c.period == period,
                        publishing_logs.c.job == daily_briefs.name,
                    )
                )
                == 1
            )
        assert any(
            p["title"] == "Щоденний огляд — 2026-12-03" for p in fixture.pages.values()
        )
    finally:
        with db.begin() as conn:
            conn.execute(
                publishing_logs.delete().where(publishing_logs.c.period == period)
            )
            conn.execute(daily_briefs.delete().where(daily_briefs.c.period == period))
        db.dispose()
