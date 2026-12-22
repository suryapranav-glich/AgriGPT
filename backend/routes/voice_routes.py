import logging
import os
import shutil
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from agents.voice_agent import (
    MIME_TO_EXT,
    VoiceInvalidAudioError,
    VoiceRateLimitError,
    process_voice_turn,
    synthesize_speech,
    transcribe_audio,
)
from auth.db import voice_queries_col
from auth.utils import decode_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice", tags=["Voice Assistant"])

# Allowed audio MIME types from browser MediaRecorder
ALLOWED_AUDIO_TYPES = {
    "audio/webm",
    "audio/webm;codecs=opus",
    "audio/wav",
    "audio/mp3",
    "audio/mpeg",
    "audio/ogg",
    "audio/m4a",
    "audio/mp4",
    "audio/aac",
    "application/octet-stream",  # some browsers send this for .webm
}


class TTSRequest(BaseModel):
    text: str
    language: str   # "en" | "te" | "hi"


# ─── Helpers ────────────────────────────────────────────────────────────────

def _save_upload(audio: UploadFile) -> str:
    """Save uploaded audio to a temp file using an extension matching its content type."""
    base_ct = (audio.content_type or "").split(";", 1)[0].strip().lower()
    suffix = MIME_TO_EXT.get(base_ct) or (Path(audio.filename).suffix.lower() if audio.filename else "") or ".webm"
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as f:
        shutil.copyfileobj(audio.file, f)
    return path


def _safe_remove(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _safe_header_value(value: str) -> str:
    single_line = " ".join(value.splitlines()).strip()
    return urllib.parse.quote(single_line.encode("utf-8"))


# ─── Routes ─────────────────────────────────────────────────────────────────

@router.post("/transcribe")
async def transcribe_voice(audio: UploadFile = File(...)):
    """
    Step 1 — Accept audio blob, return transcribed text + detected language.
    Frontend calls this first to show the farmer what was heard.
    """
    tmp_path = _save_upload(audio)
    try:
        size = os.path.getsize(tmp_path)
        logger.info("Voice transcribe upload: filename=%r content_type=%r bytes=%d", audio.filename, audio.content_type, size)
        if size < 512:
            raise HTTPException(
                status_code=422,
                detail="Recording was too short or empty — please speak clearly for at least 1 second and try again.",
            )
        result = await transcribe_audio(tmp_path, content_type=audio.content_type)
        return {
            "success":           True,
            "text":              result["text"],
            "detected_language": result["detected_language"],
            "language_name":     result["language_name"],
        }
    except HTTPException:
        raise
    except VoiceInvalidAudioError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except VoiceRateLimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Transcription failed: {str(e)}")
    finally:
        _safe_remove(tmp_path)


@router.post("/speak")
async def speak_text(req: TTSRequest, background_tasks: BackgroundTasks):
    """
    Step 2 — Convert any text to speech in the requested language.
    Returns an MP3 audio file.
    """
    if req.language not in ("en", "te", "hi"):
        raise HTTPException(status_code=400, detail="language must be 'en', 'te', or 'hi'")
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="text cannot be empty")

    try:
        audio_path, provider = await synthesize_speech(req.text, req.language)
        background_tasks.add_task(_safe_remove, audio_path)
        return FileResponse(
            audio_path,
            media_type="audio/mpeg",
            filename="response.mp3",
            headers={
                "X-TTS-Provider": provider,
                "Access-Control-Expose-Headers": "X-TTS-Provider",
            },
        )
    except VoiceRateLimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"TTS failed: {str(e)}")


@router.post("/process")
async def process_voice_query(
    background_tasks: BackgroundTasks,
    audio: UploadFile = File(...),
    lat: float = Form(None),
    lng: float = Form(None),
    authorization: str = Header(default=""),
):
    """
    Full pipeline — Audio in → Single-call STT + Reply (Gemini / Groq fallback) → TTS (edge-tts / gTTS) → Audio out.
    If server-side TTS is rate-limited/unavailable, gracefully returns JSON so the frontend can use browser speechSynthesis.
    """
    tmp_path = _save_upload(audio)
    try:
        size = os.path.getsize(tmp_path)
        logger.info("Voice process upload: filename=%r content_type=%r bytes=%d", audio.filename, audio.content_type, size)
        if size < 512:
            raise HTTPException(
                status_code=422,
                detail="Recording was too short or empty — please speak clearly for at least 1 second and try again.",
            )

        # ── 1. Speech → Text + Agricultural Reply (single API call) ───────
        turn = await process_voice_turn(
            tmp_path,
            content_type=audio.content_type,
            lat=lat,
            lng=lng,
        )
        text = turn["text"]
        lang = turn["detected_language"]
        lang_name = turn["language_name"]
        agent_response = turn["reply"]

        if not text:
            raise HTTPException(status_code=422, detail="Could not transcribe audio — please speak clearly.")

        # ── 2. Text → Speech (edge-tts primary, gTTS fallback) ────────────
        audio_path = None
        tts_provider = "none"
        tts_error = None
        try:
            audio_path, tts_provider = await synthesize_speech(agent_response, lang)
        except Exception as e:
            tts_error = str(e)
            logger.warning("Server TTS unavailable (%s); returning JSON fallback for browser speech.", tts_error)

        # ── 3. MongoDB History Storage ────────────────────────────────────
        user_id = None
        if authorization and authorization.startswith("Bearer "):
            token = authorization.split(" ", 1)[1]
            user_id = decode_token(token)

        if user_id:
            try:
                try:
                    parsed_uid = ObjectId(user_id)
                except Exception:
                    parsed_uid = user_id
                voice_queries_col().insert_one({
                    "user_id": parsed_uid,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "detected_language": lang,
                    "transcript": text,
                    "agent_reply": agent_response,
                    "agent_type": "market",
                    "audio_duration_seconds": 0.0,
                    "tts_served": audio_path is not None,
                    "tts_provider": tts_provider,
                })
            except Exception as e:
                logger.warning("Failed to save voice history to MongoDB: %s", e)

        # ── 4. Return MP3 or JSON fallback ────────────────────────────────
        if audio_path is not None:
            background_tasks.add_task(_safe_remove, audio_path)
            return FileResponse(
                audio_path,
                media_type="audio/mpeg",
                filename="response.mp3",
                headers={
                    "X-Transcribed-Text":  _safe_header_value(text),
                    "X-Detected-Language": _safe_header_value(lang),
                    "X-Agent-Response":    _safe_header_value(agent_response[:2000]),
                    "X-TTS-Provider":      tts_provider,
                    "Access-Control-Expose-Headers":
                        "X-Transcribed-Text, X-Detected-Language, X-Agent-Response, X-TTS-Provider",
                },
            )

        return JSONResponse(
            status_code=200,
            content={
                "transcript": text,
                "detected_language": lang,
                "language_name": lang_name,
                "agent_reply": agent_response,
                "tts_fallback": True,
                "tts_error": tts_error,
            },
        )
    except HTTPException:
        raise
    except VoiceInvalidAudioError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except VoiceRateLimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except Exception as e:
        logger.exception("Voice query processing failed")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        _safe_remove(tmp_path)


@router.get("/history")
async def get_voice_history(authorization: str = Header(default="")):
    """
    Fetch the recent voice queries for the authenticated user.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ", 1)[1]
    user_id = decode_token(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")

    try:
        parsed_uid = ObjectId(user_id)
    except Exception:
        parsed_uid = user_id

    docs = voice_queries_col().find({
        "$or": [
            {"user_id": parsed_uid},
            {"user_id": user_id},
        ]
    }).sort("timestamp", -1).limit(20)

    history = []
    for doc in docs:
        history.append({
            "q": doc.get("transcript", ""),
            "agent": doc.get("agent_type", "market"),
            "t": doc.get("timestamp", ""),
        })
    return {"history": history}
