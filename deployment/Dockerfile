FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

RUN useradd --create-home --shell /bin/sh appuser
COPY pyproject.toml README.md /app/
COPY src /app/src
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -e ".[dev]"
# Playwright's bundled node driver needs libatomic1 before `--with-deps` can run apt itself.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /ms-playwright && python -m playwright install --with-deps chromium && chmod -R 755 /ms-playwright

COPY alembic.ini /app/alembic.ini
COPY migrations /app/migrations
COPY documentation /app/documentation

# Uploads (issue 0196): compose mounts a named volume here. Creating it owned by appuser lets
# Docker initialise a new volume with that ownership.
RUN mkdir -p /app/data/uploads && chown -R appuser:appuser /app/data

USER appuser
EXPOSE 8000
CMD ["uvicorn", "issue_tracker.web.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
