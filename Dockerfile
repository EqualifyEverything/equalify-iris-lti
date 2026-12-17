FROM python:3.11-slim

# curl for the health check. Pango, Cairo, GDK-Pixbuf and HarfBuzz for
# WeasyPrint, which renders the tagged PDF of a document someone edited.
# Tesseract reads scanned pages for the privacy check.
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        fonts-dejavu-core \
        fonts-liberation \
        libcairo2 \
        libffi8 \
        libgdk-pixbuf-2.0-0 \
        libharfbuzz0b \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        tesseract-ocr \
        tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH"

# Exactly the versions in uv.lock. Dependencies get their own layer, so a
# code change does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-editable

COPY README.md ./
COPY connector/ ./connector/
COPY scripts/ ./scripts/
RUN uv sync --frozen --no-editable

# Run as an ordinary user, uid 10001. The LTI private key mounted at
# /app/keys must be readable by that uid (see docs/DEPLOY.md). /app/data
# keeps the tagged PDFs between restarts; font and Matplotlib caches go to /tmp.
RUN groupadd --gid 10001 connector \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /app --shell /usr/sbin/nologin connector \
    && mkdir -p /app/data \
    && chown connector:connector /app/data
ENV XDG_CACHE_HOME=/tmp/.cache \
    MPLCONFIGDIR=/tmp/matplotlib
USER connector

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1

CMD ["uvicorn", "connector.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
