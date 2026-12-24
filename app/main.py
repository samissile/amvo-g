# app/main.py
from fastapi import FastAPI, File, UploadFile, HTTPException, Form, Request, Depends, BackgroundTasks, Response, Cookie
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import secrets
import os
import logging
import aiofiles
import asyncio
import glob
import atexit
import tempfile
import hashlib
from typing import List, Optional
from datetime import datetime, timedelta
from dotenv import load_dotenv

from app.transcriber import transcribe_audio_file_streaming, summarize_with_gemini, get_audio_duration
from app.db import (
    create_task, update_task, get_task, get_tasks_for_key,
    init_db, cleanup_old_tasks,
    create_session, get_session, delete_session, cleanup_old_sessions
)
from app.youtube_downloader import download_audio_from_url

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

load_dotenv()

app = FastAPI(title="Amway Speech AI")

# === CONFIG ===
VALID_API_KEY_HASH = os.getenv("VALID_API_KEY_HASH")
API_KEY_SALT = os.getenv("API_KEY_SALT")
SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "24"))
COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "amvo_session")
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true").lower() in ("true", "1", "yes")

if not VALID_API_KEY_HASH or not API_KEY_SALT:
    raise ValueError("❌ VALID_API_KEY_HASH or API_KEY_SALT not set in .env")

STATIC_DIR = os.path.join(os.path.dirname(__file__), 'static')

RESULTS_DIR = os.getenv("RESULTS_DIR", os.path.join(os.path.dirname(__file__), 'results'))

# Temp files should stay in /tmp (non-persistent) for speed
UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "audio_uploads")
SEGMENT_DIR = os.path.join(tempfile.gettempdir(), "segments")
YT_DOWNLOAD_DIR = os.path.join(tempfile.gettempdir(), "yt_downloads")

# Create all directories
for directory in [RESULTS_DIR, UPLOAD_DIR, SEGMENT_DIR, YT_DOWNLOAD_DIR]:
    os.makedirs(directory, exist_ok=True)

logger.info(f"📁 Results: {RESULTS_DIR}")
logger.info(f"📁 Upload: {UPLOAD_DIR}")
logger.info(f"📁 YouTube: {YT_DOWNLOAD_DIR}")

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=STATIC_DIR)

# === SECURITY UTILS ===
def hash_api_key(raw_key: str) -> str:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        raw_key.encode("utf-8"),
        API_KEY_SALT.encode("utf-8"),
        200_000
    )
    return dk.hex()

def verify_api_key(raw_key: str) -> bool:
    if not raw_key:
        return False
    hashed = hash_api_key(raw_key)
    return secrets.compare_digest(hashed, VALID_API_KEY_HASH)

# === SESSION AUTH ===
async def get_current_user_hash(
    session_id: Optional[str] = Cookie(default=None, alias=COOKIE_NAME)
):
    if not session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    session = await get_session(session_id)
    if not session:
        raise HTTPException(status_code=401, detail="Session invalid")

    # Check expiry
    expires_at = datetime.strptime(session.expires_at, "%Y-%m-%d %H:%M:%S")
    if expires_at < datetime.utcnow():
        await delete_session(session_id)
        raise HTTPException(status_code=401, detail="Session expired")

    return session.api_key_hash

# === CLEANUP ===
def cleanup_temp_files():
    logger.info("🧹 Cleaning up temporary files...")
    for directory in [UPLOAD_DIR, SEGMENT_DIR, YT_DOWNLOAD_DIR]:
        pattern = os.path.join(directory, "*")
        for file in glob.glob(pattern):
            try:
                os.remove(file)
                logger.debug(f"Deleted: {file}")
            except Exception as e:
                logger.warning(f"Failed to delete {file}: {e}")

async def cleanup_old_temp_files():
    """Delete temp files older than 1 hours"""
    now = datetime.now()
    cutoff = now - timedelta(hours=1)

    for directory in [UPLOAD_DIR, SEGMENT_DIR, YT_DOWNLOAD_DIR]:
        pattern = os.path.join(directory, "*")
        for file in glob.glob(pattern):
            try:
                file_time = datetime.fromtimestamp(os.path.getmtime(file))
                if file_time < cutoff:
                    os.remove(file)
                    logger.info(f"🧹 Deleted old temp: {file}")
            except Exception as e:
                logger.warning(f"Cleanup failed: {e}")

async def cleanup_old_result_files(days_old: int = 5):
    """Delete result files older than 5 days"""
    now = datetime.now()
    cutoff = now - timedelta(days=days_old)

    pattern = os.path.join(RESULTS_DIR, "result_*.txt")
    for file in glob.glob(pattern):
        try:
            file_time = datetime.fromtimestamp(os.path.getmtime(file))
            if file_time < cutoff:
                os.remove(file)
                logger.info(f"🧹 Deleted old result: {file}")
        except Exception as e:
            logger.warning(f"Cleanup failed: {e}")

async def periodic_cleanup():
    """Run cleanup every 30 minutes"""
    while True:
        await asyncio.sleep(1800)
        await cleanup_old_temp_files()
        await cleanup_old_result_files(days_old=10)
        try:
            await cleanup_old_tasks(days_old=10)
            await cleanup_old_sessions()
        except Exception as e:
            logger.error(f"DB cleanup failed: {e}")

atexit.register(cleanup_temp_files)

# === STARTUP/SHUTDOWN ===
@app.on_event("startup")
async def startup_event():
    await init_db()
    await cleanup_old_tasks(days_old=10)
    await cleanup_old_sessions()
    await cleanup_old_result_files(days_old=10)
    asyncio.create_task(periodic_cleanup())
    logger.info("✅ App started with YouTube + batch processing (10-day retention)")

@app.on_event("shutdown")
async def shutdown_event():
    cleanup_temp_files()
    import gc
    gc.collect()
    logger.info("👋 Shutdown complete")

# === ROUTES ===
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})

@app.post("/auth")
async def auth(api_key: str = Form(...)):
    if not verify_api_key(api_key):
        raise HTTPException(status_code=401, detail="Invalid API key")
    session_id = secrets.token_urlsafe(32)
    expires = datetime.utcnow() + timedelta(hours=SESSION_TTL_HOURS)
    await create_session(session_id, hash_api_key(api_key), expires)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key=COOKIE_NAME,
        value=session_id,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=SESSION_TTL_HOURS * 3600
    )
    return resp

@app.post("/logout")
async def logout(session_id: Optional[str] = Cookie(default=None, alias=COOKIE_NAME)):
    if session_id:
        await delete_session(session_id)
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response

@app.get("/", response_class=HTMLResponse)
async def home(request: Request, session_id: Optional[str] = Cookie(default=None, alias=COOKIE_NAME)):
    # Not logged in -> redirect to login page
    if not session_id:
        return RedirectResponse(url="/login", status_code=303)

    session = await get_session(session_id)
    if not session:
        return RedirectResponse(url="/login", status_code=303)

    # Check expiry
    try:
        expires_at = datetime.strptime(session.expires_at, "%Y-%m-%d %H:%M:%S")
    except Exception:
        await delete_session(session_id)
        return RedirectResponse(url="/login", status_code=303)

    if expires_at < datetime.utcnow():
        await delete_session(session_id)
        return RedirectResponse(url="/login", status_code=303)

    tasks = await get_tasks_for_key(session.api_key_hash)
    return templates.TemplateResponse("status.html", {"request": request, "tasks": tasks})

@app.post("/transcribe")
async def transcribe_files(
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
    summarize: str = Form("true"),
    custom_prompt: str = Form(""),
    transcription_context: str = Form(""),
    api_key_hash: str = Depends(get_current_user_hash)
):
    """Handle multiple file uploads"""
    if not files or all(f.filename == '' for f in files):
        raise HTTPException(400, "No files provided")

    summarize_bool = summarize.lower() in ("true", "on", "1")
    task_ids = []

    for file in files:
        if file.filename == '':
            continue

        ALLOWED_EXTENSIONS = {
            ".mp3", ".m4a", ".wav", ".aac", ".flac",
            ".ogg", ".opus", ".wma", ".webm", ".mp4", ".mkv"
        }

        _, ext = os.path.splitext(file.filename.lower())
        if ext not in ALLOWED_EXTENSIONS:
            logger.warning(f"Skipping unsupported: {file.filename} (ext={ext})")
            continue

        temp_filename = f"upload_{secrets.token_hex(8)}_{file.filename}"
        temp_path = os.path.join(UPLOAD_DIR, temp_filename)
        file_size = 0

        try:
            logger.info(f"📥 Streaming upload: {file.filename}")
            async with aiofiles.open(temp_path, 'wb') as f:
                while chunk := await file.read(8192):
                    await f.write(chunk)
                    file_size += len(chunk)

            logger.info(f"✅ Upload complete: {file_size / 1024 / 1024:.2f}MB")

            if file_size > 500 * 1024 * 1024:
                os.remove(temp_path)
                continue

            audio_duration = await get_audio_duration(temp_path)
            task_id = await create_task(
                api_key_hash,
                file.filename,
                file_size,
                audio_duration,
                source_type="upload"
            )

            background_tasks.add_task(
                process_audio_from_file,
                temp_path,
                file.filename,
                summarize_bool,
                task_id,
                custom_prompt,
                transcription_context
            )

            task_ids.append(task_id)

        except Exception as e:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            logger.error(f"Upload failed: {e}")

    if not task_ids:
        raise HTTPException(400, "No valid files")

    return {"task_ids": task_ids, "message": f"{len(task_ids)} tasks started"}

async def extract_video_title(url: str) -> str:
    """
    Extract video title from URL without downloading
    Returns title or a fallback name
    """
    try:
        from app.youtube_downloader import extract_title_only
        title = await extract_title_only(url)
        return title if title else "YouTube Video"
    except Exception as e:
        logger.warning(f"Failed to extract title: {e}")
        if 'youtube.com' in url or 'youtu.be' in url:
            return "YouTube Video"
        elif 'vimeo.com' in url:
            return "Vimeo Video"
        else:
            return "Video"

@app.post("/transcribe-youtube")
async def transcribe_youtube(
    background_tasks: BackgroundTasks,
    urls: str = Form(...),
    summarize: str = Form("true"),
    custom_prompt: str = Form(""),
    transcription_context: str = Form(""),
    api_key_hash: str = Depends(get_current_user_hash)
):
    """Handle multiple YouTube URLs"""
    logger.info(f"📥 Received YouTube request with URLs: {urls[:100]}")

    # Parse URLs
    url_list = []
    for line in urls.split('\n'):
        line = line.strip()
        if line and (line.startswith('http://') or line.startswith('https://')):
            url_list.append(line)

    logger.info(f"📊 Parsed {len(url_list)} URLs from input")

    if not url_list:
        logger.error(f"❌ No valid URLs found in: {urls}")
        raise HTTPException(400, "No valid URLs provided")

    summarize_bool = summarize.lower() in ("true", "on", "1")
    task_ids = []

    for idx, url in enumerate(url_list):
        try:
            logger.info(f"🔗 Creating task for URL {idx+1}: {url}")

            title = await extract_video_title(url)

            task_id = await create_task(
                api_key_hash=api_key_hash,
                filename=title,
                file_size=0,
                audio_duration=0,
                source_type="youtube",
                source_url=url
            )

            logger.info(f"✅ Task {task_id} created for: {title}")

            background_tasks.add_task(
                process_youtube_url,
                url,
                summarize_bool,
                task_id,
                custom_prompt,
                transcription_context
            )

            task_ids.append(task_id)

        except Exception as e:
            logger.error(f"❌ Failed to create task for URL {idx+1} ({url}): {e}", exc_info=True)

    if not task_ids:
        logger.error("❌ No tasks were created")
        raise HTTPException(400, "Failed to create tasks for any URLs")

    logger.info(f"✅ Created {len(task_ids)} tasks")
    return {"task_ids": task_ids, "message": f"{len(task_ids)} YouTube tasks started"}

async def process_youtube_url(
    url: str,
    summarize: bool,
    task_id: int,
    custom_prompt: str,
    transcription_context: str = ""
):
    """Download from YouTube and process"""
    temp_path = None

    try:
        await update_task(task_id, status='downloading', progress=5)

        try:
            temp_path, title, duration = await download_audio_from_url(url, task_id)
        except ValueError as e:
            error_msg = str(e)
            if "not available" in error_msg.lower():
                error_msg = "YouTube 限制了此影片的下載。請稍後重試或嘗試其他影片。"
            elif "403" in error_msg:
                error_msg = "存取被拒絕。YouTube 可能已封鎖此請求。"
            logger.error(f"❌ YouTube task {task_id} failed: {error_msg}")
            # Standardized terminal state: all errors end at 100%
            await update_task(task_id, status='error', progress=100, error=error_msg)
            return

        file_size = os.path.getsize(temp_path)
        await update_task(
            task_id,
            status='processing',
            progress=10,
            file_size=file_size,
            audio_duration=duration,
            filename=title
        )

        await process_audio_from_file(
                    temp_path,
                    title,
                    summarize,
                    task_id,
                    custom_prompt,
                    transcription_context,
                    initial_progress=10
                )

    except Exception as e:
        logger.error(f"❌ YouTube task {task_id} failed: {e}")
        # Standardized terminal state: all errors end at 100%
        await update_task(task_id, status='error', progress=100, error=str(e))

    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
                logger.info(f"🧹 Deleted YouTube download")
            except Exception as e:
                logger.warning(f"Failed to delete: {e}")

async def process_audio_from_file(
    file_path: str,
    filename: str,
    summarize: bool,
    task_id: int,
    custom_prompt: str,
    transcription_context: str = "",
    initial_progress: int = 0
):
    """Process audio file (from upload or YouTube).

    File lifecycle owner:
    - This function owns and deletes `file_path` in finally.
    """
    result_file_path = None

    try:
        transcript = await transcribe_audio_file_streaming(
            file_path,
            filename,
            task_id,
            initial_progress=initial_progress,
            transcription_context=transcription_context
        )

        if not summarize:
            result = transcript
        else:
            summary, info = await summarize_with_gemini(transcript, task_id, filename, custom_prompt)
            result = (
                "================================================\n"
                "AI 演講內容總結:\n"
                "================================================\n"
                f"{summary}\n\n"
                "================================================\n"
                "完整轉錄文字稿:\n"
                "================================================\n"
                f"{transcript}"
            )

        result_file_path = os.path.join(RESULTS_DIR, f"result_{task_id}.txt")
        async with aiofiles.open(result_file_path, 'w', encoding='utf-8') as f:
            await f.write(result)

        logger.info(f"💾 Result saved: {result_file_path}")

        await update_task(task_id, status='done', progress=100, result_file=result_file_path)
        logger.info(f"✅ Task {task_id} completed")

    except Exception as e:
        logger.error(f"❌ Task {task_id} failed: {e}")
        await update_task(task_id, status='error', progress=100, error=str(e))

    finally:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
                logger.info(f"🧹 Deleted input file: {file_path}")
            except Exception as e:
                logger.warning(f"Failed to delete input file {file_path}: {e}")

@app.get("/status/{task_id}")
async def get_status(task_id: int, api_key_hash: str = Depends(get_current_user_hash)):
    task = await get_task(task_id)
    if not task or task.api_key != api_key_hash:
        raise HTTPException(404, "Task not found")

    has_result = task.result_file and os.path.exists(task.result_file)

    return {
        "status": task.status,
        "progress": task.progress,
        "error": task.error,
        "has_result": has_result,
        "file_size": task.file_size,
        "audio_duration": task.audio_duration,
        "filename": task.filename,
        "source_type": getattr(task, 'source_type', 'upload')
    }

@app.get("/download/{task_id}")
async def download(task_id: int, api_key_hash: str = Depends(get_current_user_hash)):
    task = await get_task(task_id)
    if not task or task.api_key != api_key_hash:
        raise HTTPException(404, "Task not found")

    if task.status != 'done' or not task.result_file:
        raise HTTPException(400, "Task not ready")

    if not os.path.exists(task.result_file):
        raise HTTPException(404, "Result file not found")

    original_name = task.filename.rsplit('.', 1)[0]
    download_filename = f"{original_name}_result.txt"

    from urllib.parse import quote
    filename_utf8 = quote(download_filename.encode('utf-8'), safe='')

    return FileResponse(
        path=task.result_file,
        media_type="text/plain; charset=utf-8",
        filename=download_filename,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename_utf8}"
        }
    )

@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "features": ["file_upload", "youtube_download", "batch_processing"],
        "cleanup_days": 5,
        "max_file_size_mb": 500
    }

# ==========================================
# 🍪 COOKIE MANAGEMENT (HOT SWAP)
# ==========================================

@app.get("/admin/cookies", response_class=HTMLResponse)
async def cookies_page(request: Request, api_key_hash: str = Depends(get_current_user_hash)):
    """Simple page to upload new cookies.txt"""
    html_content = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Update Cookies</title>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
            body { font-family: sans-serif; display:flex; justify-content:center; align-items:center; height:100vh; background:#f0f2f5; margin:0;}
            .box { background: white; padding: 40px; border-radius: 10px; box-shadow: 0 4px 12px rgba(0,0,0,0.1); text-align: center; max-width: 400px; width: 100%; }
            button { background: #2d8659; color: white; border: none; padding: 12px 24px; border-radius: 5px; cursor: pointer; font-size: 16px; margin-top: 15px; width: 100%; }
            button:hover { background: #1b5e3f; }
            input { margin-bottom: 15px; width: 100%; box-sizing: border-box; padding: 10px; border: 1px solid #ccc; border-radius: 5px; }
            h1 { color: #333; margin-top: 0; }
            p { color: #666; font-size: 14px; }
        </style>
    </head>
    <body>
        <div class="box">
            <h1>🍪 Update Cookies</h1>
            <p>Upload a fresh <code>cookies.txt</code> to fix YouTube download errors.</p>
            <form action="/admin/cookies" method="post" enctype="multipart/form-data">
                <input type="file" name="file" accept=".txt" required>
                <button type="submit">Upload & Apply</button>
            </form>
        </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)

@app.post("/admin/cookies")
async def upload_cookies(
    file: UploadFile = File(...),
    api_key_hash: str = Depends(get_current_user_hash)
):
    # Save to Persistent Storage
    save_dir = "/mnt/data"
    if not os.path.exists(save_dir):
        save_dir = os.getcwd()

    file_path = os.path.join(save_dir, "cookies.txt")

    try:
        content = await file.read()

        # Basic Validation: Check for Netscape format indicators
        if b"FALSE" not in content and b"TRUE" not in content and b"google.com" not in content:
            raise HTTPException(400, "Invalid format. Please use 'Get cookies.txt LOCALLY' extension.")

        async with aiofiles.open(file_path, 'wb') as f:
            await f.write(content)

        logger.info(f"✅ Cookies updated manually at {file_path}")
        return HTMLResponse(content=f"""
            <div style="font-family:sans-serif; text-align:center; padding:50px;">
                <h1 style="color:green;">✅ Cookies Updated!</h1>
                <p>New cookies saved to: {file_path}</p>
                <p><b>The app will now use these cookies immediately.</b></p>
                <a href="/" style="color:#2d8659; text-decoration:none; font-weight:bold;">Back to Home</a>
            </div>
        """)

    except Exception as e:
        logger.error(f"Cookie upload failed: {e}")
        raise HTTPException(500, f"Failed to save file: {e}")

# ==========================================
# 🔐 ADMIN: HASH GENERATOR (INLINE, NO SAVE)
# ==========================================
@app.get("/admin/hash", response_class=HTMLResponse)
async def admin_hash_page(request: Request, api_key_hash: str = Depends(get_current_user_hash)):
    html_content = """
    <!DOCTYPE html>
    <html lang="zh-TW">
    <head>
      <meta charset="UTF-8">
      <title>API Key Hash 產生器</title>
      <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
      <style>
        body { font-family: sans-serif; background:#f4f7fa; margin:0; padding:30px; }
        .box { max-width: 560px; margin:auto; background:white; padding:30px; border-radius:12px; box-shadow:0 4px 20px rgba(0,0,0,0.08);}
        h1 { margin-top:0; color:#2d8659; }
        input, textarea, button {
          width: 100%; padding:12px; border-radius:8px; border:1px solid #ddd; box-sizing:border-box;
          font-size:16px; margin-top:10px;
        }
        button { background:#2d8659; color:white; border:none; cursor:pointer; font-weight:600; }
        button:hover { background:#1b5e3f; }
        .hint { font-size:13px; color:#666; margin-top:10px;}
        .hash-box { background:#f6f8fa; padding:12px; border-radius:8px; margin-top:15px; font-family:monospace; word-break:break-all;}
        .back { display:inline-block; margin-top:15px; color:#2d8659; text-decoration:none; font-weight:600;}
      </style>
    </head>
    <body>
      <div class="box">
        <h1>🔐 API Key Hash 產生器</h1>
        <form method="post" action="/admin/hash">
          <label>輸入原始 API Key：</label>
          <input type="password" name="raw_key" placeholder="API Key..." required>

          <button type="submit">產生 Hash</button>
          <p class="hint">⚠️ Hash 只會顯示於此頁面，不會保存至資料庫。</p>
        </form>

        <a class="back" href="/">← 返回首頁</a>
      </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)

@app.post("/admin/hash", response_class=HTMLResponse)
async def admin_hash_generate(
    request: Request,
    raw_key: str = Form(...),
    api_key_hash: str = Depends(get_current_user_hash)
):
    generated = hash_api_key(raw_key)  # DO NOT SAVE

    html_content = f"""
    <!DOCTYPE html>
    <html lang="zh-TW">
    <head>
      <meta charset="UTF-8">
      <title>API Key Hash 產生器</title>
      <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
      <style>
        body {{ font-family: sans-serif; background:#f4f7fa; margin:0; padding:30px; }}
        .box {{ max-width: 560px; margin:auto; background:white; padding:30px; border-radius:12px; box-shadow:0 4px 20px rgba(0,0,0,0.08);}}
        h1 {{ margin-top:0; color:#2d8659; }}
        input, textarea, button {{
          width: 100%; padding:12px; border-radius:8px; border:1px solid #ddd; box-sizing:border-box;
          font-size:16px; margin-top:10px;
        }}
        button {{ background:#2d8659; color:white; border:none; cursor:pointer; font-weight:600; }}
        button:hover {{ background:#1b5e3f; }}
        .hint {{ font-size:13px; color:#666; margin-top:10px;}}
        .hash-box {{ background:#f6f8fa; padding:12px; border-radius:8px; margin-top:15px; font-family:monospace; word-break:break-all;}}
        .copy-btn {{ background:#ff9800; margin-top:10px; }}
        .copy-btn:hover {{ background:#f57c00; }}
        .back {{ display:inline-block; margin-top:15px; color:#2d8659; text-decoration:none; font-weight:600;}}
        .copied {{ color:#2d8659; font-size:13px; display:none; margin-top:8px; }}
      </style>
    </head>
    <body>
      <div class="box">
        <h1>🔐 API Key Hash 產生器</h1>
        <form method="post" action="/admin/hash">
          <label>輸入原始 API Key：</label>
          <input type="password" name="raw_key" placeholder="API Key..." required>
          <button type="submit">再次產生</button>
          <p class="hint">⚠️ Hash 只會顯示於此頁面，不會保存至資料庫。</p>
        </form>

        <div class="hash-box" id="hashValue">{generated}</div>
        <button class="copy-btn" type="button" onclick="copyHash()">複製 Hash</button>
        <div id="copiedMsg" class="copied">✅ 已複製到剪貼簿</div>

        <div class="hint">請將此值放入 .env 的 <b>VALID_API_KEY_HASH</b></div>

        <a class="back" href="/">← 返回首頁</a>
      </div>

      <script>
        function copyHash() {{
          const text = document.getElementById('hashValue').innerText;
          navigator.clipboard.writeText(text).then(() => {{
            const msg = document.getElementById('copiedMsg');
            msg.style.display = 'block';
            setTimeout(() => msg.style.display = 'none', 2000);
          }});
        }}
      </script>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)