"""Worker entry point. Placeholder loop so the stack boots; job processing comes later."""

import os
import time

import redis
from prometheus_client import Gauge, start_http_server

METRICS_PORT = 9100

heartbeat = Gauge("worker_heartbeat_timestamp_seconds", "Last time the worker loop ran")


def main() -> None:
    start_http_server(METRICS_PORT)
    client = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6380/0"))
    client.ping()
    print(f"worker started; metrics on :{METRICS_PORT}")
    while True:
        heartbeat.set_to_current_time()
        time.sleep(5)


if __name__ == "__main__":
    main()
