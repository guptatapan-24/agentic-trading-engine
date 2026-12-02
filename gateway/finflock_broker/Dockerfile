FROM python:3.12-slim

ARG OCI_VERSION=unspecified
ARG OCI_REVISION=unspecified
ARG OCI_CREATED=unspecified
LABEL org.opencontainers.image.title="FinFlock Broker" \
      org.opencontainers.image.description="One-session Kite market data + FinFlock paper executor behind the gateway API" \
      org.opencontainers.image.version="$OCI_VERSION" \
      org.opencontainers.image.revision="$OCI_REVISION" \
      org.opencontainers.image.created="$OCI_CREATED"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl nginx supervisor tini gettext-base && \
    rm -rf /var/lib/apt/lists/* && \
    useradd -m -u 1000 finflock && mkdir -p /data /var/log/supervisor && chown finflock:finflock /data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY manage.py runtime_config.py ensure_database.py entrypoint.sh supervisord.conf nginx.conf.template proxy_headers.conf ./
COPY broker ./broker
COPY config ./config
COPY gateway_service ./gateway_service
RUN chmod +x entrypoint.sh && python -m compileall -q broker config gateway_service

EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=5s --retries=5 CMD curl -fsS http://127.0.0.1:${PORT:-8080}/healthz || exit 1
ENTRYPOINT ["/usr/bin/tini", "--", "./entrypoint.sh"]
