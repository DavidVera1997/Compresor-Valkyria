FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        tini \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN useradd --create-home --uid 10001 bot \
    && mkdir -p /data/logs /data/jobs \
    && chown -R bot:bot /data

USER bot

ENV DATA_DIR=/data

ENTRYPOINT ["tini", "--"]
CMD ["python", "-m", "app"]
