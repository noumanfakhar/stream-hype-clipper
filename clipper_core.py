"""Core engine: platform detection, chat fetching (Twitch/YouTube/Kick), hype detection, and clip encoding."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

# Default hype keywords and patterns across Twitch, YouTube, and Kick
BASE_HYPE_TERMS = [
    r"clip(?:\s+it)?", r"clipped", r"kekw?", r"lulw?", r"omegalul", r"lmao+", r"lmfao+",
    r"pog(?:gers|champ|u)?", r"pagman", r"icant", r"w+", r"massive\s+w", r"l+",
    r"insane", r"no\s+way", r"ain'?t\s+no\s+way", r"holy+", r"wtf+", r"omg+",
    r"oh\s+my\s+god", r"lol+", r"rip", r"goat(?:ed)?", r"sheesh+", r"crazy",
    r"wild", r"unreal", r"let'?s\s+go+", r"lfg+", r"clutch(?:ed)?", r"cooked",
    r"cinema", r"banger", r"hype", r"nah+", r"bruh", r"bro+", r"dead", r"ayo+",
    r"ez+", r"gg+", r"diff", r"what\s+a\s+(?:play|shot|save|goal|hit|win)",
]
HYPE_EMOJIS = set("🔥💀😭😂🤣😱🤯👏💯🎉👑⚡🐐🫡")
HYPE_RE = re.compile(r"\b(?:" + "|".join(BASE_HYPE_TERMS) + r")\b", re.IGNORECASE)
TOKEN_RE = re.compile(r"[a-zA-Z0-9_']{2,}")
EXCLAM_RE = re.compile(r"[!?]{2,}")

# Public Twitch web client ID used by Twitch's own web player for anonymous GQL reads
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"

ALLOWED_HEIGHTS = (720, 1080)
BITRATE_PRESETS = (8, 10, 12, 15, 18, 20, 25)
DEFAULT_BITRATE_MBPS = 15
DEFAULT_HEIGHT = 1080
DEFAULT_BEFORE_S = 30
DEFAULT_AFTER_S = 30


def platform(url: str) -> str:
    u = (url or "").strip().lower()
    if "twitch.tv" in u:
        return "twitch"
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "kick.com" in u:
        return "kick"
    raise ValueError("Only YouTube, Twitch, and Kick links are supported.")


def normalize_height(h: int) -> int:
    try:
        val = int(h)
    except (TypeError, ValueError):
        return DEFAULT_HEIGHT
    return 720 if val <= 720 else 1080


def normalize_bitrate(br: float) -> float:
    try:
        val = float(br)
    except (TypeError, ValueError):
        return float(DEFAULT_BITRATE_MBPS)
    return max(2.0, min(50.0, round(val, 1)))


def parse_twitch_vod_id(url: str) -> Optional[str]:
    m = re.search(r"twitch\.tv/videos/(\d+)", url, re.I)
    if m:
        return m.group(1)
    m = re.search(r"[?&]video=v?(\d+)", url, re.I)
    return m.group(1) if m else None


def parse_twitch_channel(url: str) -> Optional[str]:
    m = re.search(r"twitch\.tv/([a-zA-Z0-9_]{2,32})", url, re.I)
    if not m:
        return None
    name = m.group(1).lower()
    if name in {"videos", "directory", "clips", "downloads", "jobs", "settings", "p", "search"}:
        return None
    return name


def parse_youtube_id(url: str) -> Optional[str]:
    parsed = urllib.parse.urlparse(url.strip())
    host = parsed.netloc.lower()
    if "youtu.be" in host:
        vid = parsed.path.strip("/").split("/")[0]
        return vid or None
    if "youtube.com" in host:
        qs = urllib.parse.parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            return qs["v"][0]
        for prefix in ("/live/", "/shorts/", "/embed/", "/v/"):
            if prefix in parsed.path:
                part = parsed.path.split(prefix, 1)[1].split("/")[0]
                if part:
                    return part
    return None


def parse_kick_vod_id(url: str) -> Optional[str]:
    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", url, re.I)
    return m.group(1).lower() if m else None


def parse_kick_channel(url: str) -> Optional[str]:
    m = re.search(r"kick\.com/([a-zA-Z0-9_\-]{2,40})", url, re.I)
    if not m:
        return None
    slug = m.group(1).lower()
    if slug in {"video", "videos", "categories", "browse", "following", "search", "clip", "clips"}:
        return None
    return slug


def _dt(s: str) -> datetime:
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ---------------- Kick HTTP helpers ---------------- #

_ks = None


def _get_kick_session(url_hint: Optional[str] = None):
    global _ks
    from curl_cffi import requests as cr
    if _ks is None:
        _ks = cr.Session(impersonate="chrome131")
        _ks.headers.update({
            "Accept-Language": "en-US,en;q=0.9",
            "sec-fetch-site": "same-origin",
        })
        try:
            _ks.get("https://kick.com/", timeout=15)
        except Exception:
            pass
    if url_hint:
        try:
            _ks.get(url_hint, timeout=15)
        except Exception:
            pass
    return _ks


def kick_get(path: str, url_hint: Optional[str] = None, **params):
    s = _get_kick_session(url_hint=url_hint)
    r = s.get(
        "https://kick.com" + path,
        params=params or None,
        headers={"Accept": "application/json", "Referer": url_hint or "https://kick.com/"},
        timeout=20,
    )
    if r.status_code == 403 or "cloudflare" in r.text.lower()[:500]:
        raise RuntimeError(f"Kick blocked the request (HTTP {r.status_code}, bot check).")
    if r.status_code == 404:
        raise RuntimeError(f"Kick resource not found (HTTP 404): {path}")
    try:
        return r.json()
    except Exception:
        raise RuntimeError(f"Kick returned HTTP {r.status_code}, non-JSON response.")


def get_kick_channel_info(slug: str) -> dict:
    """Returns channel metadata including chatroom_id and livestream info."""
    data = kick_get(f"/api/v2/channels/{slug}", url_hint=f"https://kick.com/{slug}")
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected Kick channel response for {slug}")
    return data


def fetch_kick(url: str, progress: Optional[Callable[[str], None]] = None) -> list[tuple[float, str]]:
    """Best-effort Kick past chat fetcher using Kick's internal video & messages endpoints."""
    vid = parse_kick_vod_id(url)
    if not vid:
        raise ValueError("Couldn't find a video ID in that Kick link (expected a VOD URL with UUID).")
    if progress:
        progress("Fetching Kick video info...")
    v, tried = None, []
    for path in (f"/api/v1/video/{vid}", f"/api/v2/video/{vid}"):
        try:
            d = kick_get(path, url_hint=url)
        except RuntimeError as e:
            tried.append(str(e))
            continue
        d = d.get("data", d) if isinstance(d, dict) else {}
        if isinstance(d, dict) and d.get("livestream"):
            v = d
            break
    if not v:
        raise RuntimeError(
            "Kick didn't return video info. " + (tried[-1] if tried else "Unknown response.")
        )
    ls = v["livestream"]
    ch = ls.get("channel_id") or (ls.get("channel") or {}).get("id")
    if not ch:
        raise RuntimeError("Kick video info did not contain a channel ID.")
    start_raw = ls.get("start_time") or ls.get("created_at")
    start = _dt(start_raw)
    dur = float(ls.get("duration") or v.get("duration") or 0) / 1000.0
    cursor = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    seen_cursors = {cursor}
    out: list[tuple[float, str]] = []
    for page in range(3000):
        r = kick_get(f"/api/v2/channels/{ch}/messages", url_hint=url, start_time=cursor)
        data = r.get("data", {}) if isinstance(r, dict) else {}
        msgs = data.get("messages", [])
        if not msgs:
            break
        for x in msgs:
            try:
                t = (_dt(x["created_at"]) - start).total_seconds()
            except Exception:
                continue
            if t >= 0:
                content = x.get("content") or ""
                if content:
                    out.append((t, content))
        if progress and page % 5 == 0:
            progress(f"Fetching Kick chat ({len(out):,} messages)...")
        if dur and out and out[-1][0] > dur + 10:
            break
        nxt = data.get("cursor")
        if not nxt or nxt in seen_cursors:
            break
        seen_cursors.add(nxt)
        cursor = nxt
    if not out:
        raise RuntimeError(
            "Kick returned no chat scrollback for this VOD. Falling back to audio loudness, "
            "or watch the channel live in the Live tab to capture chat in real time."
        )
    return out


# ---------------- Twitch GQL chat fetcher ---------------- #

def _twitch_gql_post(payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Client-Id": TWITCH_CLIENT_ID,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://www.twitch.tv",
        "Referer": "https://www.twitch.tv/",
    }
    try:
        from curl_cffi import requests as cr
        r = cr.post(TWITCH_GQL_URL, data=body, headers=headers, impersonate="chrome131", timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"Twitch GQL HTTP {r.status_code}")
        return r.json()
    except ImportError:
        req = urllib.request.Request(TWITCH_GQL_URL, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))


def fetch_twitch(url: str, progress: Optional[Callable[[str], None]] = None) -> list[tuple[float, str]]:
    """Fetches Twitch VOD chat replay via Twitch's public web GraphQL endpoint."""
    vod_id = parse_twitch_vod_id(url)
    if not vod_id:
        raise ValueError(
            "Couldn't find a Twitch VOD ID in that link (expected twitch.tv/videos/123456789). "
            "For live channels, use the Live Monitor tab."
        )
    if progress:
        progress(f"Fetching Twitch VOD {vod_id} chat...")

    query = """
    query($videoID: ID!, $cursor: Cursor, $contentOffsetSeconds: Int) {
      video(id: $videoID) {
        id
        lengthSeconds
        comments(after: $cursor, contentOffsetSeconds: $contentOffsetSeconds) {
          edges {
            cursor
            node {
              contentOffsetSeconds
              message {
                fragments {
                  text
                }
              }
            }
          }
          pageInfo {
            hasNextPage
          }
        }
      }
    }
    """
    out: list[tuple[float, str]] = []
    cursor: Optional[str] = None
    seen_cursors: set[str] = set()
    page = 0

    while page < 4000:
        variables: dict = {"videoID": str(vod_id)}
        if cursor:
            variables["cursor"] = cursor
        else:
            variables["contentOffsetSeconds"] = 0
        resp = _twitch_gql_post({"query": query, "variables": variables})
        if resp.get("errors"):
            err_msg = resp["errors"][0].get("message", "unknown GraphQL error")
            if page == 0:
                raise RuntimeError(f"Twitch chat error: {err_msg}")
            break
        video = (resp.get("data") or {}).get("video")
        if not video:
            if page == 0:
                raise RuntimeError("Twitch VOD not found or unavailable.")
            break
        comments = video.get("comments") or {}
        edges = comments.get("edges") or []
        if not edges:
            break
        for edge in edges:
            node = edge.get("node") or {}
            t = node.get("contentOffsetSeconds")
            frags = (node.get("message") or {}).get("fragments") or []
            txt = "".join(f.get("text", "") for f in frags).strip()
            if t is not None and txt:
                out.append((max(0.0, float(t)), txt))
        page += 1
        if progress and page % 10 == 0:
            last_t = int(out[-1][0]) if out else 0
            progress(f"Fetching Twitch chat ({len(out):,} msgs, at {format_ts(last_t)})...")
        has_next = (comments.get("pageInfo") or {}).get("hasNextPage", False)
        nxt = edges[-1].get("cursor")
        if not has_next or not nxt or nxt in seen_cursors:
            break
        seen_cursors.add(nxt)
        cursor = nxt

    if not out:
        raise RuntimeError("No chat replay messages found for this Twitch VOD.")
    return out


# ---------------- YouTube live chat replay fetcher ---------------- #

def _extract_yt_runs(runs: list) -> str:
    parts = []
    for run in runs or []:
        if "text" in run:
            parts.append(run["text"])
        elif "emoji" in run:
            em = run["emoji"]
            shortcuts = em.get("shortcuts") or []
            if shortcuts:
                parts.append(shortcuts[0])
            elif em.get("emojiId"):
                parts.append(em["emojiId"])
    return "".join(parts).strip()


def _parse_yt_chat_file(path: Path) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    raw = path.read_text(encoding="utf-8", errors="ignore")
    # yt-dlp's .live_chat.json is NDJSON (one JSON object per line)
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        replay = obj.get("replayChatItemAction")
        if not replay:
            continue
        offset_ms = replay.get("videoOffsetTimeMsec")
        if offset_ms is None:
            continue
        try:
            t = max(0.0, float(offset_ms) / 1000.0)
        except (TypeError, ValueError):
            continue
        for action in replay.get("actions") or []:
            item = ((action.get("addChatItemAction") or {}).get("item") or {})
            renderer = (
                item.get("liveChatTextMessageRenderer")
                or item.get("liveChatPaidMessageRenderer")
                or item.get("liveChatMembershipItemRenderer")
            )
            if not renderer:
                continue
            txt = _extract_yt_runs(((renderer.get("message") or {}).get("runs") or []))
            if txt:
                out.append((t, txt))
    return out


def fetch_youtube(url: str, progress: Optional[Callable[[str], None]] = None) -> list[tuple[float, str]]:
    """Downloads and parses YouTube live chat replay via yt-dlp."""
    vid = parse_youtube_id(url)
    if not vid:
        raise ValueError("Couldn't find a YouTube video ID in that link.")
    if progress:
        progress("Downloading YouTube live chat replay...")
    with tempfile.TemporaryDirectory() as d:
        out_tpl = str(Path(d) / "chat.%(ext)s")
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--skip-download",
            "--no-playlist",
            "--write-subs",
            "--sub-langs", "live_chat",
            "-o", out_tpl,
            url,
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        files = sorted(Path(d).glob("chat*.json*"))
        if not files:
            tail = (p.stderr or p.stdout or "").strip()[-240:]
            raise RuntimeError(
                f"YouTube video has no live chat replay available. {('(' + tail + ')') if tail else ''}"
            )
        if progress:
            progress("Parsing YouTube chat messages...")
        msgs = _parse_yt_chat_file(files[0])
        if not msgs:
            raise RuntimeError("YouTube chat replay file contained no text messages.")
        return msgs


def fetch_chat(url: str, plat: str, progress: Optional[Callable[[str], None]] = None) -> list[tuple[float, str]]:
    fn = {"kick": fetch_kick, "youtube": fetch_youtube, "twitch": fetch_twitch}.get(plat)
    if not fn:
        raise ValueError(f"Unsupported platform: {plat}")
    return fn(url, progress=progress)


def load_chat_jsonl(path: str) -> list[tuple[float, str]]:
    p = Path(path)
    if not p.exists():
        raise RuntimeError(f"File not found: {path}")
    out: list[tuple[float, str]] = []
    first: Optional[datetime] = None
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if "t" in row:
            t = float(row["t"])
        elif "content_offset_seconds" in row:
            t = float(row["content_offset_seconds"])
        elif "wall" in row:
            w = _dt(row["wall"])
            first = first or w
            t = (w - first).total_seconds()
        else:
            continue
        msg = row.get("message") or row.get("content") or ""
        if msg:
            out.append((max(0.0, t), str(msg)))
    if not out:
        raise RuntimeError("Chat file had no usable rows.")
    return out


# ---------------- Hype Scoring & Peak Detection ---------------- #

def compile_hype_regex(extra_keywords: Optional[list[str]] = None) -> re.Pattern:
    terms = list(BASE_HYPE_TERMS)
    if extra_keywords:
        for kw in extra_keywords:
            kw = kw.strip()
            if kw:
                terms.append(re.escape(kw))
    return re.compile(r"\b(?:" + "|".join(terms) + r")\b", re.IGNORECASE)


def score_message(txt: str, hype_re: re.Pattern = HYPE_RE, hype_boost: float = 1.0) -> tuple[float, list[str]]:
    """Returns (weight, matched_hype_terms) for one chat message."""
    if not txt:
        return 0.0, []
    boost = max(0.0, min(5.0, float(hype_boost)))
    w = 1.0
    hits = [m.group(0).lower() for m in hype_re.finditer(txt)]
    if hits:
        w += boost
    if any(ch in HYPE_EMOJIS for ch in txt):
        w += 0.5 * max(0.5, boost)
        hits.append("🔥" if "🔥" in txt else "emote")
    alpha = [c for c in txt if c.isalpha()]
    if (len(alpha) >= 6 and sum(1 for c in alpha if c.isupper()) / len(alpha) >= 0.75) or EXCLAM_RE.search(txt):
        w += 0.35 * max(0.5, min(2.0, boost))
    return w, hits


def _pick_peaks(
    scores: list[float],
    raw_counts: Optional[list[int]],
    bin_s: int,
    win: int,
    k: float,
    top: int,
    sep: float,
    lag: float,
    min_v: float,
    sd_floor: float,
    bin_hits: Optional[list[Counter]] = None,
    fill_to_top: bool = False,
    allow_audio_override: Optional[list[float]] = None,
    min_audio_override: float = 0.0,
) -> list[dict]:
    if not scores:
        return []
    n = len(scores)
    win = max(2, min(win, n // 2 if n >= 6 else 2))
    scored_all = []
    cand = []
    for i, v in enumerate(scores):
        w = scores[max(0, i - win):i] + scores[i + 1:i + win + 1]
        if len(w) < 2:
            mu = 0.0
            sd = sd_floor
        else:
            mu = statistics.mean(w)
            sd = max(statistics.pstdev(w), sd_floor)
        z = (v - mu) / sd
        if v > 0:
            scored_all.append((z, v, i))
        raw_v = raw_counts[i] if raw_counts is not None else v
        audio_ok = (
            allow_audio_override is not None
            and i < len(allow_audio_override)
            and allow_audio_override[i] >= min_audio_override
        )
        if z >= k and (raw_v >= min_v or audio_ok):
            cand.append((z, v, i, "hybrid" if (audio_ok and raw_v < min_v) else "detected"))

    def _make_peak(z_val: float, i_val: int, src: str) -> dict:
        t = max(0.0, i_val * bin_s + bin_s / 2.0 - lag)
        words: list[str] = []
        if bin_hits:
            agg = Counter()
            for j in range(max(0, i_val - 1), min(len(bin_hits), i_val + 2)):
                agg.update(bin_hits[j])
            words = [word for word, _ in agg.most_common(4)]
        raw_sum = 0
        if raw_counts is not None:
            raw_sum = sum(raw_counts[max(0, i_val - 1):min(len(raw_counts), i_val + 2)])
        return {
            "time": round(t, 1),
            "score": round(z_val, 2),
            "msgs": int(raw_sum),
            "rate": round((raw_counts[i_val] / bin_s) if raw_counts is not None else 0.0, 2),
            "keywords": words,
            "source": src,
        }

    peaks: list[dict] = []
    for z, _v, i, src in sorted(cand, key=lambda x: (x[0], x[1]), reverse=True):
        t = max(0.0, i * bin_s + bin_s / 2.0 - lag)
        if all(abs(t - p["time"]) >= sep for p in peaks):
            peaks.append(_make_peak(z, i, src))
        if len(peaks) >= top:
            break

    # Fill up to target clip count using next-best non-overlapping moments when requested
    if fill_to_top and len(peaks) < top and scored_all:
        ranked = sorted(scored_all, key=lambda x: (x[0], x[1]), reverse=True)
        # Try requested separation first, then gently relax for short VODs so multiple clips still happen
        total_dur = n * bin_s
        eff_sep = sep
        for try_sep in (eff_sep, max(15.0, min(eff_sep, total_dur / max(2, top + 1)))):
            for z, _v, i in ranked:
                if len(peaks) >= top:
                    break
                t = max(0.0, i * bin_s + bin_s / 2.0 - lag)
                if all(abs(t - p["time"]) >= try_sep for p in peaks):
                    peaks.append(_make_peak(z, i, "top_moment"))
            if len(peaks) >= top:
                break

    return sorted(peaks, key=lambda p: p["time"])


def detect(
    msgs: list[tuple[float, str]],
    bin_s: int = 5,
    win: int = 24,
    k: float = 2.0,
    top: int = 10,
    sep: float = 60,
    lag: float = 4,
    min_msgs: int = 4,
    extra_keywords: Optional[list[str]] = None,
    hype_boost: float = 1.0,
    hype_only: bool = False,
    fill_to_top: bool = False,
) -> tuple[list[dict], list[float]]:
    if not msgs:
        return [], []
    bin_s = max(2, min(60, int(bin_s)))
    # Scale baseline window roughly to ~2 min on each side regardless of bin size
    win = max(6, int(round(120 / bin_s))) if win == 24 and bin_s != 5 else win
    hype_re = compile_hype_regex(extra_keywords) if extra_keywords else HYPE_RE
    max_t = max(max(0.0, t) for t, _ in msgs)
    n = max(1, int(max_t // bin_s) + 1)
    weighted = [0.0] * n
    raw_counts = [0] * n
    bin_hits: list[Counter] = [Counter() for _ in range(n)]
    for t, txt in msgs:
        idx = min(n - 1, max(0, int(t // bin_s)))
        weight, hits = score_message(txt, hype_re, hype_boost=hype_boost)
        if hype_only and not hits:
            continue
        weighted[idx] += weight
        raw_counts[idx] += 1
        if hits:
            bin_hits[idx].update(hits)
    # Use a softer noise floor for tiny/small streams so 1-2 hype messages still pop cleanly
    sd_floor = 0.75 if min_msgs <= 1 else (0.9 if min_msgs <= 2 else 1.0)
    peaks = _pick_peaks(
        weighted, raw_counts, bin_s, win, k, top, sep, lag, min_msgs, sd_floor,
        bin_hits=bin_hits, fill_to_top=fill_to_top,
    )
    return peaks, [round(x, 2) for x in weighted]


def audio_levels(url: str, progress: Optional[Callable[[str], None]] = None) -> list[float]:
    """Downloads a lightweight audio-only copy (concurrent HLS fragments) and computes RMS loudness per second."""
    pct_re = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%(?:.*?at\s+([^\s]+))?(?:.*?ETA\s+([^\s]+))?")
    with tempfile.TemporaryDirectory() as d:
        if progress:
            progress("Downloading lightweight audio (parallel fragments)...")
        cmd = [
            sys.executable, "-m", "yt_dlp", "--no-playlist",
            "--newline", "--progress",
            "--concurrent-fragments", "16",
            "--retries", "5", "--fragment-retries", "5",
            "-f", "ba[abr<=128]/ba/wa/worst",
            "-o", f"{d}/a.%(ext)s", url,
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        tail: list[str] = []
        last_report = 0.0
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.strip()
            if s:
                tail.append(s)
                if len(tail) > 20:
                    tail.pop(0)
            m = pct_re.search(s)
            if m and progress:
                import time as _time
                now = _time.monotonic()
                if now - last_report >= 0.8:
                    last_report = now
                    pct = m.group(1)
                    spd = m.group(2) or ""
                    eta = m.group(3) or ""
                    extra = " · ".join(x for x in (spd, f"ETA {eta}" if eta else "") if x)
                    progress(f"Downloading audio {pct}%{(' (' + extra + ')') if extra else ''}...")
        rc = proc.wait(timeout=1800)
        files = [f for f in Path(d).glob("a.*") if f.is_file() and f.suffix != ".part"]
        if rc != 0 or not files:
            raise RuntimeError("Couldn't download audio: " + " | ".join(tail)[-250:])
        if progress:
            progress("Measuring audio loudness spikes...")
        af = (
            "aresample=8000:async=1,asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,"
            "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
        )
        p = subprocess.run(
            [
                "ffmpeg", "-v", "quiet",
                "-fflags", "+discardcorrupt", "-err_detect", "ignore_err",
                "-i", str(files[0]), "-vn", "-af", af, "-f", "null", "-",
            ],
            capture_output=True, text=True, timeout=900,
        )
        vals = []
        for line in p.stdout.splitlines():
            if "RMS_level=" in line:
                x = line.split("=", 1)[1].strip()
                try:
                    v = float(x)
                    vals.append(0.0 if math.isinf(v) else 10 ** (v / 20))
                except ValueError:
                    vals.append(0.0)
        if not vals:
            raise RuntimeError("Audio analysis failed (verify ffmpeg is installed and on PATH).")
        return vals


def detect_audio(
    levels: list[float],
    bin_s: int = 5,
    win: int = 24,
    k: float = 2.0,
    top: int = 10,
    sep: float = 60,
    fill_to_top: bool = False,
) -> tuple[list[dict], list[float]]:
    if not levels:
        return [], []
    bin_s = max(2, min(60, int(bin_s)))
    win = max(6, int(round(120 / bin_s))) if win == 24 and bin_s != 5 else win
    c = [statistics.mean(levels[i:i + bin_s]) for i in range(0, len(levels), bin_s)]
    floor = max(statistics.median(c) * 0.3, 1e-4)
    peaks = _pick_peaks(c, None, bin_s, win, k, top, sep, 0.0, 0.0, floor, fill_to_top=fill_to_top)
    return peaks, [round(x, 5) for x in c]


def detect_hybrid(
    msgs: list[tuple[float, str]],
    levels: list[float],
    bin_s: int = 5,
    win: int = 24,
    k: float = 2.0,
    top: int = 10,
    sep: float = 60,
    lag: float = 4,
    min_msgs: int = 2,
    extra_keywords: Optional[list[str]] = None,
    hype_boost: float = 1.0,
    hype_only: bool = False,
    fill_to_top: bool = False,
) -> tuple[list[dict], list[float]]:
    """Combines chat hype and audio loudness so quiet streams still yield multiple clips."""
    if not msgs:
        return detect_audio(levels, bin_s=bin_s, win=win, k=k, top=top, sep=sep, fill_to_top=fill_to_top)
    if not levels:
        return detect(msgs, bin_s=bin_s, win=win, k=k, top=top, sep=sep, lag=lag, min_msgs=min_msgs,
                      extra_keywords=extra_keywords, hype_boost=hype_boost, hype_only=hype_only,
                      fill_to_top=fill_to_top)
    bin_s = max(2, min(60, int(bin_s)))
    win = max(6, int(round(120 / bin_s))) if win == 24 and bin_s != 5 else win
    _, chat_c = detect(msgs, bin_s=bin_s, win=win, k=k, top=top, sep=sep, lag=lag, min_msgs=min_msgs,
                       extra_keywords=extra_keywords, hype_boost=hype_boost, hype_only=hype_only)
    _, aud_c = detect_audio(levels, bin_s=bin_s, win=win, k=k, top=top, sep=sep)
    n = max(len(chat_c), len(aud_c))
    chat_c = chat_c + [0.0] * (n - len(chat_c))
    aud_c = aud_c + [0.0] * (n - len(aud_c))
    mx_c = max(chat_c) or 1.0
    mx_a = max(aud_c) or 1.0
    # Shift audio slightly forward so reaction lag aligns with chat
    lag_bins = max(0, int(round(lag / bin_s)))
    # Keep normalized audio signal so strong audio spikes can trigger even when chat is sparse
    aud_norm = [round((aud_c[max(0, i - lag_bins)] / mx_a) * 10.0, 2) for i in range(n)]
    # Dynamically balance weights: if chat is very sparse (<10 msgs), lean more on audio
    chat_w = 0.7 if len(msgs) >= 15 else 0.45
    aud_w = 1.0 - chat_w
    combined = [
        round(chat_w * (chat_c[i] / mx_c) * 10.0 + aud_w * aud_norm[i], 2)
        for i in range(n)
    ]

    # Reuse chat raw counts and keywords for display
    hype_re = compile_hype_regex(extra_keywords) if extra_keywords else HYPE_RE
    raw_counts = [0] * n
    bin_hits: list[Counter] = [Counter() for _ in range(n)]
    for t, txt in msgs:
        idx = min(n - 1, max(0, int(t // bin_s)))
        _, hits = score_message(txt, hype_re, hype_boost=hype_boost)
        if hype_only and not hits:
            continue
        raw_counts[idx] += 1
        if hits:
            bin_hits[idx].update(hits)

    nonzero_aud = [x for x in aud_norm if x > 0]
    med_aud = statistics.median(nonzero_aud) if nonzero_aud else 0.0
    floor = max(statistics.median([x for x in combined if x > 0]) * 0.35 if any(x > 0 for x in combined) else 0.25, 0.25)
    # Allow strong audio spikes (>1.8x median loudness) to pass even if chat had fewer than min_msgs
    peaks = _pick_peaks(
        combined, raw_counts, bin_s, win, k, top, sep, lag, min_msgs, floor,
        bin_hits=bin_hits, fill_to_top=fill_to_top,
        allow_audio_override=aud_norm,
        min_audio_override=max(med_aud * 1.8, 1.5),
    )
    return peaks, combined


# ---------------- Video metadata & FFmpeg encoding ---------------- #

def format_ts(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def probe_video_info(url: str) -> dict:
    """Fetches basic VOD/stream metadata without downloading media."""
    plat = platform(url)
    info = {"url": url, "platform": plat, "title": "", "uploader": "", "duration": 0, "thumbnail": "", "is_live": False}
    try:
        p = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--dump-single-json", "--no-playlist", "--no-warnings", url],
            capture_output=True, text=True, timeout=45,
        )
        if p.returncode == 0 and p.stdout.strip():
            data = json.loads(p.stdout.splitlines()[-1])
            info["title"] = data.get("title") or ""
            info["uploader"] = data.get("uploader") or data.get("channel") or ""
            info["duration"] = int(data.get("duration") or 0)
            info["thumbnail"] = data.get("thumbnail") or ""
            info["is_live"] = bool(data.get("is_live"))
    except Exception:
        pass
    return info


def probe_media_file(path: Path) -> dict:
    """Uses ffprobe to extract duration, resolution, bitrate, and size of a local clip."""
    meta = {"size_bytes": path.stat().st_size if path.exists() else 0, "duration": 0.0, "width": 0, "height": 0, "bitrate_mbps": 0.0}
    try:
        p = subprocess.run(
            [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", str(path),
            ],
            capture_output=True, text=True, timeout=20,
        )
        if p.returncode == 0 and p.stdout.strip():
            data = json.loads(p.stdout)
            fmt = data.get("format") or {}
            meta["duration"] = round(float(fmt.get("duration") or 0), 2)
            br = float(fmt.get("bit_rate") or 0)
            meta["bitrate_mbps"] = round(br / 1_000_000, 2)
            for s in data.get("streams") or []:
                if s.get("codec_type") == "video":
                    meta["width"] = int(s.get("width") or 0)
                    meta["height"] = int(s.get("height") or 0)
                    break
    except Exception:
        pass
    return meta


def make_thumbnail(video_path: Path, thumb_path: Path, seek_s: float = 2.0) -> bool:
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "quiet",
        "-ss", f"{max(0.0, seek_s):.2f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", "scale=480:-2",
        "-q:v", "4",
        str(thumb_path),
    ]
    p = subprocess.run(cmd, capture_output=True, timeout=30)
    return p.returncode == 0 and thumb_path.exists()


def encode_clip_from_file(
    input_path: Path,
    output_path: Path,
    height: int = DEFAULT_HEIGHT,
    bitrate_mbps: float = DEFAULT_BITRATE_MBPS,
    start_s: Optional[float] = None,
    duration_s: Optional[float] = None,
) -> dict:
    """Transcodes a local video segment to clean H.264/AAC MP4 at exact height and target bitrate."""
    h = normalize_height(height)
    br = normalize_bitrate(bitrate_mbps)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start_s is not None and start_s > 0:
        cmd += ["-ss", f"{start_s:.2f}"]
    cmd += ["-i", str(input_path)]
    if duration_s is not None and duration_s > 0:
        cmd += ["-t", f"{duration_s:.2f}"]
    maxrate = round(br * 1.15, 2)
    bufsize = round(br * 2.0, 2)
    cmd += [
        "-vf", f"scale=-2:{h}:flags=lanczos,setsar=1",
        "-c:v", "libx264",
        "-preset", "fast",
        "-pix_fmt", "yuv420p",
        "-b:v", f"{br:g}M",
        "-maxrate", f"{maxrate:g}M",
        "-bufsize", f"{bufsize:g}M",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-movflags", "+faststart",
        str(output_path),
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if p.returncode != 0 or not output_path.exists():
        raise RuntimeError(f"FFmpeg encode failed: {(p.stderr or 'unknown error')[-350:]}")
    return probe_media_file(output_path)


def cut_clip(
    url: str,
    start_s: float,
    end_s: float,
    output_path: Path,
    thumb_path: Optional[Path] = None,
    height: int = DEFAULT_HEIGHT,
    bitrate_mbps: float = DEFAULT_BITRATE_MBPS,
) -> dict:
    """Downloads exact VOD window with yt-dlp and encodes cleanly to target height & bitrate."""
    h = normalize_height(height)
    br = normalize_bitrate(bitrate_mbps)
    s = max(0.0, float(start_s))
    e = max(s + 1.0, float(end_s))

    with tempfile.TemporaryDirectory() as d:
        raw_tpl = str(Path(d) / "raw.%(ext)s")
        # Request source <= target height so 720p is faster; fall back to best if exact height missing
        fmt = f"bv*[height<={h}]+ba/b[height<={h}]/bv*[height<=1080]+ba/b"
        dl_cmd = [
            sys.executable, "-m", "yt_dlp",
            "--no-playlist",
            "--concurrent-fragments", "8",
            "--download-sections", f"*{s:.2f}-{e:.2f}",
            "--force-keyframes-at-cuts",
            "-f", fmt,
            "--merge-output-format", "mkv",
            "-o", raw_tpl,
            url,
        ]
        p = subprocess.run(dl_cmd, capture_output=True, text=True, timeout=900)
        raw_files = [f for f in Path(d).glob("raw.*") if f.is_file() and f.suffix != ".part"]
        if p.returncode != 0 or not raw_files:
            err = (p.stderr or p.stdout or "yt-dlp failed")[-400:]
            raise RuntimeError(f"Clip download failed: {err}")

        meta = encode_clip_from_file(raw_files[0], output_path, height=h, bitrate_mbps=br)

    if thumb_path is not None:
        seek = min(3.0, max(0.2, meta["duration"] * 0.25))
        make_thumbnail(output_path, thumb_path, seek_s=seek)

    return meta


def resolve_live_stream_url(url: str, height: int = DEFAULT_HEIGHT) -> str:
    """Uses yt-dlp -g to resolve a playable HLS/stream URL for live capture."""
    h = normalize_height(height)
    fmt = f"b[height<={h}]/bv*[height<={h}]+ba/b"
    p = subprocess.run(
        [sys.executable, "-m", "yt_dlp", "--no-playlist", "-f", fmt, "-g", url],
        capture_output=True, text=True, timeout=45,
    )
    if p.returncode != 0 or not p.stdout.strip():
        raise RuntimeError(f"Could not resolve live stream URL: {(p.stderr or p.stdout)[-300:]}")
    # First line is primary muxed/video URL
    return p.stdout.strip().splitlines()[0].strip()


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None
