"""
Tests for /chat and its tool loop. No model or mcp-server is needed: demo mode
or fakes stand in for them, and conftest.py blocks everything real.
"""
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import openai
import pytest
from fastapi.testclient import TestClient
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from openai.types.chat import ChatCompletionMessage

from src import api, llm_client, orchestrator
from src.tool_schema import mcp_tool_to_openai

client = TestClient(api.app)

GET_PRODUCTS = Tool(
    name="get_products",
    description="Search the catalog",
    inputSchema={"type": "object", "properties": {"search": {"type": "string"}}},
)


def test_app_is_up_and_exposes_chat():
    response = client.get("/openapi.json")

    assert response.status_code == 200
    assert "/chat" in response.json()["paths"]


def test_demo_mode_replies_without_calling_the_model(monkeypatch):
    ask = AsyncMock()
    monkeypatch.setattr(api, "ask", ask)

    response = client.post("/chat", json={"message": "hi"})

    assert response.status_code == 200
    assert response.json() == {"reply": api.AI_DISABLED_REPLY, "products": []}
    ask.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"message": "hi", "history": [{"role": "system", "text": "x"}]},
        {"message": "hi", "conversationId": "../a"},
    ],
    ids=["missing message", "system role", "path traversal id"],
)
def test_invalid_input_is_rejected(body):
    assert client.post("/chat", json=body).status_code == 422


def test_rate_limit(monkeypatch):
    monkeypatch.setattr(api, "_RATE_LIMIT", 2)

    statuses = [
        client.post("/chat", json={"message": "hi"}).status_code for _ in range(3)
    ]

    assert statuses == [200, 200, 429]


def test_mcp_tool_is_converted_to_openai_format():
    assert mcp_tool_to_openai(GET_PRODUCTS) == {
        "type": "function",
        "function": {
            "name": "get_products",
            "description": "Search the catalog",
            "parameters": GET_PRODUCTS.inputSchema,
        },
    }


def _model_turn(content=None, tool=None, args=None):
    """A fake model response: either a tool call or a final text reply."""
    message = {"role": "assistant", "content": content}
    if tool:
        function = {"name": tool, "arguments": json.dumps(args)}
        message["tool_calls"] = [
            {"id": f"call_{tool}", "type": "function", "function": function}
        ]
    return SimpleNamespace(
        choices=[SimpleNamespace(message=ChatCompletionMessage.model_validate(message))]
    )


def test_chat_runs_tools_and_returns_picked_products(monkeypatch):
    apple = {"id": 1, "name": "Apple", "price": 2.5}
    pear = {"id": 2, "name": "Pear", "price": 3}
    catalog = json.dumps({"products": [apple, pear]})
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(tools=[GET_PRODUCTS])
    session.call_tool.return_value = CallToolResult(
        content=[TextContent(type="text", text=catalog)]
    )

    @asynccontextmanager
    async def fake_mcp_session():
        yield session

    model = Mock(
        side_effect=[
            _model_turn(tool="get_products", args={"search": "apple"}),
            # 99 was never returned by a lookup, so it must not become a card.
            _model_turn(tool="show_products", args={"product_ids": [1, 99]}),
            _model_turn(content="# Pick\nTry the **Apple**."),
        ]
    )
    monkeypatch.setattr(api, "_ai_enabled", lambda: True)
    # Patched where it's used: orchestrator holds its own reference to chat().
    monkeypatch.setattr(orchestrator, "chat", model)
    monkeypatch.setattr(orchestrator, "mcp_session", fake_mcp_session)

    response = client.post("/chat", json={"message": "any apples?"})

    assert response.status_code == 200
    assert response.json() == {"reply": "Pick\nTry the Apple.", "products": [apple]}
    assert model.call_count == 3
    sent = model.call_args.kwargs["messages"]
    assert any(m["role"] == "tool" and m["content"] == catalog for m in sent)
    offered = [tool["function"]["name"] for tool in model.call_args.kwargs["tools"]]
    assert offered == ["get_products", "show_products"]
    session.call_tool.assert_awaited_once_with("get_products", {"search": "apple"})


def test_failure_returns_generic_502(monkeypatch):
    monkeypatch.setattr(api, "_ai_enabled", lambda: True)
    monkeypatch.setattr(api, "ask", AsyncMock(side_effect=RuntimeError("secret detail")))

    response = client.post("/chat", json={"message": "hi"})

    assert response.status_code == 502
    assert response.json() == {"error": "Couldn't reach the assistant."}


def test_real_model_client_refuses_to_run_without_a_key(monkeypatch):
    # Puts back the real SDK class that conftest.py blocks. The network stays
    # blocked, so this also proves the SDK stops before sending anything.
    monkeypatch.setattr(llm_client, "OpenAI", openai.OpenAI)

    with pytest.raises((openai.OpenAIError, TypeError), match="api_key"):
        llm_client.chat([{"role": "user", "content": "hi"}])
