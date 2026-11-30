FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /service
COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir . && useradd --system runner
COPY alembic.ini ./
COPY migrations ./migrations
USER runner
CMD ["python", "-m", "app.jobs.collect", "--scheduled"]
