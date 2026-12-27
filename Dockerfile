FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    EXPENSE_DATA_DIR=/data
WORKDIR /srv/expense

COPY requirements-api.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements-api.txt \
    && python -m pip check \
    && install -d -m 0700 -o 10001 -g 10001 /data

COPY app/ ./app/
COPY scripts/ ./scripts/
USER 10001:10001
RUN python -m scripts.check_sqlite && python -c "import app.main, scripts.service_setup"
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=4s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health',timeout=3).close()"]
CMD ["python", "-m", "uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
