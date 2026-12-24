import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlparse

import httpx
import yt_dlp
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("instagram-video-bot")

app = FastAPI(title="Instagram Video Downloader API", version="1.2.0")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API_SECRET = os.getenv("API_SHARED_SECRET", "").strip()
COOKIES_TEXT = os.getenv("INSTAGRAM_COOKIES_TEXT", "")
DOWNLOAD_TIMEOUT = max(30, int(os.getenv("DOWNLOAD_TIMEOUT", "300")))
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "2")))

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}" if BOT_TOKEN else ""
JOB_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

ALLOWED_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
ALLOWED_PATH_RE = re.compile(r"^/(reel|reels|p|tv)/", re.IGNORECASE)
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}


class DownloadRequest(BaseModel):
    url: str = Field(min_length=10, max_length=2048)
    chat_id: int


def validate_instagram_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)

    if parsed.scheme != "https":
        raise ValueError("Yalnızca HTTPS Instagram bağlantıları desteklenir.")
    if parsed.username or parsed.password:
        raise ValueError("Bağlantıda kimlik bilgisi bulunamaz.")
    if parsed.port not in (None, 443):
        raise ValueError("Geçersiz bağlantı noktası.")

    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError("Yalnızca herkese açık Instagram bağlantıları desteklenir.")

    if not ALLOWED_PATH_RE.match(parsed.path or ""):
        raise ValueError("Desteklenmeyen Instagram içeriği.")

    return cleaned


def create_cookie_file(directory: Path) -> Optional[str]:
    if not COOKIES_TEXT or not COOKIES_TEXT.strip():
        return None
    if "# Netscape HTTP Cookie File" not in COOKIES_TEXT and "\t" not in COOKIES_TEXT:
        logger.warning("INSTAGRAM_COOKIES_TEXT format looks invalid; skipping cookie file.")
        return None

    cookie_path = directory / "instagram_cookies.txt"
    cookie_path.write_text(COOKIES_TEXT, encoding="utf-8")
    try:
        os.chmod(cookie_path, 0o600)
    except OSError:
        pass
    return str(cookie_path)


def detect_mime_type(path: Path) -> str:
    ext = path.suffix.lower()
    return {
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".webm": "video/webm",
        ".mkv": "video/x-matroska",
        ".m4v": "video/mp4",
    }.get(ext, "video/mp4")


def probe_video_dimensions(video_path: Path) -> Tuple[Optional[int], Optional[int]]:
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None, None

    try:
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:stream_tags=rotate",
                "-show_entries",
                "stream_side_data=rotation",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None, None

        payload = json.loads(proc.stdout)
        streams = payload.get("streams") or []
        if not streams:
            return None, None

        stream = streams[0]
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
        if width <= 0 or height <= 0:
            return None, None

        rotation = 0
        tags = stream.get("tags") or {}
        if "rotate" in tags:
            try:
                rotation = int(float(tags["rotate"]))
            except (TypeError, ValueError):
                rotation = 0

        if rotation == 0:
            for side in stream.get("side_data_list") or []:
                if "rotation" in side:
                    try:
                        rotation = int(float(side["rotation"]))
                        break
                    except (TypeError, ValueError):
                        pass

        if abs(rotation) % 180 == 90:
            width, height = height, width

        return width, height
    except Exception:
        logger.debug("ffprobe dimension check failed", exc_info=True)
        return None, None


def _run_yt_dlp_subprocess(url: str, out_dir: Path, cookie_file: Optional[str]) -> Path:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg binary not found")

    output_template = str(out_dir / "video.%(ext)s")
    opts = {
        "outtmpl": output_template,
        "format": "bestvideo*+bestaudio/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "socket_timeout": 30,
        "continuedl": False,
        "overwrites": True,
        "cachedir": False,
        "restrictfilenames": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.instagram.com/",
        },
    }
    if cookie_file:
        opts["cookiefile"] = cookie_file

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

    if not info:
        raise RuntimeError("empty media response")

    candidates = [
        p
        for p in out_dir.iterdir()
        if p.is_file() and p.name.startswith("video.") and p.suffix.lower() in VIDEO_EXTS
    ]
    if not candidates:
        raise RuntimeError("empty media response")

    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    video_path = candidates[0]
    if video_path.stat().st_size <= 0:
        raise RuntimeError("empty media response")

    return video_path


def download_instagram_video_sync(url: str, out_dir: Path, cookie_file: Optional[str]) -> Path:
    return _run_yt_dlp_subprocess(url, out_dir, cookie_file)


async def send_telegram_message(chat_id: int, text: str) -> bool:
    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is missing")
        return False

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{TELEGRAM_API}/sendMessage",
                json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            )
            data = resp.json() if resp.content else {}
            if not resp.is_success or not data.get("ok"):
                logger.error("Telegram sendMessage failed: status=%s", resp.status_code)
                return False
            return True
    except Exception:
        logger.exception("Telegram sendMessage exception")
        return False


def send_video_sync(chat_id: int, video_path: Path) -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Telegram bot token is missing")

    mime_type = detect_mime_type(video_path)
    width, height = probe_video_dimensions(video_path)

    data = {
        "chat_id": str(chat_id),
        "supports_streaming": "true",
        "caption": "✅ Instagram videon hazır!",
    }
    if width and height:
        data["width"] = str(width)
        data["height"] = str(height)

    with video_path.open("rb") as video_file:
        resp = httpx.post(
            f"{TELEGRAM_API}/sendVideo",
            data=data,
            files={"video": (video_path.name, video_file, mime_type)},
            timeout=httpx.Timeout(300, connect=30),
        )

    try:
        resp_json = resp.json()
    except Exception:
        resp_json = {}

    if not resp.is_success or not resp_json.get("ok"):
        desc = resp_json.get("description", f"Telegram HTTP {resp.status_code}")
        raise RuntimeError(f"Telegram video upload failed: {desc}")


def classify_error(error: Exception) -> str:
    msg = str(error).lower()

    if "ffmpeg binary not found" in msg or "ffmpeg" in msg or "postprocessing" in msg:
        return "Video dönüştürme sırasında sorun oluştu. Lütfen başka bir video dene."
    if "impersonate" in msg or "curl_cffi" in msg or "impersonation" in msg:
        return "İstemci bağlantısı sırasında sorun oluştu. Lütfen daha sonra tekrar dene."
    if "empty media response" in msg or "no video" in msg or "no formats found" in msg:
        return (
            "Instagram videoya erişilemedi. Oturum veya içerik erişim kısıtlaması olabilir. "
            "Yalnızca herkese açık videolar desteklenir."
        )
    if "login required" in msg or "private" in msg or "not available" in msg or "login" in msg:
        return "Bu Instagram içeriğine erişilemiyor. Yalnızca herkese açık videolar desteklenir."
    if "429" in msg or "rate limit" in msg:
        return "Instagram istek sınırına ulaşıldı. Lütfen daha sonra tekrar dene."
    if "403" in msg:
        return "Instagram erişimi reddetti. İçerik kısıtlı veya geçici olarak engelli olabilir."
    if "telegram video upload failed" in msg and ("too big" in msg or "file is too large" in msg):
        return "Video indirildi ancak Telegram gönderim sınırını (50 MB) aştığı için gönderilemedi."
    if "telegram video upload failed" in msg:
        return "Video indirildi ancak Telegram'a yüklenemedi. Lütfen tekrar dene."

    return "Video indirilirken beklenmeyen bir sorun oluştu. Lütfen daha sonra tekrar dene."


async def process_download(chat_id: int, url: str) -> None:
    async with JOB_SEMAPHORE:
        tmp_dir = Path(tempfile.mkdtemp(prefix="instagram_"))
        try:
            logger.info("Download started for chat_id=%s", chat_id)
            cookie_file = create_cookie_file(tmp_dir)

            try:
                video_path = await asyncio.wait_for(
                    asyncio.to_thread(download_instagram_video_sync, url, tmp_dir, cookie_file),
                    timeout=DOWNLOAD_TIMEOUT,
                )
            except Exception as first_err:
                logger.warning("Primary download attempt failed for chat_id=%s: %s", chat_id, type(first_err).__name__)
                if not cookie_file:
                    raise
                video_path = await asyncio.wait_for(
                    asyncio.to_thread(download_instagram_video_sync, url, tmp_dir, None),
                    timeout=DOWNLOAD_TIMEOUT,
                )

            logger.info("Download completed for chat_id=%s (%s bytes)", chat_id, video_path.stat().st_size)
            await asyncio.to_thread(send_video_sync, chat_id, video_path)
            logger.info("Video sent to chat_id=%s", chat_id)

        except asyncio.TimeoutError:
            logger.error("Download timeout for chat_id=%s", chat_id)
            await send_telegram_message(chat_id, "⏱️ Video indirme işlemi zaman aşımına uğradı. Lütfen tekrar dene.")
        except Exception as exc:
            logger.exception("Download failed for chat_id=%s", chat_id)
            await send_telegram_message(chat_id, f"❌ {classify_error(exc)}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@app.get("/")
async def home():
    return {
        "status": "online",
        "service": "Instagram Video Downloader",
        "supported_platform": "Instagram",
        "tiktok_enabled": False,
    }


@app.get("/health")
async def health():
    return {"status": "healthy"}


@app.post("/download-video", status_code=202)
async def download_video(
    payload: DownloadRequest,
    background_tasks: BackgroundTasks,
    x_api_key: str = Header(default=""),
):
    if not API_SECRET:
        raise HTTPException(status_code=503, detail="API_SHARED_SECRET is not configured")
    if x_api_key != API_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        validated_url = validate_instagram_url(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    background_tasks.add_task(process_download, payload.chat_id, validated_url)
    return {"accepted": True, "message": "Download task accepted", "platform": "instagram"}
