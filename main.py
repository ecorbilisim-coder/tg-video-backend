import os
import shutil
import tempfile
from typing import Any, Dict, Optional

import httpx
import yt_dlp
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
YTDLP_PROXY = os.getenv("YTDLP_PROXY", "").strip()
MAX_DURATION_DEFAULT = int(os.getenv("MAX_DURATION_SECONDS", "1800"))
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", str(50 * 1024 * 1024)))
TG_DIRECT_UPLOAD_LIMIT = int(os.getenv("TG_DIRECT_UPLOAD_LIMIT", str(50 * 1024 * 1024)))

NO_MEDIA_MESSAGE = (
    "Bu gönderide indirilebilir bir video bulunamadı veya Instagram erişim vermedi. "
    "Şu an yalnızca açık video bağlantıları destekleniyor; fotoğraf, karusel ve kısıtlı gönderiler indirilemiyor."
)


def tg_api_url(method: str) -> str:
    return f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"


def build_headers() -> Dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        ),
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    }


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
    async with httpx.AsyncClient(timeout=300) as client:
        with open(file_path, "rb") as f:
            files = {"video": (os.path.basename(file_path), f, "video/mp4")}
            data = {"chat_id": str(chat_id), "supports_streaming": "true"}
            if caption:
                data["caption"] = caption[:1024]
            resp = await client.post(tg_api_url("sendVideo"), data=data, files=files)
            return resp.status_code == 200 and resp.json().get("ok", False)


def build_ydl_opts(out_dir: str, max_duration: int, tiktok_fallback: bool = False) -> Dict[str, Any]:
    def duration_filter(info: Dict[str, Any], *, incomplete: bool) -> Optional[str]:
        dur = info.get("duration")
        if dur and dur > max_duration:
            return f"Video süresi {max_duration} saniyeden uzun."
        return None

    opts: Dict[str, Any] = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "match_filter": duration_filter,
        "http_headers": build_headers(),
    }
    if YTDLP_PROXY:
        opts["proxy"] = YTDLP_PROXY
    if tiktok_fallback:
        opts["extractor_args"] = {
            "tiktok": {
                "api_hostname": ["api22-normal-c-useast1a.tiktokv.com"],
            }
        }
    return opts


def download_video_sync(url: str, out_dir: str, max_duration: int) -> Dict[str, Any]:
    is_tiktok = "tiktok.com" in url.lower()
    attempts = [False, True] if is_tiktok else [False]

    info: Optional[Dict[str, Any]] = None
    ydl_used: Optional[yt_dlp.YoutubeDL] = None
    last_err: Optional[Exception] = None

    for fallback in attempts:
        opts = build_ydl_opts(out_dir, max_duration, tiktok_fallback=fallback)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                ydl_used = ydl
            last_err = None
            break
        except yt_dlp.utils.DownloadError as err:
            last_err = err
            err_text = str(err)
            if fallback or (
                "status code 0" not in err_text
                and "impersonate" not in err_text
                and "empty media response" not in err_text
            ):
                raise

    if last_err:
        raise last_err
    if not info or not ydl_used:
        return {"ok": False, "reason": "no_info"}

    if "entries" in info and info["entries"]:
        info = next((e for e in info["entries"] if e), info)

    filepath = ydl_used.prepare_filename(info)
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
        return {"ok": False, "reason": "too_large_config", "size": size}
    if size > TG_DIRECT_UPLOAD_LIMIT:
        return {"ok": False, "reason": "too_large_telegram", "size": size}

    return {"ok": True, "path": filepath, "title": info.get("title") or "", "size": size}


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {"ok": True, "max_file_bytes": MAX_FILE_BYTES}


@app.post("/download-video")
async def download_video(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)

    chat_id = payload.get("chat_id")
    url = (payload.get("url") or "").strip()
    max_duration = int(payload.get("max_duration_seconds") or MAX_DURATION_DEFAULT)

    if not chat_id or not url:
        return JSONResponse({"ok": False, "error": "missing_params"}, status_code=400)

    try:
        parsed = httpx.URL(url)
        host = (parsed.host or "").lower()
        path = parsed.path.rstrip("/")
        if ("tiktok.com" in host or host in ("vm.tiktok.com", "vt.tiktok.com")) and path in (
            "",
            "/foryou",
            "/following",
            "/explore",
        ):
            await send_tg_message(
                chat_id,
                "Lütfen TikTok ana sayfası yerine doğrudan bir video bağlantısı gönder.",
            )
            return JSONResponse({"ok": False, "error": "unsupported_url"}, status_code=400)
    except Exception:
        pass

    tmp_dir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        result = download_video_sync(url, tmp_dir, max_duration)
        if result.get("ok"):
            sent = await send_tg_video(chat_id, result["path"], result.get("title", ""))
            if sent:
                return JSONResponse({"ok": True, "type": "video", "size": result.get("size", 0)})
            await send_tg_message(chat_id, "Video Telegram'a yüklenemedi. Lütfen tekrar dene.")
            return JSONResponse({"ok": False, "error": "send_video_failed"}, status_code=500)

        reason = result.get("reason", "download_failed")
        if reason in ("too_large_telegram", "too_large_config"):
            size_mb = round((result.get("size", 0)) / (1024 * 1024), 1)
            await send_tg_message(
                chat_id,
                f"Video boyutu ({size_mb} MB) izin verilen 50 MB sınırını aştığı için gönderilemedi.",
            )
            return JSONResponse({"ok": False, "error": "too_large"})

        await send_tg_message(chat_id, NO_MEDIA_MESSAGE)
        return JSONResponse({"ok": False, "error": reason})

    except yt_dlp.utils.DownloadError as e:
        err_text = str(e)
        print(f"[yt-dlp DownloadError] {err_text}")
        if "Unsupported URL" in err_text:
            await send_tg_message(
                chat_id,
                "Bu bağlantı desteklenmiyor. Lütfen doğrudan bir video bağlantısı gönder.",
            )
            return JSONResponse({"ok": False, "error": "unsupported_url"})
        if (
            "No video formats found" in err_text
            or "Requested format is not available" in err_text
            or "empty media response" in err_text
            or "not granting access" in err_text
        ):
            await send_tg_message(chat_id, NO_MEDIA_MESSAGE)
            return JSONResponse({"ok": False, "error": "no_video_formats"})
        if "status code 0" in err_text or "impersonate" in err_text:
            await send_tg_message(
                chat_id,
                "Platform bu sunucudan bağlantıyı kesti (geçici erişim/IP engeli). Bir süre sonra tekrar dene.",
            )
            return JSONResponse({"ok": False, "error": "blocked_or_network"})
        if "saniyeden uzun" in err_text:
            await send_tg_message(chat_id, "Video süresi izin verilen sınırın üzerinde.")
            return JSONResponse({"ok": False, "error": "duration_exceeded"})

        await send_tg_message(chat_id, "Video indirilemedi. Bağlantı özel, süresi uzun veya kısıtlı olabilir.")
        return JSONResponse({"ok": False, "error": "download_error"})
    except Exception as e:
        print(f"[internal_error] {e}")
        await send_tg_message(chat_id, "İndirme sırasında beklenmeyen bir hata oluştu.")
        return JSONResponse({"ok": False, "error": "internal_error"}, status_code=500)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
