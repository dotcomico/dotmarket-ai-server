"""
Guards that keep the test suite away from the paid LLM API (and from any
other server). They apply to every test automatically.
"""
import os
import socket
import sys

import pytest

# Set before importing src. Assigned "" rather than deleted: load_dotenv()
# refills missing variables from a developer's .env, but keeps empty ones.
for _name in (
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_KEY",
    "OPENAI_BASE_URL",
    "LLM_BASE_URL",
    "CHAT_TRACE_ENABLED",
    "CORS_ORIGINS",
):
    os.environ[_name] = ""
os.environ["AI_RATE_LIMIT_PER_MINUTE"] = "10"  # parsed as int on import

from src import api, llm_client  # noqa: E402


@pytest.fixture(autouse=True)
def no_external_calls(monkeypatch):
    """Blocks network access and the real model client, and fails the test if
    either was tried. Raising alone isn't enough: /chat turns every exception
    into a 502, which would hide the attempt."""
    attempts = []

    def block(name):
        def blocked(*args, **kwargs):
            attempts.append(name)
            raise RuntimeError(f"{name} is blocked in tests")

        return blocked

    real_connect = socket.socket.connect
    blocked_connect = block("socket.connect")

    def connect(sock, address):
        # On Windows, asyncio's event loop starts with a socketpair() that
        # connects to itself. That is the only connection allowed.
        if sys._getframe(1).f_code.co_name.endswith("socketpair"):
            return real_connect(sock, address)
        return blocked_connect()

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", block("socket.connect_ex"))
    monkeypatch.setattr(socket, "getaddrinfo", block("socket.getaddrinfo"))
    monkeypatch.setattr(llm_client, "OpenAI", block("OpenAI client"))

    # Module-level state that would otherwise leak between tests.
    monkeypatch.setattr(llm_client, "_client", None)
    api._hits.clear()

    yield

    assert attempts == [], f"test tried to reach the outside: {attempts}"
