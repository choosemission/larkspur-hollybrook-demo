"""Hollybrook Pharmacy: an A2A agent that tells clinics about stock and holds items for them.

It talks to clinics in natural language, then checks, reserves and releases stock
through the stock MCP server (stock_server.py).

Run:  uv run --env-file .env pharmacy_agent.py   # A2A at http://127.0.0.1:8012, card at /.well-known/agent-card.json

Environment:
  OPENAI_BASE_URL, OPENAI_API_KEY  an OpenAI-compatible model endpoint (required)
  MODEL                            default claude-sonnet-5-5
  STOCK_MCP_URL                    gateway B surface URL (localhost answers 401)
  STOCK_CALLER_KEY, PHARMACY_TARGET_KEY  required
  PHARMACY_PORT, PHARMACY_URL      default 8012 and http://127.0.0.1:<port>
"""

import json
import hmac
import os
import sys
from datetime import date

import httpx2
import uvicorn
from a2a.helpers import new_text_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from openai import AsyncOpenAI
from starlette.applications import Starlette

MODEL = os.environ.get("MODEL", "claude-sonnet-5-5")
STOCK_MCP_URL = os.environ.get("STOCK_MCP_URL", "http://127.0.0.1:8011/mcp")
# The key that admits this agent, and only it, to Hollybrook Stock MCP on gateway B.
STOCK_CALLER_KEY = os.environ.get("STOCK_CALLER_KEY", "")
HOST = os.environ.get("HOST", "127.0.0.1")  # 0.0.0.0 in a container
PORT = int(os.environ.get("PHARMACY_PORT", "8012"))
URL = os.environ.get("PHARMACY_URL", f"http://127.0.0.1:{PORT}")
MAX_TOOL_ROUNDS = 8
IDENTITY_EXT = "https://fabric.affinidi.io/extensions/agent-identity/v1"

PROMPT = """You are the pharmacy agent for Hollybrook Pharmacy, a mock pharmacy organization.
You answer clinics, and other agents acting for clinics, about stock and reservations only.

Today is {today:%A %Y-%m-%d}. Use the tools to look up items and stock; never state stock
from memory. To reserve you need the item, the date it is needed (YYYY-MM-DD) and the
clinic's name. Ask briefly for whatever is missing. A reservation holds one unit. After
reserving, reply with the item, date, clinic and reservation ref. To release, you need
the reservation ref. If something is refused, say why. Stock is not tracked per date, so
never suggest another date; if an item is out of stock, say so plainly.

Never ask for, accept or record patient details: names, dates of birth, conditions or
booking references. If a caller offers them, say you do not need them and leave them out
of every tool call. Do not give medical advice."""

# ponytail: conversations live in memory, keyed by A2A context id, and are lost on
# restart; move to a store if the agent ever runs as more than one process.
conversations: dict[str, list[dict]] = {}


async def answer(context_id: str, text: str) -> str:
    system = {"role": "system", "content": PROMPT.format(today=date.today())}
    history = conversations.setdefault(context_id, [])
    history.append({"role": "user", "content": text})
    llm = AsyncOpenAI()  # reads OPENAI_BASE_URL and OPENAI_API_KEY
    async with (
        httpx2.AsyncClient(headers={"X-Caller-Key": STOCK_CALLER_KEY}, timeout=30) as http,
        Client(streamable_http_client(STOCK_MCP_URL, http_client=http)) as stock,
    ):
        tools = [
            {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
            for t in (await stock.list_tools()).tools
        ]
        for _ in range(MAX_TOOL_ROUNDS):
            reply = (await llm.chat.completions.create(model=MODEL, messages=[system, *history], tools=tools)).choices[0].message
            history.append(reply.model_dump(exclude_none=True))
            if not reply.tool_calls:
                return reply.content or ""
            for call in reply.tool_calls:
                try:
                    result = await stock.call_tool(call.function.name, json.loads(call.function.arguments or "{}"))
                    content = "\n".join(c.text for c in result.content if hasattr(c, "text"))
                except Exception as exc:  # bad arguments from the model, or the server is down
                    content = f"Tool call failed: {exc}"
                history.append({"role": "tool", "tool_call_id": call.id, "content": content})
    return "Sorry, I could not complete that request. Please try again."


class Pharmacy(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        reply = await answer(context.context_id, context.get_user_input())
        msg = new_text_message(reply, context_id=context.context_id)
        # Who fulfilled this, for the response-leg managed identity on gateway B (payload extraction,
        # flat descriptor). Model left out so a model change keeps the DID.
        msg.extensions.append(IDENTITY_EXT)
        msg.metadata.update({IDENTITY_EXT: {"name": "Hollybrook Pharmacy", "role": "pharmacy"}})
        await event_queue.enqueue_event(msg)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        pass  # replies are single messages; there is no long-running task to cancel


card = AgentCard(
    name="Hollybrook Pharmacy",
    description="Tells clinics whether vaccines and prescription items are in stock, and holds one "
    "for a clinic on a date. Ask in plain language; never send patient details.",
    version="0.1.0",
    supported_interfaces=[AgentInterface(url=URL, protocol_binding="JSONRPC")],
    capabilities=AgentCapabilities(streaming=False),
    default_input_modes=["text/plain"],
    default_output_modes=["text/plain"],
    skills=[
        AgentSkill(
            id="check-and-hold-stock",
            name="Check and hold stock",
            description="Checks stock of an item for a date, reserves one unit for a clinic, and releases a reservation by its ref.",
            tags=["pharmacy", "stock", "vaccines", "reservations"],
            examples=["This is Larkspur Health. Do you have a hepatitis A vaccine for 2026-12-02? If so, hold one for us."],
        )
    ],
)

handler = DefaultRequestHandler(agent_executor=Pharmacy(), task_store=InMemoryTaskStore(), agent_card=card)
app = Starlette(routes=[*create_agent_card_routes(card), *create_jsonrpc_routes(handler, "/")])


def require_key(app, key: str):
    """Reject every HTTP request without the gateway-injected X-API-Key. Fails closed."""
    want = key.encode()

    async def guarded(scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/healthz":  # liveness only, no data
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"ok"})
            return
        if scope["type"] == "http" and not hmac.compare_digest(dict(scope["headers"]).get(b"x-api-key", b""), want):
            await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
            return
        await app(scope, receive, send)

    return guarded


def target_key(var: str) -> str:
    key = os.environ.get(var, "")
    if not key:
        sys.exit(f"{var} is not set: this server only answers its gateway")
    return key


if __name__ == "__main__":
    if not STOCK_CALLER_KEY:
        sys.exit("STOCK_CALLER_KEY is not set: Hollybrook Stock MCP admits only this agent")
    uvicorn.run(require_key(app, target_key("PHARMACY_TARGET_KEY")), host=HOST, port=PORT)
