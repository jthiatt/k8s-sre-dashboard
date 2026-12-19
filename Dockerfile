FROM python:3.15-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY dashboard dashboard
COPY runbooks runbooks
USER 65534
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 GUNICORN_CMD_ARGS="--bind 0.0.0.0:8080"
EXPOSE 8080
# One worker so the in-process cache polls each cluster once; threads serve requests and log streams.
CMD ["gunicorn", "-w", "1", "-k", "gthread", "--threads", "64", "--no-control-socket", "dashboard.app:app"]
