FROM python:3.11-slim

# Beijing time is handled with a fixed UTC+8 offset in code, so no tzdata
# package is required.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DB_PATH=/data/energy.db \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Application code, templates, static assets and the sample CSVs.
COPY app ./app
COPY samples ./samples
COPY wsgi.py ./wsgi.py
COPY README.md ./README.md

# Persistent SQLite location (backed by a Docker volume in compose).
RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=6 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" || exit 1

# Same entry point used by scripts/smoke_e2e.sh verification locally.
# --preload imports the app (and initializes the SQLite schema/WAL) in the
# master before forking the two workers, so a fresh Compose volume cannot hit
# a concurrent first-boot lock between workers.
CMD ["gunicorn", "-b", "0.0.0.0:8000", "-w", "2", "--preload", "--timeout", "60", "wsgi:app"]
