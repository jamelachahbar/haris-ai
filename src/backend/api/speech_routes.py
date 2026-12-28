from fastapi import APIRouter, Query, HTTPException, UploadFile, File, Depends
from fastapi.responses import JSONResponse, Response
from services.agent_runner import stream_response
from services.audio_service import audio_service
from auth.dependencies import get_current_user
from auth.models import UserSession
import uuid
import os
import json
import tempfile
import logging

logger = logging.getLogger(__name__)

# Create router for speech endpoints
router = APIRouter()

# Speech API endpoints
@router.post("/api/speech/transcribe")
async def transcribe_audio(
    audio_file: UploadFile = File(...),
    model_size: str = Query("base", description="Whisper model size: tiny, base, small, medium, large"),
    user: UserSession = Depends(get_current_user)
):
    """
    Transcribe uploaded audio file using Whisper. Requires authentication.
    
    Supports common audio formats: WAV, MP3, M4A, FLAC, OGG
    """
    logger.info(f"User '{user.username}' requesting audio transcription")
    if not audio_file.content_type or not any(
        audio_file.content_type.startswith(prefix) for prefix in ["audio/", "video/"]
    ):
        raise HTTPException(
            status_code=400, 
            detail="Invalid file type. Please upload an audio file."
        )
    
    # Check file size (max 25MB)
    max_size = 25 * 1024 * 1024  # 25MB
    if audio_file.size and audio_file.size > max_size:
        raise HTTPException(
            status_code=400,
            detail="File too large. Maximum size is 25MB."
        )
    
    temp_file_path = None
    try:
        # Save uploaded file to temporary location
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(audio_file.filename or "audio.wav")[1]) as temp_file:
            content = await audio_file.read()
            temp_file.write(content)
            temp_file_path = temp_file.name
        
        # Transcribe using Whisper
        result = await audio_service.transcribe_audio(temp_file_path, model_size)
        
        return JSONResponse({
            "success": True,
            "transcription": result["text"],
            "language": result["language"],
            "confidence": result["confidence"],
            "duration": result["duration"],
            "model_used": model_size,
            "filename": audio_file.filename
        })
        
    except Exception as e:
        logger.error(f"Transcription error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Transcription failed: {str(e)}")
    
    finally:
        # Clean up temporary file
        if temp_file_path and os.path.exists(temp_file_path):
            os.unlink(temp_file_path)

@router.post("/api/speech/synthesize")
async def synthesize_speech_endpoint(
    text: str = Query(..., description="Text to synthesize"),
    voice: str = Query("en-US-AriaNeural", description="Voice for synthesis"),
    format: str = Query("mp3", description="Audio format: mp3, wav"),
    user: UserSession = Depends(get_current_user)
):
    """
    Synthesize speech from text using Azure Speech Services. Requires authentication.
    """
    logger.info(f"User '{user.username}' requesting speech synthesis")
    if not text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty")
    
    if len(text) > 5000:
        raise HTTPException(status_code=400, detail="Text too long. Maximum 5000 characters.")
    
    try:
        # Synthesize speech
        audio_data = await audio_service.synthesize_speech(text, voice)
        
        # Set appropriate content type
        content_type = "audio/mpeg" if format.lower() == "mp3" else "audio/wav"
        
        return Response(
            content=audio_data,
            media_type=content_type,
            headers={
                "Content-Disposition": f"attachment; filename=synthesis.{format}",
                "Content-Length": str(len(audio_data))
            }
        )
        
    except Exception as e:
        logger.error(f"Speech synthesis error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Speech synthesis failed: {str(e)}")

@router.get("/api/speech/voices")
async def get_available_voices(user: UserSession = Depends(get_current_user)):
    """Get list of available voices for speech synthesis. Requires authentication."""
    try:
        voices = await audio_service.get_available_voices()
        return JSONResponse({
            "success": True,
            "voices": voices,
            "count": len(voices)
        })
    except Exception as e:
        logger.error(f"Error retrieving voices: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to retrieve voices: {str(e)}")

@router.post("/api/speech/quick-chat")
async def speech_enabled_chat(
    audio_file: UploadFile = File(...),
    sessionId: str = Query(None),
    voice: str = Query("en-US-AriaNeural", description="Voice for response synthesis"),
    model_size: str = Query("base", description="Whisper model size"),
    user: UserSession = Depends(get_current_user)
):
    """
    Complete speech-to-speech interaction: transcribe input, get agent response, synthesize output.
    Requires authentication.
    """
    logger.info(f"User '{user.username}' requesting speech-to-speech chat")
    session_id = sessionId or str(uuid.uuid4())
    temp_file_path = None
    
    try:
        # Validate audio file
        if not audio_file.content_type or not any(
            audio_file.content_type.startswith(prefix) for prefix in ["audio/", "video/"]
        ):
            raise HTTPException(status_code=400, detail="Invalid file type. Please upload an audio file.")
        
        # Save uploaded file temporarily
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(audio_file.filename or "audio.wav")[1]) as temp_file:
            content = await audio_file.read()
            temp_file.write(content)
            temp_file_path = temp_file.name
        
        # Step 1: Transcribe audio
        transcription_result = await audio_service.transcribe_audio(temp_file_path, model_size)
        user_text = transcription_result["text"]
        
        if not user_text.strip():
            raise HTTPException(status_code=400, detail="No speech detected in audio file")
        
        # Step 2: Get agent response
        final_message = None
        try:
            for chunk in stream_response(user_text, session_id):
                if chunk.startswith("data: "):
                    data_line = chunk.replace("data: ", "").strip()
                    try:
                        payload = json.loads(data_line)
                        if payload.get("content") == "[DONE]":
                            break
                        if payload.get("role") in ("agent", "assistant") and "content" in payload:
                            final_message = payload
                    except json.JSONDecodeError:
                        continue
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Agent response failed: {str(e)}")
        
        if not final_message or not final_message.get("content"):
            raise HTTPException(status_code=500, detail="No valid agent response received")
        
        agent_text = final_message["content"]
        
        # Step 3: Synthesize agent response
        audio_data = await audio_service.synthesize_speech(agent_text, voice)
        
        return JSONResponse({
            "success": True,
            "transcription": {
                "text": user_text,
                "language": transcription_result["language"],
                "confidence": transcription_result["confidence"]
            },
            "agent_response": {
                "text": agent_text,
                "agent": final_message.get("agent", "Haris")
            },
            "audio_synthesis": {
                "voice_used": voice,
                "audio_size_bytes": len(audio_data)
            },
            "session_id": session_id
        })
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Speech-to-speech chat error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Speech chat failed: {str(e)}")
    
    finally:
        # Clean up temporary file
        if temp_file_path and os.path.exists(temp_file_path):
            os.unlink(temp_file_path)