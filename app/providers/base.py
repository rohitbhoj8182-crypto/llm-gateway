from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.schemas import ChatRequest


@dataclass
class ProviderResult:
    content: str
    finish_reason: str
    prompt_tokens: int
    completion_tokens: int


class ProviderError(Exception):
    """An upstream call failed.

    retryable=True  -> the provider is at fault (5xx, 429, timeout, bad credentials):
                       try the next target and count it against the circuit breaker.
    retryable=False -> the request itself is bad (400/413/422): return it to the client.
    """

    def __init__(self, provider: str, message: str, status: int | None = None, retryable: bool = True):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.message = message
        self.status = status
        self.retryable = retryable


CLIENT_ERROR_STATUSES = {400, 413, 422}


def classify_status(status: int) -> bool:
    """Return True if a failed upstream status should trigger failover."""
    return status not in CLIENT_ERROR_STATUSES


class Provider(ABC):
    def __init__(self, name: str):
        self.name = name

    @abstractmethod
    async def chat(self, req: ChatRequest, model: str) -> ProviderResult: ...

    async def close(self) -> None:
        return None
