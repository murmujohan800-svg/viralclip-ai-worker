"""
Phase 3B pipeline v1 — real clipping steps.

  1. download_video()   — yt-dlp (best <=720p, permissioned videos only)
  2. transcribe_audio() — faster-whisper tiny/int8 (Hindi/English/Hinglish auto)
  3. score_moments()    — hook-based scoring over transcript windows
  4. render_clip()      — FFmpeg 1080x1920 centre-crop + burned ASS subtitles
  5. process_video_clips() — orchestrates 1-4, returns GeneratedClipDraft dicts
     with mode:"live" plus extra "videoUrl" ("/files/<name>.mp4", served by
     main.py) — the app server absolutises it against the worker base URL.

Env knobs (all optional):
  WHISPER_MODEL            default "tiny" (small = fast + fits low RAM)
  CLIP_OUTPUT_DIR          default "/tmp/viralclip_clips" (ephemeral on Render free)
  MAX_VIDEOS_PER_SCAN      default 2
  VIRAL_SCORE_THRESHOLD    default 60

Notes / limits (v1):
- Synchronous: one scan = download + transcribe + render. On a free-tier
  CPU this can take minutes; the app waits up to 120s and falls back to
  demo clips if the worker times out. Async jobs are a later upgrade.
- Files live in /tmp and disappear on restart/redeploy (free Render has no
  persistent disk). Swap CLIP_OUTPUT_DIR to cloud storage in Phase 3C.
- Captions: ASS burn-in via libass. Hindi/Hinglish use Noto Sans Devanagari
  (fontconfig falls back to any Devanagari font installed on the machine).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap

# Render captures stdout/stderr as pipes. Line buffering makes pipeline
# diagnostics visible while the long-running worker is still active.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(line_buffering=True)

# ---------------------------------------------------------------- helpers


def _ffmpeg() -> str:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        exe = shutil.which("ffmpeg")
        if not exe:
            raise RuntimeError("ffmpeg not found (install imageio-ffmpeg)")
        return exe


def _output_root() -> str:
    root = os.getenv("CLIP_OUTPUT_DIR", "/tmp/viralclip_clips")
    os.makedirs(root, exist_ok=True)
    return root


def get_duration(path: str) -> float:
    """Duration in seconds, parsed from `ffmpeg -i` output."""
    proc = subprocess.run(
        [_ffmpeg(), "-i", path],
        capture_output=True,
        text=True,
        timeout=60,
    )
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", proc.stderr or "")
    if not m:
        return 0.0
    h, mn, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600 + mn * 60 + s


# ---------------------------------------------------------------- step 1


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _non_retryable_video_error(exc: Exception) -> bool:
    """Do not spend more YouTube requests on malformed/inaccessible URLs."""
    message = str(exc).lower()
    markers = (
        "incomplete youtube id",
        "private video",
        "deleted video",
        "sign in to confirm your age",
    )
    return any(marker in message for marker in markers)


def _client_supports_cookies(client: str) -> bool:
    if client == "default":
        return True
    # Some Innertube clients cannot send an account cookie jar. Trying those
    # without the cookie file is more useful than sending an incompatible
    # request; the cookie itself is never logged.
    from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS

    return bool(INNERTUBE_CLIENTS.get(client, {}).get("SUPPORTS_COOKIES", True))


def download_video(url: str, out_dir: str) -> str:
    """Download `url` into out_dir (best <=720p). Returns the file path.

    Also accepts a local file path (used by local tests).
    """
    os.makedirs(out_dir, exist_ok=True)
    if url.startswith("file://"):
        url = url[len("file://"):]
    if os.path.exists(url):
        ext = os.path.splitext(url)[1] or ".mp4"
        dest = os.path.join(out_dir, f"input{ext}")
        shutil.copyfile(url, dest)
        return dest

    import yt_dlp

    verbose = _env_flag("YTDLP_VERBOSE")
    opts = {
        "format": "bv*[height<=720]+ba/b[height<=720]/b",
        "merge_output_format": "mp4",
        "outtmpl": os.path.join(out_dir, "input.%(ext)s"),
        "noplaylist": True,
        # Keep HTTP warnings visible for Render diagnostics, but avoid a
        # progress-bar flood in the log. Do not automatically retry a refused
        # request: repeated probes can worsen an IP rate limit.
        "quiet": False,
        "no_warnings": False,
        "noprogress": True,
        "verbose": verbose,
        "retries": max(0, int(os.getenv("YTDLP_RETRIES", "0"))),
        "socket_timeout": 30,
        "force_ipv4": _env_flag("YTDLP_FORCE_IPV4", True),
        # imageio-ffmpeg supplies a binary even when system ffmpeg is absent.
        "ffmpeg_location": _ffmpeg(),
    }
    # YouTube increasingly withholds formats from datacenter IPs unless the
    # request is authenticated ("This video is not available" / SABR-only
    # formats). If a cookies file is provided (Render Secret File at
    # /etc/secrets/cookies.txt, or env YOUTUBE_COOKIES_FILE), use it.
    # NEVER put real cookies in git or chat — Render secret files only.
    cookie_source = os.getenv("YOUTUBE_COOKIES_FILE") or "/etc/secrets/cookies.txt"
    cookie_copy = None
    if cookie_source and os.path.exists(cookie_source):
        # yt-dlp writes the cookie jar back when YoutubeDL closes. Render
        # Secret Files are read-only, so always give yt-dlp a writable copy.
        fd, cookie_copy = tempfile.mkstemp(prefix="viralclip_cookies_", suffix=".txt")
        os.close(fd)
        shutil.copyfile(cookie_source, cookie_copy)
        os.chmod(cookie_copy, 0o600)
        opts["cookiefile"] = cookie_copy
        print("[pipeline] using a writable copy of YouTube cookies", flush=True)

    # Try the default extractor first, then known YouTube player clients if
    # YouTube does not return a player response. This is only for public or
    # explicitly permissioned videos; never bypass access controls.
    player_clients = os.getenv(
        "YOUTUBE_PLAYER_CLIENTS", "default,web_embedded,android_vr,mweb,tv_downgraded"
    )
    last_error = None
    try:
        for client in [c.strip() for c in player_clients.split(",") if c.strip()]:
            attempt_opts = dict(opts)
            if client != "default":
                # API-only attempts avoid repeatedly downloading the watch
                # page, which is often the first request rate-limited by
                # YouTube from a datacenter address.
                attempt_opts["extractor_args"] = {
                    "youtube": {
                        "player_client": [client],
                        "player_skip": ["webpage"],
                    }
                }
                if cookie_copy and not _client_supports_cookies(client):
                    attempt_opts.pop("cookiefile", None)
            try:
                print(f"[pipeline] yt-dlp player client: {client}", flush=True)
                with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    path = ydl.prepare_filename(info)
                break
            except Exception as exc:
                if _non_retryable_video_error(exc):
                    raise
                last_error = exc
                print(f"[pipeline] {client} failed: {exc}", flush=True)
        else:
            raise RuntimeError(f"yt-dlp failed for all player clients: {last_error}")
    finally:
        if cookie_copy and os.path.exists(cookie_copy):
            os.remove(cookie_copy)
    if not os.path.exists(path):
        # container may have been converted/merged under a different ext
        for cand in sorted(os.listdir(out_dir)):
            if cand.startswith("input."):
                return os.path.join(out_dir, cand)
        raise RuntimeError(f"yt-dlp finished but no file found in {out_dir}")
    return path


# ---------------------------------------------------------------- step 2

_MODEL = None


def _whisper_model():
    global _MODEL
    if _MODEL is None:
        from faster_whisper import WhisperModel

        _MODEL = WhisperModel(
            os.getenv("WHISPER_MODEL", "tiny"),
            device="cpu",
            compute_type=os.getenv("WHISPER_COMPUTE", "int8"),
        )
    return _MODEL


_LANG_MAP = {"Hindi": "hi", "English": "en", "Hinglish": None}


def transcribe_audio(video_path: str, language: str) -> list[dict]:
    """Extract 16kHz mono wav and transcribe. Returns [{start,end,text}]."""
    wav = os.path.splitext(video_path)[0] + "_audio.wav"
    subprocess.run(
        [_ffmpeg(), "-y", "-i", video_path, "-vn", "-ac", "1", "-ar", "16000", wav],
        capture_output=True,
        timeout=300,
        check=True,
    )
    try:
        # Decode the wav with the stdlib and hand faster-whisper a float32
        # array — this avoids PyAV version quirks in its file decoder.
        import wave

        import numpy as np

        with wave.open(wav, "rb") as wf:
            raw = wf.readframes(wf.getnframes())
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

        model = _whisper_model()
        lang = _LANG_MAP.get(language, None)
        segments, _info = model.transcribe(audio, language=lang, vad_filter=True, beam_size=1)
        out = []
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                out.append({"start": float(seg.start), "end": float(seg.end), "text": text})
        return out
    finally:
        if os.path.exists(wav):
            os.remove(wav)


# ---------------------------------------------------------------- step 3

_HOOK_WORDS = [
    # English / Hinglish
    "how", "why", "secret", "mistake", "fail", "never", "always", "best",
    "worst", "stop", "truth", "money", "lose", "win", "remember", "listen",
    "watch", "amazing", "shocking", "important", "careful", "avoid", "learn",
    "trick", "hack", "galti", "kabhi", "hamesha", "dhyan", "suno", "dekho",
    # Hindi (Devanagari)
    "कैसे", "क्यों", "रहस्य", "गलती", "कभी", "हमेशा", "सबसे", "रुको",
    "सच", "पैसा", "ध्यान", "सुनो", "देखो", "जरूरी", "बचें", "सीखो", "ट्रिक",
]


def score_moments(
    segments: list[dict],
    min_duration_sec: int,
    max_duration_sec: int,
    threshold: int = 78,
) -> list[dict]:
    """Score sliding transcript windows; return up to 3 non-overlapping hits."""
    if not segments:
        return []
    first_start = segments[0]["start"]
    total_end = segments[-1]["end"]
    target = max(min_duration_sec, min(max_duration_sec, (min_duration_sec + max_duration_sec) // 2))
    step = max(5.0, target / 4.0)

    candidates = []
    t = first_start
    while t < total_end:
        win_end = min(t + target, total_end)
        win_start = t
        if win_end - win_start < min_duration_sec:
            win_start = max(first_start, win_end - min_duration_sec)
        win_segs = [s for s in segments if s["end"] > win_start and s["start"] < win_end]
        if win_segs:
            text = " ".join(s["text"] for s in win_segs)
            words = text.split()
            covered = sum(max(0.0, min(s["end"], win_end) - max(s["start"], win_start)) for s in win_segs)
            density = len(words) / covered if covered > 0 else 0.0
            low = text.lower()
            score = 55.0
            score += min(10.0, text.count("?") * 5)
            score += min(6.0, text.count("!") * 3)
            hits = sum(1 for w in _HOOK_WORDS if w in low)
            score += min(20.0, hits * 4)
            if re.search(r"\d", text):
                score += 5
            score += max(0.0, min(12.0, (density - 1.5) * 8))
            if len(text) > 120:
                score += 5
            viral = int(max(40, min(98, round(score))))
            hook_title = " ".join(words[:8]).strip(" .!?") or "Highlight moment"
            candidates.append(
                {
                    "startSec": round(win_start, 1),
                    "endSec": round(win_end, 1),
                    "viralScore": viral,
                    "hookTitle": hook_title[:80],
                    "text": text[:600],
                }
            )
        t += step

    # keep the best, non-overlapping windows
    candidates.sort(key=lambda c: c["viralScore"], reverse=True)
    picked: list[dict] = []
    for cand in candidates:
        if cand["viralScore"] < threshold:
            continue
        overlaps = any(
            cand["startSec"] < p["endSec"] and p["startSec"] < cand["endSec"] for p in picked
        )
        if not overlaps:
            picked.append(cand)
        if len(picked) >= 3:
            break
    return picked


# ---------------------------------------------------------------- step 4


def _ass_timestamp(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _make_ass(segments: list[dict], start: float, end: float, language: str, path: str) -> str:
    font = "Noto Sans Devanagari" if language in ("Hindi", "Hinglish") else "DejaVu Sans"
    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font},54,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,"
        "-1,0,0,0,100,100,0,0,1,3,1,2,60,60,230,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    for seg in segments:
        s = max(0.0, seg["start"] - start)
        e = min(end - start, seg["end"] - start)
        if e <= s:
            continue
        text = seg["text"].replace("{", "").replace("}", "")
        # Split long segments into short caption chunks (timed proportionally)
        # so subtitles stay readable instead of one huge block.
        subs = [(s, e, text)]
        if e - s > 4.5:
            words = text.split()
            chunks = [" ".join(words[i:i + 10]) for i in range(0, len(words), 10)] or [text]
            total_w = max(1, len(words))
            done = 0
            subs = []
            for chunk in chunks:
                cw = len(chunk.split())
                cs = s + (e - s) * (done / total_w)
                ce = s + (e - s) * ((done + cw) / total_w)
                subs.append((cs, ce, chunk))
                done += cw
        for cs, ce, ctext in subs:
            wrapped = "\\N".join(textwrap.wrap(ctext, width=28, break_long_words=False) or [ctext])
            lines.append(
                f"Dialogue: 0,{_ass_timestamp(cs)},{_ass_timestamp(ce)},Default,,0,0,0,,{wrapped}"
            )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(header + "\n".join(lines) + "\n")
    return path


def render_clip(
    video_path: str,
    start_sec: float,
    end_sec: float,
    transcript: list[dict],
    language: str,
    out_dir: str,
) -> dict:
    """Cut `start_sec..end_sec`, centre-crop to 1080x1920, burn captions."""
    os.makedirs(out_dir, exist_ok=True)
    duration = max(1.0, end_sec - start_sec)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", os.path.splitext(os.path.basename(video_path))[0])
    name = f"clip_{stem}_{int(start_sec)}_{int(end_sec)}.mp4"
    out_path = os.path.join(out_dir, name)
    ass_path = os.path.join(out_dir, "subs.ass")
    _make_ass(transcript, start_sec, end_sec, language, ass_path)

    window_segs = [s for s in transcript if s["end"] > start_sec and s["start"] < end_sec]
    captions_preview = " ".join(s["text"] for s in window_segs)[:600]

    base_vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"
    ass_esc = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    vf = f"{base_vf},ass='{ass_esc}'"
    cmd = [
        _ffmpeg(), "-y",
        "-ss", f"{start_sec:.2f}", "-i", video_path, "-t", f"{duration:.2f}",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        out_path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        # Captions are non-essential: retry without burn-in so a clip still ships.
        print(f"[pipeline] subtitle burn failed, retrying plain crop: {(proc.stderr or '')[-400:]}")
        cmd[cmd.index("-vf") + 1] = base_vf
        subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=True)

    thumb_name = f"thumb_{stem}_{int(start_sec)}.jpg"
    thumb_path = os.path.join(out_dir, thumb_name)
    subprocess.run(
        [_ffmpeg(), "-y", "-ss", f"{duration / 2:.2f}", "-i", out_path,
         "-frames:v", "1", "-q:v", "3", thumb_path],
        capture_output=True,
        timeout=120,
    )
    return {
        "videoUrl": f"/files/{name}",
        "thumbnailUrl": f"/files/{thumb_name}" if os.path.exists(thumb_path) else "",
        "captionsPreview": captions_preview,
        "fileName": name,
    }


# ---------------------------------------------------------------- step 5


def _fallback_moments(duration: float, min_dur: int, max_dur: int, title: str) -> list[dict]:
    """Evenly-spaced windows when there is no usable speech (e.g. music)."""
    if duration < min_dur:
        return []
    target = max(min_dur, min(max_dur, (min_dur + max_dur) // 2))
    out = []
    for frac, score in ((0.15, 64), (0.45, 62), (0.72, 60)):
        start = min(max(0.0, duration * frac), duration - target)
        out.append(
            {
                "startSec": round(start, 1),
                "endSec": round(start + target, 1),
                "viralScore": score,
                "hookTitle": title[:80] or "Highlight moment",
                "text": "",
            }
        )
    return out


def process_video_clips(
    videos: list[dict],
    channel_input: str,
    language: str,
    min_duration_sec: int,
    max_duration_sec: int,
) -> list[dict]:
    """Download → transcribe → score → render up to 3 live clips."""
    max_videos = max(1, int(os.getenv("MAX_VIDEOS_PER_SCAN", "2")))
    threshold = int(os.getenv("VIRAL_SCORE_THRESHOLD", "60"))
    root = _output_root()
    clips: list[dict] = []

    for idx, video in enumerate(videos[:max_videos]):
        if len(clips) >= 3:
            break
        url = video.get("url") or (
            f"https://www.youtube.com/watch?v={video['id']}" if video.get("id") else ""
        )
        if not url:
            continue
        job_dir = os.path.join(root, f"job{idx}_{re.sub(r'[^A-Za-z0-9_-]+', '_', str(video.get('id') or idx))[:40]}")
        try:
            print(f"[pipeline] video {idx}: downloading {url}")
            path = download_video(url, job_dir)
            duration = get_duration(path)
            print(f"[pipeline] video {idx}: duration={duration:.1f}s, transcribing...")
            segments = transcribe_audio(path, language)
            moments = score_moments(segments, min_duration_sec, max_duration_sec, threshold)
            if not moments:
                print(f"[pipeline] video {idx}: no scored moments, using fallback windows")
                moments = _fallback_moments(
                    duration, min_duration_sec, max_duration_sec, video.get("title", "")
                )

            for moment in moments:
                if len(clips) >= 3:
                    break
                rendered = render_clip(
                    path,
                    float(moment["startSec"]),
                    float(moment["endSec"]),
                    segments,
                    language,
                    root,
                )
                src_title = (video.get("title") or "").strip()
                title = (moment.get("hookTitle") or src_title or "Highlight Clip")[:100]
                captions = rendered["captionsPreview"] or moment.get("text", "")
                hashtags = ["#Shorts", "#YouTubeShorts", "#ViralClipAI"]
                if language == "Hindi":
                    hashtags += ["#HindiShorts"]
                clips.append(
                    {
                        "sourceChannelId": channel_input,
                        "sourceChannelName": channel_input,
                        "sourceVideoTitle": src_title[:100],
                        "sourceVideoUrl": url if url.startswith("http") else src_title,
                        "sourceCredit": f"Source: {channel_input} — Clipped with permission"[:240],
                        "title": title,
                        "description": (
                            f'"{captions}"\n\nFrom: {src_title}\n\n' + " ".join(hashtags)
                        )[:1000],
                        "hashtags": hashtags[:15],
                        "captionsPreview": captions[:600],
                        "viralScore": int(moment["viralScore"]),
                        "durationSec": int(round(moment["endSec"] - moment["startSec"])),
                        "startSec": moment["startSec"],
                        "endSec": moment["endSec"],
                        "language": language,
                        "thumbnailUrl": video.get("thumbnailUrl") or rendered["thumbnailUrl"],
                        "mode": "live",
                        "videoUrl": rendered["videoUrl"],
                    }
                )
                print(f"[pipeline] clip rendered: {rendered['fileName']} score={moment['viralScore']}")
        except Exception as exc:  # one bad video must not kill the whole scan
            print(f"[pipeline] video {idx} failed: {exc}")
            continue

    return clips
