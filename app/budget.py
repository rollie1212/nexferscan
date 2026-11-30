import logging

import sqlalchemy as s

from app.database import usage

log = logging.getLogger(__name__)


class BudgetExceeded(RuntimeError):
    pass


class Budget:
    def __init__(self, engine, settings, day):
        self.engine = engine
        self.settings = settings
        self.day = day

    def ai_cost(self, input_tokens, output_tokens):
        return (
            input_tokens * self.settings.ai_input_usd_per_million
            + output_tokens * self.settings.ai_output_usd_per_million
        ) / 1000000

    def reserve(self, kind, input_tokens=0, output_tokens=0):
        tokens = input_tokens + output_tokens
        cfg = self.settings
        cost = (
            self.ai_cost(input_tokens, output_tokens)
            if kind == "ai"
            else {
                "search": cfg.search_cost_usd,
                "fetch": cfg.fetch_cost_usd,
            }[kind]
        )
        with self.engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(s.text("SELECT pg_advisory_xact_lock(731121918)"))
            ops, used_tokens, used_cost = conn.execute(
                s.select(
                    s.func.count().filter(usage.c.kind == kind),
                    s.func.coalesce(s.func.sum(usage.c.tokens), 0),
                    s.func.coalesce(s.func.sum(usage.c.estimated_usd), 0),
                ).where(usage.c.day == self.day)
            ).one()
            limit = {"search": cfg.daily_search_limit, "fetch": cfg.daily_fetch_limit}
            if (
                (kind in limit and ops >= limit[kind])
                or used_tokens + tokens > cfg.daily_ai_token_limit
                or used_cost + cost > cfg.daily_cost_limit_usd
            ):
                raise BudgetExceeded(f"{kind} daily limit reached")
            reservation = conn.scalar(
                usage.insert()
                .values(
                    day=self.day,
                    kind=kind,
                    tokens=tokens,
                    estimated_usd=cost,
                    status="reserved",
                )
                .returning(usage.c.id)
            )
        log.info(
            "Usage reserved kind=%s tokens=%s estimated_usd=%s", kind, tokens, cost
        )
        return reservation

    def record_ai(self, reservation, input_tokens, output_tokens):
        cost = self.ai_cost(input_tokens, output_tokens)
        with self.engine.begin() as conn:
            conn.execute(
                usage.update()
                .where(usage.c.id == reservation)
                .values(
                    tokens=input_tokens + output_tokens,
                    estimated_usd=cost,
                    status="reported",
                )
            )
        log.info(
            "AI usage input=%s output=%s estimated_usd=%s",
            input_tokens,
            output_tokens,
            cost,
        )
