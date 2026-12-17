"""
Thin HTTP layer over orchestrator.ask() — the only reason this file exists
is to give the frontend chat widget an HTTP endpoint to call. No new logic
lives here; it just adapts ask()'s request/response shape to JSON and turns
exceptions (mcp-server down, backend down, model failure) into a proper
error response instead of a crash.

Global/shared: this is the one HTTP entrypoint ai-server exposes. Run with
`uvicorn src.api:app --port <AI_SERVER_PORT>` from ai-server/.
"""
import logging
import os
import re
import time
import traceback
from collections import deque
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.chat_trace import ChatTrace, is_enabled as chat_trace_enabled
from src.orchestrator import ask

load_dotenv()
logger = logging.getLogger("uvicorn.error")
app = FastAPI(title="ai-server")

# OpenAI errors can quote the API key, so it's masked before anything is logged.
_API_KEY_PATTERN = re.compile(r"sk-[A-Za-z0-9_\-]{6,}|(?<=Bearer )[^\s'\"]+")


def _log_chat_error(exc: Exception) -> None:
    """Writes the failure behind a /chat 502 to the server log, key masked."""
    details = "".join(traceback.format_exception(exc))
    logger.error("/chat failed:\n%s", _API_KEY_PATTERN.sub("***", details))

# The deployed frontend calls /chat cross-origin. Unset locally = no CORS
# middleware, same as before.
_cors_origins = [
    origin.strip()
    for origin in os.environ.get("CORS_ORIGINS", "").split(",")
    if origin.strip()
]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["POST", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

AI_DISABLED_REPLY = (
    "The AI shopping assistant is turned off in this live demo. Feel free to "
    "browse the store, or run the project locally to try the assistant."
)


def _ai_enabled() -> bool:
    """No API key and no local LLM endpoint = demo mode: /chat answers with
    a friendly notice instead of calling the model or mcp-server."""
    return bool(
        os.environ.get("OPENAI_API_KEY", "").strip()
        or os.environ.get("LLM_BASE_URL", "").strip()
    )


# Simple in-memory per-IP rate limit for /chat (one process, no extra deps).
_RATE_WINDOW_SECONDS = 60
_RATE_LIMIT = int(os.environ.get("AI_RATE_LIMIT_PER_MINUTE", "10"))
_hits: dict[str, deque] = {}
_last_sweep = 0.0


def _client_ip(http_request: Request) -> str:
    # Behind Render's proxy the real client is the first X-Forwarded-For entry.
    forwarded = http_request.headers.get("x-forwarded-for", "")
    if forwarded.split(",")[0].strip():
        return forwarded.split(",")[0].strip()
    return http_request.client.host if http_request.client else "unknown"


def _rate_limited(ip: str) -> bool:
    global _last_sweep
    now = time.monotonic()
    cutoff = now - _RATE_WINDOW_SECONDS
    # Drop IPs with no recent hits once per window, so memory stays bounded.
    if now - _last_sweep > _RATE_WINDOW_SECONDS:
        for key in [k for k, q in _hits.items() if not q or q[-1] < cutoff]:
            del _hits[key]
        _last_sweep = now
    hits = _hits.setdefault(ip, deque())
    while hits and hits[0] < cutoff:
        hits.popleft()
    if len(hits) >= _RATE_LIMIT:
        return True
    hits.append(now)
    return False


class HistoryTurn(BaseModel):
    role: Literal["user", "bot"]
    text: str


class ChatRequest(BaseModel):
    message: str
    history: list[HistoryTurn] = []
    # Becomes a filename in chat_trace.py, so the pattern also blocks path traversal.
    conversationId: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,64}$")


class ChatResponse(BaseModel):
    reply: str
    # Products the model picked to show as cards, as the backend returns them.
    # Empty when the answer has no cards; clients that only read reply still work.
    products: list[dict] = []


@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest, http_request: Request):
    if _rate_limited(_client_ip(http_request)):
        return JSONResponse(
            status_code=429,
            content={"error": "Too many messages. Please wait a minute and try again."},
        )
    if not _ai_enabled():
        return ChatResponse(reply=AI_DISABLED_REPLY)

    history = [turn.model_dump() for turn in request.history]
    trace = (
        ChatTrace(request.conversationId, request.message, history)
        if chat_trace_enabled()
        else None
    )
    try:
        answer = await ask(request.message, history, trace)
        if trace:
            trace.reply = answer.reply
        return ChatResponse(reply=answer.reply, products=answer.products)
    except Exception as exc:
        _log_chat_error(exc)
        if trace:
            trace.error = str(exc)
        return JSONResponse(
            status_code=502,
            # The details stay in the server log: they can quote secrets.
            content={"error": "Couldn't reach the assistant."},
        )
    finally:
        if trace:
            trace.write()


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("AI_SERVER_PORT", 8100))
    uvicorn.run("src.api:app", host="127.0.0.1", port=port, reload=True)
