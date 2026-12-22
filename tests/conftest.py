"""
Guards that keep the test suite away from the paid LLM API. They apply to
every test automatically.
"""
import os
import socket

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
    """Blocks DNS lookups and the real model client, and fails the test if
    either was tried. Raising alone isn't enough: /chat turns every exception
    into a 502, which would hide the attempt.

    A connection to a literal IP (e.g. a local mcp-server) needs no DNS lookup,
    so it isn't blocked."""
    attempts = []

    def block(name):
        def blocked(*args, **kwargs):
            attempts.append(name)
            raise RuntimeError(f"{name} is blocked in tests")

        return blocked

    monkeypatch.setattr(socket, "getaddrinfo", block("socket.getaddrinfo"))
    monkeypatch.setattr(llm_client, "OpenAI", block("OpenAI client"))

    # Module-level state that would otherwise leak between tests.
    monkeypatch.setattr(llm_client, "_client", None)
    api._hits.clear()

    yield

    assert attempts == [], f"test tried to reach the outside: {attempts}"
