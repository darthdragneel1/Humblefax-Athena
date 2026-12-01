FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/darthdragneel1/Humblefax-Athena"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FORWARD_TO_NUMBER=18334559540 \
    HUMBLEFAX_FROM_NUMBER=13133705660 \
    TRY_ORIGINAL_FROM_NUMBER=true \
    STATE_DB_PATH=/data/humblefax_forwarder.db

RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

USER appuser

VOLUME ["/data"]
EXPOSE 8000

ENTRYPOINT ["humblefax-forwarder"]
CMD ["poll"]
