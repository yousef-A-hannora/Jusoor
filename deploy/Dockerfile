# Images of the Jusoor services. The code is not copied in: the repository is mounted at /srv/jusoor, so an edit needs a
# restart and no rebuild.
#   app      website, API and every service that does not open a browser
#   crawler  app + browsers and the Scrapling MCP server: collector and enricher
FROM python:3.13-slim AS app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
WORKDIR /srv/jusoor
ENV PYTHONPATH=/srv/jusoor \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8
ENTRYPOINT ["python", "-m"]

FROM app AS crawler
COPY agents/collector/requirements.txt /tmp/collector.txt
RUN pip install --no-cache-dir -r /tmp/collector.txt "scrapling[ai]" && scrapling install && rm -rf /var/lib/apt/lists/*
