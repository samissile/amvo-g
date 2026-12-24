# app/transcriber.py
import os
import json
import subprocess
import base64
from typing import Tuple, List, Optional
from app.db import update_task
from dotenv import load_dotenv
import asyncio
import logging
import tempfile
import requests
import random
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import google.generativeai as genai

logger = logging.getLogger(__name__)
load_dotenv()

# === CONFIG ===
# Primary: Gemini Official API
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_TRANSCRIPTION_MODEL = os.getenv("GEMINI_TRANSCRIPTION_MODEL", "gemini-2.5-flash")

# Fallback: Chat Completions with Audio
TRANSCRIPTION_API_ENDPOINT = os.getenv('TRANSCRIPTION_API_ENDPOINT', 'https://api.bltcy.ai/v1/chat/completions')
TRANSCRIPTION_API_KEY = os.getenv('TRANSCRIPTION_API_KEY')
TRANSCRIPTION_MODEL = os.getenv('TRANSCRIPTION_MODEL', 'gemini-2.5-flash')

if not GEMINI_API_KEY and not TRANSCRIPTION_API_KEY:
    raise ValueError("❌ Neither GEMINI_API_KEY nor TRANSCRIPTION_API_KEY is set. At least one is required.")

# Grok-3 Configuration (for summary)
GROK_API_ENDPOINT = os.getenv('AI_SUMMARY_API_ENDPOINT', 'https://api.bltcy.ai/v1/chat/completions')
GROK_API_AUTHORIZATION_HEADER = os.getenv('AI_SUMMARY_API_AUTHORIZATION_HEADER')
GROK_MODEL_NAME = os.getenv('AI_SUMMARY_API_MODEL_NAME', 'grok-3')

if not GROK_API_AUTHORIZATION_HEADER:
    raise ValueError("❌ AI_SUMMARY_API_AUTHORIZATION_HEADER not set in .env")

# Audio Processing
SEGMENT_DURATION = 10 * 60  # 10 minutes per chunk

SEGMENT_DIR = os.path.join(tempfile.gettempdir(), "segments")
os.makedirs(SEGMENT_DIR, exist_ok=True)

# Retry settings for transcription API (per segment)
TRANSCRIPTION_MAX_RETRIES = int(os.getenv("TRANSCRIPTION_MAX_RETRIES", "10"))
TRANSCRIPTION_RETRY_BASE_DELAY_SECONDS = float(os.getenv("TRANSCRIPTION_RETRY_BASE_DELAY_SECONDS", "2"))
TRANSCRIPTION_RETRY_JITTER_SECONDS = float(os.getenv("TRANSCRIPTION_RETRY_JITTER_SECONDS", "0.5"))

# ============================================================================ #
# SESSION MANAGEMENT
# ============================================================================ #

class SessionManager:
    """Manages HTTP sessions with retry logic"""

    _session = None

    @classmethod
    def get_session(cls) -> requests.Session:
        if cls._session is None:
            cls._session = cls._create_session()
        return cls._session

    @staticmethod
    def _create_session() -> requests.Session:
        session = requests.Session()

        retry_strategy = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["POST", "GET"]
        )

        adapter = HTTPAdapter(
            max_retries=retry_strategy,
            pool_connections=10,
            pool_maxsize=10
        )

        session.mount("http://", adapter)
        session.mount("https://", adapter)

        return session

    @classmethod
    def close(cls):
        if cls._session:
            cls._session.close()
            cls._session = None

# ============================================================================ #
# AUDIO DURATION
# ============================================================================ #

async def get_audio_duration(file_path: str) -> int:
    try:
        result = subprocess.run(
            [
                'ffprobe', '-v', 'quiet',
                '-print_format', 'json',
                '-show_format',
                file_path
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='ignore',
            timeout=30
        )

        if result.returncode != 0 or not result.stdout or result.stdout.strip() == '':
            logger.warning(f"FFprobe failed or returned empty")
            return 0

        data = json.loads(result.stdout)
        duration = int(float(data['format']['duration']))
        logger.info(f"📊 Audio duration: {duration}s ({duration/60:.1f}min)")
        return duration

    except Exception as e:
        logger.error(f"Failed to get duration: {e}")
        return 0

# ============================================================================ #
# TRANSCRIPTION
# Primary: Gemini Official API
# Fallback: Chat Completions with Audio
# ============================================================================ #

def build_transcription_instruction(transcription_context: str = "") -> str:
    """
    Build the instruction text for transcription.
    `transcription_context` is treated as hint-only context.
    """
    base_instruction = (
        "Please provide a verbatim transcription of this audio file. "
        "Do not add titles, timestamps, or speaker labels unless necessary. "
        "If uncertain about a word, keep best-guess phonetic spelling and do not invent facts."
    )

    if not transcription_context:
        return base_instruction

    # Basic sanitization + size limit
    cleaned = " ".join(transcription_context.split())
    cleaned = cleaned[:2000]

    return (
        f"{base_instruction}\n\n"
        "Additional context hints (proper nouns / jargon / expected language). "
        "Use as guidance only:\n"
        f"{cleaned}"
    )

async def transcribe_audio_segment_gemini_official(
    segment_path: str,
    transcription_context: str = ""
) -> str:
    """
    Primary transcription using Gemini Official API (google-generativeai).
    """
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY not configured")

    try:
        instruction = build_transcription_instruction(transcription_context)

        # Read audio bytes
        with open(segment_path, "rb") as f:
            audio_bytes = f.read()

        # Configure SDK
        genai.configure(api_key=GEMINI_API_KEY)
        model = genai.GenerativeModel(GEMINI_TRANSCRIPTION_MODEL)

        # Multimodal input: instruction + inline audio bytes (mp3)
        response = await asyncio.to_thread(
            model.generate_content,
            [
                instruction,
                {
                    "mime_type": "audio/mpeg",
                    "data": audio_bytes
                }
            ]
        )

        text = (getattr(response, "text", "") or "").strip()
        return text

    except Exception as e:
        logger.error(f"Gemini Official API transcription error: {e}")
        raise

async def transcribe_audio_segment_chat_fallback(
    segment_path: str,
    transcription_context: str = ""
) -> str:
    """
    Fallback transcription using chat completions with base64 audio
    """
    if not TRANSCRIPTION_API_KEY:
        raise RuntimeError("TRANSCRIPTION_API_KEY not configured")

    headers = {
        "Authorization": f"Bearer {TRANSCRIPTION_API_KEY}",
        "Content-Type": "application/json"
    }

    try:
        # Read and encode audio file
        with open(segment_path, 'rb') as audio_file:
            audio_data = base64.b64encode(audio_file.read()).decode('utf-8')

        payload = {
            "model": TRANSCRIPTION_MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": build_transcription_instruction(transcription_context)
                        },
                        {
                            "type": "input_audio",
                            "input_audio": {
                                "data": audio_data,
                                "format": "mp3"
                            }
                        }
                    ]
                }
            ]
        }

        session = SessionManager.get_session()
        response = await asyncio.to_thread(
            session.post,
            TRANSCRIPTION_API_ENDPOINT,
            headers=headers,
            json=payload,
            timeout=300
        )

        response.raise_for_status()
        response_data = response.json()

        if 'choices' in response_data and len(response_data['choices']) > 0:
            return response_data['choices'][0]['message']['content'].strip()

        return ""

    except Exception as e:
        logger.error(f"Transcription fallback API error: {e}")
        raise

async def transcribe_audio_segment(
    segment_path: str,
    transcription_context: str = ""
) -> str:
    """
    Transcribe audio segment with priority:
    1) Gemini Official API (primary)
    2) Chat Completions with Audio (fallback)
    """
    # Primary
    if GEMINI_API_KEY:
        try:
            logger.info("🎯 Transcription path: Gemini Official API (primary)")
            text = await transcribe_audio_segment_gemini_official(
                segment_path,
                transcription_context=transcription_context
            )
            if text:
                return text
            logger.warning("Gemini Official returned empty text; trying fallback...")
        except Exception as e:
            logger.warning(f"Gemini Official failed; fallback to chat-completions: {e}")

    # Fallback
    if TRANSCRIPTION_API_KEY:
        logger.info("🛟 Transcription path: Chat Completions Audio (fallback)")
        return await transcribe_audio_segment_chat_fallback(
            segment_path,
            transcription_context=transcription_context
        )

    raise RuntimeError("No transcription backend available (primary and fallback unavailable)")

async def transcribe_audio_segment_with_retry(
    segment_path: str,
    segment_index: int,
    total_segments: int,
    transcription_context: str = ""
) -> str:
    """
    Retry wrapper for segment transcription.
    Retries transient API/network failures with exponential backoff.
    """
    last_error = None

    for attempt in range(1, TRANSCRIPTION_MAX_RETRIES + 1):
        try:
            if attempt > 1:
                logger.info(
                    f"🔁 Retrying segment {segment_index}/{total_segments} "
                    f"(attempt {attempt}/{TRANSCRIPTION_MAX_RETRIES})"
                )
            return await transcribe_audio_segment(
                segment_path,
                transcription_context=transcription_context
            )

        except Exception as e:
            last_error = e
            is_last_attempt = attempt == TRANSCRIPTION_MAX_RETRIES

            if is_last_attempt:
                logger.error(
                    f"❌ Segment {segment_index}/{total_segments} failed after "
                    f"{TRANSCRIPTION_MAX_RETRIES} attempts: {e}"
                )
                break

            # Exponential backoff with jitter
            delay = (TRANSCRIPTION_RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1))) + random.uniform(
                0, TRANSCRIPTION_RETRY_JITTER_SECONDS
            )
            logger.warning(
                f"⚠️ Segment {segment_index}/{total_segments} transcription failed "
                f"(attempt {attempt}/{TRANSCRIPTION_MAX_RETRIES}): {e}. "
                f"Retrying in {delay:.2f}s..."
            )
            await asyncio.sleep(delay)

    raise last_error

async def transcribe_audio_file_streaming(
    file_path: str,
    filename: str,
    task_id: int,
    initial_progress: int = 0,
    transcription_context: str = ""
) -> str:
    """
    Process audio from disk -> FFmpeg (64k Mono) -> Transcription API

    NOTE:
    - This function does NOT delete `file_path`.
    - Caller is responsible for input file lifecycle.
    """
    duration_seconds = await get_audio_duration(file_path)

    if duration_seconds == 0:
        duration_seconds = SEGMENT_DURATION

    await update_task(task_id, audio_duration=duration_seconds)

    num_segments = (duration_seconds // SEGMENT_DURATION) + (
        1 if duration_seconds % SEGMENT_DURATION else 0
    )

    full_text: List[str] = []
    logger.info(f"📁 Processing {duration_seconds/60:.1f}min → {num_segments} segments")

    progress_range = 90 - initial_progress

    for i in range(num_segments):
        segment_path = os.path.join(SEGMENT_DIR, f"seg_{task_id}_{i}.mp3")

        try:
            start_sec = i * SEGMENT_DURATION
            end_sec = min((i + 1) * SEGMENT_DURATION, duration_seconds)

            logger.info(f"🔄 Segment {i+1}/{num_segments} ({start_sec}s-{end_sec}s)")

            SILENCE_REMOVAL_FILTER = (
                'silenceremove='
                'start_periods=1:start_duration=0.50:start_threshold=-40dB:'
            )

            audio_filters = [
                SILENCE_REMOVAL_FILTER,
                'loudnorm'
            ]

            # Extract segment
            result = subprocess.run([
                'ffmpeg', '-y',
                '-ss', str(start_sec),
                '-t', str(SEGMENT_DURATION),
                '-i', file_path,
                '-filter:a', ','.join(audio_filters),
                '-ar', '16000',
                '-ac', '1',
                '-b:a', '64k',
                '-acodec', 'libmp3lame',
                '-vn',
                segment_path
            ],
                capture_output=True,
                timeout=600,
                encoding='utf-8',
                errors='ignore'
            )

            if result.returncode != 0 or not os.path.exists(segment_path):
                logger.error(f"FFmpeg failed for segment {i+1}")
                full_text.append(f"[片段 {i+1}錯誤:提取失敗]")
                continue

            # Transcribe segment
            logger.info(f"🤖 Transcribing segment {i+1}...")
            text = await transcribe_audio_segment_with_retry(
                segment_path=segment_path,
                segment_index=i + 1,
                total_segments=num_segments,
                transcription_context=transcription_context
            )

            if text:
                full_text.append(text)
                logger.info(f"✅ Segment {i+1} complete")
            else:
                full_text.append(f"[片段 {i+1}: 無內容]")

            # Cleanup segment file
            try:
                os.remove(segment_path)
            except:
                pass

            # Update progress
            segment_progress = int(initial_progress + ((i + 1) / num_segments) * progress_range)
            await update_task(task_id, progress=segment_progress)

        except Exception as e:
            logger.error(f"Segment {i+1} error: {e}")
            full_text.append(f"[片段 {i+1} 錯誤: {str(e)[:100]}]")
            if os.path.exists(segment_path):
                try:
                    os.remove(segment_path)
                except:
                    pass

    return "\n\n".join(full_text)

# ============================================================================ #
# GROK-3 SUMMARY (Custom Prompt)
# ============================================================================ #

DEFAULT_SUMMARY_PROMPT = (
    "請根據以下演講稿進行分析，並以繁體中文回答：\n"
    "1. 回答以下問題並以a, b, c 格式列點(只給答案)：\n"
    "   a. 講者是否為安利的領袖？(回答：是/否)\n"
    "   b. 講者的名字 (若檔名和演講稿未提及，則回答：未提及)\n"
    "   c. 演講的主題 (若檔名和演講稿未提及，則回答：未提及)\n"
    "2. 請詳細歸納演講內容。\n\n"
)

async def summarize_with_grok(
    transcript: str,
    task_id: int,
    filename: str = "",
    custom_prompt: Optional[str] = None
) -> Tuple[str, str]:
    """
    Generate AI summary using Grok-3 API via bltcy.ai
    """

    headers = {
        "Authorization": GROK_API_AUTHORIZATION_HEADER,
        "Content-Type": "application/json"
    }

    filename_context = f"檔案名稱: {filename}\n" if filename else ""

    # Use custom prompt if provided, otherwise default
    if custom_prompt and custom_prompt.strip():
        prompt = f"{custom_prompt.strip()}\n\n{filename_context}演講稿:\n{transcript}"
    else:
        prompt = f"{DEFAULT_SUMMARY_PROMPT}{filename_context}演講稿:\n{transcript}"

    payload = {
        "model": GROK_MODEL_NAME,
        "messages": [
            {
                "role": "user",
                "content": prompt
            }
        ],
        "temperature": 0.7,
        "max_tokens": 8192
    }

    try:
        logger.info(f"🤖 Calling Grok-3 API for summary...")
        await update_task(task_id, progress=95)

        session = SessionManager.get_session()
        response = await asyncio.to_thread(
            session.post,
            GROK_API_ENDPOINT,
            headers=headers,
            json=payload,
            timeout=120
        )

        response.raise_for_status()
        response_data = response.json()

        if 'choices' in response_data and len(response_data['choices']) > 0:
            choice = response_data['choices'][0]
            if 'message' in choice and 'content' in choice['message']:
                summary_text = choice['message']['content'].strip()
                logger.info(f"✅ Grok-3 summary generated successfully")
                return summary_text, ""

        error = f"Unexpected response structure: {json.dumps(response_data)}"
        logger.error(f"❌ Grok-3 API Error: {error}")
        return "", error

    except requests.exceptions.HTTPError:
        error = f"HTTP {response.status_code}: {response.text}"
        logger.error(f"❌ Grok-3 HTTP Error: {error}")
        return "", error
    except Exception as e:
        error = f"Unexpected error: {str(e)}"
        logger.error(f"❌ Grok-3 Error: {error}")
        return "", error

# ============================================================================ #
# BACKWARD COMPATIBILITY
# ============================================================================ #

async def summarize_with_gemini(
    transcript: str,
    task_id: int,
    filename: str = "",
    custom_prompt: Optional[str] = None
) -> Tuple[str, str]:
    """
    Wrapper function for backward compatibility
    """
    return await summarize_with_grok(transcript, task_id, filename, custom_prompt)