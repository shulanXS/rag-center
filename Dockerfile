FROM python:3.11-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 POLICY_PROFILE=enterprise
COPY --from=ghcr.io/astral-sh/uv:0.9.9 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --extra parsers --no-install-project
ENV PATH="/app/.venv/bin:${PATH}"
COPY app app
COPY migrations migrations
COPY alembic.ini .
COPY scripts/policy_access.py scripts/policy_acceptance.py scripts/
USER 65532:65532
CMD ["python","-m","uvicorn","app.policy.main:app","--host","0.0.0.0","--port","8000","--no-access-log"]
