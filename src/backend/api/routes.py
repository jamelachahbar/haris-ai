"""
Clean FastAPI routes following best practices:
- Thin controllers handling only HTTP concerns
- Business logic delegated to service layer
- Dependency injection for clean separation
- DRY principles applied
"""

from typing import Annotated, Any
import asyncio

from fastapi import APIRouter, Request, Query, HTTPException, UploadFile, File, Depends
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse, Response
from pydantic import BaseModel, Field, StrictBool, field_validator
from models.request_models import UserInput
from services.harness.runner import approval_batch_matches
from services.harness.sse import format_error
from utils.retry_handler import user_error_message
from services.agent_runner import cleanup_session_agent, session_agents, session_conversations, force_cancel_active_runs, clear_all_caches, get_cache_status, stream_approval_response, session_pending_approvals
from services.audio_service import audio_service
from services.conversation_service import conversation_service, ConversationService
from auth.dependencies import get_current_user, get_optional_user
from auth.models import UserSession
from services.owner_context import current_tenant_id, owner_context
from utils.file_generator import verify_download_token, find_export
from core.config import DEMO_MODE, AUTH_DISABLED, DEMO_CHAT_MODE
from core.version import VERSION
import uuid
import os
import tempfile
import logging
logger = logging.getLogger(__name__)
router = APIRouter()

CurrentUserDep = Annotated[UserSession, Depends(get_current_user)]


async def _authorize_chat_session(session_id: str, user: UserSession) -> None:
    from services import review_worker
    from services.agent_runner import require_session_owner

    try:
        with owner_context(user.user_id, user.tenant_id):
            await asyncio.to_thread(require_session_owner, session_id, user.user_id, current_tenant_id())
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="Session not found. Start a new chat.") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Session ownership storage is unavailable.") from exc
    review_worker.schedule_review(session_id, pending_only=True)


# Health check and root endpoints
@router.get("/")
async def root() -> dict[str, str]:
    """Root endpoint - basic service identity."""
    return {
        "message": "Haris FinOps Assistant API",
        "version": VERSION,
        "status": "healthy",
        "docs": "/docs"
    }


@router.get("/health")
async def health_check(request: Request) -> dict[str, Any]:
    """Health check endpoint for monitoring and load balancers.

    Also surfaces demo_mode/auth_disabled so the local dev harness
    (scripts/dev.ps1, docs/development/local-development.md) can verify the backend came up
    in the expected local-demo configuration without reading .env directly.
    """
    from core.persistence_policy import PersistenceUnavailableError, strict_persistence
    try:
        ready = not strict_persistence() or getattr(request.app.state, "persistence_ready", False)
    except PersistenceUnavailableError:
        ready = False
    if not ready:
        raise HTTPException(status_code=503, detail="Required durable persistence not ready")
    return {
        "status": "healthy",
        "service": "haris-backend",
        "version": VERSION,
        "demo_mode": DEMO_MODE,
        "demo_chat_mode": DEMO_CHAT_MODE,
        "auth_disabled": AUTH_DISABLED,
    }


@router.get("/api/config")
async def get_public_config() -> dict[str, Any]:
    """Public, non-secret runtime configuration for the frontend/dev harness.

    Intentionally excludes anything sensitive (endpoints, keys, connection
    strings) — only exposes flags that are safe to show unauthenticated.
    """
    return {
        "demo_mode": DEMO_MODE,
        "demo_chat_mode": DEMO_CHAT_MODE,
        "auth_disabled": AUTH_DISABLED,
    }


@router.post("/api/admin/reload")
async def admin_reload(user: CurrentUserDep) -> dict[str, Any]:
    """Clear all caches (prompts, MCP tools, Foundry agent version).
    
    The next request will re-read agent instructions from disk and create
    a fresh Foundry agent version. Requires authentication.
    """
    logger.info(f"User '{user.username}' triggered admin reload (clear all caches)")
    clear_all_caches()
    status = get_cache_status()
    return {"message": "All caches cleared. Next request will use updated instructions.", "cache_status": status}


# Dependency injection - get service instance
def get_conversation_service() -> ConversationService:
    """Dependency injection for conversation service."""
    return conversation_service


ConversationServiceDep = Annotated[ConversationService, Depends(get_conversation_service)]


# Thin controllers - only HTTP concerns, business logic in service layer

@router.get("/api/ask-stream")
async def ask_stream(
    service: ConversationServiceDep,
    user: CurrentUserDep,
    prompt: Annotated[str, Query(min_length=1)],
    sessionId: Annotated[str | None, Query()] = None,
    insightId: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    reportVersion: Annotated[int | None, Query(ge=1)] = None,
) -> StreamingResponse:
    """Stream agent responses with Azure AI tracing. Requires authentication."""
    session_id = sessionId or str(uuid.uuid4())
    if (insightId is None) != (reportVersion is None):
        raise HTTPException(status_code=422, detail="insightId and reportVersion must be provided together.")
    pinned_report = None
    if insightId is not None:
        from api.proactive_routes import _resolve_weekly_digest
        from services.weekly_digest_access import report_data

        pinned_report = report_data(await _resolve_weekly_digest(user, insightId, reportVersion))
    await _authorize_chat_session(session_id, user)
    logger.info(f"User '{user.username}' requesting stream for prompt")
    
    try:
        # Delegate to service layer - clean separation of concerns.
        # NOTE: this is a *sync* generator on purpose. Starlette iterates sync
        # generators via iterate_in_threadpool, so the blocking event_queue.get()
        # inside the agent stream runs on a worker thread instead of stalling the
        # event loop (which would block every other concurrent request). anyio
        # copies the request context into each step, so OpenTelemetry span
        # parentage and set_attribute calls keep working as before.
        def response_generator():
            from services.agent_runner import report_context

            iterator = iter(service.stream_conversation(prompt, session_id))
            try:
                while True:
                    with owner_context(user.user_id, user.tenant_id):
                        token = report_context.set(pinned_report)
                        try:
                            chunk = next(iterator)
                        finally:
                            report_context.reset(token)
                    yield chunk
            except StopIteration:
                return
            except Exception as e:
                logger.error(f"Error during streaming: {e}")
                yield format_error(e)
        
        return StreamingResponse(response_generator(), media_type="text/event-stream")
        
    except Exception as e:
        logger.error(f"Streaming endpoint error: {e}")
        raise HTTPException(status_code=500, detail=user_error_message(e))


class ApprovalResponseInput(BaseModel):
    sessionId: str = Field(min_length=1, max_length=128, pattern=r"\S")
    approved: StrictBool
    request_ids: list[str] = Field(min_length=1)

    @field_validator("request_ids")
    @classmethod
    def validate_request_ids(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values) or len(set(values)) != len(values):
            raise ValueError("Approval request IDs must be nonblank and unique")
        return values


@router.get("/api/approval-pending")
async def approval_pending(
    user: CurrentUserDep,
    sessionId: Annotated[str, Query(min_length=1, max_length=128)],
) -> dict[str, list[dict[str, Any]]]:
    """Return approval requests still awaiting a decision so the UI can present them again."""
    from services.agent_runner import pending_approval_requests

    # Same empty answer for unknown and foreign sessions, so this is not an existence oracle.
    if sessionId not in session_pending_approvals:
        return {"requests": []}
    try:
        await _authorize_chat_session(sessionId, user)
    except HTTPException as exc:
        if exc.status_code == 404:
            return {"requests": []}
        raise
    return {"requests": pending_approval_requests(sessionId)}


@router.post("/api/approval-response")
async def approval_response(
    body: ApprovalResponseInput,
    user: CurrentUserDep,
) -> StreamingResponse:
    """
    Resume a paused agent stream with one decision for the entire reviewed batch.

    The frontend calls this endpoint after displaying an approval dialog to the user.
    Returns an SSE stream (same format as /api/ask-stream) with the continuation.
    """
    session_id = body.sessionId
    await _authorize_chat_session(session_id, user)
    pending = session_pending_approvals.get(session_id)
    if pending is None:
        raise HTTPException(
            status_code=404,
            detail="No pending approval request found for this session. "
                   "It may have already been handled or expired."
        )
    request_ids = body.request_ids.copy()
    if not approval_batch_matches(pending, request_ids):
        raise HTTPException(status_code=409, detail="Approval changed. Review the pending actions again.")

    try:
        # Sync generator (see ask_stream): Starlette runs it via iterate_in_threadpool
        # so the blocking queue reads don't stall the event loop, while tracing
        # context is preserved across steps.
        def response_generator():
            iterator = iter(stream_approval_response(session_id, body.approved, request_ids))
            try:
                while True:
                    with owner_context(user.user_id, user.tenant_id):
                        chunk = next(iterator)
                    yield chunk
            except StopIteration:
                return
            except Exception as e:
                logger.error(f"Error during approval stream: {e}")
                yield format_error(e)

        return StreamingResponse(response_generator(), media_type="text/event-stream")

    except Exception as e:
        logger.error(f"Approval endpoint error: {e}")
        raise HTTPException(status_code=500, detail=user_error_message(e))


@router.get("/api/ask-json")
async def ask_json(
    service: ConversationServiceDep,
    user: CurrentUserDep,
    prompt: Annotated[str, Query(min_length=1)],
    sessionId: Annotated[str | None, Query()] = None,
) -> JSONResponse:
    """Returns a clean JSON response without Server-Sent Events formatting. Requires authentication."""
    session_id = sessionId or str(uuid.uuid4())
    await _authorize_chat_session(session_id, user)
    logger.info(f"User '{user.username}' requesting JSON response")
    
    try:
        # Delegate to service layer
        with owner_context(user.user_id, user.tenant_id):
            result = service.get_conversation_json(prompt, session_id)
        if isinstance(result, dict):
            result.setdefault("session_id", session_id)
        return JSONResponse(result)
        
    except ValueError as e:
        logger.error(f"No valid response: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": "No valid agent response was received."}
        )
    except Exception as e:
        logger.error(f"JSON endpoint error: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": f"Unexpected error: {str(e)}"}
        )


@router.get("/api/ask")
async def ask_final(
    service: ConversationServiceDep,
    user: CurrentUserDep,
    prompt: Annotated[str, Query(min_length=1)],
    sessionId: Annotated[str | None, Query()] = None,
) -> JSONResponse:
    """Legacy endpoint - returns JSON format. Requires authentication."""
    # Delegate to existing JSON endpoint
    return await ask_json(service=service, user=user, prompt=prompt, sessionId=sessionId)


@router.get("/api/ask-content")
async def ask_content_only(
    service: ConversationServiceDep,
    user: CurrentUserDep,
    prompt: Annotated[str, Query(min_length=1)],
    sessionId: Annotated[str | None, Query()] = None,
) -> Response:
    """Returns only the content string without any metadata. Requires authentication."""
    session_id = sessionId or str(uuid.uuid4())
    await _authorize_chat_session(session_id, user)
    logger.info(f"User '{user.username}' requesting content-only response")
    
    try:
        # Delegate to service layer
        with owner_context(user.user_id, user.tenant_id):
            content = service.get_conversation_content_only(prompt, session_id)
        return Response(content=content, media_type="text/plain")
        
    except Exception as e:
        logger.error(f"Content endpoint error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get content: {str(e)}")


@router.post("/api/cleanup-session/{session_id}")
async def cleanup_session(
    session_id: str,
    user: CurrentUserDep,
) -> JSONResponse:
    """Clean up a specific session. Requires authentication."""
    await _authorize_chat_session(session_id, user)
    logger.info(f"User '{user.username}' cleaning up session {session_id}")
    try:
        result = cleanup_session_agent(session_id)
        return JSONResponse({
            "session_id": session_id,
            "cleaned": result,
            "message": "Session cleaned successfully" if result else "Session not found or already clean"
        })
    except Exception as e:
        logger.error(f"Error cleaning session {session_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to cleanup session: {str(e)}")


@router.post("/api/cleanup-all-sessions")
async def cleanup_all_sessions(user: CurrentUserDep) -> JSONResponse:
    """Clean up all sessions. Requires authentication."""
    logger.info(f"User '{user.username}' cleaning up all sessions")
    try:
        total_cleaned = 0
        cleanup_results = {}
        
        for session_id in list(session_agents.keys()):
            try:
                await _authorize_chat_session(session_id, user)
            except HTTPException as exc:
                if exc.status_code == 404:
                    continue
                raise
            result = cleanup_session_agent(session_id)
            cleanup_results[session_id] = result
            if result:
                total_cleaned += 1
        
        return JSONResponse({
            "message": f"Cleaned {total_cleaned} sessions",
            "successfully_cleaned": total_cleaned,
            "cleanup_details": cleanup_results
        })
    except Exception as e:
        logger.error(f"Error cleaning all sessions: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to cleanup sessions: {str(e)}")


@router.post("/api/force-cancel-conversation/{session_id}")
async def force_cancel_conversation(
    session_id: str,
    user: CurrentUserDep,
) -> JSONResponse:
    """Force cancel all active runs on a conversation for a specific session. Requires authentication."""
    await _authorize_chat_session(session_id, user)
    logger.info(f"User '{user.username}' force canceling conversation for session {session_id}")
    
    try:
        conversation_id = session_conversations.get(session_id)
        if not conversation_id:
            return JSONResponse(
                status_code=404,
                content={
                    "error": "Session not found",
                    "session_id": session_id
                }
            )
        
        # Import here to avoid circular imports
        from azure.identity import ChainedTokenCredential, AzureCliCredential, ManagedIdentityCredential
        from azure.ai.projects import AIProjectClient
        from core import config
        import os
        
        # Build credential — same pattern as agent_runner._build_credential()
        client_id = os.getenv("AZURE_CLIENT_ID")
        if client_id:
            credential = ManagedIdentityCredential(client_id=client_id)
        else:
            credential = ChainedTokenCredential(
                ManagedIdentityCredential(),
                AzureCliCredential(),
            )
        
        if not config.PROJECT_ENDPOINT:
            raise ValueError("AZURE_AI_PROJECT_ENDPOINT (or PROJECT_ENDPOINT) must be set")

        project_client = AIProjectClient(
            endpoint=config.PROJECT_ENDPOINT,
            credential=credential,
        )
        
        with project_client:
            result = force_cancel_active_runs(project_client, conversation_id)
        
        return JSONResponse({
            "session_id": session_id,
            "conversation_id": conversation_id,
            "canceled": result,
            "message": "Active runs canceled successfully" if result else "Failed to cancel active runs"
        })
    
    except Exception as e:
        logger.error(f"Error force canceling conversation for session {session_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to cancel conversation: {str(e)}")


@router.post("/api/upload-audio")
async def upload_audio(
    file: Annotated[UploadFile, File(description="Audio file to transcribe")],
    service: ConversationServiceDep,
    user: CurrentUserDep,
) -> JSONResponse:
    """Upload and transcribe audio file. Requires authentication."""
    logger.info(f"User '{user.username}' uploading audio file")
    if not file.filename or not file.filename.lower().endswith(('.wav', '.mp3', '.m4a', '.flac', '.ogg')):
        raise HTTPException(status_code=400, detail="Unsupported audio format")
    
    temp_file_path = None
    try:
        # Save uploaded file temporarily
        suffix = os.path.splitext(file.filename)[1] if file.filename else '.tmp'
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            content = await file.read()
            temp_file.write(content)
            temp_file_path = temp_file.name
        
        # Transcribe audio
        transcript = await audio_service.transcribe_audio(temp_file_path)
        
        # Clean up temp file
        os.unlink(temp_file_path)
        
        return JSONResponse({
            "transcript": transcript,
            "filename": file.filename
        })
        
    except Exception as e:
        # Clean up temp file if it exists
        if temp_file_path and os.path.exists(temp_file_path):
            os.unlink(temp_file_path)
        
        logger.error(f"Audio upload error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to process audio: {str(e)}")


@router.post("/api/synthesize-speech")
async def synthesize_speech(
    request: UserInput,
    user: CurrentUserDep,
) -> Response:
    """Synthesize speech from text. Requires authentication."""
    logger.info(f"User '{user.username}' requesting speech synthesis")
    try:
        # Get text from request - assuming UserInput has a text field
        text = getattr(request, 'text', None) or getattr(request, 'prompt', None) or str(request)
        audio_data = await audio_service.synthesize_speech(text)
        
        # Return audio file
        return Response(
            content=audio_data,
            media_type="audio/mpeg",
            headers={"Content-Disposition": "attachment; filename=speech.mp3"}
        )
        
    except Exception as e:
        logger.error(f"Speech synthesis error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to synthesize speech: {str(e)}")


@router.get("/api/download/{filename}")
async def download_file(
    filename: str,
    token: Annotated[str | None, Query()] = None,
    user: Annotated[UserSession | None, Depends(get_optional_user)] = None,
) -> FileResponse:
    """Download generated files.

    Accepts either an authenticated session cookie OR a valid signed download
    token in the query string. The token lets agent-generated links work when
    opened directly in the browser, where the session cookie is not reliably
    sent across the UI/API origin split.
    """
    # Authorize via session cookie or signed token (bound to this filename).
    token_ok = bool(token) and verify_download_token(filename, token)
    if user is None and not token_ok:
        logger.warning(f"Unauthorized download attempt for file: {filename}")
        raise HTTPException(status_code=401, detail="Not authenticated")

    requester = user.username if user else "token"
    logger.info(f"'{requester}' downloading file: {filename}")
    try:
        try:
            file_path = find_export(filename)
        except ValueError:
            raise HTTPException(status_code=403, detail="Access denied")
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="File not found")

        return FileResponse(
            path=file_path,
            filename=filename,
            media_type='application/octet-stream'
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Download error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to download file: {str(e)}")



