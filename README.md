# Clipper — Automated Stream Hype Studio
![Studio UI](docs/studio.png)

A local web app that automatically detects hype moments in **Twitch**, **YouTube**, and **Kick** streams (both VODs and live broadcasts) and cuts ready-to-share clips (`30s before` and `30s after` each spike).

Built as a personal portfolio project with an AI coding assistant.

## Key Features
- **Multi-platform chat hype detection**:
  - **Twitch VODs** via Twitch's public web GraphQL comments API.
  - **YouTube VODs** via `yt-dlp` live chat replay parsing.
  - **Kick VODs** via `curl_cffi` with cursor-loop safeguards.
  - **Hybrid mode** combining chat hype and audio loudness (with automatic audio-spike fallback for quiet/low-chat streams).
- **Small-streamer tuning sliders & live re-detection**:
  - Stream-size presets (**Small**, **Medium**, **Large**).
  - Inline sliders for **Min messages**, **Hype threshold**, **Hype word boost**, **Burst window**, **Clips per VOD**, and **Chat lag offset**.
  - Instant re-scoring on cached chat/audio when dragging sliders (`POST /api/job/{jid}/redetect`).
  - **Fill up to target** option + click-timeline / manual timestamp clipping so you can always pull multiple clips from a single VOD.
- **Resolution & bitrate control**:
  - Switch between **`720p`** and **`1080p`**.
  - Default **`15 Mbps`** video bitrate with presets (`8 / 10 / 12 / 15 / 18 / 20 / 25 Mbps`), stepper controls, and custom input (`2–50 Mbps`).
  - H.264/AAC encoding via `ffmpeg` with `+faststart`, `ffprobe` metadata probing, and auto-generated thumbnails.
- **Automation & live monitoring**:
  - **Auto-clip** toggle encodes all detected highlights concurrently (`ThreadPoolExecutor`).
  - **Batch mode** queues multiple VOD URLs at once.
  - **Live monitor** watches live Twitch (anonymous IRC), Kick (Pusher WebSocket), or YouTube streams using a rolling local MPEG-TS ring buffer to cut `−30s / +30s` clips in real time.
- **Modern minimal UI**:
  - Dark obsidian / light mode web studio (`static/`), interactive SVG hype timeline with hover tooltips and clickable markers, searchable clip library, and persistent local state.

## Architecture
- `app.py` — FastAPI server, job queue, background clip worker pool, REST API, and state persistence.
- `clipper_core.py` — Platform URL parsers, chat fetchers, weighted hype & hybrid detectors, concurrent audio analysis, and `ffmpeg` clip encoder.
- `live_monitor.py` — Live chat listeners (Twitch IRC, Kick Pusher WS, YouTube polling) and rolling MPEG-TS ring-buffer clipper.
- `static/` — Vanilla HTML/CSS/JS frontend (`index.html`, `styles.css`, `app.js`).
- `start.bat` — Windows launcher.

## Local Setup
1. Install **Python 3.10+** and **ffmpeg** (with `ffprobe` on `PATH`).
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Run the app:
   - Windows: double-click `start.bat` (or run `start.bat` in `cmd`).
   - Or manually:
     ```bash
     python -m uvicorn app:app --host 127.0.0.1 --port 8000 --no-access-log
     ```
4. Open **http://localhost:8000**.

## Notes
- Only clip content you own or have permission to use.
- Kick's unofficial web endpoints may occasionally trigger bot checks; when that happens, VOD analysis automatically falls back to audio loudness.
- Runtime clips, thumbnails, and local job history (`clips/` and `data/`) are excluded via `.gitignore`.
