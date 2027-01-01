# Images of the Jusoor services. The code is not copied in: its folders are mounted read only at /srv/jusoor, so an edit needs a
# restart and no rebuild. Nothing runs as root: the user `app` can write only to its home and to /srv/data.
#   app      website, API and every service that does not open a browser
#   oracle-llm  app + Oracle's library, only for that service
#   crawler  app + browsers and the Scrapling MCP server: collector and enricher
FROM python:3.13-slim AS app
COPY requirements.txt /tmp/requirements.txt
# the cache keeps what was downloaded, so a build that a bad connection stopped goes on from there
RUN --mount=type=cache,target=/root/.cache/pip pip install --retries 10 --timeout 60 -r /tmp/requirements.txt
WORKDIR /srv/jusoor
ENV PYTHONPATH=/srv/jusoor \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    HOME=/home/app
RUN useradd --uid 10001 --create-home app && mkdir -p /srv/data && chown app:app /srv/data
USER app
ENTRYPOINT ["python", "-m"]

# Oracle's language models (shared/llm_gateway.py); oci is large and nothing else needs it
FROM app AS oracle-llm
USER root
RUN --mount=type=cache,target=/root/.cache/pip PIP_CACHE_DIR=/root/.cache/pip pip install --retries 10 --timeout 60 oci
USER app

FROM app AS crawler
USER root
# a place that every user can read; the default is the home folder of root
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
COPY agents/collector/requirements.txt /tmp/collector.txt
RUN --mount=type=cache,target=/root/.cache/pip PIP_CACHE_DIR=/root/.cache/pip pip install --retries 10 --timeout 60 -r /tmp/collector.txt "scrapling[ai]"
# patchright 1.66 (2026-12) needs libatomic, which the slim image does not have
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1
RUN HOME=/root scrapling install && chmod -R a+rX /opt/browsers && rm -rf /var/lib/apt/lists/*
USER app
# Scrapling runs as a process of its own that does not get the setting above: it looks in the home folder
RUN mkdir -p /home/app/.cache && ln -s /opt/browsers /home/app/.cache/ms-playwright
