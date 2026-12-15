import json
import os
import subprocess
import uuid
from urllib.parse import urlparse
import httpx
import yt_dlp
from fastapi import FastAPI, BackgroundTasks

app = FastAPI()

BOT_TOKEN = os.environ["BOT_TOKEN"]
MAX_DURATION_DEFAULT = 900  # 15 dakika = 900 saniye

ALLOWED_DOMAINS = (
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
    "tiktok.com",
    "www.tiktok.com",
    "m.tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


def is_allowed_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        return any(host == d or host.endswith(f".{d}") for d in ALLOWED_DOMAINS)
    except Exception:
        return False


async def send_text(chat_id: int, text: str):
    async with httpx.AsyncClient(timeout=30) as client:
        await client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text},
        )


def get_video_dimensions(file_path: str) -> tuple[int | None, int | None]:
    try:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "json",
            file_path,
        ]
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True)
        data = json.loads(out)
        streams = data.get("streams") or []
        if streams:
            w = streams[0].get("width")
            h = streams[0].get("height")
            if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                return w, h
    except Exception:
        pass
    return None, None


def fast_remux(input_path: str) -> str:
    base, _ = os.path.splitext(input_path)
    out_path = f"{base}_ready.mp4"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        out_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode == 0 and os.path.exists(out_path):
        return out_path
    return input_path


def find_downloaded_file(ydl: yt_dlp.YoutubeDL, info: dict, job_id: str) -> str | None:
    candidates = []
    try:
        prep = ydl.prepare_filename(info)
        if prep:
            candidates.append(prep)
            base, _ = os.path.splitext(prep)
            candidates.append(f"{base}.mp4")
    except Exception:
        pass

    candidates.append(f"downloads/{job_id}.mp4")

    for c in candidates:
        if c and os.path.exists(c):
            return c

    if os.path.exists("downloads"):
        for fname in os.listdir("downloads"):
            if fname.startswith(job_id):
                return os.path.join("downloads", fname)
    return None


def process_media_sync(url: str, max_duration: int) -> tuple[bool, str, str]:
    os.makedirs("downloads", exist_ok=True)
    job_id = uuid.uuid4().hex[:10]
    outtmpl = f"downloads/{job_id}.%(ext)s"

    info_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    with yt_dlp.YoutubeDL(info_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    duration = info.get("duration")
    if duration is not None and duration > max_duration:
        return False, f"Video süresi ({duration // 60} dk) 15 dakika sınırını aşıyor.", ""

    dl_opts = {
        "format": "best[ext=mp4]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best",
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
    }
    with yt_dlp.YoutubeDL(dl_opts) as ydl:
        downloaded_info = ydl.extract_info(url, download=True)
        file_path = find_downloaded_file(ydl, downloaded_info, job_id)

    if not file_path or not os.path.exists(file_path):
        return False, "Medya dosyası indirilemedi.", ""

    _, ext = os.path.splitext(file_path)
    if ext.lower() in IMAGE_EXTENSIONS:
        return True, "image", file_path

    return True, "video", file_path


async def run_job(chat_id: int, url: str, max_duration: int):
    raw_path = None
    ready_path = None
    try:
        if not is_allowed_url(url):
            await send_text(chat_id, "Yalnızca Instagram ve TikTok bağlantıları desteklenmektedir.")
            return

        ok, media_type_or_msg, result_path = process_media_sync(url, max_duration)
        if not ok:
            await send_text(chat_id, media_type_or_msg)
            return

        raw_path = result_path

        if media_type_or_msg == "image":
            file_size_mb = os.path.getsize(raw_path) / (1024 * 1024)
            if file_size_mb > 10:
                await send_text(
                    chat_id,
                    f"Görsel boyutu ({file_size_mb:.1f} MB) Telegram fotoğraf sınırını aşıyor.",
                )
                return

            async with httpx.AsyncClient(timeout=120) as client:
                with open(raw_path, "rb") as f:
                    resp = await client.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                        data={"chat_id": str(chat_id)},
                        files={"photo": (os.path.basename(raw_path), f)},
                    )
            if resp.status_code != 200:
                await send_text(chat_id, f"Görsel Telegram'a gönderilemedi: {resp.text[:200]}")
            return

        ready_path = fast_remux(raw_path)
        file_size_mb = os.path.getsize(ready_path) / (1024 * 1024)
        if file_size_mb > 50:
            await send_text(
                chat_id,
                f"Video boyutu ({file_size_mb:.1f} MB) standart Telegram Bot API sınırını (50 MB) aşıyor.",
            )
            return

        width, height = get_video_dimensions(ready_path)
        form_data = {
            "chat_id": str(chat_id),
            "supports_streaming": "true",
        }
        if width and height:
            form_data["width"] = str(width)
            form_data["height"] = str(height)

        async with httpx.AsyncClient(timeout=180) as client:
            with open(ready_path, "rb") as f:
                resp = await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
                    data=form_data,
                    files={"video": (os.path.basename(ready_path), f, "video/mp4")},
                )
        if resp.status_code != 200:
            await send_text(chat_id, f"Video Telegram'a gönderilemedi: {resp.text[:200]}")

    except Exception as e:
        await send_text(chat_id, f"Hata: {str(e)[:250]}")
    finally:
        for p in {raw_path, ready_path}:
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


@app.post("/download-video")
async def download_video(payload: dict, background_tasks: BackgroundTasks):
    chat_id = payload.get("chat_id")
    url = payload.get("url")
    max_duration = int(payload.get("max_duration_seconds", MAX_DURATION_DEFAULT))

    if not chat_id or not url:
        return {"ok": False, "error": "chat_id ve url gerekli"}

    background_tasks.add_task(run_job, int(chat_id), str(url), max_duration)
    return {"ok": True}


@app.get("/")
def health():
    return {"status": "ok"}
