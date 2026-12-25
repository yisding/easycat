"""Print the journal of one conversation: everything that happened in it, in order.

This needs no API key and no microphone, because a script plays the caller and the providers.

Setup:
  uv sync --group dev
Run:
  uv run python examples/journal_demo.py
"""

import asyncio

from easycat.events import BotStoppedSpeaking
from easycat.testing import scripted_session


async def main() -> None:
    session = scripted_session(transcript="Hello, how are you?")
    answered = asyncio.Event()
    session.on(BotStoppedSpeaking, lambda _event: answered.set())
    async with session:
        await answered.wait()

    assert session.journal is not None  # Only a bot with debug="off" has none.
    for record in session.journal.read():
        data = str(record.data)[:60]
        print(f"{record.sequence:>4}  {record.kind.value:<20} {record.name:<28} {data}")


if __name__ == "__main__":
    asyncio.run(main())
