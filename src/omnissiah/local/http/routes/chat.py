"""The chat section's routes: threads with the root SME, their history and their live events.

A person talks only to the root SME, the workspace hub. Posting a message starts a turn
through the same ask path `omnissiah ask` uses, or, while a turn runs on the thread, queues
it to run as the next turn; a queued message can be cancelled until then. The thread's
event stream carries the turn's text, tool calls, policy decisions and tool results, and
each queued message's `message.queued`, `message.delivered` or `message.cancelled`, as
Server-Sent Events whose IDs a reconnecting client resumes after.
"""

from collections.abc import AsyncGenerator, AsyncIterable
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.sse import EventSourceResponse, ServerSentEvent

from omnissiah.local.chat import (
    ChatService,
    NewMessage,
    NewThread,
    StopResult,
    ThreadRename,
    TurnAccepted,
)
from omnissiah.local.chat_store import (
    ChatProblem,
    ChatThread,
    MessageList,
    QueuedMessage,
    ThreadList,
)
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.http.problems import CONFLICT, INVALID, NOT_FOUND, Responses

LOCKED = status.HTTP_423_LOCKED
UNAVAILABLE = status.HTTP_503_SERVICE_UNAVAILABLE


def chat_problems(*codes: int) -> Responses:
    """Declare the failure statuses a chat route answers with a problem+json body.

    Args:
        *codes: The HTTP statuses.

    Returns:
        The route's extra OpenAPI responses.
    """
    return {code: {"model": ChatProblem} for code in codes}


def build_router(service: LocalConfigService, chat: ChatService | None = None) -> APIRouter:
    """Build the chat section's routes over one config service.

    Args:
        service: The service whose config names the data directory and the root SME.
        chat: The chat to serve; one over `service` if omitted.

    Returns:
        The section's router, to include in the API router.
    """
    served = chat or ChatService(service)

    @asynccontextmanager
    async def lifespan(_: object) -> AsyncGenerator[None]:
        """Stop watching turns and close the chat store when the server stops."""
        yield
        await served.aclose()

    router = APIRouter(lifespan=lifespan)

    async def resume_point(
        thread_id: str,
        header: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
        last_event_id: Annotated[
            str | None, Query(description="The last event ID seen, as `Last-Event-ID` sends it.")
        ] = None,
    ) -> int:
        """Find where the stream starts; the `Last-Event-ID` header wins over the query."""
        return await served.resume_point(thread_id, header or last_event_id)

    @router.get("/chat/threads", operation_id="listChatThreads")
    async def list_threads() -> ThreadList:
        """List every chat thread, most recently updated first."""
        return await served.threads()

    @router.post(
        "/chat/threads",
        operation_id="createChatThread",
        status_code=status.HTTP_201_CREATED,
        responses=chat_problems(INVALID),
    )
    async def create_thread(body: NewThread | None = None) -> ChatThread:
        """Start a chat thread with the root SME."""
        return await served.create_thread(None if body is None else body.title)

    @router.patch(
        "/chat/threads/{thread_id}",
        operation_id="renameChatThread",
        responses=chat_problems(NOT_FOUND, INVALID),
    )
    async def rename_thread(thread_id: str, body: ThreadRename) -> ChatThread:
        """Retitle a chat thread."""
        return await served.rename(thread_id, body.title)

    @router.get(
        "/chat/threads/{thread_id}/messages",
        operation_id="listChatMessages",
        responses=chat_problems(NOT_FOUND),
    )
    async def list_messages(thread_id: str) -> MessageList:
        """Read a thread's history, oldest first, tool calls and their decisions included."""
        return await served.messages(thread_id)

    @router.post(
        "/chat/threads/{thread_id}/messages",
        operation_id="postChatMessage",
        status_code=status.HTTP_202_ACCEPTED,
        responses=chat_problems(NOT_FOUND, INVALID, LOCKED, UNAVAILABLE),
    )
    async def post_message(thread_id: str, body: NewMessage) -> TurnAccepted:
        """Send a message to the root SME, or queue it to run next while a turn runs."""
        return await served.post(thread_id, body.text)

    @router.delete(
        "/chat/threads/{thread_id}/queue/{queued_id}",
        operation_id="cancelQueuedChatMessage",
        responses=chat_problems(NOT_FOUND, CONFLICT),
    )
    async def cancel_queued(thread_id: str, queued_id: str) -> QueuedMessage:
        """Cancel a queued message before it is sent; 409 once it was sent or cancelled."""
        return await served.cancel(thread_id, queued_id)

    @router.post(
        "/chat/threads/{thread_id}/stop",
        operation_id="stopChatTurn",
        status_code=status.HTTP_202_ACCEPTED,
        responses=chat_problems(NOT_FOUND, UNAVAILABLE),
    )
    async def stop_turn(thread_id: str) -> StopResult:
        """Ask the thread's running turn to stop; it ends with a `turn.failed` event."""
        return await served.stop(thread_id)

    @router.get(
        "/chat/threads/{thread_id}/events",
        operation_id="streamChatEvents",
        response_class=EventSourceResponse,
        responses=chat_problems(NOT_FOUND, INVALID),
    )
    async def stream_events(
        thread_id: str,
        after: Annotated[int, Depends(resume_point)],
        *,
        follow: Annotated[
            bool, Query(description="Keep the stream open for new events once caught up.")
        ] = True,
    ) -> AsyncIterable[ServerSentEvent]:
        """Stream a thread's chat events past the resume point, then new ones as they come."""
        async for item in served.follow(thread_id, after, follow=follow):
            if item is None:
                yield ServerSentEvent(event="ping", data={})
            else:
                yield ServerSentEvent(event=item.event.type, id=str(item.seq), data=item.event)

    return router
