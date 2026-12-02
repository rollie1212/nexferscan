import argparse
import logging
import sys
import time as clock
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
import sqlalchemy as s

from app.budget import Budget
from app.collection import collect
from app.config import Settings
from app.database import (
    daily_briefs,
    engine_for,
    job_lock,
    publishing_logs,
    weekly_reports,
)
from app.feeds import read_feeds
from app.intelligence import analyze
from app.publishing import (
    DAILY,
    SECTIONS,
    WEEKLY,
    Notion,
    digest,
    load_articles,
    reference_pages,
)
from app.search import DeepSeekSearch

log = logging.getLogger(__name__)


def publication_due(now, zone, weekly=False):
    local = now.astimezone(zone)
    return local.hour == 8 and (not weekly or local.weekday() == 0)


def client_for(provider, secret, transport=None):
    hooks = {}
    if provider == "notion":
        base_url = "https://api.notion.com"
        extra = {"Notion-Version": "2026-03-11"}
        if transport is None:
            last_call = 0.0

            def pace(_request):
                nonlocal last_call
                clock.sleep(max(0, 0.36 - (clock.monotonic() - last_call)))
                last_call = clock.monotonic()

            hooks = {"request": [pace]}
    else:
        base_url = "https://api.deepseek.com"
        extra = {}
    return httpx.Client(
        base_url=base_url,
        timeout=30,
        follow_redirects=False,
        trust_env=False,
        headers={"Authorization": f"Bearer {secret}", **extra},
        transport=transport,
        event_hooks=hooks,
    )


def run_collect(engine, settings, client, now, *, feed_client=None):
    local = now.astimezone(settings.zone)
    budget = Budget(engine, settings, local.date())
    return collect(
        engine,
        DeepSeekSearch(client, budget.reserve),
        lambda title, content: analyze(client, settings, budget, title, content),
        now,
        settings.freshness_days,
        query_offset=local.toordinal() + now.hour // 3,
        publisher_hits=(
            read_feeds(feed_client, now, settings.freshness_days)
            if feed_client is not None
            else ()
        ),
    )


def publish(engine, settings, client, period, weekly=False):
    zone = settings.zone
    end = datetime.combine(period, time(8), zone)
    if weekly:
        week_end = datetime.combine(period, time.min, zone)
        start = week_end - timedelta(days=7)
        end = week_end
        title = f"Щотижневий огляд — {start.date()} — {period - timedelta(days=1)}"
        table = weekly_reports
        section = WEEKLY
    else:
        start = end - timedelta(days=1)
        title = f"Щоденний огляд — {period}"
        table = daily_briefs
        section = DAILY
    rows = load_articles(engine, start, end, 20 if weekly else 10, weekly=weekly)
    log.info(
        "Preparing Notion report period=%s weekly=%s articles=%d",
        period,
        weekly,
        len(rows),
    )
    markdown = digest(title, rows, zone, weekly=weekly)
    notion = Notion(client, engine)
    parent = settings.notion_parent_page_id
    pages = {name: notion.get_or_create(parent, name) for name in SECTIONS}
    if not weekly:
        for name, body in reference_pages(engine, rows, zone).items():
            notion.replace(pages[name]["id"], body)
    with engine.connect() as conn:
        page_id = conn.scalar(
            s.select(table.c.notion_id).where(table.c.period == period)
        )
    if page_id:
        page = notion.request("GET", f"/v1/pages/{page_id}")
        if page.get("in_trash") or page.get("archived"):
            raise RuntimeError("The managed Notion report is archived")
    else:
        page = notion.get_or_create(pages[section]["id"], title)
    notion.replace(page["id"], markdown)
    with engine.begin() as conn:
        columns = {
            "markdown": markdown,
            "notion_id": page["id"],
            "notion_url": page["url"],
        }
        existing = table.c.period == period
        if conn.scalar(s.select(table.c.id).where(existing)):
            conn.execute(table.update().where(existing).values(**columns))
        else:
            conn.execute(table.insert().values(period=period, **columns))
        conn.execute(
            publishing_logs.insert().values(
                job=table.name,
                period=period,
                published_at=datetime.now(UTC),
                page_url=page["url"],
            )
        )
    log.info("Published Notion report period=%s weekly=%s", period, weekly)
    return page["url"]


def main(job):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--dry-run", action="store_true", help="Run the complete workflow with fixtures"
    )
    parser.add_argument("--scheduled", action="store_true")
    if job != "collect":
        parser.add_argument(
            "--date", type=date.fromisoformat, help="Override the local reporting date"
        )
    args = parser.parse_args()
    if args.dry_run:
        from app.dry_run import dry_run

        logging.basicConfig(
            level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout
        )
        print(dry_run())
        return 0
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(levelname)s %(message)s",
        stream=sys.stdout,
    )
    now = datetime.now(UTC)
    zone: ZoneInfo = settings.zone
    weekly = job == "weekly_report"
    if args.scheduled and job != "collect" and not publication_due(now, zone, weekly):
        return 0
    if not settings.database_url:
        parser.error("DATABASE_URL is required")
    if job == "collect":
        secret = settings.deepseek_api_key
        if not secret:
            parser.error("DEEPSEEK_API_KEY is required")
    else:
        secret = settings.notion_token
        if not secret or not settings.notion_parent_page_id:
            parser.error("NOTION_TOKEN and NOTION_PARENT_PAGE_ID are required")
    engine = engine_for(settings.database_url.get_secret_value())
    try:
        with job_lock(engine, job) as acquired:
            if not acquired:
                log.info("Another %s job is running", job)
                return 0
            with client_for(
                "deepseek" if job == "collect" else "notion", secret.get_secret_value()
            ) as client:
                if job == "collect":
                    with httpx.Client(
                        timeout=8,
                        trust_env=False,
                        headers={"User-Agent": "NexFerrum-Intelligence/1.0"},
                    ) as feed_client:
                        count = run_collect(
                            engine, settings, client, now, feed_client=feed_client
                        )
                    log.info("Collected %s qualifying articles", count)
                else:
                    print(
                        publish(
                            engine,
                            settings,
                            client,
                            args.date or now.astimezone(zone).date(),
                            weekly,
                        )
                    )
    except Exception as error:
        # Remote bodies, user content and driver parameters can contain sensitive data.
        sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
        log.error(
            "%s failed type=%s status=%s sqlstate=%s",
            job,
            type(error).__name__,
            getattr(error, "status", None),
            sqlstate,
        )
        if sqlstate == "42P01":
            log.error(
                "Database table missing. Apply Alembic migrations with: alembic upgrade head"
            )
        return 1
    finally:
        engine.dispose()
    return 0
