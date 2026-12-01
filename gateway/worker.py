"""Worker entry point. Placeholder loop so the stack boots; job processing comes later.

Run with: python -m gateway.worker
"""

import asyncio
import signal
import sys

from prometheus_client import Gauge, start_http_server

# Imported for its side effect: registers every gw_* metric in this process too,
# so the worker's :9101 endpoint exposes the same metric names as the gateway.
from gateway import metrics  # noqa: F401
from gateway.redis_client import close_redis, ping_redis

METRICS_PORT = 9101
INTERVAL_SECONDS = 5

worker_up = Gauge("gw_worker_up", "1 while the worker process is running")


async def main() -> None:
    start_http_server(METRICS_PORT)
    worker_up.set(1)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass  # Windows: Ctrl+C arrives as KeyboardInterrupt instead

    try:
        while not stop.is_set():
            print(f"worker alive, redis={await ping_redis()}", flush=True)
            try:
                await asyncio.wait_for(stop.wait(), timeout=INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        worker_up.set(0)
        await close_redis()
        print("worker stopped", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    sys.exit(0)
