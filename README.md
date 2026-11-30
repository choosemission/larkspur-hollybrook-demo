# Healthcare–pharmacy demo: two organisations, two gateways

A receptionist at **Larkspur Health** (a mock clinic) books a travel vaccine. Larkspur's front-desk
agent books the slot through its own booking MCP server and asks **Hollybrook Pharmacy** (another
organisation) to hold a dose. Each organisation sits behind its own Affinidi Trust Fabric agent
gateway, so every call crosses gateway A, gateway B, or both. The reception page shows each step
from both gateways' audit logs, plus three "try to break it" buttons.

```
browser ─▶ reception ─▶ [gateway A] ─▶ front desk ─▶ [gateway A] ─▶ booking MCP
                                           │
                                           └─▶ [gateway A transit point] ═▶ [gateway B] ─▶ pharmacy ─▶ [gateway B] ─▶ stock MCP
```

The repo keeps the two organisations apart the same way. Each has its own directory with its own
`.env`, `compose.yaml`, image, network and ngrok agent. The containers share no network, so a Larkspur
container can't find a Hollybrook one by name. The networks show the boundary; the keys enforce it: on one
machine a container can still reach the other's port through the host, and gets 401 without the key.
One exception is for the demo's sake: the reception holds a read-only audit token from Hollybrook, to
show both logs.

| Dir | Process | Port | Reached through |
|---|---|---|---|
| `larkspur/` | `booking_server.py`: booking MCP over a synthetic schedule (next week only) | 8001 | gateway A, surface "Larkspur Booking MCP" |
| `larkspur/` | `front_desk.py`: A2A front-desk agent | 8002 | gateway A, surface "Larkspur Front Desk" |
| `larkspur/` | `reception.py`: sign-in, chat and the "Under the hood" panel | 8003 | the browser |
| `hollybrook/` | `stock_server.py`: stock MCP, resets to its seed each day | 8011 | gateway B, surface "Hollybrook Stock MCP" |
| `hollybrook/` | `pharmacy_agent.py`: A2A pharmacy agent | 8012 | gateway B, surface "Hollybrook Pharmacy" |

Each server except the reception refuses any request without the key its gateway injects
(`X-API-Key`), so the gateway is the only way in. `GET /healthz` is the one unauthenticated path.

**Running it needs two Agent Gateways already set up, plus an OIDC sign-in client.** The code
alone won't start a working demo. [What the gateways need](#what-the-gateways-need) lists every
setting; there is no step-by-step walkthrough yet.

## Run it standalone

Needs: Docker, [ngrok](https://ngrok.com), the `fabric` CLI signed in to both gateways, `jq`, and
two gateways
set up as in [What the gateways need](#what-the-gateways-need).

```sh
cp larkspur/.env.example larkspur/.env       # fill in every value
cp hollybrook/.env.example hollybrook/.env   # fill in every value
docker compose up -d --build --wait        # five services, healthy
NGROK="$(ngrok config check | sed 's/^Valid configuration file at //')"
ngrok start booking frontdesk --config "$NGROK" --config larkspur/ngrok.yml --log stdout > /dev/null &
ngrok start stock pharmacy --config "$NGROK" --config hollybrook/ngrok.yml --log stdout > /dev/null &
./point-surfaces.sh                        # repoint the 4 surfaces at the tunnels, check "back doors closed"
open http://localhost:8003                 # sign in, book a flu jab, try the break-it buttons
```

`point-surfaces.sh` also writes the booking server's tunnel URL into `larkspur/.env` as `BOOKING_SERVER_URL`
and restarts the reception, which needs that URL for the back-door break-it. Run it again whenever
ngrok gives you new URLs. Set `FABRIC_A` / `FABRIC_B` to the `fabric` CLI contexts for the two
gateways (defaults: the current context and `hollybrook`).

Sign-in uses the Agent Lab IdP with the public client `larkspur-reception`, whose redirect URI is
`http://localhost:8003/callback`. To use your own IdP, see [Sign-in](#sign-in).

Don't keep a `.env` in the repo root: compose would let it override both organisations' files.
To run one organisation alone: `cd larkspur && docker compose up -d --build --wait` (same for
`hollybrook`). It starts as its own compose project, with its own data volume.

Data lives in two named volumes (`schedule.json`, `stock.json`). The schedule rolls over each week
and stock reseeds each day; `docker compose down -v` resets both now.

## Run it on the Agent Lab

The Lab builds this repo at a pinned commit, one service per process, and serves it behind Caddy:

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

The Lab-side wiring (compose services, Caddy routes, secrets) lives in the Lab's own repo.

## What the gateways need

An inventory of a working setup, with your own names in `<angle brackets>`. Larkspur uses gateway A,
Hollybrook gateway B. Make every key with `openssl rand -hex 32`; the value in a gateway secret
(type ApiKey) is the same as in that organisation's `.env`.

Use the four surface names exactly as written: `point-surfaces.sh` and the reception's panel look them up.

### Sign-in

An OIDC client for the reception: public (no client secret), authorization code with PKCE (S256),
redirect URI `<RECEPTION_BASE_URL>/callback`, post-logout URI `<RECEPTION_BASE_URL>/`. Its access
tokens must carry the audience `larkspur-front-desk` (Keycloak: an audience mapper on the client's
own dedicated scope) and a `sub`. Set `OIDC_ISSUER` and `OIDC_CLIENT_ID` in `larkspur/.env`.

### The connection between them

Connect A and B (connection points, a mediator both gateways use). On B, expose only the surface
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
| Public | yes (the policy decides who gets in) | no |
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

`larkspur-only`, on Hollybrook Pharmacy:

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

On each gateway, a personal access token with the scope `audit.view` only. Both go in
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
| `*_TARGET_KEY` | the key each gateway injects for its target; the server refuses requests without it |
| `BOOKING_CALLER_KEY`, `STOCK_CALLER_KEY` | the key that admits only that agent to its MCP surface |
| `AUDIT_A_*`, `AUDIT_B_*` | Larkspur only: gateway base URLs and `audit.view`-only tokens for the reception's panel |

## Checks

```sh
cd larkspur && uv run booking_server.py --check && uv run reception.py --check
cd hollybrook && uv run stock_server.py --check
```
