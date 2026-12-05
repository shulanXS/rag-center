FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
ENV PATH="/app/.venv/bin:${PATH}" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 KNOWLEDGE_DATA=/data
COPY app/__init__.py app/__init__.py
COPY app/knowledge app/knowledge
USER 65532:65532
EXPOSE 18965
CMD ["python", "-m", "uvicorn", "app.knowledge.api:app", "--host", "127.0.0.1", "--port", "18965", "--no-access-log"]
