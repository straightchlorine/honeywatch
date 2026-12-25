"""Gunicorn configuration for the API.

Keep `workers * threads` <= the DB pool size (`src/extensions.py`) so a
fully saturated worker pool cannot exhaust the connection pool. Not enforced
in code - if you bump the env vars below, bump the pool size too.
"""

from __future__ import annotations

import os
from typing import Any

from src.logging_config import build_logging_config

bind = "0.0.0.0:5000"

# Opting for single process:
# Sessions are cached per process, so a second worker means a second cache to fill;
# two heavy operations competing for the database's CPU share.
# Since requests wait on Postgres, not on Python - threads are fine.
workers = int(os.environ.get("GUNICORN_WORKERS", "1"))
threads = int(os.environ.get("GUNICORN_THREADS", "8"))
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "30"))

# Drain in-flight requests on SIGTERM before the worker is killed.
graceful_timeout = int(os.environ.get("GUNICORN_GRACEFUL_TIMEOUT", "30"))

# Recycling workers bounds any slow memory growth;
# each recycle drops the layouts.
max_requests = 10000
max_requests_jitter = 500

worker_tmp_dir = "/dev/shm"

accesslog = "-"
errorlog = "-"

# %(h)s (client IP) is intentionally omitted so attacker IPs never hit the log.
access_log_format = '"%(r)s" %(s)s %(b)s %(L)s req=%({x-request-id}i)s'

logconfig_dict = build_logging_config()


def post_worker_init(worker: Any) -> None:
    """Build the Sessions layouts before the first visitor asks for them."""
    from src.services.sessions.pages import start_layout_warmer

    start_layout_warmer(worker.wsgi.extensions["db_session_factory"])
