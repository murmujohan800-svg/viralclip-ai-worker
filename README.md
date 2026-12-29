# ViralClip AI Worker (Python + FFmpeg) — Phase 3

This worker is the separate Python backend that the ViralClip AI web app
(AI Studio) will call. The web app stays the dashboard; this worker does the
heavy video work: download → transcribe → score → cut → subtitles.

## Contract (matches the app's clippingService.ts / server.ts)
- `GET  /health` → `{ ok, service, mode, pipelineReady }`
- `POST /api/worker/scan`  (header `x-worker-secret`)
  - Request: `{ channelInput, language, minDurationSec, maxDurationSec, videos? }`
  - Demo mode response: `{ mode:"demo", message, clips:[GeneratedClipDraft...], videosScanned }`
  - Live mode response: same shape with `mode:"live"` clips from pipeline.py
- `POST /api/worker/publish` (header `x-worker-secret`) — Phase 4 stub for now;
  real upload will be done by the app server with the user's OAuth token.

Clip limits (from the app's Firestore schema):
title ≤100 chars, description ≤1000, hashtags ≤15, captions ≤600,
duration clamped to the user's settings (30–60s typical).

## Run locally (demo mode)
```bash
pip install -r requirements.txt
CLIPPING_WORKER_SECRET=your-secret WORKER_MODE=demo uvicorn main:app --port 8000
curl http://localhost:8000/health
```

## Deploy (later, Phase 3C)
Deploy this folder as a web service (Render / Railway / Cloud Run):
- Build: `pip install -r requirements.txt`
- Start: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- Env vars: `CLIPPING_WORKER_SECRET` (long random string), `WORKER_MODE=demo` for now
- After deploy, set the ViralClip AI app's `CLIPPING_WORKER_URL` to the
  deployed URL and the **same** `CLIPPING_WORKER_SECRET` in AI Studio Secrets.

## Phase 3B — real pipeline (next)
Implement in `pipeline.py`:
1. `download_video` — yt-dlp, best ≤720p, permissioned channels only
2. `transcribe_audio` — faster-whisper (Hindi/English/Hinglish)
3. `score_moments` — hook scoring (transcript + audio energy, optional Gemini)
4. `render_clip` — FFmpeg 1080×1920 crop + burned ASS subtitles + thumbnail
5. Serve rendered files (worker `/files/...` URL or cloud storage) so the
   app can preview them; then set `WORKER_MODE=live`.
