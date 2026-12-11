"""OpenAI-compatible request/response shapes, so existing OpenAI clients can point at the gateway."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str = Field(min_length=1, max_length=100)
    messages: list[Message] = Field(min_length=1, max_length=500)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    max_tokens: int | None = Field(default=None, gt=0, le=64000)
    stop: str | list[str] | None = None
    stream: bool = False


class Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class Choice(BaseModel):
    index: int = 0
    message: Message
    finish_reason: str


class ChatResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[Choice]
    usage: Usage


class CreateKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    rpm_limit: int | None = Field(default=None, gt=0, le=1_000_000)
    monthly_budget_usd: float | None = Field(default=None, ge=0)


class ChaosRequest(BaseModel):
    failure_rate: float = Field(ge=0, le=1)
