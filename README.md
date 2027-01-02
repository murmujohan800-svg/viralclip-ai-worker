# ViralClip AI Worker (Python + FFmpeg) — Phase 3

This worker is the separate Python backend that the ViralClip AI web app
(AI Studio) will call. The web app stays the dashboard; this worker does the
heavy video work: download → transcribe → score → cut → subtitles.

## Contract (matches the app's clippingService.ts / server.ts)
- `GET  /health` → `{ ok, service, mode, pipelineReady, commit, ytDlpVersion, cookiesConfigured }`
  (runtime metadata only; never cookie values or secrets)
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

## Phase 3B — real pipeline (implemented v1 in pipeline.py)
1. `download_video` — yt-dlp, best ≤720p, permissioned channels only
2. `transcribe_audio` — faster-whisper (env `WHISPER_MODEL`, default `tiny`,
   int8 CPU); Hindi→`hi`, English→`en`, Hinglish→auto-detect
3. `score_moments` — hook scoring over transcript windows (questions, hook
   words EN/Hindi/Hinglish, numbers, speech density)
4. `render_clip` — FFmpeg 1080×1920 centre-crop + burned ASS subtitles +
   poster thumbnail; files served by the worker at `/files/<name>`
5. `process_video_clips` — up to `MAX_VIDEOS_PER_SCAN` (default 2) videos →
   up to 3 clips with `mode:"live"` + absolute `videoUrl`
   (main.py absolutises `/files/...` against the worker base URL)

Env knobs: `WHISPER_MODEL=tiny`, `CLIP_OUTPUT_DIR=/tmp/viralclip_clips`,
`MAX_VIDEOS_PER_SCAN=2`, `VIRAL_SCORE_THRESHOLD=60`.
YouTube diagnostics/network knobs: `YTDLP_RETRIES=0` (default; avoid hammering
a refused IP), `YTDLP_FORCE_IPV4=1` (default), `YTDLP_VERBOSE=0` (set to `1`
for a controlled debug run). `YOUTUBE_PLAYER_CLIENTS` can override the ordered fallback clients. Pipeline
output is line-buffered so Render logs show each attempted client.

### Known limits (v1)
- **Synchronous scan**: download+transcribe+render in one request. On a
  small CPU this can exceed the app's 120s wait (app then falls back to
  demo clips). Async jobs are a later upgrade.
- **Render free (0.1 CPU / 512 MB)** may be too small/slow for Whisper —
  expect to test there, then likely upgrade (e.g. 2 GB RAM instance).
- Files in `/tmp` vanish on restart/redeploy (no persistent disk on free).
  Move `CLIP_OUTPUT_DIR` to object storage in Phase 3C.
- **YouTube download block (seen Dec 30/Jan 2)**: yt-dlp on cloud IPs can get
  HTTP 429/403, bot checks, or `Failed to extract any player response` even
  when the same public video works locally. The worker uses a writable
  temporary copy of an optional Render **Secret File** named `cookies.txt`
  (mounted at `/etc/secrets/cookies.txt`), because yt-dlp writes the cookie
  jar back on exit and Render Secret Files are read-only. It also tries
  API-only player-client fallbacks and avoids automatic retries. Cookies are
  a login session: never commit them, never share them in chat; delete the
  secret file and revoke sessions when no longer needed. Cookies alone do
  not guarantee that a datacenter egress IP is accepted. If every client
  fails, the next options are a PO-token provider, a suitable proxy, or a
  different host/egress—not repeated scans. The worker pins yt-dlp
  2026.12.12 with its default/Deno extras for current compatibility.
- Local test passed (Dec 30): Hindi voice sample → transcript → scored
  windows → 1080×1920 MP4 with burned captions → served at `/files/...`.

### Go-live checklist
1. Upload updated `main.py`, `pipeline.py`, `requirements.txt`, `README.md`
   to GitHub repo root → Render auto-deploys (build installs new deps).
2. Keep `WORKER_MODE=live`; check `/health` for the new commit and
   `ytDlpVersion=2026.12.12`. The `cookiesConfigured` field is only a boolean.
3. Let any active YouTube rate-limit cool down; do not repeatedly probe.
4. In the app: one Scan Now on a permissioned channel. Acceptance requires
   `mode:"live"` clips and playable worker `/files/...` URLs—HTTP 200,
   health 200, or DEMO cards alone are not acceptance.
   Do not approve/post DEMO clips; publishing remains disabled until Phase 4
   OAuth. If the app preview cannot play them yet, the app still needs a
   small Step-3B prompt to store/preview `videoUrl` on ClipItem.
