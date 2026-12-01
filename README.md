# NexFerrum Intelligence

A scheduled Python service that collects public civilian robotics and automation news, stores source evidence in PostgreSQL, and publishes Ukrainian daily and weekly briefs to Notion.

## Local verification

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
ruff check .
ruff format --check .
pytest -q
python -m app.jobs.collect --dry-run
```

The dry run uses in-memory SQLite plus mocked DeepSeek and Notion responses. It checks collection, content deduplication, Ukrainian rendering, both reporting periods and repeated publication. Set `TEST_DATABASE_URL` to an isolated migrated PostgreSQL database to also test the database lock.

For real runs, copy `.env.example` to `.env` and supply the credentials through your local secret store or Railway variables. Share a dedicated Notion page titled **NexFerrum Intelligence** with an internal connection that can read, insert and update content. Set its page ID as `NOTION_PARENT_PAGE_ID`. The app creates the five Ukrainian child pages and manages their content.

```sh
alembic upgrade head
python -m app.jobs.collect
python -m app.jobs.daily_brief
python -m app.jobs.weekly_report
```

Daily publication uses the preceding Prague 08:00-to-08:00 discovery window. Weekly publication covers articles dated in the previous Monday-to-Sunday calendar week. Pass `--date YYYY-MM-DD` to rerun a reporting period. Both publishing jobs print the Notion page URL.

With `LOG_LEVEL=INFO` (the default), collection writes its queries, result counts, article titles and source hosts, skip reasons, and saved totals to stdout. In Railway, open the collection service logs. The dry run shows the same stages using fixtures.

The daily brief includes up to ten source-attributed items. A source attribution requires fetched content and matching quoted evidence. Search-index dates are stored with distinct provenance. The automatic classifier estimates source quality and relevance. It cannot independently verify every claim in the source.

See [deployment and recovery](docs/deployment.md) and [architecture](ARCHITECTURE.md).
