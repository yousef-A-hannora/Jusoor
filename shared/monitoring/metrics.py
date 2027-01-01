import os
from prometheus_client import Counter, Histogram, start_http_server

JOBS = Counter("jusoor_jobs_total", "Jobs handled", ["kind", "outcome"])
JOB_SECONDS = Histogram("jusoor_job_seconds", "Job handling time", ["kind"],
                        buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1800))
REQUESTS = Counter("jusoor_http_requests_total", "API requests", ["method", "route", "status"])
REQUEST_SECONDS = Histogram("jusoor_http_request_seconds", "API request time", ["route"])

def serve():
    port = os.environ.get("METRICS_PORT")
    if port:
        start_http_server(int(port))