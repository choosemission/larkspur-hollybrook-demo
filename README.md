# Larkspur and Hollybrook: AI agents working across an organisational boundary

> **Example demo code.** This repo shows one way to let an AI agent in one organisation ask an agent
> in another to do something, with each organisation controlling and recording its own side. Both
> organisations and all their data are fictional. It is for learning from, not for production: see
> [Limits](#limits).

A receptionist at **Larkspur Health**, a clinic, books a travel vaccine. Larkspur's front-desk agent
books the slot through its own booking server, and asks **Hollybrook Pharmacy**, a separate
organisation, to hold a dose. Each organisation sits behind its own
[Affinidi Agent Gateway](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/overview/), so every call crosses gateway A, gateway B, or both.

```
browser ─▶ reception ─▶ [gateway A] ─▶ front desk ─▶ [gateway A] ─▶ booking MCP
                                           │
                                           └─▶ [gateway A transit point] ═▶ [gateway B] ─▶ pharmacy ─▶ [gateway B] ─▶ stock MCP
```

[A2A](https://a2a-protocol.org) is how agents call agents; [MCP](https://modelcontextprotocol.io) is how
an agent calls its tools.

## What this shows

When an agent calls across a company line, the other side needs to know who is asking, through what,
and whether to allow it, without trusting the caller's word. Each hop answers part of that:

| Hop | What the gateway does |
|---|---|
| Receptionist → front desk | Gateway A checks the receptionist's sign-in and tells the agent who is asking |
| Agent → its own MCP server | The gateway checks the agent's own key, then adds the server's key, which the agent never holds |
| Larkspur → Hollybrook, leaving | Gateway A signs a proof that binds the request to that receptionist and agent |
| Larkspur → Hollybrook, arriving | Gateway B verifies the proof, and its policy admits only agents from Larkspur's gateway |
| Pharmacy → Larkspur, the reply | Gateway B signs which agent fulfilled the request |

Only the minimum crosses: Hollybrook gets the receptionist's opaque ID. The front desk is told to send the
item, date and clinic, and never the patient's name.

The [reception page](larkspur/reception.py) shows these steps from both gateways' audit logs, with a
paragraph a model writes from them for each answered message (ids and message text are not sent), and has
three "try to break it" buttons: call the pharmacy without Larkspur's gateway, call the booking surface
without its key, and go around the gateway to the server itself. Each should be refused.

## Terms

| Term | Meaning |
|---|---|
| [Agent Gateway](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/overview/) | A proxy in front of agents and MCP servers that checks, controls and records each call. Part of Affinidi Trust Fabric; [open source](https://github.com/affinidi-ai/agent-gateway) |
| [Surface](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/concepts/surfaces/) | The gateway's configuration for one agent or MCP server |
| [Access point](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/reference/surfaces/access-point/), target | The address callers use, and the real server behind it |
| [Transit point](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/reference/surfaces/transit-points/) | An agent's governed way out, through its own gateway, to something else |
| Transit token | A short-lived token the gateway gives the agent with each request; the agent returns it when calling out, which ties the two calls together |
| [DID](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/concepts/identity/) | An identifier whose owner can prove control of it by signing. The gateways give one to each agent |
| [Managed identity](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/reference/surfaces/identity/) | How the gateway derives its agent's DID, here from the name and role the agent states |
| [Workload binding](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/concepts/workload-binding/) | A signed proof, made per request, of which agent asked, for whom, and for what |
| [Gateway connection](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/concepts/connections/gateways/), [mediator](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/reference/gateways/mediator/) | An encrypted link between two gateways, and the relay that carries its messages |
| [Policy](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/concepts/opa-policies/) | Rules in Rego that allow or deny a call |

## What's in the repo

| Dir | Process | Port | Reached through |
|---|---|---|---|
| `larkspur/` | [`booking_server.py`](larkspur/booking_server.py): booking MCP over a synthetic schedule (next week only) | 8001 | gateway A, surface "Larkspur Booking MCP" |
| `larkspur/` | [`front_desk.py`](larkspur/front_desk.py): A2A front-desk agent | 8002 | gateway A, surface "Larkspur Front Desk" |
| `larkspur/` | [`reception.py`](larkspur/reception.py): sign-in, chat and the "Under the hood" panel | 8003 | the browser |
| `hollybrook/` | [`stock_server.py`](hollybrook/stock_server.py): stock MCP, resets to its seed each day | 8011 | gateway B, surface "Hollybrook Stock MCP" |
| `hollybrook/` | [`pharmacy_agent.py`](hollybrook/pharmacy_agent.py): A2A pharmacy agent | 8012 | gateway B, surface "Hollybrook Pharmacy" |

The two organisations are kept apart here too. Each has its own directory with its own `.env`,
[`compose.yaml`](compose.yaml), image, network and ngrok agent, and the containers share no network. The
networks only show the boundary. **The keys enforce it:** on one machine a container can still reach the
other organisation's port through the host, and gets 401 without the key. Every server except the
reception refuses any request without the key its gateway injects (`X-API-Key`); only `GET /healthz` is open.

One exception, for the demo's sake: the reception holds a read-only audit token from Hollybrook, so it
can show both logs.

## Run it yourself

**You need access to two Agent Gateways.** The code alone won't start a working demo, and there is no
click-by-click gateway guide here yet: step 4 is a list of settings.

You also need:
- Docker with a recent Compose (it must support `include`), `jq` and `openssl`
- [ngrok](https://ngrok.com/docs/getting-started/) with an account that allows two agents at once, two tunnels each, so the
  gateways can reach your machine
- the [`fabric` CLI](https://github.com/affinidi-ai/affinidi-trust-fabric-cli)
- an OpenAI-compatible model endpoint and key; set `MODEL` to a name your endpoint knows
- an OIDC provider, or an [Agent Lab](https://agentlab.choosemission.com/) account (below)
- [uv](https://docs.astral.sh/uv/), only for the [checks](#checks)

The **Agent Lab** is MISSION's practice environment for securing agents that work across company lines.
Sign-in uses its identity provider unless you [set your own](#sign-in).

1. **Get two gateways and connect them.** [Quickstart](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/get-started/), then
   [connect two gateways](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/how-to-guides/connections/connect-gateways/). Sign the CLI in to each:
   `fabric agent-gateway login -c <name> --host <gateway host>`. A is Larkspur's, B is Hollybrook's.
2. **Make the keys and fill in both `.env` files.** Copy each `.env.example`
   ([Larkspur](larkspur/.env.example), [Hollybrook](hollybrook/.env.example)) to `.env` beside it. Make
   each `*_KEY` except the model's with `openssl rand -hex 32`, and
   [create the audit tokens](#audit-tokens). The `*_URL` values are your gateways' addresses plus the
   routes in step 4, so you can write them now. Leave `BOOKING_SERVER_URL` empty.
3. **Start the servers and tunnels.**

   ```sh
   docker compose up -d --build --wait          # five services, healthy
   # your own ngrok config holds your authtoken; this finds it
   NGROK="$(ngrok config check | sed 's/^Valid configuration file at //')"
   ngrok start booking frontdesk --config "$NGROK" --config larkspur/ngrok.yml --log stdout > /dev/null &
   ngrok start stock pharmacy --config "$NGROK" --config hollybrook/ngrok.yml --log stdout > /dev/null &
   sleep 5                                      # let the tunnels come up
   curl -s localhost:4041/api/tunnels localhost:4042/api/tunnels | jq -r '.tunnels[] | .name + " " + .public_url'
   ```
4. **Set up the surfaces** as in [What the gateways need](#what-the-gateways-need), with the tunnel URLs
   as targets. Do gateway B first: A's transit point needs B's surface id.
5. **Check the back doors and finish the settings.**

   ```sh
   FABRIC_A=<name of A> FABRIC_B=<name of B> ./point-surfaces.sh
   ```

   [`point-surfaces.sh`](point-surfaces.sh) points the four surfaces at the current tunnels, checks that
   each server refuses a caller without its key, and sets `BOOKING_SERVER_URL`. Run it again whenever ngrok
   gives you new URLs. `BACK DOOR OPEN` means a server answered something other than 401: 200 is a server
   with no key check, and 404 or 502 usually means its tunnel or container is down. Fix that and rerun.
6. **Open http://localhost:8003**, sign in, book a flu jab, and try the break-it buttons.

Don't keep a `.env` in the repo root: compose would let it override both organisations' files.
To run one organisation alone: `cd larkspur && docker compose up -d --build --wait` (same for
`hollybrook`). It starts as its own compose project, with its own data volume.

Data lives in two named volumes (`schedule.json`, `stock.json`). The schedule rolls over each week
and stock reseeds each day; `docker compose down -v` resets both now.

## What the gateways need

Settings as they are named in the gateway's [surface reference](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/reference/surfaces/surface-reference/): an inventory of a working setup, with your own names in `<angle brackets>`. Larkspur uses gateway A,
Hollybrook gateway B. Make every key with `openssl rand -hex 32`; the value in a gateway secret
(type ApiKey) is the same as in that organisation's `.env`.

Use the four surface names exactly as written: `point-surfaces.sh` and the reception's panel look them up.

### Sign-in

An OIDC client for the reception: public (no client secret), authorization code with PKCE (S256),
redirect URI `<RECEPTION_BASE_URL>/callback`, post-logout URI `<RECEPTION_BASE_URL>/`. Its access
tokens must carry the audience `larkspur-front-desk` (Keycloak: an audience mapper on the client's
own dedicated scope) and a `sub`. Set `OIDC_ISSUER` and `OIDC_CLIENT_ID` in `larkspur/.env`.

Gateway A verifies those tokens with a JWT verification strategy: your issuer and its JWKS URL. The
Agent Lab's client `larkspur-reception` already exists and allows `http://localhost:8003/callback`; its issuer is
`https://idp.agentlab.choosemission.com/realms/mission-agent-lab`, with JWKS at that URL plus
`/protocol/openid-connect/certs`.

### The connection between them

[Connect A and B](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/how-to-guides/connections/connect-gateways/), using a mediator both can reach. On B, expose only the surface
"Hollybrook Pharmacy" to Larkspur's connection.

### Gateway A (Larkspur)

| | Larkspur Front Desk | Larkspur Booking MCP |
|---|---|---|
| Protocol, route | A2A, `/agents/larkspur/front-desk` | MCP, `/agents/larkspur/booking` |
| Listen address | `https://<gateway-a>` | `https://<gateway-a>` |
| Public | no | no |
| Caller auth | JWT bearer: strategy for your IdP (issuer + JWKS), audience `larkspur-front-desk` | API key in `X-Caller-Key`, secret = `BOOKING_CALLER_KEY` |
| Target | front desk's URL, request timeout 180 s | booking server's URL + `/mcp` |
| Target auth (reject on failure) | `X-API-Key`, secret = `FRONT_DESK_TARGET_KEY` | `X-API-Key`, secret = `BOOKING_TARGET_KEY` |
| Issuer | "Larkspur Health" | none |
| Inbound identity | from JWT claim `sub`, namespaced by `iss` | none |
| Target policy | none | `audit-allow` (below) |

Larkspur Front Desk also has a transit point, its way out to Hollybrook:

| Setting | Value |
|---|---|
| Alias, protocol | `hollybrook-pharmacy`, A2A |
| Listener | `https://<gateway-a>` + `/outbound/routes/hollybrook-pharmacy` (set both, or nothing is served) |
| Target | `fabric://<A's connection id for B>/<B's Hollybrook Pharmacy surface id>` |
| Transit token | required; surface token mode `embedded` |
| Managed identity | payload extraction from `agentIdentity`, fields `name` and `role`. Without one, workload binding does nothing |
| Workload binding | on, bind the request, caller from the transit token, caller fields `[sub]`, no credential chaining |

### Gateway B (Hollybrook)

| | Hollybrook Pharmacy | Hollybrook Stock MCP |
|---|---|---|
| Protocol, route | A2A, `/agents/hollybrook/pharmacy` | MCP, `/agents/hollybrook/stock` |
| Listen address | `https://<gateway-b>` | `https://<gateway-b>` |
| Public | yes: no caller credential is asked for, and the policy refuses everyone but Larkspur's agents | no |
| Caller auth | none | API key in `X-Caller-Key`, secret = `STOCK_CALLER_KEY` |
| Target | pharmacy's URL | stock server's URL + `/mcp` |
| Target auth (reject on failure) | `X-API-Key`, secret = `PHARMACY_TARGET_KEY` | `X-API-Key`, secret = `STOCK_TARGET_KEY` |
| Issuer | "Hollybrook Pharmacy" | none |
| Response-leg identity (`protected`) | payload extraction, fields `name` and `role` | none |
| Target policy | `larkspur-only` (below) | `audit-allow` (below) |

### Policies

`audit-allow`, on each gateway's MCP surface. Caller auth has already run; the policy makes the
gateway audit each call. Its id must end in `audit-allow`, which the reception's panel looks for.

```rego
package surface.policy

default allow := true
```

`larkspur-only`, on Hollybrook Pharmacy. To find `larkspur_gateway`, send one request from Larkspur: gateway B's
audit log records a denial whose reason shows the caller as `source_id`.

```rego
package surface.policy

import rego.v1

larkspur_gateway := "<the DID of Larkspur's connection, as gateway B sees it>"
larkspur_agent_did_host := ":<gateway-a>:"

default allow := false

from_larkspur_gateway if {
	input.gateway.direction == "inbound"
	input.gateway.source_id == larkspur_gateway
}

verified_larkspur_agent if {
	input.agent.did_verified == true
	startswith(input.agent.did, "did:webvh:")
	contains(input.agent.did, larkspur_agent_did_host)
}

allow if {
	from_larkspur_gateway
	verified_larkspur_agent
}

deny_reason := sprintf("not Larkspur's gateway (gateway=%s)", [json.marshal(object.get(input, "gateway", null))]) if {
	not from_larkspur_gateway
}

deny_reason := sprintf("not a verified Larkspur agent (agent=%s)", [json.marshal(object.get(input, "agent", null))]) if {
	from_larkspur_gateway
	not verified_larkspur_agent
}
```

### Audit tokens

On each gateway, a [personal access token](https://docs.affinidi.com/products/affinidi-trust-fabric/agent-gateway/reference/authentication/access-tokens/) with the scope `audit.view` only. Both go in
`larkspur/.env` (`AUDIT_A_TOKEN`, `AUDIT_B_TOKEN`). They expire: the panel stops loading when they do.

### Known quirks

- A hosted gateway may answer a transit point with an empty 404 before it answers 200. The front desk retries.
- A surface created with the CLI needs its listen address set to the gateway's own URL.

## Environment

Every variable is in `larkspur/.env.example` or `hollybrook/.env.example`, with a comment. In short:

| Variables | What |
|---|---|
| `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `MODEL` | any OpenAI-compatible model endpoint; each organisation sets its own |
| `*_URL` | the gateway surface URLs each process calls |
| `BOOKING_SERVER_URL` | Larkspur only: the booking server's own URL, for the back-door button. `point-surfaces.sh` sets it on your machine; set it yourself anywhere else |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `RECEPTION_BASE_URL` | Larkspur only, optional: sign-in and the reception's own address |
| `*_TARGET_KEY` | the key each gateway injects for its target; the server refuses requests without it |
| `BOOKING_CALLER_KEY`, `STOCK_CALLER_KEY` | the key that admits only that agent to its MCP surface |
| `AUDIT_A_*`, `AUDIT_B_*` | Larkspur only: gateway base URLs and `audit.view`-only tokens for the reception's panel |

## Checks

```sh
(cd larkspur && uv run booking_server.py --check && uv run reception.py --check)
(cd hollybrook && uv run stock_server.py --check)
```

## Limits

This is example code, kept small to be read. Before reusing it, know that:
- the keys between gateway and server are static, and anyone holding one can bypass the gateway
- an agent's name and role are what it says they are; the proof shows which gateway signed for it
- the front desk reads the pharmacy's reply credential but does not verify its signature
- sign-in sessions are in memory, there is no rate limit, and everyone shares one schedule and one stock
- a hold that fails to release stays held until the next daily reset

## On the Agent Lab

For whoever deploys the Lab; skip it otherwise. The Lab builds this repo at a pinned commit, one service
per process, with its own wiring (not in this repo) and serves it behind Caddy:

| Path | Service |
|---|---|
| `/larkspur/` | reception (`RECEPTION_BASE_URL=https://<site>/larkspur`) |
| `/larkspur/front-desk`, `/larkspur/booking-mcp` | front desk, booking MCP |
| `/hollybrook/pharmacy`, `/hollybrook/stock-mcp` | pharmacy, stock MCP |

Then point the surfaces at those paths:

```sh
./point-surfaces.sh https://<site>/larkspur/booking-mcp https://<site>/larkspur/front-desk \
                    https://<site>/hollybrook/stock-mcp https://<site>/hollybrook/pharmacy
```

## License

[Apache 2.0](LICENSE)
