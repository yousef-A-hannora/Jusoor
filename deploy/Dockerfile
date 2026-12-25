# Images of the Jusoor services. The code is not copied in: the repository is mounted at /app (as in the harness image),
# so an edit needs a restart and no rebuild. Build the collector's image first (agents/collector/Dockerfile).
#   docker compose -f deploy/docker-compose.yml build
FROM jusoor/harness:1.0
COPY requirements.txt /tmp/requirements.txt
RUN uv pip install --python /app/.venv/bin/python -r /tmp/requirements.txt psutil
# the harness image keeps its Python in /app/.venv, so the repository goes to /srv/jusoor
WORKDIR /srv/jusoor
ENV PYTHONPATH=/srv/jusoor \
    PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m"]
