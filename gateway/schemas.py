"""Request body and per-request context, shared by the HTTP API and the worker."""

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChatBody(BaseModel):
    """OpenAI chat request. Unknown fields (tools, tool_choice, response_format,
    max_tokens, temperature, top_p, stop, ...) are kept and passed through."""

    model_config = ConfigDict(extra="allow")

    model: str  # a request class name, never a real model
    messages: list[dict] = Field(min_length=1)
    stream: bool = False

    def passthrough_params(self) -> dict[str, Any]:
        return self.model_dump(exclude={"model", "messages", "stream"}, exclude_none=True)


@dataclass(frozen=True)
class Ctx:
    tenant: str
    feature: str
    request_id: str
    run_id: str | None = None
