FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    DATABASE_PATH=/data/airline.db \
    PORT=8000

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py seed.py ./
COPY templates ./templates

RUN useradd -m appuser && mkdir -p /data && chown appuser /data
USER appuser
VOLUME /data
EXPOSE 8000

# Set OPS_API_KEY to a long random value in production.
# One worker because SQLite is a single-file database (use PostgreSQL to scale out).
CMD ["sh", "-c", "gunicorn -w 1 --threads 4 -b 0.0.0.0:${PORT} app:app"]
