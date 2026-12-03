import logging
from datetime import timedelta
from urllib.parse import urlsplit

import sqlalchemy as s
from pydantic import ValidationError

from app.budget import BudgetExceeded
from app.database import articles, companies, sources, summaries
from app.extraction import content_hash, fresh, publication_date
from app.network import RemoteError
from app.search import QUERIES, SearchProvider, canonical_url

log = logging.getLogger(__name__)


def known(engine, url, digest=None):
    query = articles.c.canonical_url == url
    if digest:
        query |= articles.c.content_hash == digest
    with engine.connect() as conn:
        return conn.scalar(s.select(articles.c.id).where(query).limit(1)) is not None


def persist(engine, hit, page, url, date, now, date_evidence, digest, analysis):
    host = urlsplit(url).hostname
    with engine.begin() as conn:
        source_id = conn.scalar(s.select(sources.c.id).where(sources.c.host == host))
        if source_id is None:
            source_id = conn.scalar(
                sources.insert()
                .values(
                    host=host,
                    publisher=host,
                    quality=analysis.source_quality,
                )
                .returning(sources.c.id)
            )
        verified = (
            date_evidence in {"publisher", "search_only"}
            and analysis.source_quality != "other"
        )
        article_id = conn.scalar(
            articles.insert()
            .values(
                source_id=source_id,
                original_title=hit.title,
                original_url=hit.url,
                canonical_url=url,
                published_at=date,
                discovered_at=now,
                date_evidence=date_evidence,
                language=analysis.language,
                region=analysis.region,
                category=analysis.category,
                content=page.content[:100000],
                verification="source_attributed" if verified else "unverified",
                content_hash=digest,
            )
            .returning(articles.c.id)
        )
        conn.execute(
            summaries.insert().values(
                article_id=article_id,
                title_uk=analysis.title_uk,
                summary_uk=analysis.summary_uk,
                trend_uk=analysis.trend_uk,
                evidence=analysis.evidence,
            )
        )
        company = analysis.company
        if (
            verified
            and company
            and company.name in analysis.evidence
            and company.country in analysis.evidence
        ):
            match = s.and_(
                companies.c.name == company.name, companies.c.country == company.country
            )
            fields = {
                "category": analysis.category,
                "civilian_description": company.description_uk,
                "source_url": url,
                "verified_at": now,
            }
            if (
                company.official_website
                and company.official_website in analysis.evidence
            ):
                try:
                    fields["official_website"] = canonical_url(company.official_website)
                except ValueError:
                    pass
            if conn.scalar(s.select(companies.c.id).where(match)):
                conn.execute(companies.update().where(match).values(**fields))
            else:
                conn.execute(
                    companies.insert().values(
                        name=company.name, country=company.country, **fields
                    )
                )


def collect(
    engine,
    provider: SearchProvider,
    classify,
    now,
    freshness_days,
    fetch_limit=7,
    query_offset=0,
    publisher_hits=(),
    publisher_pages=None,
):
    candidates = []
    publisher_pages = publisher_pages or {}
    after = (now - timedelta(days=freshness_days + 1)).date()
    queries = list(QUERIES.items())
    offset = query_offset % len(queries)
    queries = queries[offset:] + queries[:offset]
    log.info(
        "Scan started languages=%d fetch_limit=%d after=%s",
        len(queries),
        fetch_limit,
        after,
    )
    failed = 0
    for language, topic in queries:
        query = f"{topic} lang:{language} after:{after}"
        log.info("Searching language=%s query=%s", language, query)
        try:
            hits = provider.search(query)
            candidates.append(
                (iter(sorted(hits, key=lambda hit: hit.score, reverse=True)), False)
            )
            log.info("Search complete language=%s results=%d", language, len(hits))
        except BudgetExceeded:
            log.info("Search stopped reason=budget_limit")
            break
        except (RemoteError, ValidationError) as error:
            if isinstance(error, RemoteError) and error.status in {401, 403, 404}:
                raise
            failed += 1
            log.warning(
                "Search failed language=%s type=%s", language, type(error).__name__
            )
    if publisher_hits:
        candidates.insert(0, (iter(publisher_hits), True))
    if failed and not candidates:
        raise RuntimeError("All discovery requests failed")

    saved = attempts = fetch_failures = 0
    seen = set()
    budget_limited = False
    while candidates and attempts < fetch_limit and not budget_limited:
        remaining = []
        for batch, from_publisher in candidates:
            if attempts >= fetch_limit:
                break
            hit = next(batch, None)
            if hit is None:
                continue
            remaining.append((batch, from_publisher))
            try:
                url = canonical_url(hit.url)
            except ValueError:
                log.info("Skipping result reason=unsafe_url")
                continue
            host = urlsplit(url).hostname
            if url in seen or known(engine, url):
                log.info("Skipping result source=%s reason=duplicate_url", host)
                continue
            seen.add(url)
            log.info("Fetching article source=%s title=%r", host, hit.title[:160])
            try:
                attempts += 1
                page = publisher_pages.get(url) if from_publisher else None
                if page is None:
                    page = provider.fetch(url)
            except BudgetExceeded:
                attempts -= 1
                log.info("Scan stopped reason=fetch_budget_limit")
                budget_limited = True
                break
            except (RemoteError, ValidationError) as error:
                if isinstance(error, RemoteError) and error.status in {401, 403}:
                    raise
                fetch_failures += 1
                log.warning(
                    "Article fetch failed source=%s type=%s", host, type(error).__name__
                )
                continue

            published, date_evidence = publication_date(
                hit, page, from_publisher=from_publisher
            )
            if not fresh(published, now, freshness_days):
                log.info(
                    "Skipping article source=%s reason=missing_or_outside_date_window date=%s",
                    host,
                    published,
                )
                continue
            digest = content_hash(page.content)
            if known(engine, url, digest):
                log.info("Skipping article source=%s reason=duplicate_content", host)
                continue
            log.info("Classifying article source=%s date=%s", host, published)
            try:
                analysis = classify(hit.title, page.content)
            except BudgetExceeded:
                log.info("Scan stopped reason=classification_budget_limit")
                budget_limited = True
                break
            except ValidationError as error:
                error_types = ",".join(
                    sorted(
                        {detail["type"] for detail in error.errors(include_input=False)}
                    )
                )
                log.warning(
                    "Invalid classification payload source=%s errors=%s",
                    host,
                    error_types,
                )
                continue

            evidence = analysis.evidence.strip()
            if not (
                analysis.relevant
                and analysis.supported
                and len(evidence) >= 20
                and evidence in page.content[:12000]
                and analysis.title_uk.strip()
                and analysis.summary_uk.strip()
            ):
                log.info(
                    "Skipping article source=%s reason=classification_rejected", host
                )
                continue
            persist(
                engine, hit, page, url, published, now, date_evidence, digest, analysis
            )
            saved += 1
            log.info(
                "Saved article source=%s category=%s region=%s",
                host,
                analysis.category,
                analysis.region,
            )
        candidates = remaining
    if not budget_limited and attempts and attempts == fetch_failures:
        raise RuntimeError("All article fetches failed")
    log.info(
        "Scan complete fetched=%d fetch_failures=%d saved=%d",
        attempts - fetch_failures,
        fetch_failures,
        saved,
    )
    return saved
