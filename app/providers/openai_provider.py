import openai

from app.providers.base import Provider, ProviderError, ProviderResult, classify_status
from app.schemas import ChatRequest


class OpenAIProvider(Provider):
    def __init__(self, name: str, api_key: str, timeout_s: float, base_url: str | None = None):
        super().__init__(name)
        # max_retries=0: retries and failover are the gateway's job, not the SDK's.
        self.client = openai.AsyncOpenAI(
            api_key=api_key, base_url=base_url, timeout=timeout_s, max_retries=0
        )

    async def chat(self, req: ChatRequest, model: str) -> ProviderResult:
        kwargs: dict = {
            "model": model,
            "messages": [m.model_dump() for m in req.messages],
        }
        if req.temperature is not None:
            kwargs["temperature"] = req.temperature
        if req.top_p is not None:
            kwargs["top_p"] = req.top_p
        if req.max_tokens is not None:
            kwargs["max_completion_tokens"] = req.max_tokens
        if req.stop is not None:
            kwargs["stop"] = req.stop

        try:
            resp = await self.client.chat.completions.create(**kwargs)
        except openai.APITimeoutError as e:
            raise ProviderError(self.name, "timeout") from e
        except openai.APIConnectionError as e:
            raise ProviderError(self.name, f"connection error: {e}") from e
        except openai.RateLimitError as e:
            raise ProviderError(self.name, "rate limited upstream", 429) from e
        except openai.APIStatusError as e:
            raise ProviderError(
                self.name, f"HTTP {e.status_code}: {e.message}", e.status_code, classify_status(e.status_code)
            ) from e

        choice = resp.choices[0]
        usage = resp.usage
        return ProviderResult(
            content=choice.message.content or "",
            finish_reason=choice.finish_reason or "stop",
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
        )

    async def close(self) -> None:
        await self.client.close()
