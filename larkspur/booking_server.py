"""Larkspur Health booking MCP server over synthetic schedule data.

Run:    uv run booking_server.py           # streamable HTTP at http://127.0.0.1:8001/mcp
Check:  uv run booking_server.py --check

The schedule always covers the following week, Monday to Friday. It lives in
schedule.json, which states every slot as available or taken.
"""

import json
import hmac
import os
import random
import sys
import threading
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

CLINICIANS = {
    "dr-okafor": {"name": "Dr. Amara Okafor", "specialty": "general practice"},
    "dr-lindqvist": {"name": "Dr. Erik Lindqvist", "specialty": "general practice"},
    "dr-mehta": {"name": "Dr. Priya Mehta", "specialty": "dermatology"},
    "dr-castellanos": {"name": "Dr. Rafael Castellanos", "specialty": "cardiology"},
    "pt-nakamura": {"name": "Yuki Nakamura, PT", "specialty": "physiotherapy"},
}
SLOTS_PER_DAY = 16  # 30-minute slots, 09:00 to 17:00
DATA = Path(os.environ.get("LARKSPUR_SCHEDULE") or Path(__file__).with_name("schedule.json"))
LOCK = threading.Lock()
HOST = os.environ.get("HOST", "127.0.0.1")  # 0.0.0.0 in a container


def next_week(today: date | None = None) -> list[date]:
    """Monday to Friday of the week after `today`."""
    today = today or date.today()
    monday = today + timedelta(days=7 - today.weekday())
    return [monday + timedelta(days=i) for i in range(5)]


def generate(days: list[date]) -> dict:
    rng = random.Random(days[0].isoformat())  # same week, same synthetic schedule
    slots = {}
    for cid in CLINICIANS:
        for day in days:
            for i in range(SLOTS_PER_DAY):
                start = datetime.combine(day, time(9)) + timedelta(minutes=30 * i)
                taken = rng.random() < 0.4
                slots[f"{cid}|{start:%Y-%m-%dT%H:%M}"] = (
                    {"status": "taken", "patient": "Synthetic Patient", "reason": "pre-existing"}
                    if taken
                    else {"status": "available"}
                )
    return {"week_start": days[0].isoformat(), "slots": slots}


def load() -> dict:
    # ponytail: the file is regenerated when the week rolls over, dropping last
    # week's bookings; archive the old file here if history ever matters.
    days = next_week()
    if DATA.exists():
        schedule = json.loads(DATA.read_text())
        if schedule["week_start"] == days[0].isoformat():
            return schedule
    schedule = generate(days)
    DATA.write_text(json.dumps(schedule, indent=1))
    return schedule


def _week_hint() -> str:
    days = next_week()
    return f"Bookable week is {days[0]:%A %Y-%m-%d} to {days[-1]:%A %Y-%m-%d}, 30-minute slots from 09:00 to 16:30."


mcp = MCPServer("larkspur-booking", instructions="Appointment slots and bookings for Larkspur Health, next week only.")


@mcp.tool()
def list_clinicians() -> list[dict]:
    """List Larkspur Health clinicians with their id and specialty."""
    return [{"clinician_id": cid, **c} for cid, c in CLINICIANS.items()]


@mcp.tool()
def find_slots(specialty: str | None = None, clinician_id: str | None = None, day: str | None = None) -> dict:
    """Find available appointment slots next week (Monday to Friday).

    All filters are optional. `day` is a date, YYYY-MM-DD. Returns the available
    start times per clinician per day; times not listed are taken.
    """
    if clinician_id and clinician_id not in CLINICIANS:
        raise ToolError(f"Unknown clinician_id {clinician_id!r}. Known: {', '.join(CLINICIANS)}.")
    if day and day not in {d.isoformat() for d in next_week()}:
        raise ToolError(f"{day!r} is not bookable. {_week_hint()}")
    with LOCK:
        slots = load()["slots"]
    found: dict[tuple[str, str], list[str]] = {}
    for key, slot in slots.items():
        cid, start = key.split("|")
        slot_day, slot_time = start.split("T")
        if clinician_id and cid != clinician_id:
            continue
        if specialty and specialty.lower() not in CLINICIANS[cid]["specialty"]:
            continue
        if day and slot_day != day:
            continue
        times = found.setdefault((cid, slot_day), [])
        if slot["status"] == "available":
            times.append(slot_time)
    return {
        "week": _week_hint(),
        "availability": [
            {
                "clinician_id": cid,
                **CLINICIANS[cid],
                "date": slot_day,
                "weekday": date.fromisoformat(slot_day).strftime("%A"),
                "available": times,
            }
            for (cid, slot_day), times in found.items()
        ],
    }


@mcp.tool()
def book_appointment(clinician_id: str, start: str, patient_name: str, reason: str) -> dict:
    """Book one available slot. `start` is YYYY-MM-DDTHH:MM, taken from find_slots.

    Fails if the slot does not exist next week or is already taken.
    """
    if not patient_name.strip():
        raise ToolError("patient_name is required.")
    try:
        key = f"{clinician_id}|{datetime.fromisoformat(start):%Y-%m-%dT%H:%M}"
    except ValueError:
        raise ToolError(f"start {start!r} is not a date and time like 2026-01-05T09:30.") from None
    with LOCK:
        schedule = load()
        slot = schedule["slots"].get(key)
        if slot is None:
            raise ToolError(f"No such slot for {clinician_id!r} at {start!r}. {_week_hint()}")
        if slot["status"] != "available":
            raise ToolError(f"That slot is already taken: {clinician_id} at {start}. Use find_slots for alternatives.")
        booking = {
            "status": "taken",
            "patient": patient_name.strip(),
            "reason": reason,
            "booking_ref": uuid.uuid4().hex[:8],
        }
        schedule["slots"][key] = booking
        DATA.write_text(json.dumps(schedule, indent=1))
    return {"confirmed": True, "clinician_id": clinician_id, **CLINICIANS[clinician_id], "start": key.split("|")[1], **booking}


def check() -> None:
    import tempfile

    global DATA
    # Always the following Monday to Friday, whatever day it is.
    for today in ("2026-11-16", "2026-11-20", "2026-11-22"):  # Mon, Fri, Sun
        days = next_week(date.fromisoformat(today))
        assert [d.isoformat() for d in days] == [f"2026-11-{n}" for n in range(23, 28)], (today, days)
    assert next_week(date(2026, 11, 23))[0] == date(2026, 11, 30)

    with tempfile.TemporaryDirectory() as tmp:
        DATA = Path(tmp) / "schedule.json"
        statuses = [s["status"] for s in load()["slots"].values()]
        assert len(statuses) == len(CLINICIANS) * 5 * SLOTS_PER_DAY
        assert "taken" in statuses and "available" in statuses

        row = find_slots(specialty="dermatology")["availability"][0]
        cid, start = row["clinician_id"], f"{row['date']}T{row['available'][0]}"
        ref = book_appointment(cid, start, "Test Patient", "rash")["booking_ref"]
        assert json.loads(DATA.read_text())["slots"][f"{cid}|{start}"]["booking_ref"] == ref  # persisted
        assert row["available"][0] not in find_slots(clinician_id=cid, day=row["date"])["availability"][0]["available"]

        for bad in ((cid, start), (cid, "2020-01-06T09:00"), ("dr-nobody", start), (cid, "tomorrow")):
            try:
                book_appointment(*bad, "Test Patient", "rash")
            except ToolError:
                continue
            raise AssertionError(f"booking {bad} should have been refused")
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


def target_key(var: str) -> str:
    key = os.environ.get(var, "")
    if not key:
        sys.exit(f"{var} is not set: this server only answers its gateway")
    return key


if __name__ == "__main__":
    if "--check" in sys.argv:
        check()
    else:
        app = require_key(mcp.streamable_http_app(host=HOST), target_key("BOOKING_TARGET_KEY"))
        uvicorn.run(app, host=HOST, port=int(os.environ.get("BOOKING_PORT", "8001")))
