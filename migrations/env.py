from alembic import context

from app.config import Settings
from app.database import engine_for, metadata

settings = Settings()
if not settings.database_url:
    raise RuntimeError("DATABASE_URL is required")

engine = engine_for(settings.database_url.get_secret_value())
if context.is_offline_mode():
    context.configure(
        dialect_name="postgresql", target_metadata=metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()
