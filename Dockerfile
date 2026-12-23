# The public demo: one process, because calls are kept in memory.
FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1

# Dependencies first: they change less often than the code.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY data ./data
COPY docs/CASE_STUDY.md ./docs/
RUN uv sync --frozen --no-dev && useradd --system --no-create-home app

# Public mode turns on the spending cap, separate visitor data and the call limits.
# Visitor data is in /tmp and goes away with the container. /data is the disk that stays.
ENV CLINIC_PUBLIC=true CLINIC_DB_PATH=/tmp/clinic/clinic.db CLINIC_SPEND_PATH=/data/spend.db PATH="/app/.venv/bin:$PATH"
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]

# A mounted disk belongs to root, so its folder is handed over before root is given up.
# No access log: it would record visitors' addresses.
CMD ["sh", "-c", "mkdir -p /data && chown app /data /data/* 2>/dev/null; exec setpriv --reuid=app --regid=app --clear-groups --no-new-privs uvicorn --factory clinic_agent.web.server:create_web_app --host 0.0.0.0 --port 8080 --no-access-log --ws-max-size 65536"]
