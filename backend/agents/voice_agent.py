import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

import google.generativeai as genai
from gtts import gTTS

logger = logging.getLogger(__name__)

SUPPORTED_LANGUAGES = {
    "en": "English",
    "te": "Telugu",
    "hi": "Hindi",
}

GTTS_LANG_MAP = {
    "en": "en",
    "te": "te",
    "hi": "hi",
}

# Microsoft Edge neural voices (free, no API key, avoids Google Translate 429 on cloud IPs)
EDGE_TTS_VOICES = {
    "en": "en-IN-NeerjaNeural",
    "te": "te-IN-ShrutiNeural",
    "hi": "hi-IN-SwaraNeural",
}

EXT_TO_MIME = {
    ".webm": "audio/webm",
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".mpeg": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
}

MIME_TO_EXT = {
    "audio/webm": ".webm",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mp3": ".mp3",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/flac": ".flac",
}

# Per-model / per-provider cooldowns (key -> unix timestamp when usable again)
_COOLDOWNS: dict[str, float] = {}
RATE_LIMIT_COOLDOWN_SEC = 60.0
_gemini_configured_key: Optional[str] = None


class VoiceRateLimitError(RuntimeError):
    """Raised when upstream STT/LLM/TTS providers return HTTP 429 / quota errors."""


class VoiceInvalidAudioError(RuntimeError):
    """Raised when upstream STT rejects the recording as empty/corrupt/unsupported."""


def _is_invalid_media_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in ("invalid_media_file", "could not process file", "is it a valid media file", "unsupported audio")
    )


def _is_rate_limit_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in ("429", "too many requests", "resourceexhausted", "resource_exhausted", "quota", "rate limit", "rate_limit")
    )


def _is_cooling_down(key: str) -> bool:
    return time.monotonic() < _COOLDOWNS.get(key, 0.0)


def _set_cooldown(key: str, seconds: float = RATE_LIMIT_COOLDOWN_SEC) -> None:
    _COOLDOWNS[key] = time.monotonic() + seconds


def _configure_gemini() -> bool:
    global _gemini_configured_key
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return False
    if _gemini_configured_key != api_key:
        genai.configure(api_key=api_key)
        _gemini_configured_key = api_key
    return True


def _get_gemini_models() -> list[str]:
    env_model = os.getenv("GEMINI_VOICE_MODEL", "").strip()
    candidates = [
        env_model,
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
    ]
    seen: set[str] = set()
    models: list[str] = []
    for name in candidates:
        if name and name not in seen:
            seen.add(name)
            models.append(name)
    return models


def _normalize_mime_type(audio_file_path: str, content_type: Optional[str] = None) -> str:
    if content_type:
        base = content_type.split(";", 1)[0].strip().lower()
        if base in ("audio/x-wav", "audio/wave"):
            return "audio/wav"
        if base in ("audio/m4a", "audio/x-m4a"):
            return "audio/mp4"
        if base.startswith("audio/") or base == "video/webm":
            return "audio/webm" if base == "video/webm" else base
    ext = Path(audio_file_path).suffix.lower()
    return EXT_TO_MIME.get(ext, "audio/webm")


def _convert_to_wav_if_possible(audio_file_path: str) -> Optional[str]:
    """Convert audio to 16kHz mono PCM WAV using ffmpeg if installed."""
    if not shutil.which("ffmpeg"):
        return None
    fd, wav_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", audio_file_path, "-ar", "16000", "-ac", "1", "-f", "wav", wav_path],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        if os.path.exists(wav_path) and os.path.getsize(wav_path) > 44:
            return wav_path
    except Exception as exc:
        logger.warning("ffmpeg conversion failed: %s", exc)
    try:
        if os.path.exists(wav_path):
            os.remove(wav_path)
    except OSError:
        pass
    return None


def _normalize_lang(raw_lang: Optional[str]) -> str:
    if not raw_lang:
        return "en"
    lang = raw_lang.strip().lower()
    alias = {
        "english": "en",
        "en-in": "en",
        "en-us": "en",
        "telugu": "te",
        "te-in": "te",
        "hindi": "hi",
        "hi-in": "hi",
    }
    lang = alias.get(lang, lang)
    if lang not in SUPPORTED_LANGUAGES:
        lang = lang.split("-", 1)[0]
    return lang if lang in SUPPORTED_LANGUAGES else "en"


def _extract_json(raw_text: str) -> dict:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise


def _clean_reply_for_tts(text: str) -> str:
    # Strip markdown formatting that sounds awkward when spoken aloud
    cleaned = re.sub(r"\*\*|__|[*#`_]", "", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _build_voice_system_prompt(language_hint: Optional[str] = None, lat: Optional[float] = None, lng: Optional[float] = None) -> str:
    lang_line = (
        f"You must answer the user's query in {SUPPORTED_LANGUAGES[language_hint]}."
        if language_hint in SUPPORTED_LANGUAGES
        else "You must answer the user's query in the same language the user spoke (English, Telugu, or Hindi)."
    )
    prompt = f"""You are AgriGPT, a helpful agricultural assistant for farmers in India.
{lang_line}
If they ask for market prices, provide a realistic estimated price based on current Indian market trends (e.g. Tomatoes in Guntur are around Rs. 2200 - 2500 per quintal right now).
If they ask for weather, give a realistic short weather forecast.
If they ask for schemes, provide helpful information about PM-Kisan or relevant subsidies.
Keep your answer very concise (2-4 sentences max) because it will be spoken out loud via text-to-speech.
Do NOT use markdown, bold text, or asterisks. Write in plain text."""
    if lat is not None and lng is not None:
        prompt += (
            f"\n\nContext: The user's current GPS location is Latitude: {lat}, Longitude: {lng}. "
            "If they ask something related to 'my location', use these coordinates to provide hyper-local advice."
        )
    return prompt


# ─── Groq fallbacks (STT via Whisper + LLM reply) ────────────────────────────

def _get_groq_client():
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None
    from groq import Groq
    return Groq(api_key=api_key)


def _transcribe_with_groq_sync(audio_file_path: str, content_type: Optional[str] = None) -> dict:
    client = _get_groq_client()
    if client is None:
        raise RuntimeError("GROQ_API_KEY not configured")

    mime_type = _normalize_mime_type(audio_file_path, content_type)
    ext = MIME_TO_EXT.get(mime_type, Path(audio_file_path).suffix.lower() or ".webm")
    filename = f"recording{ext}"

    with open(audio_file_path, "rb") as f:
        audio_bytes = f.read()

    if len(audio_bytes) < 100:
        raise VoiceInvalidAudioError("Recording was too short or empty. Please speak clearly and try again.")

    try:
        result = client.audio.transcriptions.create(
            file=(filename, audio_bytes, mime_type),
            model="whisper-large-v3-turbo",
            response_format="verbose_json",
        )
    except Exception as exc:
        if not _is_invalid_media_error(exc):
            raise
        logger.warning("Groq rejected audio (%s, %d bytes, %s): %s", filename, len(audio_bytes), mime_type, exc)
        wav_path = _convert_to_wav_if_possible(audio_file_path)
        if not wav_path:
            raise VoiceInvalidAudioError(
                "Could not process the audio recording. Please speak clearly for at least 1-2 seconds and try again."
            ) from exc
        try:
            with open(wav_path, "rb") as wf:
                wav_bytes = wf.read()
            result = client.audio.transcriptions.create(
                file=("recording.wav", wav_bytes, "audio/wav"),
                model="whisper-large-v3-turbo",
                response_format="verbose_json",
            )
        except Exception as retry_exc:
            if _is_invalid_media_error(retry_exc):
                raise VoiceInvalidAudioError(
                    "Could not process the audio recording. Please speak clearly for at least 1-2 seconds and try again."
                ) from retry_exc
            raise
        finally:
            try:
                if os.path.exists(wav_path):
                    os.remove(wav_path)
            except OSError:
                pass

    text = (getattr(result, "text", "") or "").strip()
    raw_lang = getattr(result, "language", "en")
    lang_code = _normalize_lang(raw_lang)
    return {
        "text": text,
        "detected_language": lang_code,
        "language_name": SUPPORTED_LANGUAGES[lang_code],
        "whisper_raw_lang": raw_lang or lang_code,
    }


def _generate_reply_with_groq_sync(text: str, lang_code: str, lat: Optional[float], lng: Optional[float]) -> str:
    client = _get_groq_client()
    if client is None:
        raise RuntimeError("GROQ_API_KEY not configured")
    model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"
    kwargs = dict(
        model=model,
        messages=[
            {"role": "system", "content": _build_voice_system_prompt(lang_code, lat, lng)},
            {"role": "user", "content": text},
        ],
        temperature=0.3,
        max_tokens=300,
    )
    if "gpt-oss" in model:
        kwargs["reasoning_effort"] = "low"
    completion = client.chat.completions.create(**kwargs)
    return _clean_reply_for_tts(completion.choices[0].message.content or "")


# ─── Gemini helpers (with model rotation & cooldown) ─────────────────────────

async def _call_gemini_json(prompt: str, audio_part: dict) -> dict:
    if not _configure_gemini():
        raise RuntimeError("GEMINI_API_KEY not configured")

    last_error: Optional[Exception] = None
    saw_rate_limit = False

    for model_name in _get_gemini_models():
        cooldown_key = f"gemini:{model_name}"
        if _is_cooling_down(cooldown_key):
            saw_rate_limit = True
            continue
        try:
            model = genai.GenerativeModel(model_name)
            response = await model.generate_content_async([prompt, audio_part])
            return _extract_json(response.text)
        except Exception as exc:
            last_error = exc
            logger.warning("Gemini voice call failed for %s: %s", model_name, exc)
            if _is_rate_limit_error(exc):
                saw_rate_limit = True
                _set_cooldown(cooldown_key)
                continue
            # Also try the next model if the model is missing/deprecated
            if "404" in str(exc) or "not found" in str(exc).lower():
                _set_cooldown(cooldown_key, 300.0)
                continue
            raise

    if saw_rate_limit:
        raise VoiceRateLimitError(
            "AI rate limit reached (429). Please wait a moment and try again."
        ) from last_error
    raise RuntimeError(f"All Gemini voice models failed: {last_error}")


# ─── Public STT & Voice Pipeline API ─────────────────────────────────────────

async def transcribe_audio(audio_file_path: str, content_type: Optional[str] = None) -> dict:
    """
    Transcribe audio and detect language (en | te | hi).
    Uses Gemini with model fallback and falls back to Groq Whisper if configured.
    """
    with open(audio_file_path, "rb") as f:
        audio_data = f.read()

    if not audio_data:
        return {
            "text": "",
            "detected_language": "en",
            "language_name": SUPPORTED_LANGUAGES["en"],
            "whisper_raw_lang": "en",
        }

    audio_part = {
        "mime_type": _normalize_mime_type(audio_file_path, content_type),
        "data": audio_data,
    }
    prompt = (
        "Please listen to this audio and transcribe it accurately.\n"
        "Also detect the language spoken.\n"
        "Return ONLY a raw JSON object with two keys:\n"
        '"text": the transcribed text,\n'
        '"language": the detected language code (must be exactly "en", "te", or "hi". '
        'If it is something else, map it to the closest one or default to "en").\n'
        "Do not wrap the JSON in markdown blocks."
    )

    try:
        data = await _call_gemini_json(prompt, audio_part)
        text = (data.get("text") or "").strip()
        lang_code = _normalize_lang(data.get("language"))
        return {
            "text": text,
            "detected_language": lang_code,
            "language_name": SUPPORTED_LANGUAGES[lang_code],
            "whisper_raw_lang": lang_code,
        }
    except Exception as gemini_err:
        logger.warning("Gemini transcription failed, attempting Groq fallback: %s", gemini_err)
        if os.getenv("GROQ_API_KEY", "").strip():
            try:
                return await asyncio.to_thread(_transcribe_with_groq_sync, audio_file_path, content_type)
            except VoiceInvalidAudioError:
                raise
            except Exception as groq_err:
                logger.error("Groq transcription fallback failed: %s", groq_err)
                if _is_invalid_media_error(groq_err):
                    raise VoiceInvalidAudioError(
                        "Could not process the audio recording. Please speak clearly for at least 1-2 seconds and try again."
                    ) from groq_err
                if _is_rate_limit_error(groq_err) or isinstance(gemini_err, VoiceRateLimitError):
                    raise VoiceRateLimitError(
                        "Voice transcription rate limit reached (429). Please wait a few seconds and try again."
                    ) from groq_err
                raise
        if isinstance(gemini_err, VoiceRateLimitError) or _is_rate_limit_error(gemini_err):
            raise VoiceRateLimitError(
                "Gemini API rate limit reached (429). Please wait a few seconds and try again."
            ) from gemini_err
        raise


async def process_voice_turn(
    audio_file_path: str,
    content_type: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
) -> dict:
    """
    Single-call STT + agricultural response pipeline.
    Sending audio + reply instructions in ONE Gemini request cuts API quota usage in half
    and falls back to Groq Whisper + Groq LLM if Gemini hits 429 or is unavailable.
    """
    with open(audio_file_path, "rb") as f:
        audio_data = f.read()

    if not audio_data:
        return {
            "text": "",
            "detected_language": "en",
            "language_name": SUPPORTED_LANGUAGES["en"],
            "reply": "",
        }

    audio_part = {
        "mime_type": _normalize_mime_type(audio_file_path, content_type),
        "data": audio_data,
    }
    system_rules = _build_voice_system_prompt(lat=lat, lng=lng)
    prompt = (
        f"{system_rules}\n\n"
        "Listen to the attached audio from the farmer, transcribe it, detect the language, "
        "and generate your concise plain-text reply in that same language.\n"
        "Return ONLY a raw JSON object with three keys:\n"
        '"text": exact transcription of what the farmer said (empty string if silent/inaudible),\n'
        '"language": detected language code (must be exactly "en", "te", or "hi"; default "en"),\n'
        '"reply": your concise 2-4 sentence plain-text answer in the detected language '
        '(empty string if text is empty).\n'
        "Do not wrap the JSON in markdown blocks."
    )

    try:
        data = await _call_gemini_json(prompt, audio_part)
        text = (data.get("text") or "").strip()
        lang_code = _normalize_lang(data.get("language"))
        reply = _clean_reply_for_tts(data.get("reply") or "")
        if text and not reply:
            reply = f"I understood you asked: {text}, but I couldn't generate a response."
        return {
            "text": text,
            "detected_language": lang_code,
            "language_name": SUPPORTED_LANGUAGES[lang_code],
            "reply": reply,
        }
    except Exception as gemini_err:
        logger.warning("Single-call Gemini voice turn failed, attempting Groq fallback: %s", gemini_err)
        if os.getenv("GROQ_API_KEY", "").strip():
            try:
                tx = await asyncio.to_thread(_transcribe_with_groq_sync, audio_file_path, content_type)
                text = tx["text"]
                lang_code = tx["detected_language"]
                if not text:
                    return {
                        "text": "",
                        "detected_language": lang_code,
                        "language_name": SUPPORTED_LANGUAGES[lang_code],
                        "reply": "",
                    }
                reply = await asyncio.to_thread(_generate_reply_with_groq_sync, text, lang_code, lat, lng)
                return {
                    "text": text,
                    "detected_language": lang_code,
                    "language_name": SUPPORTED_LANGUAGES[lang_code],
                    "reply": reply,
                }
            except VoiceInvalidAudioError:
                raise
            except Exception as groq_err:
                logger.error("Groq voice turn fallback failed: %s", groq_err)
                if _is_invalid_media_error(groq_err):
                    raise VoiceInvalidAudioError(
                        "Could not process the audio recording. Please speak clearly for at least 1-2 seconds and try again."
                    ) from groq_err
                if _is_rate_limit_error(groq_err) or isinstance(gemini_err, VoiceRateLimitError):
                    raise VoiceRateLimitError(
                        "Voice AI rate limit reached (429). Please wait a few seconds and try again."
                    ) from groq_err
                raise
        if isinstance(gemini_err, VoiceRateLimitError) or _is_rate_limit_error(gemini_err):
            raise VoiceRateLimitError(
                "Gemini API rate limit reached (429). Please wait a few seconds and try again."
            ) from gemini_err
        raise


# ─── Text-to-Speech (edge-tts primary, gTTS fallback) ────────────────────────

def _tts_output_path(language_code: str) -> str:
    out_dir = Path(tempfile.gettempdir()) / "agrigpt_tts"
    out_dir.mkdir(exist_ok=True)
    return str(out_dir / f"response_{language_code}_{os.urandom(4).hex()}.mp3")


def _generate_gtts_sync(text: str, language_code: str, out_path: str) -> None:
    gtts_lang = GTTS_LANG_MAP.get(language_code, "en")
    tts = gTTS(text=text, lang=gtts_lang, slow=False)
    tts.save(out_path)


async def text_to_speech(text: str, language_code: str) -> str:
    """
    Convert agent response text to MP3.
    Uses edge-tts first (avoids Google Translate 429 limits on shared cloud IPs like Render)
    and falls back to gTTS if edge-tts is unavailable or fails.
    """
    audio_path, _provider = await synthesize_speech(text, language_code)
    return audio_path


async def synthesize_speech(text: str, language_code: str) -> tuple[str, str]:
    """
    Convert text to MP3 and return (file_path, provider_name).
    Raises VoiceRateLimitError if all TTS providers hit HTTP 429.
    """
    lang = language_code if language_code in SUPPORTED_LANGUAGES else "en"
    clean_text = _clean_reply_for_tts(text)
    if not clean_text:
        raise ValueError("TTS text cannot be empty")

    errors: list[Exception] = []
    saw_rate_limit = False

    # 1. Primary: edge-tts (natural Indian neural voices, reliable on Render)
    if not _is_cooling_down("tts:edge"):
        out_path = _tts_output_path(lang)
        try:
            import edge_tts

            voice = EDGE_TTS_VOICES[lang]
            communicate = edge_tts.Communicate(clean_text, voice)
            await communicate.save(out_path)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                return out_path, "edge-tts"
            raise RuntimeError("edge-tts produced empty audio file")
        except ImportError as exc:
            logger.info("edge-tts not installed, falling back to gTTS")
            errors.append(exc)
        except Exception as exc:
            logger.warning("edge-tts failed (%s); falling back to gTTS", exc)
            errors.append(exc)
            if _is_rate_limit_error(exc):
                saw_rate_limit = True
                _set_cooldown("tts:edge")
            try:
                if os.path.exists(out_path):
                    os.remove(out_path)
            except OSError:
                pass

    # 2. Fallback: gTTS (run off the event loop to avoid blocking FastAPI)
    if not _is_cooling_down("tts:gtts"):
        out_path = _tts_output_path(lang)
        try:
            await asyncio.to_thread(_generate_gtts_sync, clean_text, lang, out_path)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                return out_path, "gtts"
            raise RuntimeError("gTTS produced empty audio file")
        except Exception as exc:
            logger.warning("gTTS failed: %s", exc)
            errors.append(exc)
            if _is_rate_limit_error(exc):
                saw_rate_limit = True
                _set_cooldown("tts:gtts")
            try:
                if os.path.exists(out_path):
                    os.remove(out_path)
            except OSError:
                pass
    else:
        saw_rate_limit = True

    if saw_rate_limit:
        raise VoiceRateLimitError("TTS rate limit reached (429). Falling back to browser speech.")
    raise RuntimeError(f"TTS failed: {errors[-1] if errors else 'All TTS providers unavailable'}")
