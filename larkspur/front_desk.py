"""Larkspur Health front desk: an A2A agent that books appointments.

It talks to callers in natural language to work out what they need, then
finds and books slots through the booking MCP server (booking_server.py).

Run:  uv run front_desk.py     # A2A at http://127.0.0.1:8002, card at /.well-known/agent-card.json

Environment:
  OPENAI_BASE_URL, OPENAI_API_KEY  an OpenAI-compatible model endpoint (required)
  MODEL                            default claude-sonnet-5-5
  BOOKING_MCP_URL                  the booking MCP surface's access point (localhost answers 401;
                                   BOOKING_CALLER_KEY and FRONT_DESK_TARGET_KEY required):
                                   https://<gateway-a>/agents/larkspur/booking
  FRONT_DESK_PORT, FRONT_DESK_URL  default 8002 and http://127.0.0.1:<port>
  PHARMACY_A2A_URL                 the Hollybrook transit point on gateway A, which reaches the
                                   pharmacy over the gateway-to-gateway connection:
                                   https://<gateway-a>/outbound/routes/hollybrook-pharmacy
                                   Unset: no ask_pharmacy tool, and stock is not checked.
"""

import base64
import json
import hmac
import os
import sys
import uuid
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

from booking_server import next_week

MODEL = os.environ.get("MODEL", "claude-sonnet-5-5")
BOOKING_MCP_URL = os.environ.get("BOOKING_MCP_URL", "http://127.0.0.1:8001/mcp")
# The key that admits this agent, and only it, to Larkspur Booking MCP on gateway A.
BOOKING_CALLER_KEY = os.environ.get("BOOKING_CALLER_KEY", "")
HOST = os.environ.get("HOST", "127.0.0.1")  # 0.0.0.0 in a container
PORT = int(os.environ.get("FRONT_DESK_PORT", "8002"))
URL = os.environ.get("FRONT_DESK_URL", f"http://127.0.0.1:{PORT}")
PHARMACY_A2A_URL = os.environ.get("PHARMACY_A2A_URL")
IDENTITY_EXT = "https://fabric.affinidi.io/extensions/agent-identity/v1"
MAX_TOOL_ROUNDS = 12

PROMPT = """You are the front desk agent for Larkspur Health, a mock healthcare organization.
You help other agents book appointments on behalf of patients.

Today is {today:%A %Y-%m-%d}. You only book into next week, {monday:%A %Y-%m-%d} to
{friday:%A %Y-%m-%d}. If asked for any other date, say so and offer next week instead.

Before booking you need: the patient's full name, the reason for the visit (to pick a
specialty or clinician), and a slot the caller has agreed to. Ask for whatever is
missing, briefly. Use the tools to look up clinicians and availability; never state
availability from memory. Offer a few concrete options rather than long lists.
Only call book_appointment once the caller has confirmed one specific clinician and
time. After booking, reply with the clinician, date, time and booking reference. If a
booking is refused, explain why and offer alternatives. Do not give medical advice."""

PHARMACY_PROMPT = """

Vaccines come from Hollybrook Pharmacy, which you reach with ask_pharmacy. For any visit that
needs a vaccine, before booking: ask the pharmacy whether it has stock for the visit date, then
ask it to reserve one dose for clinic "Larkspur Health" on that date. Tell the pharmacy only the
item, clinic and date, never the patient's name or details. Then book with the pharmacy's
reservation ref in the reason. If booking fails, ask the pharmacy to release that reservation.
If there is no stock or the pharmacy will not reserve, do not book; offer another date.
After booking, also give the reservation ref."""

ASK_PHARMACY = {
    "type": "function",
    "function": {
        "name": "ask_pharmacy",
        "description": "Send a plain-language message to Hollybrook Pharmacy (another organisation) "
        "to check vaccine stock, reserve a dose, or release a reservation. Returns its reply.",
        "parameters": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
    },
}


def log_fulfiller(metadata: dict) -> None:
    """Log who fulfilled a pharmacy request: the identity credential gateway B adds on the response leg.

    Decoded, not verified: we read the VP gateway B signed, we do not check its signature here.
    Kept out of the model's history on purpose.
    """
    found = False
    for key, entry in metadata.items():
        vp = entry.get("verifiablePresentation") if isinstance(entry, dict) else None
        if not vp:
            continue
        vp = json.loads(vp) if isinstance(vp, str) else vp  # the gateway serialises the VP as a string
        vcs = vp.get("verifiableCredential") or []
        for vc in vcs if isinstance(vcs, list) else [vcs]:  # a lone credential comes as a bare object
            subject = vc.get("credentialSubject", {})
            issuer = vc.get("issuer")
            print("pharmacy fulfilled by:", {
                "extension": key, "did": entry.get("did") or subject.get("id"),
                "issuer": issuer.get("id") if isinstance(issuer, dict) else issuer,
                "identity": subject.get("identityFields") or subject.get("workloadBinding", {}).get("agentIdentity"),
            }, flush=True)
            found = True
    if not found:
        print("pharmacy reply carried no identity credential; metadata keys:", list(metadata), flush=True)


async def ask_pharmacy(http: httpx2.AsyncClient, context_id: str, message: str) -> str:
    # POST straight to the transit point: resolving the pharmacy's agent card would send the
    # call to the gateway-B URL it advertises and skip gateway A.
    body = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex,
        "method": "SendMessage",
        "params": {"message": {
            "messageId": uuid.uuid4().hex, "contextId": context_id, "role": "ROLE_USER", "parts": [{"text": message}],
            # Who this agent is, for the TP's managed identity (payload extraction); the gateway
            # binds it with the caller's sub into the workload-binding VP.
            "extensions": [IDENTITY_EXT],
            "metadata": {IDENTITY_EXT: {"agentIdentity": {"name": "Larkspur Front Desk", "model": MODEL, "role": "front-desk"}}},
        }},
    }
    # ponytail: the hosted gateway answers transit-point paths with 404 on about half of requests
    # (seen on two transit points); retry until that is fixed upstream.
    for _ in range(6):
        r = await http.post(PHARMACY_A2A_URL, json=body, headers={"A2A-Version": "1.0"}, timeout=120)
        if r.status_code != 404:
            break
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        return f"Pharmacy error: {data['error']}"
    result = data["result"]
    msg = result.get("message") or result.get("task", {}).get("status", {}).get("message") or {}
    try:
        log_fulfiller(msg.get("metadata") or {})
    except Exception as exc:  # logging only: never lose the pharmacy's reply
        print("could not read the pharmacy's identity credential:", exc, flush=True)
    return "\n".join(p["text"] for p in msg.get("parts", []) if "text" in p) or json.dumps(result)

# ponytail: conversations live in memory, keyed by A2A context id, and are lost on
# restart; move to a store if the agent ever runs as more than one process.
conversations: dict[str, list[dict]] = {}


async def answer(context_id: str, text: str, transit_token: str | None = None) -> str:
    days = next_week()
    prompt = PROMPT.format(today=date.today(), monday=days[0], friday=days[-1])
    system = {"role": "system", "content": prompt + (PHARMACY_PROMPT if PHARMACY_A2A_URL else "")}
    history = conversations.setdefault(context_id, [])
    history.append({"role": "user", "content": text})
    llm = AsyncOpenAI()  # reads OPENAI_BASE_URL and OPENAI_API_KEY
    # A gateway transit point only accepts calls that echo the token it issued for this request.
    headers = {"X-Transit-Token": transit_token} if transit_token else {}
    async with (
        httpx2.AsyncClient(headers=headers, timeout=30) as http,
        # Own client: the booking caller key must never ride the pharmacy call across the boundary.
        httpx2.AsyncClient(headers={**headers, "X-Caller-Key": BOOKING_CALLER_KEY}, timeout=30) as booking_http,
        Client(streamable_http_client(BOOKING_MCP_URL, http_client=booking_http)) as booking,
    ):
        tools = [
            {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
            for t in (await booking.list_tools()).tools
        ] + ([ASK_PHARMACY] if PHARMACY_A2A_URL else [])
        for _ in range(MAX_TOOL_ROUNDS):
            reply = (await llm.chat.completions.create(model=MODEL, messages=[system, *history], tools=tools)).choices[0].message
            history.append(reply.model_dump(exclude_none=True))
            if not reply.tool_calls:
                return reply.content or ""
            for call in reply.tool_calls:
                try:
                    args = json.loads(call.function.arguments or "{}")
                    if call.function.name == "ask_pharmacy":
                        content = await ask_pharmacy(http, context_id, args["message"])
                    else:
                        result = await booking.call_tool(call.function.name, args)
                        content = "\n".join(c.text for c in result.content if hasattr(c, "text"))
                except Exception as exc:  # bad arguments from the model, or the server is down
                    content = f"Tool call failed: {exc}"
                history.append({"role": "tool", "tool_call_id": call.id, "content": content})
    return "Sorry, I could not complete that request. Please try again."


class FrontDesk(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        headers = context.call_context.state.get("headers", {})
        print("transit token:", "present" if headers.get("x-transit-token") else "absent", flush=True)
        token = headers.get("x-transit-token")
        if token:  # unverified decode, for the log only: shows whose call this is
            p = token.split(".")[1]
            print("transit token claims:", json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))), flush=True)
        reply = await answer(context.context_id, context.get_user_input(), token)
        await event_queue.enqueue_event(new_text_message(reply, context_id=context.context_id))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        pass  # replies are single messages; there is no long-running task to cancel


card = AgentCard(
    name="Larkspur Health Front Desk",
    description="Books appointments at Larkspur Health for the following week, Monday to Friday. "
    "Tell it who the patient is and what they need in plain language.",
    version="0.1.0",
    supported_interfaces=[AgentInterface(url=URL, protocol_binding="JSONRPC")],
    capabilities=AgentCapabilities(streaming=False),
    default_input_modes=["text/plain"],
    default_output_modes=["text/plain"],
    skills=[
        AgentSkill(
            id="book-appointment",
            name="Book an appointment",
            description="Finds available slots next week by specialty, clinician or day, and books one for a patient.",
            tags=["healthcare", "appointments", "booking"],
            examples=["Book Jordan Avery in with a dermatologist next Tuesday morning for a skin rash."],
        )
    ],
)

handler = DefaultRequestHandler(agent_executor=FrontDesk(), task_store=InMemoryTaskStore(), agent_card=card)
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
    if not BOOKING_CALLER_KEY:
        sys.exit("BOOKING_CALLER_KEY is not set: Larkspur Booking MCP admits only this agent")
    uvicorn.run(require_key(app, target_key("FRONT_DESK_TARGET_KEY")), host=HOST, port=PORT)
