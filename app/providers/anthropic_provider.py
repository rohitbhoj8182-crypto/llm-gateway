import anthropic

from app.providers.base import Provider, ProviderError, ProviderResult, classify_status
from app.schemas import ChatRequest

# Claude stop reasons -> OpenAI finish reasons
FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "refusal": "content_filter",
    "tool_use": "tool_calls",
}


class AnthropicProvider(Provider):
    """Translates OpenAI-style chat requests into Claude Messages API calls."""

    def __init__(self, name: str, api_key: str, timeout_s: float, default_max_tokens: int = 4096):
        super().__init__(name)
        self.default_max_tokens = default_max_tokens
        self.client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout_s, max_retries=0)

    async def chat(self, req: ChatRequest, model: str) -> ProviderResult:
        # Claude takes system prompts as a top-level field, not as a message.
        system = "\n\n".join(m.content for m in req.messages if m.role == "system")
        messages = [
            {"role": m.role, "content": m.content} for m in req.messages if m.role != "system"
        ]
        kwargs: dict = {
            "model": model,
            "max_tokens": req.max_tokens or self.default_max_tokens,
            "messages": messages,
        }
        if system:
            kwargs["system"] = system
        if req.stop is not None:
            kwargs["stop_sequences"] = [req.stop] if isinstance(req.stop, str) else req.stop
        # temperature/top_p are deliberately not forwarded: current Claude models reject them.

        try:
            msg = await self.client.messages.create(**kwargs)
        except anthropic.APITimeoutError as e:
            raise ProviderError(self.name, "timeout") from e
        except anthropic.APIConnectionError as e:
            raise ProviderError(self.name, f"connection error: {e}") from e
        except anthropic.RateLimitError as e:
            raise ProviderError(self.name, "rate limited upstream", 429) from e
        except anthropic.APIStatusError as e:
            raise ProviderError(
                self.name, f"HTTP {e.status_code}: {e.message}", e.status_code, classify_status(e.status_code)
            ) from e

        text = "".join(block.text for block in msg.content if block.type == "text")
        return ProviderResult(
            content=text,
            finish_reason=FINISH_REASONS.get(msg.stop_reason or "", "stop"),
            prompt_tokens=msg.usage.input_tokens,
            completion_tokens=msg.usage.output_tokens,
        )

    async def close(self) -> None:
        await self.client.close()
