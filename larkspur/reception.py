"""Larkspur reception: a receptionist signs in and chats with the front desk through gateway A.

The AgentLab IdP stands in for Larkspur's own IdP. Sign-in is OIDC authorization code + PKCE
with the public client larkspur-reception; the access token stays on this server and is sent to
the front desk as a bearer token, so gateway A sees which receptionist is asking.

Run:  uv run --env-file .env reception.py        # http://localhost:8003
      uv run reception.py --check                # self-check, no network

Environment:
  OIDC_ISSUER      default https://idp.agentlab.choosemission.com/realms/mission-agent-lab
  OIDC_CLIENT_ID   default larkspur-reception
  FRONT_DESK_URL, HOLLYBROOK_URL, BOOKING_MCP_URL  gateway surface URLs (required)
  BOOKING_SERVER_URL  the booking server's own URL, for the back-door break-it (point-surfaces.sh sets it)
  RECEPTION_PORT   default 8003
  RECEPTION_BASE_URL  default http://localhost:<port>; the IdP redirect URI is <base>/callback
  AUDIT_A_URL/TOKEN, AUDIT_B_URL/TOKEN  gateway URLs + audit.view-only tokens (the "Under the hood" panel)
"""

import asyncio
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

ISSUER = os.environ.get("OIDC_ISSUER", "https://idp.agentlab.choosemission.com/realms/mission-agent-lab").rstrip("/")
CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "larkspur-reception")
FRONT_DESK_URL = os.environ.get("FRONT_DESK_URL", "")
PORT = int(os.environ.get("RECEPTION_PORT", "8003"))
HOST = os.environ.get("HOST", "127.0.0.1")  # 0.0.0.0 in a container
# Public URL of this page; behind a path prefix (the Lab's /larkspur) the page uses relative links.
BASE = os.environ.get("RECEPTION_BASE_URL", f"http://localhost:{PORT}").rstrip("/")
REDIRECT_URI = f"{BASE}/callback"
COOKIE = "reception_session"

# ponytail: sessions live in memory in one process, keyed by a random cookie id; a restart signs
# everyone out. Move to a store if this is ever hosted for many participants.
sessions: dict[str, dict] = {}


def claims(token: str) -> dict:
    """The JWT payload, unverified: for display only. Gateway A does the verifying."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def session(request: Request) -> dict | None:
    return sessions.get(request.cookies.get(COOKIE, ""))


def signed_in(request: Request) -> dict | None:
    s = session(request)
    if s and s.get("token") and claims(s["token"]).get("exp", 0) > time.time() + 10:
        return s
    return None


async def login(request: Request):
    sid = secrets.token_urlsafe(32)
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    sessions[sid] = {"state": state, "verifier": verifier}
    query = urlencode({
        "client_id": CLIENT_ID, "response_type": "code", "scope": "openid", "redirect_uri": REDIRECT_URI,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })
    response = RedirectResponse(f"{ISSUER}/protocol/openid-connect/auth?{query}")
    response.set_cookie(COOKIE, sid, httponly=True, samesite="lax", secure=BASE.startswith("https:"))
    return response


async def callback(request: Request):
    s = session(request)
    if not s or not s.get("state") or request.query_params.get("state") != s["state"]:
        return PlainTextResponse("Sign-in state mismatch. Start again at /login.", status_code=400)
    if "error" in request.query_params:
        return PlainTextResponse(f"Sign-in failed: {request.query_params['error']}", status_code=400)
    async with httpx2.AsyncClient(timeout=20) as http:
        r = await http.post(f"{ISSUER}/protocol/openid-connect/token", data={
            "grant_type": "authorization_code", "code": request.query_params.get("code", ""),
            "redirect_uri": REDIRECT_URI, "client_id": CLIENT_ID, "code_verifier": s["verifier"],
        })
    if r.status_code != 200:
        return PlainTextResponse(f"Token exchange failed: {r.status_code} {r.text[:300]}", status_code=400)
    s.clear()
    s.update(token=r.json()["access_token"], context_id=uuid.uuid4().hex)
    return RedirectResponse(f"{BASE}/")


async def logout(request: Request):
    sessions.pop(request.cookies.get(COOKIE, ""), None)
    response = RedirectResponse(f"{ISSUER}/protocol/openid-connect/logout?" + urlencode(
        {"client_id": CLIENT_ID, "post_logout_redirect_uri": f"{BASE}/"}))
    response.delete_cookie(COOKIE)
    return response


async def whoami(request: Request):
    s = signed_in(request)
    if not s:
        return JSONResponse({"signed_in": False}, status_code=401)
    c = claims(s["token"])
    return JSONResponse({k: c.get(k) for k in ("sub", "aud", "azp", "iss", "exp", "preferred_username")})


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- Under the hood: both gateways' audit logs, read with audit.view-only tokens (never sent to the page)

GATEWAYS = {
    "A": {"org": "Larkspur", "url": os.environ.get("AUDIT_A_URL", "").rstrip("/"), "token": os.environ.get("AUDIT_A_TOKEN", "")},
    "B": {"org": "Hollybrook", "url": os.environ.get("AUDIT_B_URL", "").rstrip("/"), "token": os.environ.get("AUDIT_B_TOKEN", "")},
}
MCP_CHANNELS = {"A": "Larkspur Booking MCP", "B": "Hollybrook Stock MCP"}
NOISE = {"identity_binding_failed"}  # logged on every A call with no agent-identity extension; not a failure


async def audit(gw: str, **params) -> list[dict]:
    g = GATEWAYS[gw]
    if not g["token"]:
        return []
    async with httpx2.AsyncClient(timeout=20) as http:
        r = await http.get(f"{g['url']}/api/v1/audit", params={"limit": 100, **params},
                           headers={"Authorization": f"Bearer {g['token']}"})
    r.raise_for_status()
    return [dict(e, gateway=gw) for e in r.json().get("events", [])]


def category(e: dict) -> str:
    ev = e.get("event")
    return next(iter(ev)) if isinstance(ev, dict) else str(ev)


def short(did: str | None) -> str:
    return f"{did[:22]}…{did[-8:]}" if did and len(did) > 34 else (did or "none")


def narrate(e: dict) -> dict:
    """One audit event as a step a participant can read: which org, what the gateway did, ok or refused."""
    cat, ev, caller = category(e), e.get("event"), e.get("caller") or {}
    detail, channel = e.get("detail"), e.get("channel_name", "")
    org = GATEWAYS[e["gateway"]]["org"]
    ok, title, text = True, cat, ""
    if cat == "vp_injected" and detail == "request_path":
        title = f"{channel}: your sign-in checked"
        text = (f"The gateway verified your token ({caller.get('auth_method')}, sub {caller.get('sub')}, issuer "
                f"{caller.get('iss')}) and handed the agent a signed proof of who is asking.")
    elif cat == "vp_injected" and detail == "transit_point":
        title = "Leaving Larkspur through the transit point"
        text = (f"The request is bound to receptionist {caller.get('sub')} and sent over the G2G connection "
                f"to {e.get('target_endpoint')}. Signed by the transit point's identity {short(e.get('agent_did'))}.")
    elif cat == "vp_injected" and detail == "request_path_fabric_received":
        title = f"{channel}: arrived over G2G, identity verified"
        text = (f"Hollybrook's gateway verified the proof: on behalf of {caller.get('sub')}, issued by "
                f"{short(caller.get('iss'))} (Larkspur's gateway), from agent {short(e.get('agent_did'))}.")
    elif cat == "policy_decision":
        p = ev["policy_decision"]
        ok = p.get("decision") == "allow"
        if channel in MCP_CHANNELS.values() and p.get("policy_definition_id", "").endswith("audit-allow"):
            title = f"{channel}: request admitted"
            text = "The caller's own API key was checked; the gateway added the server's key and forwarded it."
        else:
            title = f"{channel}: policy “{p.get('policy_name')}” → {p.get('decision')}"
            text = (f"Caller {short(p.get('caller_did'))}, flow {p.get('flow')}."
                    + (f" Reason: {p['deny_reason'].split(' (gateway=')[0]}" if p.get("deny_reason") else ""))
    elif cat == "auth_failed":
        a = ev["auth_failed"]
        ok, title = False, f"{channel}: refused at the door"
        text = f"{a.get('reason')} ({a.get('scheme')}). The request never reached the server."
    return {"time": e.get("timestamp", "")[11:23], "org": org, "ok": ok, "title": title, "text": text,
            "raw": {k: v for k, v in e.items() if k != "gateway"}}


def steps(events: list[dict]) -> list[dict]:
    seen, out = set(), []
    for e in sorted(events, key=lambda e: e.get("timestamp", "")):
        if category(e) in NOISE or e.get("event_id") in seen:
            continue
        seen.add(e.get("event_id"))
        step = narrate(e)
        prev = out[-1] if out else None
        if prev and prev["title"] == step["title"] and step["title"].endswith("request admitted"):
            prev["count"] = prev.get("count", 1) + 1  # an MCP tool call is several requests (initialize, list, call)
            continue
        out.append(step)
    for st in out:
        n = st.pop("count", 1)
        if st["title"].endswith("request admitted"):
            st["title"] = st["title"].replace("request admitted", f"{n} request{'s' if n != 1 else ''} admitted")
            st["text"] = ("The agent's MCP client: opening a session takes 2 requests (initialize, list tools), then "
                          "one per tool call. Each was checked against the agent's own key and the gateway added the "
                          "server's key. The audit records the request, not which tool it called.")
    return out


async def turn_events(trace: str | None, sub: str, since: str, until: str) -> list[dict]:
    """A turn = its Front Desk trace on both gateways + MCP calls on either gateway inside the turn's window.
    ponytail: MCP calls have their own trace and no caller identity, so concurrent participants' MCP calls
    can land in each other's window; upgrade = Front Desk logs its MCP calls against the turn."""
    if not trace:  # no trace header: take A's newest Front Desk request from this receptionist in the window
        for e in await audit("A", filter=sub):
            if since <= e.get("timestamp", "") <= until and e.get("detail") == "request_path":
                trace = e.get("trace_id")
                break
    found = []
    for gw in GATEWAYS:
        if trace:
            found += await audit(gw, filter=trace)
        found += [e for e in await audit(gw, filter=MCP_CHANNELS[gw]) if since <= e.get("timestamp", "") <= until]
    return found


async def trace_view(request: Request):
    s = signed_in(request)
    if not s:
        return JSONResponse({"error": "signed out"}, status_code=401)
    turn = s.get("turns", {}).get(request.query_params.get("turn", ""))
    if not turn:
        return JSONResponse({"error": "unknown turn"}, status_code=404)
    sub = claims(s["token"]).get("sub", "")
    try:
        events = await turn_events(turn["trace_id"], sub, turn["since"], turn["until"])
    except httpx2.HTTPError as e:
        return JSONResponse({"error": f"audit read failed: {e}"}, status_code=502)
    return JSONResponse({"steps": [dict(x, text=x["text"].replace(sub, f"{sub} (you)")) if sub else x for x in steps(events)]})


async def send(request: Request):
    s = signed_in(request)
    if not s:
        return JSONResponse({"error": "signed out", "login": "/login"}, status_code=401)
    text = (await request.json()).get("text", "").strip()
    if not text:
        return JSONResponse({"error": "empty message"}, status_code=400)
    body = {
        "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "SendMessage",
        "params": {"message": {"messageId": uuid.uuid4().hex, "contextId": s["context_id"], "role": "ROLE_USER", "parts": [{"text": text}]}},
    }
    since = now()
    async with httpx2.AsyncClient(timeout=200) as http:  # the front desk's own timeout is 180 s
        r = await http.post(FRONT_DESK_URL, json=body, headers={"A2A-Version": "1.0", "Authorization": f"Bearer {s['token']}"})
    turn = {"trace_id": r.headers.get("x-gateway-trace-id"), "since": since, "until": now()}
    turn_id = uuid.uuid4().hex
    s.setdefault("turns", {})[turn_id] = turn
    turn = {"turn": turn_id, "trace_id": turn["trace_id"]}
    if r.status_code != 200:
        return JSONResponse({"error": f"front desk answered {r.status_code}: {r.text[:300]}", **turn}, status_code=502)
    data = r.json()
    if "error" in data:
        return JSONResponse({"error": str(data["error"]), **turn}, status_code=502)
    result = data["result"]
    msg = result.get("message") or result.get("task", {}).get("status", {}).get("message") or {}
    reply = "\n".join(p["text"] for p in msg.get("parts", []) if "text" in p) or json.dumps(result)
    return JSONResponse({"reply": reply, **turn})


# --- Try to break it: each attack runs from this server, then shows the refusal and the gateway's record of it

HOLLYBROOK_URL = os.environ.get("HOLLYBROOK_URL", "")
BOOKING_MCP_URL = os.environ.get("BOOKING_MCP_URL", "")
REQUIRED = ("FRONT_DESK_URL", "HOLLYBROOK_URL", "BOOKING_MCP_URL")


def backdoor_url() -> str:
    """The booking server's own URL, behind the gateway (its ngrok tunnel, or its Lab path)."""
    return os.environ["BOOKING_SERVER_URL"]


ATTACKS = {
    "hollybrook": {
        "label": "Call Hollybrook's pharmacy directly, skipping Larkspur's gateway",
        "gateway": "B", "channel": "Hollybrook Pharmacy", "expect": "policy_decision",
        "request": lambda: ("POST", HOLLYBROOK_URL, {"A2A-Version": "1.0"}, {
            "jsonrpc": "2.0", "id": "1", "method": "SendMessage",
            "params": {"message": {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "parts": [{"text": "Hold one hep A for me."}]}}}),
        "none": "",
    },
    "nokey": {
        "label": "Call Larkspur's Booking MCP without its caller key",
        "gateway": "A", "channel": "Larkspur Booking MCP", "expect": "auth_failed",
        "request": lambda: ("POST", BOOKING_MCP_URL, {"Accept": "application/json, text/event-stream"},
                            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
        "none": "",
    },
    "backdoor": {
        "label": "Call the booking server's own URL, going around the gateway",
        "gateway": None, "channel": None,
        "request": lambda: ("POST", backdoor_url(), {"Accept": "application/json, text/event-stream"},
                            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
        "none": "No gateway saw this call: the server refused it itself, because only its gateway holds the server's key.",
    },
}


async def attack(request: Request):
    if not signed_in(request):
        return JSONResponse({"error": "signed out"}, status_code=401)
    a = ATTACKS.get(request.path_params["kind"])
    if not a:
        return JSONResponse({"error": "unknown attack"}, status_code=404)
    since = now()
    try:
        method, url, headers, body = a["request"]()
        async with httpx2.AsyncClient(timeout=30) as http:
            r = await http.request(method, url, json=body, headers=headers)
        status, answer = r.status_code, r.text[:300]
    except (httpx2.HTTPError, StopIteration, KeyError) as e:
        return JSONResponse({"error": f"attack could not run: {e!r}"}, status_code=502)
    found = []
    if a["gateway"]:
        for _ in range(4):  # the audit write can trail the response by a moment
            await asyncio.sleep(1)
            found = [e for e in await audit(a["gateway"], filter=a["channel"])
                     if e.get("timestamp", "") >= since and category(e) == a["expect"] and not narrate(dict(e, gateway=a["gateway"]))["ok"]]
            if found:
                break
    return JSONResponse({"label": a["label"], "status": status, "answer": answer, "steps": steps(found),
                         "note": a["none"] or ("" if found else "The gateway refused it but wrote no audit event for it.")})


# The Lab's own strip along the bottom edge and the "fictional" line above it, as on Fernhill Bank's pages
# (affinidi-lab, servers/fernhill): same CSS, so change both. No recipe link until there is a recipe.
LAB = "https://agentlab.choosemission.com"
FOOT = f"""<footer class="foot"><div class="in">Larkspur Health and Hollybrook Pharmacy are fictional, practice organisations in the Agent Lab. No real visit is booked and no real dose is held.</div></footer>
<div class="lab"><span>A practice service in the Agent Lab</span><a href="{LAB}/">Agent Lab home</a></div>
</body></html>"""
STYLE = """<style>
:root{color-scheme:light;--bg:#f3f4fa;--paper:#fff;--fg:#23263a;--muted:#5d6178;--line:#d9dcea;--card:#f6f7fc;--brand:#4548a8;--brand-2:#363991;--on-brand:#fff;--tint:#e9eaf8;--me:#4548a8;--ok:#1e7b3a;--bad:#b00020;--a:#4548a8;--b:#0b6e63;--g2g:#a85f00}
@media (prefers-color-scheme: dark){:root{color-scheme:dark;--bg:#14151f;--paper:#1c1e2b;--fg:#e7e8f2;--muted:#a3a7bd;--line:#363a50;--card:#232636;--brand:#a9adf5;--brand-2:#c0c3fa;--on-brand:#14151f;--tint:#2a2d48;--me:#a9adf5;--ok:#6fcf8e;--bad:#ff7a8a;--a:#a9adf5;--b:#5cc9b8;--g2g:#f0a040}}
*{box-sizing:border-box}a{color:var(--brand)}
body{font:15px/1.55 "Avenir Next",Avenir,"Segoe UI",system-ui,sans-serif;margin:0;min-height:100vh;display:flex;flex-direction:column;background:var(--bg);color:var(--fg)}
.in{width:100%;max-width:84rem;margin:0 auto;padding:0 20px}
:focus-visible{outline:2px solid var(--brand);outline-offset:2px}
.site{background:var(--paper);border-top:4px solid var(--brand);border-bottom:1px solid var(--line)}
.site .in{display:flex;align-items:center;justify-content:space-between;gap:8px 20px;flex-wrap:wrap;min-height:68px;padding-top:10px;padding-bottom:10px}
.brand{display:flex;align-items:center;gap:12px;color:var(--brand)}.brand svg{width:36px;height:36px;flex:none}
.word{font-size:21px;font-weight:600;line-height:1.1;letter-spacing:-.01em;color:var(--fg)}
.word small{display:block;font-size:12px;font-weight:500;letter-spacing:.02em;color:var(--muted);margin-top:3px}
.who{font-size:14px;color:var(--muted)}.who b{color:var(--fg);font-weight:600}.who a{margin-left:12px}
h1{font-size:28px;line-height:1.2;font-weight:600;letter-spacing:-.015em;margin:0 0 6px;text-wrap:balance}h2{font-size:18px;font-weight:600;margin:0 0 6px}
.page{flex:1 0 auto;padding-top:28px;padding-bottom:40px}
.lead{margin:0 0 4px;max-width:44rem}
code{font:.92em ui-monospace,Menlo,monospace;overflow-wrap:anywhere}
.muted{color:var(--muted);font-size:13px}.err{color:var(--bad)}
.panel,.wire{background:var(--paper);border:1px solid var(--line);border-radius:12px;padding:20px}
button,.btn{display:inline-block;padding:9px 16px;font:inherit;border:1px solid var(--line);border-radius:8px;background:var(--paper);color:var(--fg);cursor:pointer;text-decoration:none}
button:hover{border-color:var(--brand)}button:disabled{opacity:.5;cursor:default}
.primary{background:var(--brand);border-color:var(--brand);color:var(--on-brand);font-weight:600}.primary:hover{background:var(--brand-2)}
.foot{border-top:1px solid var(--line);color:var(--muted);font-size:13px}.foot .in{padding-top:20px;padding-bottom:20px}
.lab{background:#0a0b12;color:#b9bfcc;font:13px/1.5 "IBM Plex Mono",ui-monospace,Menlo,monospace;padding:12px 16px;display:flex;flex-wrap:wrap;justify-content:center;gap:6px 20px}.lab a{color:#8fb0ff}
"""
HEAD = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>__TITLE__</title>
""" + STYLE
BRAND = """<div class="brand"><svg viewBox="0 0 36 36" aria-hidden="true"><g fill="currentColor"><ellipse id="pt" cx="18" cy="9" rx="5.2" ry="8"/><use href="#pt" transform="rotate(72 18 18)"/><use href="#pt" transform="rotate(144 18 18)"/><use href="#pt" transform="rotate(216 18 18)"/><use href="#pt" transform="rotate(288 18 18)"/></g><circle cx="18" cy="18" r="4" fill="var(--paper)"/></svg>
<span class="word">Larkspur Health<small>Reception</small></span></div>"""

SIGNED_OUT = HEAD.replace("__TITLE__", "Larkspur Health · Staff sign-in") + """
.page{display:grid;place-items:center}.door{width:100%;max-width:27rem;padding:32px}.door .btn{display:block;text-align:center;margin:20px 0 12px}
</style></head><body>
<header class="site"><div class="in">""" + BRAND + """</div></header>
<main class="in page"><div class="panel door">
<h1>Staff sign-in</h1>
<p class="lead">Book patients in with our clinicians, and reserve vaccines with Hollybrook Pharmacy.</p>
<a class="btn primary" href="login">Sign in</a>
<p class="muted">You sign in with your Agent Lab account.</p>
</div></main>
""" + FOOT

PAGE = HEAD.replace("__TITLE__", "Larkspur Health · Reception") + """
main{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);gap:20px;align-items:start;margin:20px 0}
@media (max-width:52rem){main{grid-template-columns:minmax(0,1fr)}}
#log{display:flex;flex-direction:column;gap:10px;border:1px solid var(--line);border-radius:10px;padding:16px;min-height:18rem;max-height:max(18rem,42vh);overflow-y:auto;white-space:pre-wrap;overflow-wrap:anywhere;background:var(--card)}
#log:empty::before{content:'Your conversation appears here.';color:var(--muted);margin:auto}
#log p{margin:0;max-width:88%}
#log .me,#log .desk{padding:10px 14px;border-radius:14px}
#log .me{align-self:flex-end;background:var(--brand);color:var(--on-brand);border-bottom-right-radius:4px}#log .desk{align-self:flex-start;background:var(--paper);border:1px solid var(--line);border-bottom-left-radius:4px}
.me[title]{cursor:pointer}#log .me.sel{box-shadow:0 0 0 2px var(--card),0 0 0 4px var(--brand)}
#f{display:flex;gap:8px;margin-top:12px}input{flex:1;min-width:0;padding:9px 12px;font:inherit;background:var(--paper);color:var(--fg);border:1px solid #868ba3;border-radius:8px}
.turn{border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:12px;overflow-wrap:anywhere}.turn>p{margin:0 0 8px}
ol{list-style:none;margin:0;padding:0}li{border-left:4px solid var(--line);padding:8px 12px;margin:8px 0;background:var(--card);border-radius:0 8px 8px 0;overflow-wrap:anywhere}
li.Larkspur{border-left-color:var(--a)}li.Hollybrook{border-left-color:var(--b)}
.org{font-size:12px;font-weight:600;letter-spacing:.02em}.Larkspur .org{color:var(--a)}.Hollybrook .org{color:var(--b)}
.mark{font-weight:700}.yes{color:var(--ok)}.no{color:var(--bad)}.t{font-weight:600}
details summary{cursor:pointer;color:var(--muted);font-size:12px}pre{font-size:11px;overflow:auto;max-height:16rem;background:var(--paper);padding:8px;border-radius:6px}
.wire summary{font-size:18px;font-weight:600;color:var(--fg)}.wire figure{margin:12px 0 0}.wire svg{width:100%;height:auto;color:var(--fg);display:block}
.wire .box{fill:var(--paper);stroke:currentColor;stroke-width:1.2}.wire .la{stroke:var(--a);stroke-width:2}.wire .hb{stroke:var(--b);stroke-width:2}
.wire .band{fill:var(--card);stroke:var(--line)}.wire .boundary{stroke:var(--muted);stroke-dasharray:6 5}
.wire .org{font-size:15px;font-weight:700}.wire .la-t{fill:var(--a)}.wire .hb-t{fill:var(--b)}
.wire .ti{font-size:13px;font-weight:600;fill:currentColor}.wire .su{font-size:11px;fill:var(--muted)}.wire .k{font-size:10px;letter-spacing:.05em;fill:var(--muted)}
.wire .arr{stroke:currentColor;stroke-width:1.4}.wire .arr.no{stroke:var(--bad);stroke-dasharray:4 4}.wire .no-t{font-size:11px;fill:var(--bad)}
.wire .g2g{stroke:var(--g2g);stroke-width:4}.wire .g2gfill{fill:var(--g2g)}.wire .g2g-t{font-size:12px;font-weight:700;fill:var(--g2g)}
.wire .badge circle{fill:var(--paper);stroke:currentColor}.wire .badge text{font-size:11px;font-weight:700;fill:currentColor}
.wire figcaption{font-size:14px;max-width:60rem}.wire .hops{margin:4px 0;padding-left:1.4rem;list-style:decimal}.wire .hops li{border:0;background:none;padding:2px 0;margin:0}
.examples,.attacks{display:flex;flex-direction:column;gap:8px;margin:10px 0 14px}.examples button,.attacks button{text-align:left}
.ex{background:var(--tint);border-color:transparent}
.sub{border-top:1px solid var(--line);margin-top:20px;padding-top:18px}
</style></head><body>
<header class="site"><div class="in">""" + BRAND + """<span class="who">Signed in as <b>__WHO__</b><a href="logout">Sign out</a></span></div></header>
<div class="in page">
<h1>Book a visit</h1>
<p class="lead">Ask the front desk to book a patient in. It reserves any vaccine with Hollybrook Pharmacy.</p>
<p class="muted">Receptionist ID <code>__SUB__</code>: your Lab account's <code>sub</code>, the identity both gateways see and pass across.</p>
<main>
<section class="panel"><h2>Front desk chat</h2>
<p class="muted">You are Larkspur Health's receptionist. Click an example to send it:</p>
<div class="examples">
<button type="button" class="ex">Book a flu vaccine with Dr. Erik Lindqvist next week.</button>
<button type="button" class="ex">Book a yellow fever vaccine with Dr. Erik Lindqvist next week.</button>
</div>
<div id="log" role="log" aria-label="Conversation" tabindex="0"></div>
<form id="f"><label for="t" hidden>Message</label><input id="t" autocomplete="off" placeholder="Or type your own…" required><button class="primary">Send</button></form>
</section>
<section class="panel"><h2>Under the hood</h2>
<p class="muted">What Larkspur's and Hollybrook's gateways recorded for your latest message, from their audit logs. Click an earlier message of yours to see its trail.</p>
<div id="hood"><p class="muted">Send a message to see the calls it made.</p></div>
<h2 class="sub">Try to break it</h2>
<div class="attacks" id="attacks">__ATTACKS__</div>
<div id="broken"></div>
</section></main>
<details class="wire" open><summary>How it's wired</summary>
<figure>
<svg viewBox="0 0 1000 400" role="img" aria-label="Two organisations, each with its own Agent Gateway. The receptionist reaches Larkspur's Front Desk agent through an access point; the Front Desk reaches its Booking MCP server through another, and reaches Hollybrook through a transit point and the gateway-to-gateway connection. Hollybrook's gateway verifies the request and its policy before the Pharmacy agent sees it, and the Pharmacy agent reaches its Stock MCP server through its own access point. Servers refuse any call that skips their gateway.">
<defs>
<marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="currentColor"/></marker>
<marker id="ahg" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="3.2" markerHeight="3.2" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" class="g2gfill"/></marker>
</defs>
<text x="40" y="30" class="org la-t">Larkspur Health</text>
<text x="535" y="30" class="org hb-t">Hollybrook Pharmacy</text>
<line x1="500" y1="12" x2="500" y2="392" class="boundary"/>
<rect x="30" y="145" width="450" height="140" rx="10" class="band"/>
<rect x="520" y="145" width="450" height="140" rx="10" class="band"/>
<text x="44" y="276" class="su">Larkspur's Agent Gateway (A)</text>
<text x="956" y="276" class="su" text-anchor="end">Hollybrook's Agent Gateway (B)</text>
<!-- Larkspur processes -->
<rect x="40" y="50" width="130" height="60" rx="8" class="box la"/><text x="105" y="75" class="ti" text-anchor="middle">Receptionist</text><text x="105" y="93" class="su" text-anchor="middle">this page · Lab sign-in</text>
<rect x="190" y="50" width="130" height="60" rx="8" class="box la"/><text x="255" y="75" class="ti" text-anchor="middle">Front Desk agent</text><text x="255" y="93" class="su" text-anchor="middle">A2A · books visits</text>
<rect x="190" y="330" width="130" height="55" rx="8" class="box la"/><text x="255" y="353" class="ti" text-anchor="middle">Booking server</text><text x="255" y="371" class="su" text-anchor="middle">MCP · schedule</text>
<text x="330" y="362" class="no-t">✗ direct call: 401</text>
<!-- Larkspur gateway entries -->
<rect x="40" y="158" width="130" height="80" rx="6" class="box"/><text x="105" y="177" class="k" text-anchor="middle">ACCESS POINT · A2A</text><text x="105" y="198" class="ti" text-anchor="middle">Front Desk</text><text x="105" y="217" class="su" text-anchor="middle">checks sign-in</text>
<rect x="190" y="158" width="130" height="80" rx="6" class="box"/><text x="255" y="177" class="k" text-anchor="middle">ACCESS POINT · MCP</text><text x="255" y="198" class="ti" text-anchor="middle">Booking MCP</text><text x="255" y="217" class="su" text-anchor="middle">checks caller key</text>
<rect x="340" y="158" width="130" height="80" rx="6" class="box"/><text x="405" y="177" class="k" text-anchor="middle">TRANSIT POINT</text><text x="405" y="198" class="ti" text-anchor="middle">→ Hollybrook</text><text x="405" y="217" class="su" text-anchor="middle">binds receptionist</text>
<!-- Hollybrook processes -->
<rect x="705" y="50" width="130" height="60" rx="8" class="box hb"/><text x="770" y="75" class="ti" text-anchor="middle">Pharmacy agent</text><text x="770" y="93" class="su" text-anchor="middle">A2A · holds stock</text>
<rect x="705" y="330" width="130" height="55" rx="8" class="box hb"/><text x="770" y="353" class="ti" text-anchor="middle">Stock server</text><text x="770" y="371" class="su" text-anchor="middle">MCP · stock</text>
<text x="845" y="362" class="no-t">✗ direct call: 401</text>
<!-- Hollybrook gateway entries -->
<rect x="535" y="158" width="150" height="80" rx="6" class="box"/><text x="610" y="177" class="k" text-anchor="middle">ACCESS POINT · A2A</text><text x="610" y="198" class="ti" text-anchor="middle">Hollybrook Pharmacy</text><text x="610" y="217" class="su" text-anchor="middle">verifies proof</text><text x="610" y="231" class="su" text-anchor="middle">policy: Larkspur only</text>
<rect x="705" y="158" width="130" height="80" rx="6" class="box"/><text x="770" y="177" class="k" text-anchor="middle">ACCESS POINT · MCP</text><text x="770" y="198" class="ti" text-anchor="middle">Stock MCP</text><text x="770" y="217" class="su" text-anchor="middle">checks caller key</text>
<!-- request arrows -->
<line x1="105" y1="110" x2="105" y2="156" class="arr" marker-end="url(#ah)"/>
<line x1="150" y1="158" x2="205" y2="112" class="arr" marker-end="url(#ah)"/>
<line x1="255" y1="110" x2="255" y2="156" class="arr" marker-end="url(#ah)"/>
<line x1="255" y1="238" x2="255" y2="328" class="arr" marker-end="url(#ah)"/>
<line x1="305" y1="110" x2="360" y2="156" class="arr" marker-end="url(#ah)"/>
<line x1="470" y1="198" x2="533" y2="198" class="g2g" marker-end="url(#ahg)"/>
<text x="502" y="188" class="g2g-t" text-anchor="middle">G2G</text>
<line x1="660" y1="158" x2="715" y2="112" class="arr" marker-end="url(#ah)"/>
<line x1="770" y1="110" x2="770" y2="156" class="arr" marker-end="url(#ah)"/>
<line x1="770" y1="238" x2="770" y2="328" class="arr" marker-end="url(#ah)"/>
<line x1="610" y1="330" x2="610" y2="240" class="arr no" marker-end="url(#ah)"/><text x="610" y="350" class="no-t" text-anchor="middle">✗ anyone else: 403</text>
<text x="263" y="300" class="su">server key added</text><text x="778" y="300" class="su">server key added</text>
<!-- hop numbers -->
<g class="badge"><circle cx="105" cy="133" r="9"/><text x="105" y="137" text-anchor="middle">1</text></g>
<g class="badge"><circle cx="178" cy="135" r="9"/><text x="178" y="139" text-anchor="middle">2</text></g>
<g class="badge"><circle cx="255" cy="133" r="9"/><text x="255" y="137" text-anchor="middle">3</text></g>
<g class="badge"><circle cx="333" cy="133" r="9"/><text x="333" y="137" text-anchor="middle">4</text></g>
<g class="badge"><circle cx="502" cy="216" r="9"/><text x="502" y="220" text-anchor="middle">5</text></g>
<g class="badge"><circle cx="688" cy="135" r="9"/><text x="688" y="139" text-anchor="middle">6</text></g>
<g class="badge"><circle cx="770" cy="133" r="9"/><text x="770" y="137" text-anchor="middle">7</text></g>
</svg>
<figcaption>
<p>Each organisation runs its own Agent Gateway. Every agent and MCP server sits behind one as a <b>surface</b>: an <b>access point</b> is the way in, a <b>transit point</b> is an agent's way out to another organisation. Arrows are requests; replies come back the same way.</p>
<ol class="hops">
<li>You chat. Your Lab sign-in token goes with every message.</li>
<li>Larkspur's gateway verifies the token and tells the Front Desk agent who is asking.</li>
<li>The Front Desk finds and books slots on its Booking MCP server. The gateway checks the agent's own key and adds the server's key.</li>
<li>For a vaccine, the Front Desk asks the pharmacy through its transit point, which binds the request to you.</li>
<li>The request crosses to Hollybrook over the gateway-to-gateway (G2G) connection, carrying a proof of who you are, signed by Larkspur's gateway.</li>
<li>Hollybrook's gateway verifies that proof and its policy (Larkspur agents only) before the Pharmacy agent sees the request.</li>
<li>The Pharmacy agent checks and holds stock on its Stock MCP server, again through its own gateway.</li>
</ol>
<p class="muted">No server answers anyone but its gateway, and Hollybrook answers no one but Larkspur's gateway: the red ✗ marks are what “Try to break it” tests.</p>
</figcaption></figure></details>
</div>
<script>
const $=id=>document.getElementById(id),log=$('log'),f=$('f'),t=$('t'),hood=$('hood'),broken=$('broken');
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e}
function add(cls,text){const p=log.appendChild(el('p',cls,text));log.scrollTop=log.scrollHeight;return p}
function renderSteps(list,steps){
 for(const s of steps){const li=el('li',s.org);
  const head=el('div');head.append(el('span','mark '+(s.ok?'yes':'no'),s.ok?'✓ ':'✗ '),el('span','org',s.org+' gateway · '+s.time+'  '),el('span','t',s.title+(s.count?' ×'+s.count:'')));
  const d=el('details');d.append(el('summary',null,'raw audit event'),el('pre',null,JSON.stringify(s.raw,null,2)));
  li.append(head,el('div',null,s.text),d);list.appendChild(li)}}
async function loadTurn(box,turn,tries){
 const r=await fetch('trace?turn='+turn.turn),d=await r.json();box.querySelector('ol')?.remove();box.querySelector('.empty')?.remove();
 if(d.error){box.appendChild(el('p','err',d.error));return}
 const ol=el('ol');renderSteps(ol,d.steps);box.appendChild(ol);
 if(!d.steps.length)box.appendChild(el('p','muted empty','No gateway events yet.'));
 if(tries>0)setTimeout(()=>loadTurn(box,turn,tries-1),2500)}  // audit writes can trail the reply
function show(me,box){hood.replaceChildren(box);log.querySelectorAll('.me').forEach(p=>p.classList.toggle('sel',p===me))}
f.onsubmit=async e=>{e.preventDefault();const text=t.value;t.value='';const me=add('me','You: '+text);
 const wait=add('muted','Front desk is working…');f.querySelector('button').disabled=true;
 try{const r=await fetch('send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})});
  const d=await r.json();if(r.status===401){location='login';return}
  wait.remove();add(d.error?'err':'desk',d.error?('Error: '+d.error):('Front desk: '+d.reply));
  const box=el('div','turn');box.append(el('p',null,'“'+text+'”'),el('p','muted','gateway trace '+(d.trace_id||'not returned (found from the audit log)')));
  show(me,box);me.title='Show this message in Under the hood';me.onclick=()=>show(me,box);if(d.turn)loadTurn(box,d,1)}
 catch(err){wait.remove();add('err','Error: '+err)}finally{f.querySelector('button').disabled=false;t.focus()}};
document.querySelectorAll('.ex').forEach(b=>b.onclick=()=>{if(f.querySelector('button').disabled)return;t.value=b.textContent;f.requestSubmit()});
$('attacks').onclick=async e=>{const b=e.target.closest('button');if(!b)return;b.disabled=true;
 const box=el('div','turn');box.append(el('p',null,b.textContent),el('p','muted','running…'));broken.replaceChildren(box);
 try{const r=await fetch('break/'+b.dataset.kind,{method:'POST'}),d=await r.json();box.querySelector('.muted').remove();
  if(d.error){box.appendChild(el('p','err',d.error));return}
  box.appendChild(el('p',null,'Answer: HTTP '+d.status+' '+d.answer));const ol=el('ol');renderSteps(ol,d.steps);box.appendChild(ol);
  if(d.note)box.appendChild(el('p','muted',d.note))}
 catch(err){box.appendChild(el('p','err',''+err))}finally{b.disabled=false}};
</script>
""" + FOOT


async def home(request: Request):
    s = signed_in(request)
    if not s:
        return HTMLResponse(SIGNED_OUT)
    # A page load shows an empty chat, so start a conversation the agent has no memory of either.
    # ponytail: one conversation per sign-in, so loading a second tab also resets the first's.
    s["context_id"] = uuid.uuid4().hex
    c = claims(s["token"])
    who = c.get("preferred_username") or c.get("sub", "signed in")
    buttons = "".join(f'<button data-kind="{k}">{a["label"]}</button>' for k, a in ATTACKS.items())
    sub = str(c.get("sub", "")).replace("<", "&lt;")
    return HTMLResponse(PAGE.replace("__WHO__", str(who).replace("<", "&lt;")).replace("__SUB__", sub).replace("__ATTACKS__", buttons))


app = Starlette(routes=[
    Route("/", home), Route("/login", login), Route("/callback", callback), Route("/logout", logout),
    Route("/whoami", whoami), Route("/send", send, methods=["POST"]), Route("/trace", trace_view),
    Route("/break/{kind}", attack, methods=["POST"]),
    Route("/healthz", lambda request: PlainTextResponse("ok")),
])


def check() -> None:
    verifier, challenge = pkce_pair()
    assert challenge == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert "=" not in challenge and 43 <= len(verifier) <= 128
    body = base64.urlsafe_b64encode(json.dumps({"sub": "abc", "exp": 1}).encode()).rstrip(b"=").decode()
    assert claims(f"x.{body}.y") == {"sub": "abc", "exp": 1}
    ev = [
        {"gateway": "B", "event_id": "2", "timestamp": "2026-11-27T10:46:59.2Z", "channel_name": "Hollybrook Pharmacy",
         "event": {"policy_decision": {"decision": "deny", "policy_name": "Larkspur agents only", "deny_reason": "not Larkspur's gateway"}}},
        {"gateway": "A", "event_id": "1", "timestamp": "2026-11-27T10:46:53.5Z", "channel_name": "Larkspur Front Desk",
         "event": "vp_injected", "detail": "request_path", "caller": {"auth_method": "jwt_bearer", "sub": "abc"}},
        {"gateway": "A", "event_id": "3", "timestamp": "2026-11-27T10:46:53.4Z", "event": {"identity_binding_failed": {}}},
        {"gateway": "A", "event_id": "1", "timestamp": "2026-11-27T10:46:53.5Z", "event": "vp_injected"},
    ]
    s = steps(ev)
    assert [x["org"] for x in s] == ["Larkspur", "Hollybrook"], s  # sorted, noise and duplicates dropped
    assert s[0]["ok"] and "sub abc" in s[0]["text"] and not s[1]["ok"] and "not Larkspur" in s[1]["text"]
    mcp = {"channel_name": "Larkspur Booking MCP", "event": {"policy_decision": {"decision": "allow", "policy_definition_id": "larkspur-audit-allow"}}}
    assert [x["title"] for x in steps([dict(mcp, gateway="A", event_id=str(i), timestamp=f"T{i}") for i in range(4)])] == ["Larkspur Booking MCP: 4 requests admitted"]
    print("check ok")


if __name__ == "__main__":
    if "--check" in sys.argv:
        check()
    else:
        if missing := [v for v in REQUIRED if not os.environ.get(v)]:
            sys.exit(f"Set {', '.join(missing)} (see .env.example)")
        uvicorn.run(app, host=HOST, port=PORT)
