"""
ViralClip AI — Python clipping worker (Phase 3 skeleton).

Contract (from the ViralClip AI app's clippingService.ts / server.ts):
  POST /api/worker/scan  (header: x-worker-secret)
    request : { channelInput, language, minDurationSec, maxDurationSec,
                videos?: [{ id, title, url, thumbnailUrl }] }
    response: { mode, message, clips: GeneratedClipDraft[], videosScanned }
  POST /api/worker/publish (header: x-worker-secret) — Phase 4 stub for now.
  GET  /health

Run locally:
  pip install -r requirements.txt
  CLIPPING_WORKER_SECRET=your-secret WORKER_MODE=demo uvicorn main:app --port 8000
"""

import os
import secrets
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="ViralClip AI Worker", version="0.1.0")

# Phase 3B: rendered clips/posters are served under /files/<name> from this
# folder (ephemeral on Render free — files vanish on restart/redeploy).
OUTPUT_DIR = os.getenv("CLIP_OUTPUT_DIR", "/tmp/viralclip_clips")
os.makedirs(OUTPUT_DIR, exist_ok=True)
app.mount("/files", StaticFiles(directory=OUTPUT_DIR), name="files")

WORKER_SECRET = os.getenv("CLIPPING_WORKER_SECRET", "")
MODE = os.getenv("WORKER_MODE", "demo")  # "demo" | "live"


def check_secret(x_worker_secret: Optional[str]) -> None:
    """Verify the shared secret if one is configured on the worker."""
    if not WORKER_SECRET:
        return
    if not x_worker_secret or not secrets.compare_digest(x_worker_secret, WORKER_SECRET):
        raise HTTPException(status_code=401, detail="Invalid worker secret")


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


class VideoIn(BaseModel):
    id: str = ""
    title: str = ""
    url: str = ""
    thumbnailUrl: str = ""


class ScanRequest(BaseModel):
    channelInput: str
    language: str = "Hinglish"
    minDurationSec: int = 30
    maxDurationSec: int = 60
    videos: list[VideoIn] = []


class PublishRequest(BaseModel):
    clipId: str
    title: Optional[str] = None
    videoUrl: Optional[str] = None


def demo_clips(req: ScanRequest) -> list[dict]:
    """Demo-shaped clips so app integration can be tested before the
    real yt-dlp/Whisper/FFmpeg pipeline (pipeline.py) is enabled."""
    min_d = clamp(req.minDurationSec, 30, 55)
    max_d = clamp(req.maxDurationSec, 35, 60)
    base = clamp(round((min_d + max_d) / 2), min_d, max_d)
    durations = [
        clamp(base - 4, min_d, max_d),
        clamp(base + 2, min_d, max_d),
        clamp(base - 8, min_d, max_d),
    ]
    starts = [120, 260, 410]
    scores = [94, 87, 81]
    clips = []
    for i in range(3):
        video = req.videos[i] if i < len(req.videos) else None
        title = (video.title if video and video.title else f"Highlight Clip {i + 1}")[:100]
        url = (
            video.url
            if video and video.url
            else (f"https://www.youtube.com/watch?v={video.id}" if video and video.id else req.channelInput)
        )
        clips.append(
            {
                "sourceChannelId": req.channelInput,
                "sourceChannelName": req.channelInput,
                "sourceVideoTitle": title,
                "sourceVideoUrl": url,
                "sourceCredit": f"Source: {req.channelInput} — Clipped with permission",
                "title": f"[DEMO] {title}"[:100],
                "description": f"Demo worker clip draft for \"{title}\".\n\n#Shorts #YouTubeShorts"[:1000],
                "hashtags": ["#Shorts", "#YouTubeShorts", "#DemoClip"][:15],
                "captionsPreview": "DEMO caption preview: real subtitles will be burned in by the FFmpeg pipeline.",
                "viralScore": scores[i],
                "durationSec": durations[i],
                "startSec": starts[i],
                "endSec": starts[i] + durations[i],
                "language": req.language,
                "thumbnailUrl": video.thumbnailUrl if video else "",
                "mode": "demo",
            }
        )
    return clips


@app.get("/")
def root():
    return {"service": "ViralClip AI Worker", "mode": MODE, "health": "/health"}


@app.get("/health")
def health():
    try:
        import yt_dlp

        yt_dlp_version = yt_dlp.version.__version__
    except Exception:
        yt_dlp_version = "unavailable"
    cookie_configured = bool(
        os.getenv("YOUTUBE_COOKIES_FILE") or os.path.exists("/etc/secrets/cookies.txt")
    )
    # Only non-secret runtime metadata is exposed here. Cookie values, worker
    # secrets, API keys, and proxy credentials must never be returned.
    return {
        "ok": True,
        "service": "viralclip-worker",
        "mode": MODE,
        "pipelineReady": MODE == "live",
        "commit": os.getenv("RENDER_GIT_COMMIT", ""),
        "ytDlpVersion": yt_dlp_version,
        "cookiesConfigured": cookie_configured,
    }


@app.post("/api/worker/scan")
def scan(req: ScanRequest, request: Request, x_worker_secret: Optional[str] = Header(default=None)):
    check_secret(x_worker_secret)
    if MODE != "live":
        return {
            "mode": "demo",
            "message": "Demo worker response — plumbing test only. Set WORKER_MODE=live after the pipeline is ready.",
            "clips": demo_clips(req),
            "videosScanned": len(req.videos),
        }

    # Live pipeline (Phase 3B): implemented in pipeline.py
    from pipeline import process_video_clips

    try:
        clips = process_video_clips(
            videos=[v.model_dump() for v in req.videos],
            channel_input=req.channelInput,
            language=req.language,
            min_duration_sec=req.minDurationSec,
            max_duration_sec=req.maxDurationSec,
        )
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc))
    except Exception as exc:  # download/whisper/ffmpeg failure -> clean 502
        raise HTTPException(status_code=502, detail=f"Live pipeline error: {str(exc)[:300]}")

    if not clips:
        # Do not report a successful live scan when every video failed. The
        # app can then surface an error instead of silently creating DEMO
        # clips, while the worker logs retain the extraction/render cause.
        raise HTTPException(
            status_code=502,
            detail="Live pipeline produced no clips; see worker logs for extraction/render errors",
        )

    # Absolutise /files URLs so the app (different origin) can preview them.
    base = str(request.base_url).rstrip("/")
    for clip in clips:
        for key in ("videoUrl", "thumbnailUrl"):
            val = clip.get(key)
            if isinstance(val, str) and val.startswith("/files/"):
                clip[key] = base + val
    return {"mode": "live", "message": "Live scan complete.", "clips": clips, "videosScanned": len(req.videos)}


@app.post("/api/worker/publish")
def publish(req: PublishRequest, x_worker_secret: Optional[str] = Header(default=None)):
    check_secret(x_worker_secret)
    # Phase 4: real upload happens in the app server with the user's OAuth
    # token (youtube.upload scope). The worker only renders files.
    return {
        "mode": "demo",
        "ok": False,
        "message": "Publish is disabled until Phase 4 (OAuth upload) is configured.",
        "clipId": req.clipId,
    }
