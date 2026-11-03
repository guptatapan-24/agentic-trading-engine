# Self-contained production image: Kestra + the nightly worker in ONE container.
# Built for a QCH sub-container (QCH supplies only: image, command, env, network. No volumes, ports or Docker socket),
# so nothing is mounted: the pipeline code, Python 3.10 environment, worker and flow are baked in, the flow runs
# through Kestra's Process runner, and all configuration arrives as environment variables.
#
# Build with:  python kestra/prod/build_image.py          (assembles the context, see that script)
FROM ghcr.io/astral-sh/uv:0.8.22 AS uv

# Only two plugins are needed (shell Commands task, email); the bundled set is 242 jars / 9 GB, the slim base is 0.75 GB.
FROM kestra/kestra:v2.0.8 AS plugins

FROM kestra/kestra:v2.0.8-no-plugins
USER root
COPY --from=plugins /app/plugins/io_kestra_plugin__plugin-script-shell__*.jar /app/plugins/io_kestra_plugin__plugin-email__*.jar /app/plugins/

# Python 3.10 (what the pipeline is pinned and tested on) next to Kestra, via a standalone build.
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_LINK_MODE=copy
COPY requirements.txt /tmp/requirements.txt
RUN uv python install 3.10 \
    && uv venv --python 3.10 /opt/nfo-venv \
    && uv pip install --python /opt/nfo-venv/bin/python --no-cache -r /tmp/requirements.txt \
    && chmod -R a+rX /opt/python /opt/nfo-venv \
    && /opt/nfo-venv/bin/python -c "import ibapi, pandas, pyarrow, psycopg, scipy, numpy, zoneinfo; zoneinfo.ZoneInfo('Asia/Kolkata')"

# The pipeline is copied in unchanged by build_image.py; the worker and flow are ours.
COPY nfo_pipeline /opt/nfo/nfo_pipeline
COPY run_nightly.py /opt/nfo/worker/run_nightly.py
COPY spot_gateway.py /opt/nfo/worker/spot_gateway.py
COPY dropbox_shared.py /opt/nfo/worker/dropbox_shared.py
COPY flows /opt/nfo/flows
COPY git-shim.sh /usr/local/bin/git
COPY start.sh /opt/nfo/start.sh
RUN sed -i 's/\r$//' /usr/local/bin/git /opt/nfo/start.sh \
    && chmod 0755 /usr/local/bin/git /opt/nfo/start.sh \
    && /opt/nfo-venv/bin/python -c "import sys; sys.path[:0] = ['/opt/nfo', '/opt/nfo/worker']; import nfo_pipeline.service, nfo_pipeline.runner, nfo_pipeline.acquire, spot_gateway, dropbox_shared, run_nightly"

ARG NFO_CODE_REVISION=UNVERSIONED
ENV NFO_CODE_REVISION=${NFO_CODE_REVISION} \
    PYTHONPATH=/opt/nfo \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ENV_FILE=/nonexistent \
    TZ=Asia/Kolkata \
    JAVA_OPTS="-Xms256m -Xmx1g" \
    ENV_MIN_SESSION_DATE=2026-11-03 \
    ENV_SCHEDULE_ENABLED=false \
    ENV_MAX_SESSIONS_PER_RUN=2 \
    ENV_RUN_DEADLINE_IST=01:30

USER kestra
EXPOSE 8080
ENTRYPOINT ["/opt/nfo/start.sh"]
