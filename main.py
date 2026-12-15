import json
import os
import subprocess
import uuid
import httpx
import yt_dlp
from fastapi import FastAPI, BackgroundTasks

app = FastAPI()

BOT_TOKEN = os.environ["BOT_TOKEN"]
MAX_DURATION_DEFAULT = 900  # 15 dakika = 900 saniye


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


def normalize_for_telegram(input_path: str) -> str:
    base, _ = os.path.splitext(input_path)
    fixed_path = f"{base}_fixed.mp4"

    # Telefonda en-boy oranı bozulmasını önlemek için SAR=1 ve standart H.264/AAC uyumluluğu sağla
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-vf",
        "setsar=1",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        fixed_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return fixed_path


def process_video_sync(url: str, max_duration: int) -> tuple[bool, str]:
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
        return False, f"Video süresi ({duration // 60} dk) 15 dakika sınırını aşıyor."

    dl_opts = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
    }
    with yt_dlp.YoutubeDL(dl_opts) as ydl:
        downloaded_info = ydl.extract_info(url, download=True)
        file_path = ydl.prepare_filename(downloaded_info)
        base_no_ext, _ = os.path.splitext(file_path)
        mp4_candidate = f"{base_no_ext}.mp4"
        if not os.path.exists(file_path) and os.path.exists(mp4_candidate):
            file_path = mp4_candidate
        elif not os.path.exists(file_path) and os.path.exists(f"downloads/{job_id}.mp4"):
            file_path = f"downloads/{job_id}.mp4"

    return True, file_path


async def run_job(chat_id: int, url: str, max_duration: int):
    raw_path = None
    final_path = None
    try:
        ok, result = process_video_sync(url, max_duration)
        if not ok:
            await send_text(chat_id, result)
            return

        raw_path = result
        final_path = normalize_for_telegram(raw_path)

        file_size_mb = os.path.getsize(final_path) / (1024 * 1024)
        if file_size_mb > 50:
            await send_text(
                chat_id,
                f"Video boyutu ({file_size_mb:.1f} MB) standart Telegram Bot API sınırını (50 MB) aşıyor.",
            )
            return

        width, height = get_video_dimensions(final_path)
        form_data = {
            "chat_id": str(chat_id),
            "supports_streaming": "true",
        }
        if width and height:
            form_data["width"] = str(width)
            form_data["height"] = str(height)

        async with httpx.AsyncClient(timeout=180) as client:
            with open(final_path, "rb") as f:
                resp = await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
                    data=form_data,
                    files={"video": (os.path.basename(final_path), f, "video/mp4")},
                )
        if resp.status_code != 200:
            await send_text(chat_id, f"Video Telegram'a gönderilemedi: {resp.text[:200]}")

    except Exception as e:
        await send_text(chat_id, f"İşlem sırasında hata oluştu: {str(e)[:200]}")
    finally:
        for p in (raw_path, final_path):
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
