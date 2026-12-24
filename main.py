import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Literal, Optional, Tuple
from urllib.parse import urlparse

import httpx
import yt_dlp
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("instagram-media-bot")

app = FastAPI(title="Instagram Media Downloader API", version="1.3.0")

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
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

CAPTIONS = {
    "tr": {
        "video_ok": "✅ Instagram videon hazır!",
        "photo_ok": "✅ Instagram fotoğrafın hazır!",
        "timeout": "⏱️ İndirme işlemi zaman aşımına uğradı. Lütfen tekrar dene.",
    },
    "en": {
        "video_ok": "✅ Your Instagram video is ready!",
        "photo_ok": "✅ Your Instagram photo is ready!",
        "timeout": "⏱️ Download timed out. Please try again.",
    },
    "ru": {
        "video_ok": "✅ Видео из Instagram готово!",
        "photo_ok": "✅ Фото из Instagram готово!",
        "timeout": "⏱️ Время загрузки истекло. Попробуйте ещё раз.",
    },
    "ar": {
        "video_ok": "✅ فيديو Instagram جاهز!",
        "photo_ok": "✅ صورة Instagram جاهزة!",
        "timeout": "⏱️ انتهت مهلة التنزيل. حاول مرة أخرى.",
    },
}


class DownloadRequest(BaseModel):
    url: str = Field(min_length=10, max_length=2048)
    chat_id: int
    media_type: Literal["auto", "video", "photo"] = "auto"
    lang: str = "tr"


def get_captions(lang: str) -> dict:
    code = (lang or "tr").lower()
    for k in ("en", "ru", "ar", "tr"):
        if code.startswith(k):
            return CAPTIONS[k]
    return CAPTIONS["tr"]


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
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(ext, "application/octet-stream")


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


def _download_video_sync(url: str, out_dir: Path, cookie_file: Optional[str]) -> Path:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg binary not found")

    output_template = str(out_dir / "media.%(ext)s")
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
        if p.is_file() and p.name.startswith("media.") and p.suffix.lower() in VIDEO_EXTS
    ]
    if not candidates:
        raise RuntimeError("empty media response")

    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    video_path = candidates[0]
    if video_path.stat().st_size <= 0:
        raise RuntimeError("empty media response")

    return video_path


def _download_photo_sync(url: str, out_dir: Path, cookie_file: Optional[str]) -> Path:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.instagram.com/",
    }
    opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "http_headers": headers,
    }
    if cookie_file:
        opts["cookiefile"] = cookie_file

    photo_url = None
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}

    if isinstance(info, dict):
        if info.get("entries"):
            first = info["entries"][0] or {}
            photo_url = first.get("url") or first.get("thumbnail")
        else:
            photo_url = info.get("thumbnail") or info.get("url")

    if not photo_url or not str(photo_url).startswith("https://"):
        raise RuntimeError("empty media response")

    resp = httpx.get(photo_url, headers=headers, timeout=60, follow_redirects=True)
    resp.raise_for_status()
    if not resp.content:
        raise RuntimeError("empty media response")

    ctype = (resp.headers.get("content-type") or "").lower()
    ext = ".jpg"
    if "png" in ctype:
        ext = ".png"
    elif "webp" in ctype:
        ext = ".webp"

    out_path = out_dir / f"photo{ext}"
    out_path.write_bytes(resp.content)
    return out_path


def download_instagram_media_sync(
    url: str, out_dir: Path, cookie_file: Optional[str], media_type: str
) -> Tuple[Literal["video", "photo"], Path]:
    if media_type == "photo":
        return "photo", _download_photo_sync(url, out_dir, cookie_file)

    try:
        return "video", _download_video_sync(url, out_dir, cookie_file)
    except Exception as vid_err:
        if media_type == "video":
            raise
        if re.match(r"^https?://(?:www\.|m\.)?instagram\.com/p/", url, re.IGNORECASE):
            logger.info("Video fetch failed for /p/ link, trying photo fallback: %s", type(vid_err).__name__)
            return "photo", _download_photo_sync(url, out_dir, cookie_file)
        raise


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


def send_video_sync(chat_id: int, video_path: Path, caption: str) -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Telegram bot token is missing")

    mime_type = detect_mime_type(video_path)
    width, height = probe_video_dimensions(video_path)

    data = {
        "chat_id": str(chat_id),
        "supports_streaming": "true",
        "caption": caption,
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


def send_photo_sync(chat_id: int, photo_path: Path, caption: str) -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Telegram bot token is missing")

    mime_type = detect_mime_type(photo_path)
    with photo_path.open("rb") as photo_file:
        resp = httpx.post(
            f"{TELEGRAM_API}/sendPhoto",
            data={"chat_id": str(chat_id), "caption": caption},
            files={"photo": (photo_path.name, photo_file, mime_type)},
            timeout=httpx.Timeout(120, connect=30),
        )

    try:
        resp_json = resp.json()
    except Exception:
        resp_json = {}

    if not resp.is_success or not resp_json.get("ok"):
        desc = resp_json.get("description", f"Telegram HTTP {resp.status_code}")
        raise RuntimeError(f"Telegram photo upload failed: {desc}")


def classify_error(error: Exception) -> str:
    msg = str(error).lower()

    if "ffmpeg binary not found" in msg or "ffmpeg" in msg or "postprocessing" in msg:
        return "Video dönüştürme sırasında sorun oluştu. Lütfen başka bir içerik dene."
    if "empty media response" in msg or "no video" in msg or "no formats found" in msg:
        return (
            "Instagram içeriğine erişilemedi. Oturum veya erişim kısıtlaması olabilir. "
            "Yalnızca herkese açık içerikler desteklenir."
        )
    if "login required" in msg or "private" in msg or "not available" in msg or "login" in msg:
        return "Bu Instagram içeriğine erişilemiyor. Yalnızca herkese açık içerikler desteklenir."
    if "429" in msg or "rate limit" in msg:
        return "Instagram istek sınırına ulaşıldı. Lütfen daha sonra tekrar dene."
    if "403" in msg:
        return "Instagram erişimi reddetti. İçerik kısıtlı veya geçici olarak engelli olabilir."
    if "too big" in msg or "file is too large" in msg:
        return "Dosya Telegram gönderim sınırını aştığı için gönderilemedi."

    return "İçerik indirilirken beklenmeyen bir sorun oluştu. Lütfen daha sonra tekrar dene."


async def process_download(chat_id: int, url: str, media_type: str, lang: str) -> None:
    caps = get_captions(lang)
    async with JOB_SEMAPHORE:
        tmp_dir = Path(tempfile.mkdtemp(prefix="instagram_"))
        try:
            logger.info("Download started for chat_id=%s type=%s", chat_id, media_type)
            cookie_file = create_cookie_file(tmp_dir)

            try:
                kind, media_path = await asyncio.wait_for(
                    asyncio.to_thread(download_instagram_media_sync, url, tmp_dir, cookie_file, media_type),
                    timeout=DOWNLOAD_TIMEOUT,
                )
            except Exception as first_err:
                logger.warning("Primary attempt failed for chat_id=%s: %s", chat_id, type(first_err).__name__)
                if not cookie_file:
                    raise
                kind, media_path = await asyncio.wait_for(
                    asyncio.to_thread(download_instagram_media_sync, url, tmp_dir, None, media_type),
                    timeout=DOWNLOAD_TIMEOUT,
                )

            if kind == "photo":
                await asyncio.to_thread(send_photo_sync, chat_id, media_path, caps["photo_ok"])
            else:
                await asyncio.to_thread(send_video_sync, chat_id, media_path, caps["video_ok"])
            logger.info("Media sent to chat_id=%s (%s)", chat_id, kind)

        except asyncio.TimeoutError:
            logger.error("Download timeout for chat_id=%s", chat_id)
            await send_telegram_message(chat_id, caps["timeout"])
        except Exception as exc:
            logger.exception("Download failed for chat_id=%s", chat_id)
            await send_telegram_message(chat_id, f"❌ {classify_error(exc)}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@app.get("/")
async def home():
    return {
        "status": "online",
        "service": "Instagram Media Downloader",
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

    background_tasks.add_task(
        process_download, payload.chat_id, validated_url, payload.media_type, payload.lang
    )
    return {"accepted": True, "message": "Download task accepted", "platform": "instagram"}
