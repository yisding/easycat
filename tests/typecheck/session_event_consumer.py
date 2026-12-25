"""Static downstream contract for typed Session event subscriptions."""

from easycat import Session
from easycat.events import AgentFinal, EventSubscription, STTFinal


def register_transcript_handlers(session: Session) -> EventSubscription:
    transcripts: list[str] = []

    def on_final(event: STTFinal) -> None:
        transcripts.append(event.text)

    async def on_final_async(event: STTFinal) -> None:
        transcripts.append(event.text)

    subscription = session.on(STTFinal, on_final)
    async_subscription = session.on(STTFinal, on_final_async)
    inferred_subscription = session.on(
        STTFinal,
        lambda event: transcripts.append(event.text),
    )

    either_subscription = session.on(
        (STTFinal, AgentFinal),
        lambda event: transcripts.append(type(event).__name__),
    )

    async_subscription.unsubscribe()
    either_subscription.unsubscribe()
    inferred_subscription.unsubscribe()
    return subscription
