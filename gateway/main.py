"""Gateway entry point. Placeholder app so the stack boots; routes come later."""

from fastapi import FastAPI
from prometheus_client import make_asgi_app

app = FastAPI(title="LLM Gateway")
app.mount("/metrics", make_asgi_app())


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}
