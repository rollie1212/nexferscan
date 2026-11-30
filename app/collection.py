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
):
    candidates = []
    after = (now - timedelta(days=freshness_days + 1)).date()
    queries = [
        f"{query} lang:{language} after:{after}" for language, query in QUERIES.items()
    ]
    queries = (
        queries[query_offset % len(queries) :] + queries[: query_offset % len(queries)]
    )
    failed = 0
    for query in queries:
        try:
            candidates.append(
                iter(
                    sorted(
                        provider.search(query), key=lambda hit: hit.score, reverse=True
                    )
                )
            )
        except BudgetExceeded:
            break
        except (RemoteError, ValidationError) as error:
            if isinstance(error, RemoteError) and error.status in {401, 403, 404}:
                raise
            failed += 1
            log.warning("Search failed type=%s", type(error).__name__)
    if failed and not candidates:
        raise RuntimeError("All discovery requests failed")

    saved = attempts = fetch_failures = 0
    seen = set()
    while candidates and attempts < fetch_limit:
        remaining = []
        for batch in candidates:
            hit = next(batch, None)
            if hit is None:
                continue
            remaining.append(batch)
            try:
                url = canonical_url(hit.url)
            except ValueError:
                continue
            if url in seen or known(engine, url):
                continue
            seen.add(url)
            try:
                attempts += 1
                page = provider.fetch(url)
            except BudgetExceeded:
                return saved
            except (RemoteError, ValidationError) as error:
                if isinstance(error, RemoteError) and error.status in {401, 403}:
                    raise
                fetch_failures += 1
                log.warning("Article fetch failed type=%s", type(error).__name__)
            else:
                published, date_evidence = publication_date(hit, page)
                digest = content_hash(page.content)
                if fresh(published, now, freshness_days) and not known(
                    engine, url, digest
                ):
                    try:
                        analysis = classify(hit.title, page.content)
                    except BudgetExceeded:
                        return saved
                    except ValidationError:
                        log.warning("Invalid classification payload")
                    else:
                        evidence = analysis.evidence.strip()
                        if (
                            analysis.relevant
                            and analysis.supported
                            and len(evidence) >= 20
                            and evidence in page.content[:12000]
                            and analysis.title_uk.strip()
                            and analysis.summary_uk.strip()
                        ):
                            persist(
                                engine,
                                hit,
                                page,
                                url,
                                published,
                                now,
                                date_evidence,
                                digest,
                                analysis,
                            )
                            saved += 1
            if attempts >= fetch_limit:
                break
        candidates = remaining
    if attempts and attempts == fetch_failures:
        raise RuntimeError("All article fetches failed")
    return saved
