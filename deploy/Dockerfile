# Images of the Jusoor services. The code is not copied in: the repository is mounted at /srv/jusoor, so an edit needs a
# restart and no rebuild.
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
    PYTHONIOENCODING=utf-8
ENTRYPOINT ["python", "-m"]

# Oracle's language models (shared/llm_gateway.py); oci is large and nothing else needs it
FROM app AS oracle-llm
RUN --mount=type=cache,target=/root/.cache/pip pip install --retries 10 --timeout 60 oci

FROM app AS crawler
COPY agents/collector/requirements.txt /tmp/collector.txt
RUN --mount=type=cache,target=/root/.cache/pip pip install --retries 10 --timeout 60 -r /tmp/collector.txt "scrapling[ai]"
RUN scrapling install && rm -rf /var/lib/apt/lists/*
