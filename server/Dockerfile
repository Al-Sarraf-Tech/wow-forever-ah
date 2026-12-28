# Build context is the repo root (see docker-compose.yml: build.context = .)
FROM python:3.15-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DB_PATH=/data/ah.sqlite3 PORT=8765 \
    PACKAGES_DIR=/app/packages PYTHONPATH=/app
COPY server/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY server/app.py server/auth.py server/alerts.py server/storage.py /app/
COPY server/feeds /app/feeds
COPY server/static /app/static
COPY packages/ /app/packages/
RUN useradd -u 10001 -m ah && mkdir -p /data && chown -R ah:ah /app /data
USER ah
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=15s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8765'), timeout=4)"
CMD ["sh", "-c", "uvicorn app:app --host ${AH_BIND:-0.0.0.0} --port ${PORT:-8765} --proxy-headers"]
