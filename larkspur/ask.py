"""Talk to the front desk over A2A, as a calling agent would.

  uv run ask.py "Book Jordan Avery with a dermatologist next Tuesday morning"
  uv run ask.py            # interactive, one conversation
"""

import asyncio
import os
import sys
import uuid

import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_stream_response_text, new_text_message
from a2a.types import Role, SendMessageRequest


async def main() -> None:
    # The agent may take several model and tool rounds to reply; httpx defaults to 5s.
    config = ClientConfig(httpx_client=httpx.AsyncClient(timeout=120))
    client = await create_client(os.environ.get("FRONT_DESK_URL", "http://127.0.0.1:8002"), config)
    context_id = uuid.uuid4().hex
    lines = sys.argv[1:] or iter(lambda: input("> "), "")
    for line in lines:
        message = new_text_message(line, context_id=context_id, role=Role.ROLE_USER)
        async for response in client.send_message(SendMessageRequest(message=message)):
            print(get_stream_response_text(response))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (EOFError, KeyboardInterrupt):
        pass
