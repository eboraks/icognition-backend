from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from typing import List, Optional
from app.services.chat_session_service import ChatSessionService, get_chat_session_service
from app.core.user_context import UserContext, get_authenticated_user_context
from app.models import ChatSession, ChatMessage
from pydantic import BaseModel
from app.api.routes.websocket import manager
from app.services.chat_agent_service import get_chat_agent_service, ChatAgentService
from app.services.agent_config_service import get_agent_config
from app.db.database import get_session, async_session
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.config import settings
import json
import logging
import re
import uuid
import asyncio
# format_chat_message removed — frontend renders markdown via marked.js

logger = logging.getLogger(__name__)


def _esc_attr(value) -> str:
    """HTML attribute escape (also collapses whitespace so newlines inside
    snippets don't break attribute parsing on the client)."""
    s = (value or "")
    if not isinstance(s, str):
        s = str(s)
    return (
        re.sub(r"\s+", " ", s)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .strip()
    )


def _inline_citation_metadata(text: str, citations: list) -> str:
    """
    Replace bare `<source web_id="cite-X"/>` markers with self-contained
    variants that carry the citation's title/url/domain/snippet as attributes.

    This is what gets saved to the chat history so that when the user reloads
    a session (after navigating away), the chips can be rebuilt from the
    markers alone — no separate citation map is needed.
    """
    if not text or not citations:
        return text
    by_id = {c.get("id"): c for c in citations if isinstance(c, dict) and c.get("id")}
    if not by_id:
        return text

    def _replace(m: "re.Match") -> str:
        cite_id = m.group(1)
        c = by_id.get(cite_id)
        if not c:
            return m.group(0)  # LLM hallucinated cite_id — leave bare so it
                               # renders as a loading chip rather than asserting
        snippet = (c.get("snippet") or "")[:400]
        return (
            f'<source web_id="{_esc_attr(cite_id)}"'
            f' data-title="{_esc_attr(c.get("title"))}"'
            f' data-url="{_esc_attr(c.get("url"))}"'
            f' data-domain="{_esc_attr(c.get("domain"))}"'
            f' data-snippet="{_esc_attr(snippet)}"/>'
        )

    return re.sub(
        r'<source\s+web_id=["\']([^"\']+)["\'][^>]*?/?>',
        _replace,
        text,
    )

class WebSocketMessage(BaseModel):
    # WS chat endpoint is legacy and not used by any current frontend.
    # The active wire format is SSE (see /sessions/{id}/stream).
    type: str  # e.g., "token", "content", "draft_replace", "status", "done", "error"
    content: str = ""
    message_id: str | None = None  # Optional for tracking streamed messages

router = APIRouter(
    prefix="/api/v1/chat",
    tags=["chat"],
    responses={404: {"description": "Not found"}},
)

class ChatSessionCreate(BaseModel):
    title: str
    scope_type: str
    scope_id: int | None = None


@router.get("/config")
async def get_chat_config():
    """
    Return the YAML-driven model catalog, defaults, and supported thinking levels
    so UI dropdowns stay in sync with ``backend/agent/agent_config.yaml``.
    """
    return get_agent_config().to_public_dict()

@router.post("/sessions", response_model=ChatSession)
async def create_chat_session(
    session_data: ChatSessionCreate,
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_session_service: ChatSessionService = Depends(get_chat_session_service),
):
    """
    Create a new chat session or return an existing one for the same scope.
    """
    # Check if a session already exists for this scope if it's a document/collection
    if session_data.scope_id:
        existing_session = await chat_session_service.get_session_by_scope(
            user_id=user_context.user.id,
            scope_type=session_data.scope_type,
            scope_id=session_data.scope_id
        )
        if existing_session:
            logger.info(f"Reusing existing chat session {existing_session.id} for scope {session_data.scope_type}:{session_data.scope_id}")
            return existing_session

    session = await chat_session_service.create_chat_session(
        user_id=user_context.user.id,
        title=session_data.title,
        scope_type=session_data.scope_type,
        scope_id=session_data.scope_id,
    )
    return session

@router.get("/sessions", response_model=List[ChatSession])
async def get_user_sessions(
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_session_service: ChatSessionService = Depends(get_chat_session_service),
):
    """
    Get all chat sessions for the authenticated user.
    """
    try:
        return await chat_session_service.get_user_sessions(user_id=user_context.user.id)
    except Exception as e:
        from app.core.config import settings
        if settings.DISABLE_AUTH:
            logger.warning(f"Database error in get_user_sessions (No-Auth mode): {e}")
            return []
        raise

@router.get("/sessions/{session_id}/messages", response_model=List[ChatMessage])
async def get_session_messages(
    session_id: int,
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_session_service: ChatSessionService = Depends(get_chat_session_service),
):
    """
    Get all messages for a specific chat session.
    """
    try:
        return await chat_session_service.get_session_messages(session_id=session_id, user_id=user_context.user.id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Chat session not found")
    except Exception as e:
        from app.core.config import settings
        if settings.DISABLE_AUTH:
            logger.warning(f"Database error in get_session_messages (No-Auth mode): {e}")
            return []
        raise

@router.delete("/sessions/{session_id}", status_code=204)
async def delete_chat_session(
    session_id: int,
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_session_service: ChatSessionService = Depends(get_chat_session_service),
):
    """
    Delete a chat session.
    """
    success = await chat_session_service.delete_session(session_id=session_id, user_id=user_context.user.id)
    if not success:
        raise HTTPException(status_code=404, detail="Chat session not found")
    return {"ok": True}

class ChatSessionScopeUpdate(BaseModel):
    scope_type: str
    scope_id: int | None = None

@router.put("/sessions/{session_id}/scope", response_model=ChatSession)
async def update_session_scope(
    session_id: int,
    scope_data: ChatSessionScopeUpdate,
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_session_service: ChatSessionService = Depends(get_chat_session_service),
):
    """
    Update the scope of a chat session.
    """
    session = await chat_session_service.get_session_by_id(session_id, user_context.user.id)
    if not session:
        raise HTTPException(status_code=404, detail="Chat session not found")
    
    session.scope_type = scope_data.scope_type
    session.scope_id = scope_data.scope_id
    
    await chat_session_service.session.commit()
    await chat_session_service.session.refresh(session)
    
    return session


class ChatSessionTitleUpdate(BaseModel):
    title: str

@router.put("/sessions/{session_id}/title", response_model=ChatSession)
async def update_session_title(
    session_id: int,
    title_data: ChatSessionTitleUpdate,
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_session_service: ChatSessionService = Depends(get_chat_session_service),
):
    """
    Update the title of a chat session.
    """
    session = await chat_session_service.update_session_title(session_id, user_context.user.id, title_data.title)
    if not session:
        raise HTTPException(status_code=404, detail="Chat session not found")
    return session


class ChatMessageCreate(BaseModel):
    content: str


@router.post("/sessions/{session_id}/messages", response_model=ChatMessage)
async def send_chat_message(
    session_id: int,
    message_data: ChatMessageCreate,
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_session_service: ChatSessionService = Depends(get_chat_session_service),
):
    """
    Send a message to a chat session. Returns the saved user message.
    The AI response will be streamed via the SSE endpoint.
    """
    # Verify session exists and belongs to user
    chat_session = await chat_session_service.get_session_by_id(session_id, user_context.user.id)
    if not chat_session:
        raise HTTPException(status_code=404, detail="Chat session not found")
    
    if not message_data.content or not message_data.content.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    
    # Save user message
    try:
        saved_message = await chat_session_service.save_message(session_id, "user", message_data.content)
        logger.info(f"Saved user message to session {session_id}, message_id: {saved_message.id}")
        return saved_message
    except Exception as e:
        logger.error(f"Failed to save user message: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save message")


@router.get("/sessions/{session_id}/stream")
async def stream_chat_response(
    session_id: int,
    message_id: int,
    skill: Optional[str] = None,
    model: Optional[str] = None,
    thinking_level: Optional[str] = None,
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_agent_service: ChatAgentService = Depends(get_chat_agent_service),
    chat_session_service: ChatSessionService = Depends(get_chat_session_service),
):
    """
    Stream AI response for a chat message using Server-Sent Events (SSE).
    
    This endpoint streams the AI's response to a user message. The user message
    should be sent first via POST /sessions/{session_id}/messages, and then
    this endpoint should be called with the returned message_id.
    
    SSE events (post-Agent_Architecture_May_24):
    - event: token         — incremental text delta (append to buffer)
    - event: content       — full-text replacement (research path; replaces buffer)
    - event: draft_replace — reflection rejected the draft; clear buffer
    - event: status        — UI hint {status_type, content}
    - event: done          — end of stream + {entity_ids, document_ids}
    - event: error         — failure
    """
    # Verify session exists and belongs to user
    chat_session = await chat_session_service.get_session_by_id(session_id, user_context.user.id)
    if not chat_session:
        raise HTTPException(status_code=404, detail="Chat session not found")
    
    # Get the user message to respond to
    messages = await chat_session_service.get_session_messages(session_id, user_context.user.id)
    user_message_obj = next((m for m in messages if m.id == message_id and m.role == "user"), None)
    
    if not user_message_obj:
        raise HTTPException(status_code=404, detail="Message not found")
    
    user_message = user_message_obj.content
    
    async def generate_stream():
        """
        SSE generator. Event names match backend chunk types one-to-one — no rename
        layer. The frontend dispatches on the `type` field in each payload.
        """
        logger.info(f"[Session {session_id}] SSE generate_stream() started for message_id: {message_id}")

        async with async_session() as session:
            local_session_service = ChatSessionService(session)
            response_message_id = str(uuid.uuid4())

            # Server-side accumulator — what gets saved to the DB at the end.
            assistant_response = ""
            # Buffered until end-of-stream so we can ship one `done` event.
            final_entity_ids: list = []
            final_document_ids: list = []
            final_web_citations: list = []

            def sse(event: str, payload: dict) -> str:
                payload = {**payload, "type": event, "message_id": response_message_id}
                return f"event: {event}\ndata: {json.dumps(payload)}\n\n"

            try:
                async for chunk in chat_agent_service.get_stream(
                    session_id,
                    user_message,
                    user_context.user.id,
                    skill_override=skill,
                    model_override=model,
                    thinking_level_override=thinking_level,
                ):
                    chunk_type = chunk.get("type")

                    if chunk_type == "token":
                        token = chunk.get("content", "")
                        if token:
                            assistant_response += token
                            yield sse("token", {"content": token})

                    elif chunk_type == "content":
                        # Research path one-shot: replace the accumulator (no token stream preceded this).
                        content = chunk.get("content")
                        if content:
                            assistant_response = content
                            yield sse("content", {"content": content})

                    elif chunk_type == "draft_replace":
                        # Reflection rejected the draft — both server- and client-side buffers clear.
                        assistant_response = ""
                        yield sse("draft_replace", {})

                    elif chunk_type == "status":
                        yield sse("status", {
                            "status_type": chunk.get("status_type"),
                            "content": chunk.get("content"),
                        })

                    elif chunk_type == "chat_context":
                        # Buffer — shipped with the `done` event below.
                        final_entity_ids = chunk.get("entity_ids", []) or []
                        final_document_ids = chunk.get("document_ids", []) or []
                        final_web_citations = chunk.get("web_citations", []) or []

                    elif chunk_type == "error":
                        yield sse("error", {"content": chunk.get("content")})

                logger.info(
                    f"[Session {session_id}] Stream done. assistant_response={len(assistant_response)} chars, "
                    f"entity_ids={len(final_entity_ids)}, document_ids={len(final_document_ids)}, "
                    f"web_citations={len(final_web_citations)}"
                )

                # Single end-of-stream signal — no redundant full-text payload.
                yield sse("done", {
                    "entity_ids": final_entity_ids,
                    "document_ids": final_document_ids,
                    "web_citations": final_web_citations,
                })

                if assistant_response:
                    try:
                        save_text = _inline_citation_metadata(assistant_response, final_web_citations)
                        await local_session_service.save_message(session_id, "assistant", save_text)
                    except Exception as save_error:
                        logger.error(f"[Session {session_id}] Failed to save assistant response: {save_error}", exc_info=True)

            except Exception as e:
                logger.error(f"Error during streaming for session {session_id}: {e}", exc_info=True)
                if assistant_response:
                    try:
                        # Best-effort: enrich what we have so partial saves still get chip metadata.
                        save_text = _inline_citation_metadata(assistant_response, final_web_citations)
                        await local_session_service.save_message(session_id, "assistant", save_text)
                    except Exception as save_error:
                        logger.error(f"[Session {session_id}] Failed to save partial assistant response: {save_error}")
                yield sse("error", {"content": f"\n\nError: {str(e)}. Please try again."})
    
    return StreamingResponse(
        generate_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable buffering in nginx
        }
    )

class ChatSuggestRequest(BaseModel):
    text: str
    session_id: int
    context: Optional[str] = None

@router.post("/sessions/{session_id}/suggest")
async def get_chat_suggestion(
    session_id: int,
    request_data: ChatSuggestRequest,
    user_context: UserContext = Depends(get_authenticated_user_context),
    chat_agent_service: ChatAgentService = Depends(get_chat_agent_service),
):
    """
    Get a Gmail-style ghost text completion suggestion for the current input.
    """
    suggestion = await chat_agent_service.get_suggestion(
        user_id=user_context.user.id,
        session_id=session_id,
        current_text=request_data.text,
        context=request_data.context
    )
    return {"prediction": suggestion}

@router.websocket("/ws/{session_id}/{user_id}")
async def chat_websocket_endpoint(
    websocket: WebSocket,
    session_id: int,
    user_id: str,
    chat_agent_service: ChatAgentService = Depends(get_chat_agent_service)
):
    channel_name = f"chat:{session_id}"
    await manager.connect(websocket, user_id, channel=channel_name)
    logger.info(f"WebSocket connected for session {session_id}, user {user_id}")
    
    db_session = async_session()
    try:
        chat_session_service = ChatSessionService(db_session)
        
        # Verify session exists and belongs to user
        chat_session = await chat_session_service.get_session_by_id(session_id, user_id)
        if not chat_session:
            logger.error(f"Chat session {session_id} not found for user {user_id}")
            await websocket.send_text(json.dumps({"error": "Chat session not found"}))
            await websocket.close()
            return
        
        while True:
            try:
                data = await websocket.receive_text()
                logger.debug(f"Received message from session {session_id}: {len(data)} bytes")
                
                try:
                    message_data = json.loads(data)
                    user_message = message_data.get('content', '')
                    ws_skill_override = message_data.get('skill', None)
                    ws_model_override = message_data.get('model', None)
                    ws_thinking_override = message_data.get('thinking_level', None)

                    if not user_message or not user_message.strip():
                        logger.warning(f"Empty message received from session {session_id}")
                        await websocket.send_text(json.dumps({"error": "Message cannot be empty"}))
                        continue
                except (json.JSONDecodeError, KeyError) as e:
                    logger.error(f"Invalid message format from session {session_id}: {e}")
                    await websocket.send_text(json.dumps({"error": "Invalid message format"}))
                    continue
                
                # Save user message
                try:
                    await chat_session_service.save_message(session_id, "user", user_message)
                    logger.info(f"Saved user message to session {session_id}, length: {len(user_message)}")
                except Exception as e:
                    logger.error(f"Failed to save user message: {e}", exc_info=True)
                    # Continue anyway - don't block the chat flow
                
                # Collect assistant response chunks
                assistant_response = ""
                sent_stream_chunk = False
                stream_error = None
                
                # Generate a unique message_id for this assistant response
                response_message_id = str(uuid.uuid4())

                try:
                    async for chunk in chat_agent_service.get_stream(
                        session_id,
                        user_message,
                        user_id,
                        skill_override=ws_skill_override,
                        model_override=ws_model_override,
                        thinking_level_override=ws_thinking_override,
                    ):
                        chunk_type = chunk.get("type")
                        
                        if chunk_type == "content":
                            content = chunk.get("content")
                            if content:
                                assistant_response += content
                                try:
                                    # Send each chunk wrapped in a structured message
                                    formatted_content = assistant_response
                                    await websocket.send_text(WebSocketMessage(
                                        type="stream_chunk",
                                        content=formatted_content,
                                        message_id=response_message_id
                                    ).json())
                                    sent_stream_chunk = True
                                except Exception as send_error:
                                    logger.error(f"Failed to send chunk to websocket: {send_error}", exc_info=True)
                                    stream_error = send_error
                                    break
                        
                        elif chunk_type == "status":
                            # Send status update
                            try:
                                await websocket.send_text(json.dumps({
                                    "type": "agent_status",
                                    "status_type": chunk.get("status_type"),
                                    "content": chunk.get("content"),
                                    "message_id": response_message_id
                                }))
                            except Exception as e:
                                logger.error(f"Failed to send status to websocket: {e}")
                        
                        elif chunk_type == "error":
                            # Stream error
                            stream_error = chunk.get("content")
                            break
                    
                    # If we never streamed (e.g., model responded at once) but we have content, emit it now
                    if assistant_response and not sent_stream_chunk:
                        formatted_content = assistant_response
                        await websocket.send_text(WebSocketMessage(
                            type="stream_chunk",
                            content=formatted_content,
                            message_id=response_message_id
                        ).json())
                        sent_stream_chunk = True
                    
                    # Send an explicit end_stream message
                    await websocket.send_text(WebSocketMessage(
                        type="end_stream",
                        content=assistant_response,
                        message_id=response_message_id
                    ).json())

                    # Save assistant response after streaming completes
                    if assistant_response:
                        try:
                            await chat_session_service.save_message(session_id, "assistant", assistant_response)
                            logger.info(f"Saved assistant response to session {session_id}, length: {len(assistant_response)}")
                        except Exception as save_error:
                            logger.error(f"Failed to save assistant response: {save_error}", exc_info=True)
                    
                    if stream_error:
                        # Send error message to client
                        error_msg = f"\n\nError: Failed to send response. Please try again."
                        await websocket.send_text(WebSocketMessage(type="error", content=error_msg, message_id=response_message_id).json())
                        
                except Exception as e:
                    logger.error(f"Error during streaming for session {session_id}: {e}", exc_info=True)
                    
                    # Try to save partial response if available
                    if assistant_response:
                        cleaned_partial = assistant_response
                        try:
                            await chat_session_service.save_message(session_id, "assistant", cleaned_partial)
                            logger.info(f"Saved partial assistant response ({len(cleaned_partial)} chars)")
                        except Exception as save_error:
                            logger.error(f"Failed to save partial assistant response: {save_error}", exc_info=True)
                    
                    # Send error message to client
                    error_msg = f"\n\nError: {str(e)}. Please try again."
                    try:
                        await websocket.send_text(WebSocketMessage(type="error", content=error_msg, message_id=response_message_id).json())
                    except Exception:
                        logger.error("Failed to send error message to client", exc_info=True)

            except WebSocketDisconnect:
                logger.info(f"WebSocket disconnected for session {session_id}, user {user_id}")
                break
            except Exception as e:
                logger.error(f"Unexpected error in WebSocket loop for session {session_id}: {e}", exc_info=True)
                try:
                    await websocket.send_text(json.dumps({"error": "An unexpected error occurred"}))
                except Exception:
                    pass
                break

    except WebSocketDisconnect:
        logger.info(f"WebSocket disconnected for session {session_id}, user {user_id}")
        await manager.disconnect(websocket, user_id, channel=channel_name)
    except Exception as e:
        logger.error(f"Fatal error in WebSocket endpoint: {e}", exc_info=True)
        await manager.disconnect(websocket, user_id, channel=channel_name)
    finally:
        # Close the database session
        try:
            await db_session.close()
            logger.info(f"Closed database session for WebSocket session {session_id}")
        except Exception as e:
            logger.error(f"Error closing database session: {e}", exc_info=True)
