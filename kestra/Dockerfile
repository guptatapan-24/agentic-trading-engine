# Worker image for the nightly NFO ingestion. Contains Python deps and run_nightly.py ONLY.
# The pipeline code (nfo_pipeline) is NOT copied in: Kestra mounts the options-dashboard repo
# read-only at /app, so there is one source of truth.   Build: docker build -t nfo-ingest:local kestra/
FROM python:3.10-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    ENV_FILE=/nonexistent \
    TZ=Asia/Kolkata

# git: nfo_pipeline records `git rev-parse HEAD` in its ledger. safe.directory: the mount is owned by another uid.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory /app

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY run_nightly.py /opt/worker/run_nightly.py
COPY spot_gateway.py /opt/worker/spot_gateway.py
COPY dropbox_shared.py /opt/worker/dropbox_shared.py

# Runs from /app so git finds the repository. Scratch and data live on their own mounts.
WORKDIR /app
ENTRYPOINT []
CMD ["python", "/opt/worker/run_nightly.py", "--dry-run"]
