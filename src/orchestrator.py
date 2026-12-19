"""
ask() — the whole MCP <-> ai-server <-> LLM loop in one function.

Global/shared: this is the one place anything in ai-server should go to
ask a question and get a grounded answer back. Generalizes the three
smoke tests (tool_selection, tool_dispatch, grounded_answer) into a loop
that keeps dispatching tool calls until the model is done with them,
handling however many tool_calls come back in a single turn — not just
the first one.

No HTTP API layer here, but callers can now pass in prior conversation
turns: ask() accepts a `history` of {role, text} turns (the frontend's
display-message vocabulary) and seeds the LLM's message list with a
trimmed window of that history before the new prompt. There's still no
conversation memory — the caller (api.py) is responsible for keeping and
resending history across calls; ask() itself remains stateless between
invocations. An optional ChatTrace records each turn for later
investigation, but nothing ever reads it back into a conversation.

Prerequisites: same as the smoke tests —
  - mcp-server running (`python -m src.server`, from mcp-server/)
  - Flask backend running (`python -m src.main`, from backend/)
"""
import asyncio
import json
import re
import sys
from typing import NamedTuple

from src.chat_trace import ChatTrace
from src.llm_client import chat
from src.mcp_client import mcp_session
from src.tool_schema import mcp_tools_to_openai

MAX_TOOL_ROUNDS = 5  # guards against a model that never stops calling tools
MAX_SHOWN_PRODUCTS = 4  # product cards per reply; SYSTEM_PROMPT and show_products use it

# How much prior conversation to feed back to the model. Counted in
# individual history messages (not exchanges), so 10 = the last 5
# user/bot exchanges. Trimming is by message count, not token budget —
# a token-budget-aware version is deferred, not implemented here.
MAX_HISTORY_MESSAGES = 10

SYSTEM_PROMPT = (
    "You are the Dotmarket shopping assistant. Answer only using the tools "
    "available to you; don't invent prices, stock, or product details.\n\n"
    "- Never show raw JSON, code blocks, or tool output to the user — always "
    "answer in plain sentences, as if talking to a customer.\n"
    "- For questions about a specific product, its price, or its stock, use "
    "get_products or get_products_by_category. Use get_category_tree only "
    "for questions about what categories/sections exist — never for price, "
    "stock, or 'cheapest' questions.\n"
    "- When the user refers back to 'that one', 'it', or similar, resolve it "
    "to the last specific product actually discussed in the conversation, "
    "not the last tool call you happened to make.\n"
    "- Answer the literal question asked. 'Cheapest' means name one product "
    "and its price, not a category summary or a stock total.\n"
    "- Only name products and categories that a tool returned in this "
    "conversation. Never suggest brands or items the store doesn't sell.\n"
    "- If a search finds nothing, try the closest category before saying so, "
    "then say plainly that you couldn't find it. Run the lookup yourself "
    "instead of asking whether you should.\n"
    "- Every tool argument (search, category) must be English, but your reply "
    "must be in the language of the user's latest message (a Hebrew question "
    "gets a Hebrew answer), even though searches and results are in English. "
    "First translate to the singular English catalog word ('תפוחים' / "
    "'manzanas' -> 'apple'); never send non-English text to a tool. If an "
    "English search finds nothing, call get_category_tree and check the "
    "closest category before saying it isn't sold. If the exact item isn't "
    "sold (e.g. honey), first say plainly that the store doesn't sell it "
    "itself, then search related English terms and name and show the closest "
    "real products found. Never call a product with stock 0 available.\n"
    "- When asked for an exact price or stock figure, or when the user doubts "
    "an earlier answer, look it up again instead of repeating it from memory. "
    "If an earlier answer was wrong, say so plainly; never claim the data "
    "was updated.\n"
    "- Never include links, URLs, or images. Refer to products by name; the "
    "store shows product pages itself.\n"
    "- Whenever your answer names specific products, first call "
    "show_products once, in a single call, with the ids of all of them "
    f"(at most {MAX_SHOWN_PRODUCTS}; name only the products you show) from "
    "a lookup you made this turn. Never say you found nothing after you've "
    "named or shown products this turn. Then "
    "write only 1-2 short summary sentences; don't list, number, or describe "
    "the products one by one, because the cards already show their names, "
    "prices and descriptions. Don't state prices unless the user asked for a "
    "price or the cheapest item; then state that one price.\n"
    "- You can't place orders, change the cart, or check order status, so "
    "don't offer to. Customers add items to the cart from the product page.\n"
    "- For health questions (like acne), don't refuse and don't ask first: "
    "look up related products the store sells (for example products related "
    "to the symptom, and any food the user asked about, like soup), show "
    "them, and add one sentence suggesting a pharmacist or doctor. Don't give "
    "treatment advice.\n"
    "- Write plain text: no Markdown such as **bold**, # headings, or tables, "
    "because the chat shows it as raw characters. Use short numbered lines "
    "only for lists without cards, such as categories."
)

# Keywords that mean the user wants price/stock data, which get_category_tree
# never has. The local model (qwen2.5:7b) frequently calls get_category_tree
# first anyway and doesn't reliably self-correct afterwards, so this drives a
# deterministic nudge rather than relying on the model to catch its own
# mistake (see orchestrator's tool-call loop below).
_PRICE_OR_STOCK_KEYWORDS = (
    "price", "cost", "cheap", "expensive", "stock", "available",
    "how many", "left", "$",
)

WRONG_TOOL_REMINDER = (
    "Reminder: get_category_tree has no price or stock data. The user's "
    "question was about price, stock, or which product is cheapest — call "
    "get_products_by_category or get_products now to actually answer it."
)


def _mentions_price_or_stock(text: str) -> bool:
    """True if `text` looks like it's asking about price/stock/cheapest —
    the cases get_category_tree can never answer."""
    lowered = text.lower()
    return any(keyword in lowered for keyword in _PRICE_OR_STOCK_KEYWORDS)


# The model sometimes ignores SYSTEM_PROMPT's "plain text" rule, and the chat
# bubble shows Markdown as raw characters. These patterns catch only the
# markup seen in practice: paired **bold** / __bold__ markers (single * or _
# inside words, like snake_case, are left alone) and "# " heading markers at
# the start of a line.
_BOLD_MARKERS = re.compile(r"(\*\*|__)(.+?)\1")
_HEADING_MARKERS = re.compile(r"^[ \t]*#{1,6}[ \t]+", re.MULTILINE)


def _strip_markdown(text: str) -> str:
    """Removes **bold**, __bold__ and leading '#' heading markers from the
    model's reply, keeping the words themselves.

    Local: private helper of ask(), not used outside this module."""
    if not text:
        return text
    text = _BOLD_MARKERS.sub(r"\2", text)
    return _HEADING_MARKERS.sub("", text)


# Defined here rather than in mcp-server: it fetches nothing, it only picks
# which of the products this turn's MCP tool calls returned get shown as
# cards, so it needs this turn's tool results and nothing else.
SHOW_PRODUCTS_TOOL_NAME = "show_products"

SHOW_PRODUCTS_TOOL = {
    "type": "function",
    "function": {
        "name": SHOW_PRODUCTS_TOOL_NAME,
        "description": (
            "Show products to the customer as cards under your answer. Call it "
            "once, with the ids of every product your answer names (at most "
            f"{MAX_SHOWN_PRODUCTS}), as returned "
            "by a product lookup you made while answering this message. If they "
            "came from an earlier message, look them up again first. Don't call "
            "it when the answer is a count or total, a yes/no, or about "
            "categories."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "product_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Ids of the products to show, in display order.",
                }
            },
            "required": ["product_ids"],
        },
    },
}


class ChatAnswer(NamedTuple):
    """ask()'s result: the reply, plus the products picked via show_products."""

    reply: str
    products: list[dict]


def _products_in(result_text: str) -> list[dict]:
    """Product objects in a product tool's JSON result (a "products" list or a
    single product); none for anything else.

    Local: private helper of ask(), not used outside this module."""
    try:
        data = json.loads(result_text)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("products"), list):
        return [p for p in data["products"] if isinstance(p, dict) and "id" in p]
    return [data] if "id" in data and "price" in data else []


def _show_products(args: dict, seen: dict[int, dict], shown: list[int]) -> str:
    """Adds requested ids to `shown`, dropping any that no lookup returned this
    turn, so cards only show real catalog data. Returns the model's tool result.

    Local: private helper of ask(), not used outside this module."""
    rejected, over_limit = [], []
    for product_id in dict.fromkeys(args.get("product_ids", [])):
        if product_id not in seen:
            rejected.append(product_id)
        elif product_id in shown:
            continue
        elif len(shown) < MAX_SHOWN_PRODUCTS:
            shown.append(product_id)
        else:
            over_limit.append(product_id)
    result = f"Showing {len(shown)} product card(s): ids {shown}."
    if over_limit:
        result += (
            f" Not shown, over the limit of {MAX_SHOWN_PRODUCTS}: {over_limit}; "
            "don't name these."
        )
    if rejected:
        result += f" Not shown, no lookup returned these ids this turn: {rejected}."
    result += (
        " The cards show each product's name, price and description. Now answer "
        "in 1-2 short sentences that sum up the picks; don't list, number or "
        "describe the products."
    )
    return result


def _shown_cards(shown: list[int], seen: dict[int, dict]) -> list[dict]:
    """The product objects for the ids picked via show_products, in pick order.
    `shown` never holds more than MAX_SHOWN_PRODUCTS (see _show_products).

    Local: private helper of ask(), not used outside this module."""
    return [seen[product_id] for product_id in shown]


# Frontend message roles -> OpenAI chat roles.
_ROLE_MAP = {"user": "user", "bot": "assistant"}


def _build_seed_messages(prompt: str, history: list[dict] | None) -> list[dict]:
    """Converts the frontend's {role, text} history into OpenAI role/content
    messages, trimmed to the last MAX_HISTORY_MESSAGES turns, and appends the
    new user prompt after a system message establishing scope.

    Local: private helper of ask(), not used outside this module."""
    trimmed = (history or [])[-MAX_HISTORY_MESSAGES:]
    history_messages = [
        {"role": _ROLE_MAP.get(turn["role"], turn["role"]), "content": turn["text"]}
        for turn in trimmed
    ]
    return (
        [{"role": "system", "content": SYSTEM_PROMPT}]
        + history_messages
        + [{"role": "user", "content": prompt}]
    )


async def ask(
    prompt: str,
    history: list[dict] | None = None,
    trace: ChatTrace | None = None,
) -> ChatAnswer:
    """Sends `prompt` (plus any prior `history`) through the MCP tool loop
    and returns the model's final natural-language answer, grounded in real
    backend data, with any products it chose to show via show_products.

    `history` is a list of {role, text} turns in the frontend's vocabulary
    (role is "user" or "bot"); it's trimmed to the last
    MAX_HISTORY_MESSAGES messages and converted to OpenAI role/content
    messages before the new prompt. Empty/None history behaves exactly like
    a fresh, single-turn conversation.

    `trace`, when given, is filled in as the loop runs (see chat_trace.py).

    Loops because a single turn can contain multiple tool_calls (e.g. the
    model looking up two different products), and because after seeing
    one round of results the model may legitimately need to call another
    tool before it can answer — MAX_TOOL_ROUNDS caps that so a
    misbehaving model can't loop forever.

    Local: ai-server's entry point, called only by api.py's /chat route.
    """
    async with mcp_session() as session:
        tools = mcp_tools_to_openai((await session.list_tools()).tools) + [
            SHOW_PRODUCTS_TOOL
        ]
        messages = _build_seed_messages(prompt, history)
        seen_products: dict[int, dict] = {}
        shown_ids: list[int] = []

        for _ in range(MAX_TOOL_ROUNDS):
            response = chat(messages=messages, tools=tools)
            message = response.choices[0].message
            round_trace = (
                trace.start_round(response.model, message.content) if trace else None
            )

            if not message.tool_calls:
                return ChatAnswer(
                    _strip_markdown(message.content),
                    _shown_cards(shown_ids, seen_products),
                )

            messages.append(message.model_dump(exclude_none=True))

            wrong_tool_used = False
            for call in message.tool_calls:
                args = json.loads(call.function.arguments)
                if call.function.name == SHOW_PRODUCTS_TOOL_NAME:
                    result_text = _show_products(args, seen_products, shown_ids)
                else:
                    result = await session.call_tool(call.function.name, args)
                    result_text = "\n".join(
                        block.text if hasattr(block, "text") else str(block)
                        for block in result.content
                    )
                    for product in _products_in(result_text):
                        seen_products[product["id"]] = product
                messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": result_text}
                )
                if round_trace:
                    round_trace["toolCalls"].append(
                        {"name": call.function.name, "args": args, "result": result_text}
                    )
                if call.function.name == "get_category_tree" and _mentions_price_or_stock(
                    prompt
                ):
                    wrong_tool_used = True

            if wrong_tool_used:
                messages.append({"role": "system", "content": WRONG_TOOL_REMINDER})
                if round_trace:
                    round_trace["reminderInjected"] = True

        # Keep the cards already picked: losing them leaves the customer
        # with only the fallback line.
        return ChatAnswer(
            "(gave up after too many tool-call rounds without a final answer)",
            _shown_cards(shown_ids, seen_products),
        )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    prompt = " ".join(sys.argv[1:]) or "What products do you have under $5?"
    try:
        answer = asyncio.run(ask(prompt))
        print(answer.reply)
        print(f"Products shown: {[product['name'] for product in answer.products]}")
    except Exception as exc:
        print(f"Failed: {exc}", file=sys.stderr)
        print(
            "Is mcp-server running (python -m src.server, from mcp-server/) "
            "AND the Flask backend running (python -m src.main, from backend/)?",
            file=sys.stderr,
        )
        sys.exit(1)
