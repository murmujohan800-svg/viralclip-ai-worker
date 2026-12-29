"""
Phase 3B pipeline stubs — the real clipping steps from the app's TODO list.

Each step raises NotImplementedError until implemented and tested:
  1. download_video()   — yt-dlp (only permissioned channels/videos)
  2. transcribe_audio() — faster-whisper (Hindi / English / Hinglish)
  3. score_moments()    — transcript hooks + audio energy (+ optional LLM)
  4. render_clip()      — FFmpeg 1080x1920 crop + burned ASS subtitles
  5. process_video_clips() — orchestrates 1-4 and returns GeneratedClipDraft dicts
     (mode:"live", with rendered MP4 + thumbnail URLs)
"""


def download_video(url: str, out_dir: str) -> str:
    raise NotImplementedError("Phase 3B: implement yt-dlp download (max 720p, permissioned videos only).")


def transcribe_audio(video_path: str, language: str) -> list[dict]:
    # Expected: [{start, end, text}, ...] with timestamps in seconds.
    raise NotImplementedError("Phase 3B: implement faster-whisper transcription.")


def score_moments(
    segments: list[dict],
    min_duration_sec: int,
    max_duration_sec: int,
    threshold: int = 78,
) -> list[dict]:
    # Expected: [{startSec, endSec, viralScore, hookTitle}, ...] sorted by score.
    raise NotImplementedError("Phase 3B: implement viral moment scoring.")


def render_clip(
    video_path: str,
    start_sec: float,
    end_sec: float,
    transcript: list[dict],
    language: str,
    out_dir: str,
) -> dict:
    # Expected: {"videoUrl": ..., "thumbnailUrl": ..., "captionsPreview": ...}
    raise NotImplementedError("Phase 3B: implement FFmpeg 1080x1920 render with ASS subtitles.")


def process_video_clips(
    videos: list[dict],
    channel_input: str,
    language: str,
    min_duration_sec: int,
    max_duration_sec: int,
) -> list[dict]:
    raise NotImplementedError(
        "Live pipeline not enabled yet. Complete Phase 3B steps in pipeline.py, "
        "then set WORKER_MODE=live on the deployed worker."
    )
