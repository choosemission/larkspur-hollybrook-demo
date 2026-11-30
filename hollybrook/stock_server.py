"""Hollybrook Pharmacy stock MCP server over synthetic stock.

Run:    uv run stock_server.py           # streamable HTTP at http://127.0.0.1:8011/mcp
Check:  uv run stock_server.py --check

Stock lives in stock.json: a quantity per item and the reservations held against it.
It reseeds from ITEMS on the first load of each day.
A reservation carries item, date and clinic only, never patient details.
"""

import json
import hmac
import os
import sys
import threading
import uuid
from datetime import date
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

ITEMS = {
    "hep-a": {"name": "Hepatitis A vaccine", "kind": "travel vaccine", "quantity": 6},
    "typhoid": {"name": "Typhoid vaccine", "kind": "travel vaccine", "quantity": 4},
    "yellow-fever": {"name": "Yellow fever vaccine", "kind": "travel vaccine", "quantity": 0},
    "flu": {"name": "Seasonal flu vaccine", "kind": "vaccine", "quantity": 20},
    "amoxicillin": {"name": "Amoxicillin 500mg capsules (21)", "kind": "prescription", "quantity": 12},
    "salbutamol": {"name": "Salbutamol 100mcg inhaler", "kind": "prescription", "quantity": 0},
}
DATA = Path(os.environ.get("HOLLYBROOK_STOCK") or Path(__file__).with_name("stock.json"))
LOCK = threading.Lock()
HOST = os.environ.get("HOST", "127.0.0.1")  # 0.0.0.0 in a container


def load() -> dict:
    """Stock resets to ITEMS once a day, so a shared demo never stays sold out."""
    today = date.today().isoformat()
    if DATA.exists():
        stock = json.loads(DATA.read_text())
        if stock.get("seeded") == today:
            return stock
    save({"seeded": today, "items": ITEMS, "reservations": {}})
    return json.loads(DATA.read_text())  # a copy, so ITEMS stays the pristine seed


def save(stock: dict) -> None:
    DATA.write_text(json.dumps(stock, indent=1))


def _item(stock: dict, item_id: str) -> dict:
    if item_id not in stock["items"]:
        raise ToolError(f"Unknown item_id {item_id!r}. Use list_items to find one.")
    return stock["items"][item_id]


def _date(day: str) -> str:
    try:
        d = date.fromisoformat(day)
    except ValueError:
        raise ToolError(f"date {day!r} is not a date like 2026-12-02.") from None
    if d < date.today():
        raise ToolError(f"{day} is in the past.")
    return d.isoformat()


mcp = MCPServer("hollybrook-stock", instructions="Stock and reservations at Hollybrook Pharmacy.")


@mcp.tool()
def list_items(query: str | None = None) -> list[dict]:
    """List stocked items with their id, name, kind and quantity. `query` filters by name or kind."""
    with LOCK:
        items = load()["items"]
    q = (query or "").lower()
    return [{"item_id": i, **it} for i, it in items.items() if q in f"{i} {it['name']} {it['kind']}".lower()]


@mcp.tool()
def check_stock(item_id: str, date: str) -> dict:
    """Check whether an item can be reserved for a date (YYYY-MM-DD)."""
    day = _date(date)
    with LOCK:
        item = _item(load(), item_id)
    return {"item_id": item_id, "name": item["name"], "date": day, "quantity": item["quantity"], "in_stock": item["quantity"] > 0}


@mcp.tool()
def reserve_item(item_id: str, date: str, clinic: str) -> dict:
    """Hold one unit of an item for a clinic on a date (YYYY-MM-DD). Returns a reservation_ref.

    Takes no patient details. Fails if the item is unknown or out of stock.
    """
    day = _date(date)
    if not clinic.strip():
        raise ToolError("clinic is required.")
    with LOCK:
        stock = load()
        item = _item(stock, item_id)
        if item["quantity"] < 1:
            raise ToolError(f"{item['name']} is out of stock.")
        item["quantity"] -= 1
        ref = "HB-" + uuid.uuid4().hex[:8]
        stock["reservations"][ref] = {"item_id": item_id, "date": day, "clinic": clinic.strip(), "status": "held"}
        save(stock)
    return {"reservation_ref": ref, "name": item["name"], **stock["reservations"][ref]}


@mcp.tool()
def release_reservation(reservation_ref: str) -> dict:
    """Release a held reservation and return its unit to stock."""
    with LOCK:
        stock = load()
        res = stock["reservations"].get(reservation_ref)
        if res is None:
            raise ToolError(f"Unknown reservation_ref {reservation_ref!r}.")
        if res["status"] != "held":
            raise ToolError(f"{reservation_ref} is already {res['status']}.")
        res["status"] = "released"
        stock["items"][res["item_id"]]["quantity"] += 1
        save(stock)
    return {"reservation_ref": reservation_ref, **res}


def check() -> None:
    import tempfile

    global DATA
    with tempfile.TemporaryDirectory() as tmp:
        DATA = Path(tmp) / "stock.json"
        day = date.today().isoformat()
        assert {i["item_id"] for i in list_items("travel")} == {"hep-a", "typhoid", "yellow-fever"}
        before = check_stock("hep-a", day)["quantity"]

        ref = reserve_item("hep-a", day, "Larkspur Health")["reservation_ref"]
        stock = json.loads(DATA.read_text())
        assert stock["items"]["hep-a"]["quantity"] == before - 1
        assert stock["reservations"][ref] == {"item_id": "hep-a", "date": day, "clinic": "Larkspur Health", "status": "held"}

        release_reservation(ref)
        stock = json.loads(DATA.read_text())
        assert stock["items"]["hep-a"]["quantity"] == before
        assert stock["reservations"][ref]["status"] == "released"

        refusals = [
            lambda: reserve_item("yellow-fever", day, "Larkspur Health"),  # out of stock
            lambda: reserve_item("hep-b", day, "Larkspur Health"),  # unknown item
            lambda: reserve_item("hep-a", "2020-01-01", "Larkspur Health"),  # past
            lambda: reserve_item("hep-a", "soon", "Larkspur Health"),  # not a date
            lambda: release_reservation(ref),  # already released
            lambda: release_reservation("HB-nope"),  # unknown ref
        ]
        for i, bad in enumerate(refusals):
            try:
                bad()
            except ToolError:
                continue
            raise AssertionError(f"refusal {i} should have raised")

        reserve_item("hep-a", day, "Larkspur Health")
        stale = json.loads(DATA.read_text()) | {"seeded": "2020-01-01"}
        save(stale)
        assert load()["items"]["hep-a"]["quantity"] == ITEMS["hep-a"]["quantity"] and not load()["reservations"]
    print("ok")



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


def check_guard() -> None:
    import asyncio

    async def ok(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    def status(headers, kind="http", path="/mcp"):
        sent = []

        async def send(m):
            sent.append(m)

        asyncio.run(require_key(ok, "k")({"type": kind, "headers": headers, "path": path}, None, send))
        return sent[0]["status"] if sent else None

    assert status([]) == 401
    assert status([(b"x-api-key", b"wrong")]) == 401
    assert status([(b"x-caller-key", b"k")]) == 401  # the caller key is not the target key
    assert status([(b"x-api-key", b"k")]) == 200
    assert status([], path="/healthz") == 200  # liveness passes without a key
    assert status([], kind="lifespan") == 200  # lifespan passes, so the MCP session manager starts
    print("guard ok")


def target_key(var: str) -> str:
    key = os.environ.get(var, "")
    if not key:
        sys.exit(f"{var} is not set: this server only answers its gateway")
    return key


if __name__ == "__main__":
    if "--check" in sys.argv:
        check()
        check_guard()
    else:
        app = require_key(mcp.streamable_http_app(host=HOST), target_key("STOCK_TARGET_KEY"))
        uvicorn.run(app, host=HOST, port=int(os.environ.get("STOCK_PORT", "8011")))
