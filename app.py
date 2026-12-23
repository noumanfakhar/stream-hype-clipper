"""Automated Stream Hype Clipper — FastAPI backend."""
from __future__ import annotations

import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import clipper_core as core
from live_monitor import LiveManager

BASE = Path(__file__).parent
CLIPS = BASE / "clips"
THUMBS = CLIPS / ".thumbs"
DATA = BASE / "data"
LIVE_BUF = DATA / "live_buf"
for d in (CLIPS, THUMBS, DATA, LIVE_BUF):
    d.mkdir(parents=True, exist_ok=True)

SETTINGS_FILE = DATA / "settings.json"
JOBS_FILE = DATA / "jobs.json"
CLIPS_FILE = DATA / "clips.json"

DEFAULT_SETTINGS = {
    "height": core.DEFAULT_HEIGHT,          # 720 or 1080
    "bitrate_mbps": core.DEFAULT_BITRATE_MBPS,  # default 15 Mbps
    "before": core.DEFAULT_BEFORE_S,          # 30s before hype
    "after": core.DEFAULT_AFTER_S,            # 30s after hype
    "top": 10,
    "sensitivity": 2.0,
    "lag": 4.0,
    "min_msgs": 4,
    "hype_boost": 1.5,                        # extra weight for hype words/emotes
    "bin_s": 5,                               # time bucket (5s..30s) for burst grouping
    "hype_only": False,                       # only count messages containing hype words/emotes
    "fill_clips": True,                       # fill up to target clip count with top moments if quiet
    "sep": 60.0,
    "mode": "chat",                           # chat | hybrid | audio
    "auto_clip": True,
    "max_workers": 2,
    "extra_keywords": [],
}

STATE_LOCK = threading.Lock()
SETTINGS: dict = {}
JOBS: dict[str, dict] = {}
JOB_RAW: dict[str, dict] = {}   # in-memory cache of fetched msgs/levels for instant slider re-detect
CLIPS_META: dict[str, dict] = {}
CANCEL_FLAGS: dict[str, threading.Event] = {}
CLIP_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="clip-worker")


def _load_json(path: Path, default):
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _save_json(path: Path, payload):
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def load_state():
    global SETTINGS, JOBS, CLIPS_META
    SETTINGS = {**DEFAULT_SETTINGS, **_load_json(SETTINGS_FILE, {})}
    SETTINGS["height"] = core.normalize_height(SETTINGS.get("height", 1080))
    SETTINGS["bitrate_mbps"] = core.normalize_bitrate(SETTINGS.get("bitrate_mbps", 15))
    JOBS = _load_json(JOBS_FILE, {})
    # Mark jobs interrupted by a server restart as error so they don't appear stuck forever
    for j in JOBS.values():
        if j.get("status") not in ("done", "error", "cancelled"):
            j["status"] = "error"
            j["error"] = "Interrupted by server restart."
        for p in j.get("peaks") or []:
            if p.get("clip_status") in ("queued", "cutting"):
                p["clip_status"] = "idle"
    CLIPS_META = _load_json(CLIPS_FILE, {})
    sync_clips_with_disk()


def save_jobs():
    with STATE_LOCK:
        # Keep the newest 50 jobs persisted
        items = sorted(JOBS.items(), key=lambda kv: kv[1].get("created_at", ""), reverse=True)[:50]
        _save_json(JOBS_FILE, dict(items))


def save_clips_meta():
    with STATE_LOCK:
        _save_json(CLIPS_FILE, CLIPS_META)


def record_clip(meta: dict):
    fname = meta.get("filename")
    if not fname:
        return
    with STATE_LOCK:
        CLIPS_META[fname] = meta
    save_clips_meta()


def sync_clips_with_disk():
    """Ensures CLIPS_META reflects actual files in ./clips (handles pre-existing or deleted files)."""
    changed = False
    with STATE_LOCK:
        existing = {p.name: p for p in CLIPS.glob("*.mp4") if p.is_file()}
        # Drop metadata for deleted files
        for fname in list(CLIPS_META.keys()):
            if fname not in existing:
                CLIPS_META.pop(fname, None)
                changed = True
        # Add metadata stubs for unmanaged mp4 files
        for fname, path in existing.items():
            if fname not in CLIPS_META:
                info = core.probe_media_file(path)
                thumb_path = THUMBS / f"{path.stem}.jpg"
                if not thumb_path.exists():
                    core.make_thumbnail(path, thumb_path, seek_s=min(2.0, max(0.2, info["duration"] * 0.25)))
                CLIPS_META[fname] = {
                    "filename": fname,
                    "url": f"/clips/{fname}",
                    "thumb_url": f"/api/clips/{fname}/thumb" if thumb_path.exists() else "",
                    "source_url": "",
                    "title": path.stem,
                    "platform": "unknown",
                    "mode": "vod",
                    "height": core.normalize_height(info["height"] or 1080),
                    "bitrate_mbps": info["bitrate_mbps"] or 15,
                    "created_at": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(),
                    **info,
                }
                changed = True
    if changed:
        save_clips_meta()


def _safe_filename(name: str) -> str:
    if not name or "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Invalid filename")
    return name


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _reconfigure_pool(max_workers: int):
    global CLIP_POOL
    mw = max(1, min(4, int(max_workers or 2)))
    CLIP_POOL = ThreadPoolExecutor(max_workers=mw, thread_name_prefix="clip-worker")


LIVE = LiveManager(CLIPS, LIVE_BUF, on_clip_saved=record_clip)
load_state()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    LIVE.stop_all()


app = FastAPI(title="Clipper — Automated Stream Hype Studio", lifespan=lifespan)


# ---------------- Request Models ---------------- #

class SettingsUpdate(BaseModel):
    height: Optional[int] = None
    bitrate_mbps: Optional[float] = None
    before: Optional[float] = None
    after: Optional[float] = None
    top: Optional[int] = None
    sensitivity: Optional[float] = None
    lag: Optional[float] = None
    min_msgs: Optional[int] = None
    hype_boost: Optional[float] = None
    bin_s: Optional[int] = None
    hype_only: Optional[bool] = None
    fill_clips: Optional[bool] = None
    sep: Optional[float] = None
    mode: Optional[str] = None
    auto_clip: Optional[bool] = None
    max_workers: Optional[int] = None
    extra_keywords: Optional[list[str]] = None


class AnalyzeReq(BaseModel):
    url: str
    top: Optional[int] = None
    sensitivity: Optional[float] = None
    lag: Optional[float] = None
    min_msgs: Optional[int] = None
    hype_boost: Optional[float] = None
    bin_s: Optional[int] = None
    hype_only: Optional[bool] = None
    fill_clips: Optional[bool] = None
    sep: Optional[float] = None
    mode: Optional[str] = None
    before: Optional[float] = None
    after: Optional[float] = None
    height: Optional[int] = None
    bitrate_mbps: Optional[float] = None
    auto_clip: Optional[bool] = None
    chat_file: str = ""


class BatchReq(BaseModel):
    urls: list[str]
    top: Optional[int] = None
    sensitivity: Optional[float] = None
    lag: Optional[float] = None
    min_msgs: Optional[int] = None
    hype_boost: Optional[float] = None
    bin_s: Optional[int] = None
    hype_only: Optional[bool] = None
    fill_clips: Optional[bool] = None
    sep: Optional[float] = None
    mode: Optional[str] = None
    before: Optional[float] = None
    after: Optional[float] = None
    height: Optional[int] = None
    bitrate_mbps: Optional[float] = None
    auto_clip: bool = True


class RedetectReq(BaseModel):
    top: Optional[int] = None
    sensitivity: Optional[float] = None
    lag: Optional[float] = None
    min_msgs: Optional[int] = None
    hype_boost: Optional[float] = None
    bin_s: Optional[int] = None
    hype_only: Optional[bool] = None
    fill_clips: Optional[bool] = None
    sep: Optional[float] = None
    before: Optional[float] = None
    after: Optional[float] = None


class AddPeakReq(BaseModel):
    time: float
    before: Optional[float] = None
    after: Optional[float] = None
    auto_cut: bool = False


class ClipReq(BaseModel):
    job: str
    index: int
    before: Optional[float] = None
    after: Optional[float] = None
    height: Optional[int] = None
    bitrate_mbps: Optional[float] = None


class ClipAllReq(BaseModel):
    job: str
    before: Optional[float] = None
    after: Optional[float] = None
    height: Optional[int] = None
    bitrate_mbps: Optional[float] = None


class LiveStartReq(BaseModel):
    url: str
    height: Optional[int] = None
    bitrate_mbps: Optional[float] = None
    before: Optional[float] = None
    after: Optional[float] = None
    sensitivity: Optional[float] = None
    min_msgs: Optional[int] = None
    hype_boost: Optional[float] = None
    bin_s: Optional[int] = None
    hype_only: Optional[bool] = None
    cooldown: Optional[float] = None
    lag: Optional[float] = None


# ---------------- Core Job Pipeline ---------------- #

def _execute_clip(jid: str, index: int, before: float, after: float, height: int, bitrate_mbps: float) -> dict:
    with STATE_LOCK:
        j = JOBS.get(jid)
        if not j or not (0 <= index < len(j.get("peaks") or [])):
            raise RuntimeError("Job or peak not found.")
        peak = j["peaks"][index]
        cancel_ev = CANCEL_FLAGS.get(jid)
        if cancel_ev and cancel_ev.is_set():
            peak["clip_status"] = "cancelled"
            return peak
        peak["clip_status"] = "cutting"
        peak["clip_error"] = ""
        peak["height"] = height
        peak["bitrate_mbps"] = bitrate_mbps
        peak["before"] = before
        peak["after"] = after
        url = j["url"]
        title = j.get("title") or ""
        plat = j.get("platform") or "unknown"
        t = float(peak["time"])

    s = max(0.0, t - before)
    e = t + after
    h = core.normalize_height(height)
    br = core.normalize_bitrate(bitrate_mbps)
    br_label = f"{br:g}"
    safe_plat = re.sub(r"[^a-z0-9]", "", plat.lower()) or "vod"
    fname = f"{safe_plat}_{jid}_{index:02d}_{int(s)}s_{h}p_{br_label}m.mp4"
    out_path = CLIPS / fname
    thumb_path = THUMBS / f"{out_path.stem}.jpg"

    try:
        meta = core.cut_clip(url, s, e, out_path, thumb_path=thumb_path, height=h, bitrate_mbps=br)
        clip_record = {
            "filename": fname,
            "url": f"/clips/{fname}",
            "thumb_url": f"/api/clips/{fname}/thumb" if thumb_path.exists() else "",
            "source_url": url,
            "job_id": jid,
            "peak_index": index,
            "peak_time": t,
            "title": title or f"{plat.title()} hype @ {core.format_ts(t)}",
            "platform": plat,
            "mode": "vod",
            "height": h,
            "bitrate_mbps": br,
            "before": before,
            "after": after,
            "score": peak.get("score", 0),
            "keywords": peak.get("keywords", []),
            "created_at": _now_iso(),
            **meta,
        }
        record_clip(clip_record)
        with STATE_LOCK:
            peak["clip_status"] = "ready"
            peak["clip_url"] = clip_record["url"]
            peak["thumb_url"] = clip_record["thumb_url"]
            peak["filename"] = fname
            peak["size_bytes"] = meta.get("size_bytes", 0)
            peak["duration"] = meta.get("duration", 0)
            peak["actual_bitrate_mbps"] = meta.get("bitrate_mbps", br)
            _update_clip_counts(j)
        save_jobs()
        return clip_record
    except Exception as exc:
        with STATE_LOCK:
            peak["clip_status"] = "error"
            peak["clip_error"] = str(exc)[:350]
            _update_clip_counts(j)
        save_jobs()
        raise


def _update_clip_counts(j: dict):
    peaks = j.get("peaks") or []
    j["clips_ready"] = sum(1 for p in peaks if p.get("clip_status") == "ready")
    j["clips_failed"] = sum(1 for p in peaks if p.get("clip_status") == "error")
    j["clips_active"] = sum(1 for p in peaks if p.get("clip_status") in ("queued", "cutting"))


def _queue_clip(jid: str, index: int, before: float, after: float, height: int, bitrate_mbps: float):
    with STATE_LOCK:
        j = JOBS.get(jid)
        if not j or not (0 <= index < len(j.get("peaks") or [])):
            return
        j["peaks"][index]["clip_status"] = "queued"
        j["peaks"][index]["clip_error"] = ""
        _update_clip_counts(j)

    def _task():
        try:
            _execute_clip(jid, index, before, after, height, bitrate_mbps)
        except Exception:
            pass

    CLIP_POOL.submit(_task)


def _run_analysis_job(jid: str, cfg: dict):
    cancel_ev = CANCEL_FLAGS[jid]
    j = JOBS[jid]

    def set_status(msg: str, stage: Optional[str] = None):
        stage_changed = False
        with STATE_LOCK:
            j["status"] = msg
            if stage and j.get("stage") != stage:
                j["stage"] = stage
                stage_changed = True
        if stage_changed:
            print(f"[job {jid}] {msg}", flush=True)
            save_jobs()

    try:
        plat = core.platform(cfg["url"])
        with STATE_LOCK:
            j["platform"] = plat

        if cancel_ev.is_set():
            raise InterruptedError("Cancelled")

        set_status("Fetching video info...", "metadata")
        info = core.probe_video_info(cfg["url"])
        with STATE_LOCK:
            j["title"] = info.get("title") or cfg["url"]
            j["uploader"] = info.get("uploader") or ""
            j["duration"] = info.get("duration") or 0
            j["thumbnail"] = info.get("thumbnail") or ""
            j["is_live"] = bool(info.get("is_live"))

        if cancel_ev.is_set():
            raise InterruptedError("Cancelled")

        extra_kw = list(SETTINGS.get("extra_keywords") or [])
        mode = cfg["mode"]
        msgs = []
        levels = []
        peaks = None
        counts = []
        note = ""

        # Fetch chat if chat or hybrid mode
        if mode in ("chat", "hybrid"):
            try:
                if cfg.get("chat_file"):
                    set_status("Reading recorded chat file...", "chat")
                    msgs = core.load_chat_jsonl(cfg["chat_file"])
                else:
                    set_status(f"Fetching {plat.title()} chat...", "chat")
                    msgs = core.fetch_chat(cfg["url"], plat, progress=lambda m: set_status(m, "chat"))
                if not msgs:
                    raise RuntimeError("No chat messages found.")
            except Exception as e:
                note = f"Chat unavailable ({str(e)[:140]}); using audio loudness fallback."
                mode = "audio"

        if cancel_ev.is_set():
            raise InterruptedError("Cancelled")

        # Fetch audio if audio or hybrid mode
        if mode in ("audio", "hybrid"):
            try:
                set_status("Analyzing audio loudness...", "audio")
                levels = core.audio_levels(cfg["url"], progress=lambda m: set_status(m, "audio"))
            except Exception as e:
                if not msgs:
                    raise RuntimeError(f"Audio fallback failed: {e}")
                note = (note + " " if note else "") + f"Audio unavailable ({str(e)[:120]}); using chat only."
                mode = "chat"

        if cancel_ev.is_set():
            raise InterruptedError("Cancelled")

        set_status("Detecting hype spikes...", "detect")
        bin_s = int(cfg.get("bin_s", 5))
        hype_boost = float(cfg.get("hype_boost", 1.5))
        hype_only = bool(cfg.get("hype_only", False))
        fill_clips = bool(cfg.get("fill_clips", True))
        # Cache raw fetched chat/audio so sliders can re-detect instantly in-place
        with STATE_LOCK:
            JOB_RAW[jid] = {"msgs": msgs, "levels": levels, "mode": mode}

        if mode == "hybrid" and msgs and levels:
            peaks, counts = core.detect_hybrid(
                msgs, levels, bin_s=bin_s,
                top=cfg["top"], k=cfg["sensitivity"], sep=cfg["sep"],
                lag=cfg["lag"], min_msgs=cfg["min_msgs"], extra_keywords=extra_kw,
                hype_boost=hype_boost, hype_only=hype_only, fill_to_top=fill_clips,
            )
            j["total"] = len(msgs)
            j["unit"] = "chat msgs + audio"
        elif mode == "chat" and msgs:
            peaks, counts = core.detect(
                msgs, bin_s=bin_s,
                top=cfg["top"], k=cfg["sensitivity"], sep=cfg["sep"],
                lag=cfg["lag"], min_msgs=cfg["min_msgs"], extra_keywords=extra_kw,
                hype_boost=hype_boost, hype_only=hype_only, fill_to_top=fill_clips,
            )
            j["total"] = len(msgs)
            j["unit"] = "chat messages"
        else:
            peaks, counts = core.detect_audio(
                levels, bin_s=bin_s,
                top=cfg["top"], k=cfg["sensitivity"], sep=cfg["sep"],
                fill_to_top=fill_clips,
            )
            j["total"] = len(levels)
            j["unit"] = "seconds of audio"

        for i, p in enumerate(peaks):
            p.update({
                "index": i,
                "clip_status": "idle",
                "clip_url": "",
                "thumb_url": "",
                "clip_error": "",
                "before": cfg["before"],
                "after": cfg["after"],
                "height": cfg["height"],
                "bitrate_mbps": cfg["bitrate_mbps"],
            })

        with STATE_LOCK:
            j.update({
                "status": "done",
                "stage": "done",
                "mode_used": mode,
                "note": note,
                "peaks": peaks,
                "counts": counts,
                "bin": bin_s,
                "can_redetect": True,
                "clips_ready": 0,
                "clips_failed": 0,
                "clips_active": 0,
            })
        save_jobs()

        # Automate clipping immediately when auto_clip is enabled
        if cfg.get("auto_clip") and peaks and not cancel_ev.is_set():
            for i in range(len(peaks)):
                _queue_clip(jid, i, cfg["before"], cfg["after"], cfg["height"], cfg["bitrate_mbps"])
            save_jobs()

    except InterruptedError:
        with STATE_LOCK:
            j["status"] = "cancelled"
            j["stage"] = "cancelled"
            j["error"] = "Job cancelled."
        save_jobs()
    except Exception as exc:
        with STATE_LOCK:
            j["status"] = "error"
            j["stage"] = "error"
            j["error"] = str(exc)
        save_jobs()


def _create_job(url: str, overrides: dict) -> dict:
    url = (url or "").strip()
    if not url:
        raise HTTPException(400, "URL is required.")
    try:
        plat = core.platform(url)
    except ValueError as e:
        raise HTTPException(400, str(e))

    s = SETTINGS
    cfg = {
        "url": url,
        "height": core.normalize_height(overrides.get("height") if overrides.get("height") is not None else s["height"]),
        "bitrate_mbps": core.normalize_bitrate(overrides.get("bitrate_mbps") if overrides.get("bitrate_mbps") is not None else s["bitrate_mbps"]),
        "before": max(5.0, min(180.0, float(overrides.get("before") if overrides.get("before") is not None else s["before"]))),
        "after": max(5.0, min(180.0, float(overrides.get("after") if overrides.get("after") is not None else s["after"]))),
        "top": max(1, min(50, int(overrides.get("top") if overrides.get("top") is not None else s["top"]))),
        "sensitivity": max(0.3, min(6.0, float(overrides.get("sensitivity") if overrides.get("sensitivity") is not None else s["sensitivity"]))),
        "lag": max(0.0, min(20.0, float(overrides.get("lag") if overrides.get("lag") is not None else s["lag"]))),
        "min_msgs": max(1, min(100, int(overrides.get("min_msgs") if overrides.get("min_msgs") is not None else s["min_msgs"]))),
        "hype_boost": max(0.0, min(5.0, float(overrides.get("hype_boost") if overrides.get("hype_boost") is not None else s.get("hype_boost", 1.5)))),
        "bin_s": max(2, min(60, int(overrides.get("bin_s") if overrides.get("bin_s") is not None else s.get("bin_s", 5)))),
        "hype_only": bool(overrides.get("hype_only") if overrides.get("hype_only") is not None else s.get("hype_only", False)),
        "fill_clips": bool(overrides.get("fill_clips") if overrides.get("fill_clips") is not None else s.get("fill_clips", True)),
        "sep": max(10.0, min(600.0, float(overrides.get("sep") if overrides.get("sep") is not None else s["sep"]))),
        "mode": overrides.get("mode") if overrides.get("mode") in ("chat", "hybrid", "audio") else s["mode"],
        "auto_clip": bool(overrides.get("auto_clip") if overrides.get("auto_clip") is not None else s["auto_clip"]),
        "chat_file": (overrides.get("chat_file") or "").strip(),
    }

    jid = uuid.uuid4().hex[:8]
    job = {
        "id": jid,
        "url": url,
        "platform": plat,
        "title": url,
        "uploader": "",
        "duration": 0,
        "thumbnail": "",
        "status": "Queued...",
        "stage": "queued",
        "error": "",
        "note": "",
        "config": cfg,
        "peaks": [],
        "counts": [],
        "bin": 5,
        "total": 0,
        "unit": "",
        "clips_ready": 0,
        "clips_failed": 0,
        "clips_active": 0,
        "created_at": _now_iso(),
    }
    with STATE_LOCK:
        JOBS[jid] = job
        CANCEL_FLAGS[jid] = threading.Event()
    save_jobs()
    threading.Thread(target=_run_analysis_job, args=(jid, cfg), daemon=True).start()
    return {"job": jid, "data": job}


# ---------------- API Routes ---------------- #

@app.get("/api/health")
def health():
    return {
        "ok": True,
        "ffmpeg": core.ffmpeg_available(),
        "default_bitrate_mbps": SETTINGS["bitrate_mbps"],
        "default_height": SETTINGS["height"],
        "bitrate_presets": list(core.BITRATE_PRESETS),
        "resolutions": list(core.ALLOWED_HEIGHTS),
    }


@app.get("/api/settings")
def get_settings():
    return {
        **SETTINGS,
        "bitrate_presets": list(core.BITRATE_PRESETS),
        "resolutions": list(core.ALLOWED_HEIGHTS),
    }


@app.put("/api/settings")
def update_settings(req: SettingsUpdate):
    data = req.model_dump(exclude_none=True)
    if "height" in data:
        data["height"] = core.normalize_height(data["height"])
    if "bitrate_mbps" in data:
        data["bitrate_mbps"] = core.normalize_bitrate(data["bitrate_mbps"])
    if "before" in data:
        data["before"] = max(5.0, min(180.0, float(data["before"])))
    if "after" in data:
        data["after"] = max(5.0, min(180.0, float(data["after"])))
    if "top" in data:
        data["top"] = max(1, min(50, int(data["top"])))
    if "sensitivity" in data:
        data["sensitivity"] = max(0.3, min(6.0, float(data["sensitivity"])))
    if "lag" in data:
        data["lag"] = max(0.0, min(20.0, float(data["lag"])))
    if "min_msgs" in data:
        data["min_msgs"] = max(1, min(100, int(data["min_msgs"])))
    if "hype_boost" in data:
        data["hype_boost"] = max(0.0, min(5.0, float(data["hype_boost"])))
    if "bin_s" in data:
        data["bin_s"] = max(2, min(60, int(data["bin_s"])))
    if "hype_only" in data:
        data["hype_only"] = bool(data["hype_only"])
    if "fill_clips" in data:
        data["fill_clips"] = bool(data["fill_clips"])
    if "sep" in data:
        data["sep"] = max(10.0, min(600.0, float(data["sep"])))
    if "mode" in data and data["mode"] not in ("chat", "hybrid", "audio"):
        raise HTTPException(400, "Mode must be chat, hybrid, or audio.")
    if "max_workers" in data:
        data["max_workers"] = max(1, min(4, int(data["max_workers"])))
    if "extra_keywords" in data:
        data["extra_keywords"] = [str(k).strip() for k in data["extra_keywords"] if str(k).strip()]

    old_workers = SETTINGS.get("max_workers", 2)
    SETTINGS.update(data)
    _save_json(SETTINGS_FILE, SETTINGS)
    if SETTINGS.get("max_workers") != old_workers:
        _reconfigure_pool(SETTINGS["max_workers"])
    return get_settings()


@app.post("/api/analyze")
def analyze(req: AnalyzeReq):
    return _create_job(req.url, req.model_dump(exclude_none=True))


@app.post("/api/batch")
def batch_analyze(req: BatchReq):
    urls = [u.strip() for u in req.urls if u and u.strip()]
    if not urls:
        raise HTTPException(400, "Provide at least one stream or VOD URL.")
    overrides = req.model_dump(exclude={"urls"}, exclude_none=True)
    created = []
    errors = []
    for u in urls[:20]:
        try:
            res = _create_job(u, overrides)
            created.append(res["job"])
        except HTTPException as e:
            errors.append({"url": u, "error": e.detail})
    return {"jobs": created, "errors": errors}


@app.get("/api/jobs")
def list_jobs():
    with STATE_LOCK:
        items = []
        for j in sorted(JOBS.values(), key=lambda x: x.get("created_at", ""), reverse=True)[:40]:
            # Return compact summary without huge counts array
            items.append({k: v for k, v in j.items() if k != "counts"})
    return {"jobs": items}


@app.get("/api/job/{jid}")
def get_job(jid: str):
    with STATE_LOCK:
        j = JOBS.get(jid)
        if not j:
            raise HTTPException(404, "Job not found.")
        return {**j, "can_redetect": jid in JOB_RAW}


@app.post("/api/job/{jid}/redetect")
def redetect_job(jid: str, r: RedetectReq):
    """Re-runs peak detection instantaneously on cached chat/audio when sliders change."""
    with STATE_LOCK:
        j = JOBS.get(jid)
        raw = JOB_RAW.get(jid)
        if not j:
            raise HTTPException(404, "Job not found.")
        if not raw:
            raise HTTPException(409, "Raw chat cache unavailable (re-analyze this VOD once to enable live slider tuning).")
        cfg = dict(j.get("config") or SETTINGS)
        for field in ("top", "sensitivity", "lag", "min_msgs", "hype_boost", "bin_s", "hype_only", "fill_clips", "sep", "before", "after"):
            val = getattr(r, field)
            if val is not None:
                cfg[field] = val
        cfg["sensitivity"] = max(0.3, min(6.0, float(cfg.get("sensitivity", 2.0))))
        cfg["min_msgs"] = max(1, min(100, int(cfg.get("min_msgs", 4))))
        cfg["hype_boost"] = max(0.0, min(5.0, float(cfg.get("hype_boost", 1.5))))
        cfg["bin_s"] = max(2, min(60, int(cfg.get("bin_s", 5))))
        cfg["hype_only"] = bool(cfg.get("hype_only", False))
        cfg["fill_clips"] = bool(cfg.get("fill_clips", True))
        cfg["top"] = max(1, min(50, int(cfg.get("top", 10))))
        cfg["lag"] = max(0.0, min(20.0, float(cfg.get("lag", 4.0))))
        cfg["sep"] = max(10.0, min(600.0, float(cfg.get("sep", 60.0))))
        cfg["before"] = max(5.0, min(180.0, float(cfg.get("before", 30.0))))
        cfg["after"] = max(5.0, min(180.0, float(cfg.get("after", 30.0))))
        extra_kw = list(SETTINGS.get("extra_keywords") or [])
        msgs = raw["msgs"]
        levels = raw["levels"]
        mode = raw["mode"]

    if mode == "hybrid" and msgs and levels:
        peaks, counts = core.detect_hybrid(
            msgs, levels, bin_s=cfg["bin_s"],
            top=cfg["top"], k=cfg["sensitivity"], sep=cfg["sep"],
            lag=cfg["lag"], min_msgs=cfg["min_msgs"], extra_keywords=extra_kw,
            hype_boost=cfg["hype_boost"], hype_only=cfg["hype_only"], fill_to_top=cfg["fill_clips"],
        )
    elif mode == "chat" and msgs:
        peaks, counts = core.detect(
            msgs, bin_s=cfg["bin_s"],
            top=cfg["top"], k=cfg["sensitivity"], sep=cfg["sep"],
            lag=cfg["lag"], min_msgs=cfg["min_msgs"], extra_keywords=extra_kw,
            hype_boost=cfg["hype_boost"], hype_only=cfg["hype_only"], fill_to_top=cfg["fill_clips"],
        )
    else:
        peaks, counts = core.detect_audio(
            levels, bin_s=cfg["bin_s"],
            top=cfg["top"], k=cfg["sensitivity"], sep=cfg["sep"],
            fill_to_top=cfg["fill_clips"],
        )

    for i, p in enumerate(peaks):
        p.update({
            "index": i,
            "clip_status": "idle",
            "clip_url": "",
            "thumb_url": "",
            "clip_error": "",
            "before": cfg["before"],
            "after": cfg["after"],
            "height": cfg.get("height", SETTINGS["height"]),
            "bitrate_mbps": cfg.get("bitrate_mbps", SETTINGS["bitrate_mbps"]),
        })

    with STATE_LOCK:
        j["config"] = cfg
        j["peaks"] = peaks
        j["counts"] = counts
        j["bin"] = cfg["bin_s"]
        _update_clip_counts(j)
        snap = {**j, "can_redetect": True}
    save_jobs()
    return snap


@app.post("/api/job/{jid}/add-peak")
def add_peak(jid: str, r: AddPeakReq):
    """Adds a manual clip moment at any timestamp on a VOD (e.g. from clicking the timeline)."""
    with STATE_LOCK:
        j = JOBS.get(jid)
        if not j:
            raise HTTPException(404, "Job not found.")
        cfg = j.get("config") or SETTINGS
        t = max(0.0, float(r.time))
        dur = float(j.get("duration") or 0)
        if dur > 0:
            t = min(t, max(0.0, dur - 1.0))
        before = float(r.before if r.before is not None else cfg.get("before", SETTINGS["before"]))
        after = float(r.after if r.after is not None else cfg.get("after", SETTINGS["after"]))
        height = core.normalize_height(cfg.get("height", SETTINGS["height"]))
        br = core.normalize_bitrate(cfg.get("bitrate_mbps", SETTINGS["bitrate_mbps"]))
        peaks = list(j.get("peaks") or [])
        peaks.append({
            "time": round(t, 1),
            "score": 0.0,
            "msgs": 0,
            "rate": 0.0,
            "keywords": ["manual"],
            "source": "manual",
            "clip_status": "idle",
            "clip_url": "",
            "thumb_url": "",
            "clip_error": "",
            "before": before,
            "after": after,
            "height": height,
            "bitrate_mbps": br,
        })
        peaks.sort(key=lambda p: p["time"])
        new_idx = 0
        for idx, p in enumerate(peaks):
            p["index"] = idx
            if p.get("source") == "manual" and abs(p["time"] - round(t, 1)) < 0.05:
                new_idx = idx
        j["peaks"] = peaks
        _update_clip_counts(j)
    if r.auto_cut:
        _queue_clip(jid, new_idx, before, after, height, br)
    save_jobs()
    with STATE_LOCK:
        return {**j, "can_redetect": jid in JOB_RAW}


@app.delete("/api/job/{jid}/peak/{index}")
def remove_peak(jid: str, index: int):
    with STATE_LOCK:
        j = JOBS.get(jid)
        if not j:
            raise HTTPException(404, "Job not found.")
        peaks = list(j.get("peaks") or [])
        if not (0 <= index < len(peaks)):
            raise HTTPException(400, "Peak index out of range.")
        peaks.pop(index)
        for i, p in enumerate(peaks):
            p["index"] = i
        j["peaks"] = peaks
        _update_clip_counts(j)
        snap = {**j, "can_redetect": jid in JOB_RAW}
    save_jobs()
    return snap


@app.post("/api/job/{jid}/cancel")
def cancel_job(jid: str):
    with STATE_LOCK:
        ev = CANCEL_FLAGS.get(jid)
        j = JOBS.get(jid)
        if not j:
            raise HTTPException(404, "Job not found.")
        if ev:
            ev.set()
        for p in j.get("peaks") or []:
            if p.get("clip_status") == "queued":
                p["clip_status"] = "cancelled"
        _update_clip_counts(j)
    save_jobs()
    return {"ok": True}


@app.delete("/api/job/{jid}")
def delete_job(jid: str):
    with STATE_LOCK:
        ev = CANCEL_FLAGS.pop(jid, None)
        if ev:
            ev.set()
        removed = JOBS.pop(jid, None)
    if not removed:
        raise HTTPException(404, "Job not found.")
    save_jobs()
    return {"ok": True}


@app.post("/api/clip")
def clip_one(r: ClipReq):
    with STATE_LOCK:
        j = JOBS.get(r.job)
        if not j or not j.get("peaks"):
            raise HTTPException(404, "Unknown job or no peaks detected.")
        if not (0 <= r.index < len(j["peaks"])):
            raise HTTPException(400, "Peak index out of range.")
        cfg = j.get("config") or SETTINGS
    before = float(r.before if r.before is not None else cfg.get("before", SETTINGS["before"]))
    after = float(r.after if r.after is not None else cfg.get("after", SETTINGS["after"]))
    height = core.normalize_height(r.height if r.height is not None else cfg.get("height", SETTINGS["height"]))
    br = core.normalize_bitrate(r.bitrate_mbps if r.bitrate_mbps is not None else cfg.get("bitrate_mbps", SETTINGS["bitrate_mbps"]))
    try:
        meta = _execute_clip(r.job, r.index, before, after, height, br)
        return {"url": meta["url"], "clip": meta}
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/api/clip-all")
def clip_all(r: ClipAllReq):
    with STATE_LOCK:
        j = JOBS.get(r.job)
        if not j or not j.get("peaks"):
            raise HTTPException(404, "Unknown job or no peaks detected.")
        cfg = j.get("config") or SETTINGS
        indices = [
            i for i, p in enumerate(j["peaks"])
            if p.get("clip_status") not in ("ready", "queued", "cutting")
        ]
    before = float(r.before if r.before is not None else cfg.get("before", SETTINGS["before"]))
    after = float(r.after if r.after is not None else cfg.get("after", SETTINGS["after"]))
    height = core.normalize_height(r.height if r.height is not None else cfg.get("height", SETTINGS["height"]))
    br = core.normalize_bitrate(r.bitrate_mbps if r.bitrate_mbps is not None else cfg.get("bitrate_mbps", SETTINGS["bitrate_mbps"]))
    for i in indices:
        _queue_clip(r.job, i, before, after, height, br)
    save_jobs()
    return {"queued": len(indices)}


# ---------------- Library Endpoints ---------------- #

@app.get("/api/clips")
def list_clips(platform: Optional[str] = None, q: Optional[str] = None):
    sync_clips_with_disk()
    with STATE_LOCK:
        items = list(CLIPS_META.values())
    if platform and platform.lower() in ("twitch", "youtube", "kick"):
        items = [c for c in items if c.get("platform") == platform.lower()]
    if q:
        ql = q.lower().strip()
        items = [
            c for c in items
            if ql in (c.get("title") or "").lower()
            or ql in (c.get("filename") or "").lower()
            or any(ql in str(k).lower() for k in (c.get("keywords") or []))
        ]
    items.sort(key=lambda c: c.get("created_at", ""), reverse=True)
    return {"clips": items}


@app.get("/api/clips/{filename}/thumb")
def get_clip_thumb(filename: str):
    fname = _safe_filename(filename)
    thumb = THUMBS / f"{Path(fname).stem}.jpg"
    if not thumb.exists():
        video = CLIPS / fname
        if video.exists():
            core.make_thumbnail(video, thumb, seek_s=1.5)
    if not thumb.exists():
        raise HTTPException(404, "Thumbnail not found.")
    return FileResponse(thumb, media_type="image/jpeg")


@app.delete("/api/clips/{filename}")
def delete_clip(filename: str):
    fname = _safe_filename(filename)
    video = CLIPS / fname
    thumb = THUMBS / f"{Path(fname).stem}.jpg"
    if video.exists():
        video.unlink(missing_ok=True)
    if thumb.exists():
        thumb.unlink(missing_ok=True)
    with STATE_LOCK:
        existed = CLIPS_META.pop(fname, None) is not None
    save_clips_meta()
    if not existed and not video.exists():
        return {"ok": True}
    return {"ok": True}


# ---------------- Live Stream Monitor Endpoints ---------------- #

@app.get("/api/live")
def list_live():
    return {"monitors": LIVE.list_all()}


@app.post("/api/live/start")
def start_live(req: LiveStartReq):
    url = req.url.strip()
    try:
        core.platform(url)
    except ValueError as e:
        raise HTTPException(400, str(e))
    s = SETTINGS
    snap = LIVE.start(
        url,
        height=req.height if req.height is not None else s["height"],
        bitrate_mbps=req.bitrate_mbps if req.bitrate_mbps is not None else s["bitrate_mbps"],
        before=req.before if req.before is not None else s["before"],
        after=req.after if req.after is not None else s["after"],
        sensitivity=req.sensitivity if req.sensitivity is not None else s["sensitivity"],
        min_msgs=req.min_msgs if req.min_msgs is not None else s["min_msgs"],
        hype_boost=req.hype_boost if req.hype_boost is not None else s.get("hype_boost", 1.5),
        bin_s=req.bin_s if req.bin_s is not None else s.get("bin_s", 5),
        hype_only=req.hype_only if req.hype_only is not None else s.get("hype_only", False),
        cooldown=req.cooldown if req.cooldown is not None else s["sep"],
        lag=req.lag if req.lag is not None else s["lag"],
        extra_keywords=s.get("extra_keywords") or [],
    )
    return {"monitor": snap}


@app.post("/api/live/{mid}/stop")
def stop_live(mid: str):
    if not LIVE.stop(mid):
        raise HTTPException(404, "Monitor not found.")
    return {"ok": True}


@app.delete("/api/live/{mid}")
def delete_live(mid: str):
    if not LIVE.remove(mid):
        raise HTTPException(404, "Monitor not found.")
    return {"ok": True}


@app.post("/api/live/{mid}/clip-now")
def manual_live_clip(mid: str):
    try:
        entry = LIVE.manual_clip(mid)
        return {"clip": entry}
    except KeyError:
        raise HTTPException(404, "Monitor not found.")


# ---------------- Static Files ---------------- #

app.mount("/clips", StaticFiles(directory=CLIPS), name="clips")
app.mount("/", StaticFiles(directory=BASE / "static", html=True), name="static")
