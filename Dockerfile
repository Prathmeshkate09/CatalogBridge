FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.15 /uv /usr/local/bin/uv
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
ENV PATH="/srv/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
COPY app app
COPY migrations migrations
COPY scripts scripts
COPY alembic.ini .
USER 10001
CMD ["sh","-c","alembic upgrade head && python -m scripts.seed_merchants && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
