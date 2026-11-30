from contextlib import contextmanager
from datetime import UTC, datetime

import sqlalchemy as s

metadata = s.MetaData()


def table(name, *columns):
    return s.Table(
        name, metadata, s.Column("id", s.Integer, primary_key=True), *columns
    )


sources = table(
    "sources",
    s.Column("host", s.String(253), unique=True, nullable=False),
    s.Column("publisher", s.Text, nullable=False),
    s.Column("quality", s.String(32), nullable=False),
)
articles = table(
    "articles",
    s.Column("source_id", s.ForeignKey("sources.id"), nullable=False),
    s.Column("original_title", s.Text, nullable=False),
    s.Column("original_url", s.Text, nullable=False),
    s.Column("canonical_url", s.Text, unique=True, nullable=False),
    s.Column("published_at", s.DateTime(timezone=True), nullable=False, index=True),
    s.Column("discovered_at", s.DateTime(timezone=True), nullable=False, index=True),
    s.Column("date_evidence", s.String(32), nullable=False),
    s.Column("language", s.String(8), nullable=False),
    s.Column("region", s.String(32), nullable=False),
    s.Column("category", s.String(32), nullable=False),
    s.Column("content", s.Text, nullable=False),
    s.Column("verification", s.String(32), nullable=False, index=True),
    s.Column("content_hash", s.String(64), unique=True, nullable=False),
)
summaries = table(
    "article_summaries",
    s.Column("article_id", s.ForeignKey("articles.id"), unique=True, nullable=False),
    s.Column("title_uk", s.Text, nullable=False),
    s.Column("summary_uk", s.Text, nullable=False),
    s.Column("trend_uk", s.Text, nullable=False),
    s.Column("evidence", s.Text, nullable=False),
)
companies = table(
    "companies",
    s.Column("name", s.Text, nullable=False),
    s.Column("country", s.Text, nullable=False),
    s.Column("official_website", s.Text),
    s.Column("category", s.String(32), nullable=False),
    s.Column("civilian_description", s.Text, nullable=False),
    s.Column("source_url", s.Text, nullable=False),
    s.Column("verified_at", s.DateTime(timezone=True), nullable=False),
    s.UniqueConstraint("name", "country"),
)
daily_briefs, weekly_reports = (
    table(
        name,
        s.Column("period", s.Date, unique=True, nullable=False),
        s.Column("markdown", s.Text, nullable=False),
        s.Column("notion_id", s.String(36)),
        s.Column("notion_url", s.Text),
    )
    for name in ("daily_briefs", "weekly_reports")
)
job_runs = table(
    "job_runs",
    s.Column("job", s.String(32), nullable=False, index=True),
    s.Column("started_at", s.DateTime(timezone=True), nullable=False),
    s.Column("finished_at", s.DateTime(timezone=True)),
    s.Column("status", s.String(32), nullable=False),
)
publishing_logs = table(
    "publishing_logs",
    s.Column("job", s.String(32), nullable=False),
    s.Column("period", s.Date, nullable=False, index=True),
    s.Column("published_at", s.DateTime(timezone=True), nullable=False),
    s.Column("page_url", s.Text, nullable=False),
)
usage = table(
    "api_usage",
    s.Column("day", s.Date, nullable=False, index=True),
    s.Column("kind", s.String(16), nullable=False),
    s.Column("tokens", s.Integer, nullable=False),
    s.Column("estimated_usd", s.Numeric(15, 8), nullable=False),
    s.Column("status", s.String(16), nullable=False),
)


def engine_for(url):
    url = s.make_url(url.replace("postgres://", "postgresql://", 1))
    return s.create_engine(
        url.set(drivername="postgresql+psycopg"), hide_parameters=True
    )


@contextmanager
def job_lock(engine, job):
    with engine.connect() as lock:
        acquired = lock.scalar(
            s.text("SELECT pg_try_advisory_lock(hashtextextended(:job, 0))"),
            {"job": job},
        )
        lock.commit()
        if not acquired:
            yield False
            return
        try:
            with engine.begin() as conn:
                conn.execute(
                    job_runs.update()
                    .where(
                        job_runs.c.job == job,
                        job_runs.c.status == "running",
                    )
                    .values(status="interrupted", finished_at=datetime.now(UTC))
                )
                run_id = conn.scalar(
                    job_runs.insert()
                    .values(job=job, status="running", started_at=datetime.now(UTC))
                    .returning(job_runs.c.id)
                )
            status = "failed"
            try:
                yield True
                status = "succeeded"
            finally:
                with engine.begin() as conn:
                    conn.execute(
                        job_runs.update()
                        .where(job_runs.c.id == run_id)
                        .values(status=status, finished_at=datetime.now(UTC))
                    )
        finally:
            lock.execute(
                s.text("SELECT pg_advisory_unlock(hashtextextended(:job, 0))"),
                {"job": job},
            )
            lock.commit()


notion_creates = table(
    "notion_creates",
    s.Column("parent", s.String(36), nullable=False),
    s.Column("title", s.Text, nullable=False),
    s.UniqueConstraint("parent", "title"),
)
