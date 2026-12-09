FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SQLITE_TMPDIR=/tmp \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 1000 cinight && useradd -u 1000 -g 1000 -m -s /usr/sbin/nologin cinight

WORKDIR /app

COPY pyproject.toml README.md ./
COPY cinight ./cinight
COPY migrations ./migrations
COPY templates ./templates
COPY static ./static

RUN pip install --no-cache-dir . \
    && mkdir -p /app/data/backups \
    && chown -R 1000:1000 /app/data

USER 1000:1000

EXPOSE 8088

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request, sys; r = urllib.request.urlopen('http://127.0.0.1:8088/health', timeout=4); sys.exit(0 if r.status == 200 else 1)"

CMD ["uvicorn", "cinight.main:app", "--host", "0.0.0.0", "--port", "8088", "--workers", "1"]
