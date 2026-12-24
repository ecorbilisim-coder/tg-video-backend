import os
import re
import tempfile
import shutil
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

import httpx
import yt_dlp
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
INSTAGRAM_COOKIE = os.getenv("INSTAGRAM_COOKIE", "").strip()
MAX_DURATION_DEFAULT = int(os.getenv("MAX_DURATION_SECONDS", "900"))
MAX_FILE_BYTES = 50 * 1024 * 1024


def tg_api_url(method: str) -> str:
    return f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"


async def send_tg_message(chat_id: int | str, text: str) -> None:
    if not BOT_TOKEN:
        return
    async with httpx.AsyncClient(timeout=20) as client:
        await client.post(
            tg_api_url("sendMessage"),
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        )


async def send_tg_video(chat_id: int | str, file_path: str, caption: str = "") -> bool:
    if not BOT_TOKEN:
        return False
    async with httpx.AsyncClient(timeout=180) as client:
        with open(file_path, "rb") as f:
            files = {"video": (os.path.basename(file_path), f, "video/mp4")}
            data = {"chat_id": str(chat_id), "supports_streaming": "true"}
            if caption:
                data["caption"] = caption[:1024]
            resp = await client.post(tg_api_url("sendVideo"), data=data, files=files)
            return resp.status_code == 200 and resp.json().get("ok", False)


async def send_tg_photo_urls(chat_id: int | str, image_urls: List[str]) -> bool:
    if not BOT_TOKEN or not image_urls:
        return False

    urls = image_urls[:10]
    async with httpx.AsyncClient(timeout=60) as client:
        if len(urls) == 1:
            resp = await client.post(
                tg_api_url("sendPhoto"),
                json={"chat_id": chat_id, "photo": urls[0]},
            )
            return resp.status_code == 200 and resp.json().get("ok", False)

        media = [{"type": "photo", "media": u} for u in urls]
        resp = await client.post(
            tg_api_url("sendMediaGroup"),
            json={"chat_id": chat_id, "media": media},
        )
        return resp.status_code == 200 and resp.json().get("ok", False)


def build_ydl_opts(out_dir: str, max_duration: int) -> Dict[str, Any]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        ),
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if INSTAGRAM_COOKIE:
        headers["Cookie"] = INSTAGRAM_COOKIE

    def duration_filter(info: Dict[str, Any], *, incomplete: bool) -> Optional[str]:
        dur = info.get("duration")
        if dur and dur > max_duration:
            return f"Video süresi {max_duration} saniyeden uzun."
        return None

    return {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "format": "best[ext=mp4][filesize<=50M]/best[filesize<=50M]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "match_filter": duration_filter,
        "http_headers": headers,
        "extractor_args": {"instagram": {"skip": ["dash"]}},
    }


def download_video_sync(url: str, out_dir: str, max_duration: int) -> Dict[str, Any]:
    opts = build_ydl_opts(out_dir, max_duration)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            return {"ok": False, "reason": "no_info"}

        if "entries" in info and info["entries"]:
            info = next((e for e in info["entries"] if e), info)

        filepath = ydl.prepare_filename(info)
        if not os.path.exists(filepath):
            base, _ = os.path.splitext(filepath)
            for ext in (".mp4", ".mkv", ".webm", ".mov"):
                if os.path.exists(base + ext):
                    filepath = base + ext
                    break

        if not os.path.exists(filepath):
            return {"ok": False, "reason": "file_missing"}

        size = os.path.getsize(filepath)
        if size > MAX_FILE_BYTES:
            return {"ok": False, "reason": "too_large"}

        return {"ok": True, "path": filepath, "title": info.get("title") or ""}


def extract_images_fallback(url: str) -> List[str]:
    found: List[str] = []
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        ),
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if INSTAGRAM_COOKIE:
        headers["Cookie"] = INSTAGRAM_COOKIE

    try:
        with httpx.Client(timeout=25, follow_redirects=True, headers=headers) as client:
            r = client.get(url)
            html = r.text if r.status_code == 200 else ""
    except Exception:
        html = ""

    if html:
        for m in re.findall(r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I):
            clean = unquote(m).replace("&amp;", "&")
            if clean.startswith("http") and clean not in found:
                found.append(clean)

        for m in re.findall(r'"display_url"\s*:\s*"([^"]+)"', html):
            clean = m.replace("\\u0026", "&").replace("\\/", "/")
            if clean.startswith("http") and clean not in found:
                found.append(clean)

    # yt-dlp metadata içindeki thumbnail fallback
    if not found:
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "http_headers": headers}) as ydl:
                info = ydl.extract_info(url, download=False)
                if isinstance(info, dict):
                    thumb = info.get("thumbnail")
                    if isinstance(thumb, str) and thumb.startswith("http"):
                        found.append(thumb)
        except Exception:
            pass

    return found[:10]


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {"ok": True}


@app.post("/download-video")
async def download_video(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)

    chat_id = payload.get("chat_id")
    url = (payload.get("url") or "").strip()
    allow_images = bool(payload.get("allow_images", True))
    max_duration = int(payload.get("max_duration_seconds") or MAX_DURATION_DEFAULT)

    if not chat_id or not url:
        return JSONResponse({"ok": False, "error": "missing_params"}, status_code=400)

    tmp_dir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        result = download_video_sync(url, tmp_dir, max_duration)
        if result.get("ok"):
            sent = await send_tg_video(chat_id, result["path"], result.get("title", ""))
            if sent:
                return JSONResponse({"ok": True, "type": "video"})
            await send_tg_message(chat_id, "Video Telegram'a yüklenemedi.")
            return JSONResponse({"ok": False, "error": "send_video_failed"}, status_code=500)

        reason = result.get("reason", "download_failed")
        if reason == "too_large":
            await send_tg_message(chat_id, "Dosya 50 MB sınırını aştığı için gönderilemedi.")
            return JSONResponse({"ok": False, "error": "too_large"})

    except yt_dlp.utils.DownloadError as e:
        err_text = str(e)
        no_video = "No video formats found" in err_text or "Requested format is not available" in err_text

        if no_video and allow_images:
            images = extract_images_fallback(url)
            if images and await send_tg_photo_urls(chat_id, images):
                return JSONResponse({"ok": True, "type": "images", "count": len(images)})

            await send_tg_message(
                chat_id,
                "Bu gönderide indirilebilir video bulunamadı; fotoğraf veya gizli/giriş gerektiren gönderi olabilir."
            )
            return JSONResponse({"ok": False, "error": "no_video_formats"})

        await send_tg_message(chat_id, "İçerik indirilemedi. Bağlantı özel veya kısıtlı olabilir.")
        return JSONResponse({"ok": False, "error": "download_error"})
    except Exception:
        await send_tg_message(chat_id, "İndirme sırasında beklenmeyen bir hata oluştu.")
        return JSONResponse({"ok": False, "error": "internal_error"}, status_code=500)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
