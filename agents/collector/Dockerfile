# Jusoor harness image = Scrapling (built from the GitHub source, MCP + browsers)
#                        + DuckDB / PyArrow / PyYAML for bulk data and the warehouse.
# The harness code is NOT copied in: the project folder is mounted at /work,
# so code and data stay on the host and edits need no rebuild.
#
# Build (after building Scrapling: docker build -t jusoor/scrapling:0.5.3 vendor/Scrapling):
#   docker build -t jusoor/harness:1.0 agents/collector
FROM jusoor/scrapling:0.5.3

RUN uv pip install --python /app/.venv/bin/python duckdb==1.4.* pyarrow pyyaml \
 && /app/.venv/bin/python -c "import duckdb; duckdb.connect().execute('INSTALL httpfs')"

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONPATH=/work \
    PYTHONIOENCODING=utf-8

WORKDIR /work
ENTRYPOINT ["python", "-m", "harness.cli"]
CMD ["list"]
