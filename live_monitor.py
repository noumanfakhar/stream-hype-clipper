"""Real-time live stream hype monitor with rolling MPEG-TS ring buffer and auto-clipping."""
from __future__ import annotations

import json
import random
import re
import shutil
import socket
import statistics
import subprocess
import threading
import time
import urllib.request
import uuid
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import clipper_core as core

KICK_PUSHER_URL = (
    "wss://ws-us2.pusher.com/app/32cbd69e4b950bf97679"
    "?protocol=7&client=js&version=8.4.0-rc2&flash=false"
)
TWITCH_PRIVMSG_RE = re.compile(r"^:([^!]+)![^\s]+ PRIVMSG #[^\s]+ :(.+)$")
YT_API_KEY_RE = re.compile(r'"INNERTUBE_API_KEY":"([^"]+)"')
YT_CLIENT_VER_RE = re.compile(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"')
YT_CONT_RE = re.compile(r'"continuation":"([^"]+)"')


class LiveWatcher:
    def __init__(
        self,
        mid: str,
        url: str,
        clips_dir: Path,
        buf_root: Path,
        on_clip_saved: Callable[[dict], None],
        height: int = core.DEFAULT_HEIGHT,
        bitrate_mbps: float = core.DEFAULT_BITRATE_MBPS,
        before: float = core.DEFAULT_BEFORE_S,
        after: float = core.DEFAULT_AFTER_S,
        sensitivity: float = 2.0,
        min_msgs: int = 4,
        cooldown: float = 60.0,
        lag: float = 3.0,
        hype_boost: float = 1.0,
        bin_s: float = 5.0,
        hype_only: bool = False,
        extra_keywords: Optional[list[str]] = None,
    ):
        self.id = mid
        self.url = url.strip()
        self.platform = core.platform(self.url)
        self.clips_dir = clips_dir
        self.thumbs_dir = clips_dir / ".thumbs"
        self.buf_dir = buf_root / mid
        self.buf_dir.mkdir(parents=True, exist_ok=True)
        self.on_clip_saved = on_clip_saved

        self.height = core.normalize_height(height)
        self.bitrate_mbps = core.normalize_bitrate(bitrate_mbps)
        self.before = max(5.0, min(120.0, float(before)))
        self.after = max(5.0, min(120.0, float(after)))
        self.sensitivity = max(0.5, float(sensitivity))
        self.min_msgs = max(1, int(min_msgs))
        self.cooldown = max(15.0, float(cooldown))
        self.lag = max(0.0, float(lag))
        self.hype_boost = max(0.0, min(5.0, float(hype_boost)))
        self.bin_s = max(2.0, min(30.0, float(bin_s)))
        self.hype_only = bool(hype_only)
        self.extra_keywords = extra_keywords or []
        self.hype_re = core.compile_hype_regex(self.extra_keywords) if self.extra_keywords else core.HYPE_RE

        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.state = "starting"
        self.error = ""
        self.chat_status = "connecting"
        self.stream_status = "connecting"
        self.started_at = time.time()
        self.title = ""
        self.channel = ""

        # Rolling chat history: (epoch, text, weight, hits)
        self.chat_msgs: deque[tuple[float, str, float, list[str]]] = deque()
        self.recent_chat: deque[dict] = deque(maxlen=30)
        self.score_history: deque[dict] = deque(maxlen=48)  # 48 x 5s = 4 min sparkline
        self.total_msgs = 0
        self.last_score = 0.0
        self.last_z = 0.0
        self.last_trigger_ts = 0.0

        # Rolling MPEG-TS segments: list of {"path": Path, "start": float, "end": float}
        self.segments: list[dict] = []
        self._seg_seen: dict[str, dict] = {}
        self.ffmpeg_proc: Optional[subprocess.Popen] = None

        # Scheduled & completed clips
        self.pending_clips: list[dict] = []
        self.clips: list[dict] = []
        self._threads: list[threading.Thread] = []

    def start(self):
        self._threads = [
            threading.Thread(target=self._run_capture, daemon=True, name=f"live-cap-{self.id}"),
            threading.Thread(target=self._run_chat, daemon=True, name=f"live-chat-{self.id}"),
            threading.Thread(target=self._run_detector, daemon=True, name=f"live-det-{self.id}"),
        ]
        for t in self._threads:
            t.start()

    def stop(self):
        self.stop_event.set()
        self.state = "stopping"
        proc = self.ffmpeg_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.state = "stopped"
        self.stream_status = "stopped"
        self.chat_status = "stopped"
        try:
            shutil.rmtree(self.buf_dir, ignore_errors=True)
        except Exception:
            pass

    def trigger_manual_clip(self) -> dict:
        now = time.time()
        entry = self._schedule_clip(now, score=0.0, reason="manual", keywords=["manual"], msgs=0)
        return entry

    def _schedule_clip(self, trigger_ts: float, score: float, reason: str, keywords: list[str], msgs: int) -> dict:
        clip_id = uuid.uuid4().hex[:8]
        start_ts = trigger_ts - self.lag - self.before
        end_ts = trigger_ts - self.lag + self.after
        ready_at = end_ts + 4.0  # slight grace for final segment flush
        entry = {
            "id": clip_id,
            "trigger_ts": trigger_ts,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "ready_at": ready_at,
            "score": round(score, 2),
            "reason": reason,
            "keywords": keywords[:4],
            "msgs": msgs,
            "status": "buffering_after",
            "url": "",
            "filename": "",
            "error": "",
        }
        with self.lock:
            self.pending_clips.append(entry)
            self.last_trigger_ts = trigger_ts
        return entry

    def _on_message(self, user: str, text: str):
        text = (text or "").strip()
        if not text:
            return
        now = time.time()
        weight, hits = core.score_message(text, self.hype_re, hype_boost=self.hype_boost)
        with self.lock:
            self.chat_msgs.append((now, text, weight, hits))
            self.recent_chat.append({"t": now, "user": user[:24], "text": text[:180], "hype": bool(hits)})
            self.total_msgs += 1
            cutoff = now - max(240.0, self.bin_s * 36.0)
            while self.chat_msgs and self.chat_msgs[0][0] < cutoff:
                self.chat_msgs.popleft()

    # ---------- Stream Capture Ring Buffer ---------- #

    def _run_capture(self):
        try:
            self.stream_status = "resolving"
            info = core.probe_video_info(self.url)
            self.title = info.get("title") or self.url
            self.channel = info.get("uploader") or ""
            stream_url = core.resolve_live_stream_url(self.url, height=self.height)
            if self.stop_event.is_set():
                return
            seg_pattern = str(self.buf_dir / "seg_%06d.ts")
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
                "-i", stream_url,
                "-c", "copy",
                "-f", "segment",
                "-segment_time", "5",
                "-segment_format", "mpegts",
                "-reset_timestamps", "0",
                seg_pattern,
            ]
            self.ffmpeg_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            self.stream_status = "recording"
            self.state = "watching"
            retention = self.before + self.after + 75.0

            while not self.stop_event.is_set():
                if self.ffmpeg_proc.poll() is not None:
                    err = ""
                    try:
                        err = (self.ffmpeg_proc.stderr.read() or "").strip()[-240:]
                    except Exception:
                        pass
                    if not self.stop_event.is_set():
                        self.stream_status = "disconnected"
                        self.error = f"Stream capture ended. {err}".strip()
                    break
                self._scan_segments(retention)
                self._process_pending_clips()
                time.sleep(1.0)
        except Exception as e:
            self.stream_status = "error"
            self.state = "error"
            self.error = str(e)

    def _scan_segments(self, retention_s: float):
        now = time.time()
        files = sorted(self.buf_dir.glob("seg_*.ts"))
        with self.lock:
            for f in files:
                key = f.name
                try:
                    st = f.stat()
                except FileNotFoundError:
                    continue
                if key not in self._seg_seen:
                    # First time seen: estimate start from mtime minus assumed growing time
                    rec = {"path": f, "start": now, "end": max(now, st.st_mtime), "mtime": st.st_mtime}
                    self._seg_seen[key] = rec
                    self.segments.append(rec)
                else:
                    rec = self._seg_seen[key]
                    if st.st_mtime > rec["mtime"]:
                        rec["mtime"] = st.st_mtime
                        rec["end"] = now
            # Smoothly anchor previous segment's end to next segment's start for tight indexing
            for i in range(len(self.segments) - 1):
                nxt_start = self.segments[i + 1]["start"]
                if self.segments[i]["end"] < nxt_start:
                    self.segments[i]["end"] = nxt_start
            # Do not delete segments needed by pending clips
            min_needed = now - retention_s
            for pc in self.pending_clips:
                if pc["status"] in ("buffering_after", "encoding"):
                    min_needed = min(min_needed, pc["start_ts"] - 10.0)
            keep = []
            for rec in self.segments:
                if rec["end"] < min_needed:
                    self._seg_seen.pop(rec["path"].name, None)
                    try:
                        rec["path"].unlink(missing_ok=True)
                    except Exception:
                        pass
                else:
                    keep.append(rec)
            self.segments = keep

    def _process_pending_clips(self):
        now = time.time()
        to_encode = []
        with self.lock:
            for pc in self.pending_clips:
                if pc["status"] == "buffering_after" and now >= pc["ready_at"]:
                    pc["status"] = "encoding"
                    to_encode.append(pc)
        for pc in to_encode:
            threading.Thread(target=self._encode_live_clip, args=(pc,), daemon=True).start()

    def _encode_live_clip(self, pc: dict):
        try:
            with self.lock:
                segs = [
                    r for r in self.segments
                    if r["path"].exists() and r["end"] >= pc["start_ts"] - 5.0 and r["start"] <= pc["end_ts"] + 5.0
                ]
            if not segs:
                raise RuntimeError("Ring buffer did not have segments covering that window yet.")
            first_start = segs[0]["start"]
            offset_s = max(0.0, pc["start_ts"] - first_start)
            dur_s = max(5.0, pc["end_ts"] - pc["start_ts"])

            concat_file = self.buf_dir / f"concat_{pc['id']}.txt"
            lines = []
            for r in segs:
                escaped = str(r["path"]).replace("\\", "/").replace("'", "'\\''")
                lines.append(f"file '{escaped}'")
            concat_file.write_text("\n".join(lines), encoding="utf-8")

            merged = self.buf_dir / f"merged_{pc['id']}.ts"
            p = subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "concat", "-safe", "0", "-i", str(concat_file),
                    "-c", "copy", str(merged),
                ],
                capture_output=True, text=True, timeout=180,
            )
            if p.returncode != 0 or not merged.exists():
                raise RuntimeError(f"Segment concat failed: {(p.stderr or '')[-200:]}")

            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            h = self.height
            br = self.bitrate_mbps
            br_label = f"{br:g}"
            filename = f"live_{self.platform}_{stamp}_{pc['id']}_{h}p_{br_label}m.mp4"
            out_path = self.clips_dir / filename
            thumb_path = self.thumbs_dir / f"{out_path.stem}.jpg"

            meta = core.encode_clip_from_file(
                merged, out_path, height=h, bitrate_mbps=br, start_s=offset_s, duration_s=dur_s
            )
            core.make_thumbnail(out_path, thumb_path, seek_s=min(3.0, max(0.2, meta["duration"] * 0.25)))

            clip_record = {
                "filename": filename,
                "url": f"/clips/{filename}",
                "thumb_url": f"/api/clips/{filename}/thumb",
                "source_url": self.url,
                "title": self.title or f"Live {self.platform.title()} hype",
                "platform": self.platform,
                "mode": "live",
                "height": h,
                "bitrate_mbps": br,
                "before": self.before,
                "after": self.after,
                "score": pc["score"],
                "keywords": pc["keywords"],
                "created_at": datetime.now(timezone.utc).isoformat(),
                **meta,
            }
            self.on_clip_saved(clip_record)

            with self.lock:
                pc["status"] = "ready"
                pc["url"] = f"/clips/{filename}"
                pc["filename"] = filename
                self.clips.insert(0, clip_record)
                self.pending_clips = [x for x in self.pending_clips if x["id"] != pc["id"]]

            for tmp in (concat_file, merged):
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception as e:
            with self.lock:
                pc["status"] = "error"
                pc["error"] = str(e)

    # ---------- Real-time Hype Detector ---------- #

    def _run_detector(self):
        tick_s = 5.0
        while not self.stop_event.is_set():
            time.sleep(tick_s)
            if self.stop_event.is_set():
                break
            now = time.time()
            bin_s = self.bin_s
            with self.lock:
                n_bins = max(12, int(round(180.0 / bin_s)))
                weighted = [0.0] * n_bins
                raw = [0] * n_bins
                cur_hits = Counter()
                for t, _, w, hits in self.chat_msgs:
                    if self.hype_only and not hits:
                        continue
                    age = now - t
                    if 0 <= age < n_bins * bin_s:
                        idx = n_bins - 1 - int(age // bin_s)
                        weighted[idx] += w
                        raw[idx] += 1
                        if idx >= n_bins - 2 and hits:
                            cur_hits.update(hits)
                cur_w = weighted[-1]
                cur_raw = raw[-1]
                baseline = weighted[:-1]
                mu = statistics.mean(baseline) if baseline else 0.0
                sd_floor = 0.75 if self.min_msgs <= 1 else (0.9 if self.min_msgs <= 2 else 1.0)
                sd = max(statistics.pstdev(baseline) if len(baseline) >= 4 else sd_floor, sd_floor)
                z = (cur_w - mu) / sd
                self.last_score = round(cur_w, 2)
                self.last_z = round(z, 2)
                self.score_history.append({
                    "t": round(now, 1),
                    "v": round(cur_w, 2),
                    "z": round(z, 2),
                    "raw": cur_raw,
                })
                # Require at least 25s uptime baseline before auto-triggering
                warmed = (now - self.started_at) >= 25.0
                cooled = (now - self.last_trigger_ts) >= self.cooldown
                if warmed and cooled and z >= self.sensitivity and cur_raw >= self.min_msgs:
                    words = [w for w, _ in cur_hits.most_common(4)]
                    self._schedule_clip(now, score=z, reason="chat_hype", keywords=words, msgs=cur_raw)

    # ---------- Platform Live Chat Listeners ---------- #

    def _run_chat(self):
        try:
            if self.platform == "twitch":
                self._chat_twitch_irc()
            elif self.platform == "kick":
                self._chat_kick_pusher()
            elif self.platform == "youtube":
                self._chat_youtube_poll()
        except Exception as e:
            if not self.stop_event.is_set():
                self.chat_status = f"error: {str(e)[:120]}"

    def _chat_twitch_irc(self):
        ch = core.parse_twitch_channel(self.url)
        if not ch:
            raise RuntimeError("Enter a live Twitch channel link like https://www.twitch.tv/channelname")
        self.channel = self.channel or ch
        while not self.stop_event.is_set():
            sock = None
            try:
                self.chat_status = "connecting"
                sock = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=15)
                nick = f"justinfan{random.randint(10000, 99999)}"
                sock.sendall(f"NICK {nick}\r\nJOIN #{ch}\r\n".encode("utf-8"))
                sock.settimeout(2.0)
                self.chat_status = "live"
                buf = ""
                while not self.stop_event.is_set():
                    try:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        buf += chunk.decode("utf-8", errors="ignore")
                        while "\r\n" in buf:
                            line, buf = buf.split("\r\n", 1)
                            if line.startswith("PING"):
                                sock.sendall(b"PONG :tmi.twitch.tv\r\n")
                                continue
                            m = TWITCH_PRIVMSG_RE.match(line)
                            if m:
                                self._on_message(m.group(1), m.group(2))
                    except socket.timeout:
                        continue
            except Exception as e:
                self.chat_status = f"reconnecting ({str(e)[:60]})"
                time.sleep(3.0)
            finally:
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass

    def _chat_kick_pusher(self):
        slug = core.parse_kick_channel(self.url)
        if not slug:
            raise RuntimeError("Enter a live Kick channel link like https://kick.com/channelname")
        self.channel = self.channel or slug
        self.chat_status = "connecting"
        info = core.get_kick_channel_info(slug)
        chatroom_id = (info.get("chatroom") or {}).get("id")
        if not chatroom_id:
            raise RuntimeError("Could not find Kick chatroom ID for this channel.")
        from curl_cffi import requests as cr
        while not self.stop_event.is_set():
            ws = None
            try:
                sess = cr.Session(impersonate="chrome131")
                ws = sess.ws_connect(KICK_PUSHER_URL, timeout=15)
                sub_msg = json.dumps({
                    "event": "pusher:subscribe",
                    "data": {"auth": "", "channel": f"chatrooms.{chatroom_id}.v2"},
                })
                ws.send(sub_msg.encode("utf-8"))
                self.chat_status = "live"
                while not self.stop_event.is_set():
                    try:
                        raw, _flags = ws.recv(timeout=2.0)
                    except Exception as rx_err:
                        if "timeout" in str(rx_err).lower() or "timed out" in str(rx_err).lower():
                            continue
                        break
                    if not raw:
                        break
                    try:
                        frame = json.loads(raw.decode("utf-8", errors="ignore"))
                    except json.JSONDecodeError:
                        continue
                    event = frame.get("event", "")
                    if event == "pusher:ping":
                        ws.send(b'{"event":"pusher:pong","data":{}}')
                    elif "ChatMessageEvent" in event:
                        data = frame.get("data", "{}")
                        if isinstance(data, str):
                            data = json.loads(data)
                        user = (data.get("sender") or {}).get("username") or "user"
                        content = data.get("content") or ""
                        self._on_message(user, content)
            except Exception as e:
                self.chat_status = f"reconnecting ({str(e)[:60]})"
                time.sleep(3.0)
            finally:
                if ws:
                    try:
                        ws.close()
                    except Exception:
                        pass

    def _chat_youtube_poll(self):
        vid = core.parse_youtube_id(self.url)
        if not vid:
            raise RuntimeError("Enter a live YouTube stream URL containing a video ID.")
        watch_url = f"https://www.youtube.com/watch?v={vid}"
        self.chat_status = "connecting"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }
        req = urllib.request.Request(watch_url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        api_key_m = YT_API_KEY_RE.search(html)
        ver_m = YT_CLIENT_VER_RE.search(html)
        cont_m = YT_CONT_RE.search(html)
        if not api_key_m or not cont_m:
            raise RuntimeError("Live chat is unavailable or disabled on this YouTube stream.")
        api_key = api_key_m.group(1)
        client_ver = ver_m.group(1) if ver_m else "2.20260101.00.00"
        continuation = cont_m.group(1)
        endpoint = f"https://www.youtube.com/youtubei/v1/live_chat/get_live_chat?key={api_key}"
        self.chat_status = "live"

        while not self.stop_event.is_set() and continuation:
            payload = {
                "context": {"client": {"clientName": "WEB", "clientVersion": client_ver}},
                "continuation": continuation,
            }
            p_req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(p_req, timeout=20) as p_resp:
                data = json.loads(p_resp.read().decode("utf-8"))
            cont_data = ((data.get("continuationContents") or {}).get("liveChatContinuation") or {})
            for action in cont_data.get("actions") or []:
                item = ((action.get("addChatItemAction") or {}).get("item") or {})
                renderer = (
                    item.get("liveChatTextMessageRenderer")
                    or item.get("liveChatPaidMessageRenderer")
                )
                if not renderer:
                    continue
                author = (renderer.get("authorName") or {}).get("simpleText") or "viewer"
                txt = core._extract_yt_runs(((renderer.get("message") or {}).get("runs") or []))
                self._on_message(author, txt)
            nxt = None
            timeout_ms = 2500
            for c in cont_data.get("continuations") or []:
                for k in ("invalidationContinuationData", "timedContinuationData", "reloadContinuationData"):
                    if k in c:
                        nxt = c[k].get("continuation")
                        timeout_ms = max(1500, min(8000, int(c[k].get("timeoutMs") or 2500)))
                        break
                if nxt:
                    break
            continuation = nxt
            for _ in range(int(timeout_ms / 250)):
                if self.stop_event.is_set():
                    break
                time.sleep(0.25)

    def snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            buf_s = 0.0
            if self.segments:
                buf_s = max(0.0, self.segments[-1]["end"] - self.segments[0]["start"])
            msgs_last_min = sum(1 for t, _, _, _ in self.chat_msgs if now - t <= 60.0)
            return {
                "id": self.id,
                "url": self.url,
                "platform": self.platform,
                "title": self.title or self.url,
                "channel": self.channel,
                "state": self.state,
                "stream_status": self.stream_status,
                "chat_status": self.chat_status,
                "error": self.error,
                "height": self.height,
                "bitrate_mbps": self.bitrate_mbps,
                "before": self.before,
                "after": self.after,
                "sensitivity": self.sensitivity,
                "min_msgs": self.min_msgs,
                "hype_boost": self.hype_boost,
                "bin_s": self.bin_s,
                "hype_only": self.hype_only,
                "cooldown": self.cooldown,
                "uptime_s": round(now - self.started_at, 1),
                "buffer_s": round(buf_s, 1),
                "msgs_per_min": msgs_last_min,
                "total_msgs": self.total_msgs,
                "last_score": self.last_score,
                "last_z": self.last_z,
                "score_history": list(self.score_history),
                "recent_chat": list(self.recent_chat)[-15:],
                "pending_clips": [dict(p) for p in self.pending_clips],
                "clips_count": len(self.clips),
                "clips": list(self.clips)[:8],
            }


class LiveManager:
    def __init__(self, clips_dir: Path, buf_root: Path, on_clip_saved: Callable[[dict], None]):
        self.clips_dir = clips_dir
        self.buf_root = buf_root
        self.buf_root.mkdir(parents=True, exist_ok=True)
        self.on_clip_saved = on_clip_saved
        self.watchers: dict[str, LiveWatcher] = {}
        self.lock = threading.Lock()

    def start(self, url: str, **kwargs) -> dict:
        mid = uuid.uuid4().hex[:8]
        w = LiveWatcher(mid, url, self.clips_dir, self.buf_root, self.on_clip_saved, **kwargs)
        with self.lock:
            self.watchers[mid] = w
        w.start()
        return w.snapshot()

    def stop(self, mid: str) -> bool:
        with self.lock:
            w = self.watchers.get(mid)
        if not w:
            return False
        w.stop()
        return True

    def remove(self, mid: str) -> bool:
        with self.lock:
            w = self.watchers.pop(mid, None)
        if not w:
            return False
        w.stop()
        return True

    def manual_clip(self, mid: str) -> dict:
        with self.lock:
            w = self.watchers.get(mid)
        if not w:
            raise KeyError("Monitor not found")
        return w.trigger_manual_clip()

    def list_all(self) -> list[dict]:
        with self.lock:
            items = list(self.watchers.values())
        return [w.snapshot() for w in reversed(items)]

    def stop_all(self):
        with self.lock:
            items = list(self.watchers.values())
        for w in items:
            w.stop()
