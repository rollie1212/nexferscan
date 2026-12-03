# Deployment and recovery

Create a private GitHub repository for this directory and push a verified commit. Run the GitHub Actions workflow before enabling Railway cron. Create one Railway project, add PostgreSQL, and attach three services to the same GitHub repository and Dockerfile. Configure the following service settings in Railway.

| Service | Start command | UTC cron |
| --- | --- | --- |
| Collect | `python -m app.jobs.collect --scheduled` | `0 */3 * * *` |
| Daily | `python -m app.jobs.daily_brief --scheduled` | `0 6,7 * * *` |
| Weekly | `python -m app.jobs.weekly_report --scheduled` | `15 6,7 * * 1` |

For each job, use restart policy **Never** and set `DATABASE_URL` to `${{Postgres.DATABASE_URL}}`, adjusting the service name if necessary. Set `APP_TIMEZONE=Europe/Prague` on all services. The publishing commands start at both candidate UTC offsets and gate on Prague local time. The daily job runs from 08:00, publishes once per reporting date, and can be retried with Railway’s Run now later the same day. The Monday job starts at 08:15 local time. Use the same Docker image and run `alembic upgrade head` once as the collection service's pre-deploy command before enabling either publisher. After a migration deploy, use `alembic check` to check schema drift.

Place the DeepSeek key on the collection service. Set the Notion token and dedicated parent page ID on the publishers. The legacy `railway.toml` is included for compatibility. Configure new services in the dashboard. Railway schedules in UTC and can vary execution time by a few minutes.

## Smoke test

Run collection once and check usage and qualifying article counts. Inspect sample article rows and compare timestamps and quoted evidence against the original publisher. Trigger the daily job manually without `--scheduled` and confirm the page URL and Ukrainian content. Repeat with the same date and confirm that the page URL is identical. Run the weekly job against a Monday reporting date.

## Usage and safety

The collection job reserves an estimated cost for every request attempt, including retries, and reconciles successful chat usage against the API response. Run limits apply per Prague calendar date. Default rates use peak cache-miss pricing for the default Flash model. Update rates when switching models and after price changes. These are local estimates and actual billing comes from DeepSeek.

The local HTTP client only calls the fixed DeepSeek and Notion origins and refuses redirects. External article URLs are sent to DeepSeek Fetch as data with public-host syntax validation. DeepSeek controls remote resolution and redirects. The application stores fetched public excerpts as untrusted evidence. It does not send Notion or database content to the classifier.

## Publication recovery

Use dedicated managed Notion pages. The publisher replaces the body of each report and reference page on rerun. Keep manual edits on separate pages. If Notion may have committed a page create before its response was lost, the app lists the parent's children on the next run and adopts the page with the expected title. If the page stays missing, first confirm via Notion that no matching page exists and the earlier request did not commit. Then delete only the matching parent/title record from PostgreSQL's `notion_creates` table and rerun. An ambiguous create is never blindly retried.

## Official references

- [DeepSeek Search and Fetch](https://api-docs.deepseek.com/guides/search/)
- [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/)
- [Notion Markdown update](https://developers.notion.com/reference/update-page-markdown)
- [Railway Cron Jobs](https://docs.railway.com/cron-jobs)
- [Railway legacy Config as Code](https://docs.railway.com/config-as-code)
