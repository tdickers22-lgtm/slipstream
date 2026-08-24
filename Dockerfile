# syntax=docker/dockerfile:1.7

# Multi-architecture digest for python:3.13.14-slim-trixie (2026-06-24).
FROM python:3.13-slim@sha256:eb43ff125d8d58d7449dcba7d336c23bcac412f526d861db493b9994d8010280

LABEL org.opencontainers.image.title="Slipstream Helper" \
      org.opencontainers.image.description="Authenticated adaptive transfer relay" \
      org.opencontainers.image.source="https://github.com/tdickers22-lgtm/slipstream" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/home/slipstream \
    HOST=0.0.0.0 \
    PORT=8001 \
    SLIPSTREAM_CACHE_DIR=/var/cache/slipstream

WORKDIR /app

RUN groupadd --system --gid 10001 slipstream \
    && useradd --system --uid 10001 --gid slipstream --create-home \
       --home-dir /home/slipstream --shell /usr/sbin/nologin slipstream \
    && install -d -o slipstream -g slipstream -m 0700 /var/cache/slipstream

COPY pyproject.toml README.md LICENSE ./
COPY slipstream ./slipstream

RUN python -m pip install '.[relay]' \
    && python -m compileall -q /app/slipstream

USER 10001:10001

EXPOSE 8001
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8001')+'/health', timeout=3).read()" || exit 1

CMD ["slipstream-helper"]
