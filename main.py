import json
import os
import re
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

import httpx
import yt_dlp
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
INSTAGRAM_COOKIE = os.getenv("INSTAGRAM_COOKIE", "").strip()
MAX_DURATION_DEFAULT = int(os.getenv("MAX_DURATION_SECONDS", "900"))
AS_DOCUMENT_DEFAULT = os.getenv("AS_DOCUMENT", "false").strip().lower() in ("1", "true", "yes")
MAX_FILE_BYTES = 50 * 1024 * 1024
COOKIE_FILE_PATH = "/tmp/ig_cookies.txt"


def tg_api_url(method: str) -> str:
    return f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"


def ensure_cookie_file() -> Optional[str]:
    if not INSTAGRAM_COOKIE:
        return None
    if INSTAGRAM_COOKIE.lstrip().startswith("# Netscape HTTP Cookie File"):
        with open(COOKIE_FILE_PATH, "w", encoding="utf-8") as f:
            f.write(INSTAGRAM_COOKIE)
        return COOKIE_FILE_PATH

    lines = ["# Netscape HTTP Cookie File"]
    for part in INSTAGRAM_COOKIE.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, val = part.split("=", 1)
        name = name.strip()
        val = val.strip()
        if name:
            lines.append(f".instagram.com\tTRUE\t/\tTRUE\t2147483647\t{name}\t{val}")
    if len(lines) == 1:
        return None
    with open(COOKIE_FILE_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return COOKIE_FILE_PATH


def build_headers(include_cookie: bool = False) -> Dict[str, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        ),
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if include_cookie and INSTAGRAM_COOKIE:
        headers["Cookie"] = INSTAGRAM_COOKIE
    return headers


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


def _pick_best_image_urls(html: str, limit: int = 10) -> List[str]:
    candidates: List[Tuple[int, str]] = []

    def add_candidate(raw_url: str, score: int) -> None:
        clean = (
            unquote(raw_url)
            .replace("&amp;", "&")
            .replace("\\u0026", "&")
            .replace("\\/", "/")
            .strip()
        )
        if not clean.startswith("http"):
            return
        lower = clean.lower()
        if any(bad in lower for bad in ("s150x150", "s320x320", "150x150", "profile_pic")):
            score -= 50
        if any(good in lower for good in ("1080x1350", "1080x1080", "1080x1920", "orig")):
            score += 30
        candidates.append((score, clean))

    for m in re.findall(r'"display_url"\s*:\s*"([^"]+)"', html):
        add_candidate(m, 40)

    for m in re.findall(
        r'"url"\s*:\s*"(https?[^"]*(?:cdninstagram|fbcdn|tiktokcdn)[^"]+)"',
        html,
    ):
        add_candidate(m, 25)

    for m in re.findall(
        r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.I,
    ):
        add_candidate(m, 10)

    candidates.sort(key=lambda x: x[0], reverse=True)
    result: List[str] = []
    for _, u in candidates:
        if u not in result:
            result.append(u)
        if len(result) >= limit:
            break
    return result


async def send_tg_photo_urls(
    chat_id: int | str,
    image_urls: List[str],
    as_document: bool = False,
) -> bool:
    if not BOT_TOKEN or not image_urls:
        return False

    urls = image_urls[:10]
    headers = build_headers(include_cookie=True)
    downloaded: List[Tuple[str, bytes]] = []

    async with httpx.AsyncClient(timeout=40, follow_redirects=True, headers=headers) as client:
        for i, u in enumerate(urls):
            try:
                r = await client.get(u)
                ctype = (r.headers.get("content-type") or "").lower()
                if (
                    r.status_code == 200
                    and len(r.content) > 5_000
                    and len(r.content) <= MAX_FILE_BYTES
                    and ("image" in ctype or "octet-stream" in ctype)
                ):
                    ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
                    downloaded.append((f"photo_{i + 1}{ext}", r.content))
            except Exception:
                continue

        if not downloaded:
            return False

        if as_document:
            ok_any = False
            for fname, content in downloaded:
                resp = await client.post(
                    tg_api_url("sendDocument"),
                    data={"chat_id": str(chat_id)},
                    files={"document": (fname, content)},
                )
                if resp.status_code == 200 and resp.json().get("ok", False):
                    ok_any = True
            return ok_any

        if len(downloaded) == 1:
            fname, content = downloaded[0]
            resp = await client.post(
                tg_api_url("sendPhoto"),
                data={"chat_id": str(chat_id)},
                files={"photo": (fname, content)},
            )
            return resp.status_code == 200 and resp.json().get("ok", False)

        files: Dict[str, Tuple[str, bytes]] = {}
        media: List[Dict[str, str]] = []
        for idx, (fname, content) in enumerate(downloaded):
            field = f"file{idx}"
            files[field] = (fname, content)
            media.append({"type": "photo", "media": f"attach://{field}"})

        resp = await client.post(
            tg_api_url("sendMediaGroup"),
            data={"chat_id": str(chat_id), "media": json.dumps(media)},
            files=files,
        )
        return resp.status_code == 200 and resp.json().get("ok", False)


def build_ydl_opts(out_dir: str, max_duration: int) -> Dict[str, Any]:
    def duration_filter(info: Dict[str, Any], *, incomplete: bool) -> Optional[str]:
        dur = info.get("duration")
        if dur and dur > max_duration:
            return f"Video süresi {max_duration} saniyeden uzun."
        return None

    opts: Dict[str, Any] = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "format": "best[ext=mp4][filesize<=50M]/best[filesize<=50M]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "match_filter": duration_filter,
        "http_headers": build_headers(include_cookie=False),
        "extractor_args": {"instagram": {"skip": ["dash"]}},
    }
    cookie_path = ensure_cookie_file()
    if cookie_path:
        opts["cookiefile"] = cookie_path
    return opts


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
    headers = build_headers(include_cookie=True)
    targets = [url]

    shortcode_match = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url)
    if shortcode_match:
        code = shortcode_match.group(1)
        targets.insert(0, f"https://www.instagram.com/p/{code}/embed/")

    found: List[str] = []
    with httpx.Client(timeout=25, follow_redirects=True, headers=headers) as client:
        for target in targets:
            try:
                r = client.get(target)
                if r.status_code == 200 and r.text:
                    for u in _pick_best_image_urls(r.text, limit=10):
                        if u not in found:
                            found.append(u)
                            if len(found) >= 10:
                                return found
            except Exception:
                continue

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
    as_document = bool(payload.get("as_document", AS_DOCUMENT_DEFAULT))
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
            if images and await send_tg_photo_urls(chat_id, images, as_document=as_document):
                return JSONResponse({"ok": True, "type": "images", "count": len(images)})

            await send_tg_message(
                chat_id,
                "Bu gönderide indirilebilir video bulunamadı; fotoğraf veya gizli/giriş gerektiren gönderi olabilir.",
            )
            return JSONResponse({"ok": False, "error": "no_video_formats"})

        await send_tg_message(chat_id, "İçerik indirilemedi. Bağlantı özel veya kısıtlı olabilir.")
        return JSONResponse({"ok": False, "error": "download_error"})
    except Exception:
        await send_tg_message(chat_id, "İndirme sırasında beklenmeyen bir hata oluştu.")
        return JSONResponse({"ok": False, "error": "internal_error"}, status_code=500)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
