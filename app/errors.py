from fastapi import Request
from fastapi.responses import JSONResponse


class GatewayError(Exception):
    """Raised anywhere in the request path; rendered as an OpenAI-style error body."""

    def __init__(
        self,
        status: int,
        message: str,
        type_: str = "gateway_error",
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type_
        self.headers = headers or {}


async def gateway_error_handler(request: Request, exc: GatewayError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"message": exc.message, "type": exc.type}},
        headers=exc.headers,
    )
