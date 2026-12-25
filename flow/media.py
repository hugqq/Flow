import atexit
import json
import math
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from functools import lru_cache
from html import unescape
from pathlib import Path
from uuid import uuid4

from . import APP_DIR, FORMATS, RequestError


FORMAT_WHITELIST = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,mpeg,flv,asf,ogg,mxf"
STILL_IMAGE_CODECS = {"mjpeg", "png", "bmp", "webp", "gif", "tiff"}
INVALID_CODECS = {None, "", "none"}
SCALE_FILTER = "scale='trunc(iw*min(1,3840/max(iw,ih))/2)*2':'trunc(ih*min(1,3840/max(iw,ih))/2)*2'"
SAFE_H264_PROFILES = {None, "", "Constrained Baseline", "Baseline", "Main", "High"}
SAFE_H264_FIELD_ORDERS = {None, "", "progressive", "unknown"}
INTERLACED_FIELD_ORDERS = {"tt", "bb", "tb", "bt"}
SAFE_AAC_PROFILES = {None, "", "LC", "HE-AAC", "HE-AACv2"}
HLS_TOKEN_RE = re.compile(r"[0-9a-f]{16}")
HLS_SEGMENT_RE = re.compile(r"seg\d{5}\.ts")
SID_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def primary_video_stream(streams):
    candidates = [
        s for s in streams
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
    ]
    if not candidates:
        return {}
    return min(
        candidates,
        key=lambda s: (
            s.get("codec_name") in INVALID_CODECS or (s.get("width") or 0) <= 0 or (s.get("height") or 0) <= 0,
            s.get("codec_name") in STILL_IMAGE_CODECS,
            not s.get("disposition", {}).get("default"),
            s.get("index", 0),
        ),
    )


def primary_audio_stream(streams):
    candidates = [s for s in streams if s.get("codec_type") == "audio"]
    if not candidates:
        return {}
    return min(
        candidates,
        key=lambda s: (
            s.get("codec_name") in INVALID_CODECS or (s.get("channels") or 0) <= 0,
            not s.get("disposition", {}).get("default"),
            s.get("index", 0),
        ),
    )


@lru_cache(maxsize=256)
def probe_streams(ffprobe, path, modified_ns, size):
    result = subprocess.run(
        [ffprobe, "-v", "quiet", "-protocol_whitelist", "file,pipe", "-format_whitelist", FORMAT_WHITELIST,
         "-probesize", "10M", "-analyzeduration", "10M",
         "-show_entries",
         "format=format_name,duration:stream=index,codec_type,codec_name,profile,level,pix_fmt,field_order,channels,sample_rate,width,height:stream_tags=language,title:stream_disposition=default,attached_pic",
         "-of", "json", str(path)], stdout=subprocess.PIPE, timeout=12, check=True,
        creationflags=CREATE_NO_WINDOW)
    return json.loads(result.stdout)


@lru_cache(maxsize=4096)
def probe_duration(ffprobe, path, modified_ns, size):
    result = subprocess.run(
        [ffprobe, "-v", "quiet", "-protocol_whitelist", "file,pipe", "-format_whitelist", FORMAT_WHITELIST,
         "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        stdout=subprocess.PIPE, timeout=12, check=True, creationflags=CREATE_NO_WINDOW)
    duration = float(result.stdout.strip())
    return duration if math.isfinite(duration) and duration > 0 else None


def stream_file(request, path, formats=FORMATS, content_type=None):
    mime = content_type or formats[path.suffix.lower()]
    with path.open("rb") as file:
        size = os.fstat(file.fileno()).st_size
        start, end = 0, size - 1
        use_range = False
        requested = request.headers.get("Range")
        if requested:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested.strip())
            if match and any(match.groups()):
                use_range = True
                left, right = match.groups()
                start = int(left) if left else max(0, size - int(right))
                end = min(end, int(right)) if left and right else end
                if size == 0 or start > end or start >= size:
                    request.send_response(416)
                    request.send_header("Content-Range", f"bytes */{size}")
                    request.send_header("Content-Length", "0")
                    request.end_headers()
                    return
        request.send_response(206 if use_range else 200)
        request.send_header("Content-Type", mime)
        request.send_header("Accept-Ranges", "bytes")
        length = 0 if (size == 0 and not use_range) else (end - start + 1)
        request.send_header("Content-Length", str(length))
        if use_range:
            request.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        request.end_headers()
        if request.command == "HEAD" or length == 0:
            return
        file.seek(start)
        remaining = length
        while remaining:
            data = file.read(min(256 * 1024, remaining))
            if not data:
                break
            request.wfile.write(data)
            remaining -= len(data)


def media_tool(name):
    if os.name == "nt":
        bundled = APP_DIR / "vendor" / "ffmpeg" / "windows" / (name + ".exe")
        if bundled.is_file():
            return str(bundled)
    return shutil.which(name)


def _drain_stderr(pipe):
    chunks = bytearray()

    def run():
        try:
            while True:
                data = pipe.read(1024)
                if not data:
                    break
                chunks.extend(data)
                if len(chunks) > 2048:
                    del chunks[:-2048]
        except OSError:
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, lambda: bytes(chunks).decode("utf-8", errors="replace").strip()


def _terminate_proc(proc):
    if not proc:
        return
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass


def _client_closed(sock):
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        if not readable:
            return False
        data = sock.recv(1, socket.MSG_PEEK)
        return not data
    except BlockingIOError:
        return False
    except OSError:
        return True


def _normalize_sid(sid):
    return SID_SANITIZE_RE.sub("", str(sid or ""))[:32]


def _cleanup_temp_dir(temp_dir):
    for attempt in range(3):
        try:
            temp_dir.cleanup()
            return
        except OSError:
            if attempt < 2:
                time.sleep(0.05)
    try:
        shutil.rmtree(temp_dir.name, ignore_errors=True)
    except OSError:
        pass


class HlsSession:
    def __init__(self, token, key, video_id, temp_dir, proc, stderr_getter, slots):
        self.token = token
        self.key = key
        self.video_id = video_id
        self.temp_dir = temp_dir
        self.proc = proc
        self.stderr_getter = stderr_getter
        self._slots = slots
        self._lock = threading.Lock()
        self._slot_released = False
        self._closed = False
        self.failed = False
        self.last_access = time.monotonic()

    def release_slot(self):
        with self._lock:
            if self._slot_released:
                return
            self._slot_released = True
        self._slots.release()

    def watch(self):
        try:
            code = self.proc.wait()
            if code not in (0, None) and not self._closed:
                err = self.stderr_getter()
                if err:
                    print(f"[Flow] HLS 转码异常退出 (code={code}): {err}", file=sys.stderr, flush=True)
                self.failed = True
        except OSError:
            pass
        finally:
            self.release_slot()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        _terminate_proc(self.proc)
        self.release_slot()
        _cleanup_temp_dir(self.temp_dir)

    def render_playlist(self):
        playlist_path = Path(self.temp_dir.name) / "index.m3u8"
        text = playlist_path.read_text(encoding="utf-8")
        prefix = f"/media/{self.video_id}/hls/{self.token}/"
        return re.sub(r"(?m)^(seg\d{5}\.ts)$", prefix + r"\1", text).encode("utf-8")


class Transcoder:
    def __init__(self):
        self.ffmpeg = media_tool("ffmpeg")
        self.ffprobe = media_tool("ffprobe")
        self.slots = threading.BoundedSemaphore(4)
        self.duration_slots = threading.BoundedSemaphore(2)
        self._lock = threading.Lock()
        self._sessions = {}
        self._hls_by_key = {}
        self._hls_by_token = {}
        self._reaper_running = False
        atexit.register(self.close)

    def close(self):
        with self._lock:
            cancels = [cb for group in self._sessions.values() for cb in group]
            self._sessions.clear()
            sessions = list(self._hls_by_token.values())
            self._hls_by_token.clear()
            self._hls_by_key.clear()
        for cancel in cancels:
            try:
                cancel()
            except Exception:
                pass
        for session in sessions:
            session.close()

    def _cleanup_idle_hls(self, max_idle=90.0):
        now = time.monotonic()
        expired = []
        with self._lock:
            for token, session in list(self._hls_by_token.items()):
                if now - session.last_access > max_idle:
                    expired.append(session)
                    self._hls_by_token.pop(token, None)
                    if self._hls_by_key.get(session.key) is session:
                        self._hls_by_key.pop(session.key, None)
        for session in expired:
            session.close()

    def _ensure_hls_reaper(self):
        with self._lock:
            if self._reaper_running or not self._hls_by_token:
                return
            self._reaper_running = True
        threading.Thread(target=self._hls_reaper_loop, daemon=True).start()

    def _hls_reaper_loop(self):
        while True:
            time.sleep(15.0)
            self._cleanup_idle_hls()
            with self._lock:
                if not self._hls_by_token:
                    self._reaper_running = False
                    return

    def _cancel_sid(self, sid, keep_hls_key=None):
        if not sid:
            return
        with self._lock:
            cancels = list(self._sessions.get(sid, ()))
            old_hls = []
            for key, session in list(self._hls_by_key.items()):
                if key[0] == sid and key != keep_hls_key:
                    old_hls.append(session)
                    self._hls_by_key.pop(key, None)
                    if self._hls_by_token.get(session.token) is session:
                        self._hls_by_token.pop(session.token, None)
        for cancel in cancels:
            try:
                cancel()
            except Exception:
                pass
        for session in old_hls:
            session.close()

    def duration(self, path):
        if not self.ffprobe:
            return None
        try:
            info = path.stat()
            with self.duration_slots:
                return probe_duration(self.ffprobe, path, info.st_mtime_ns, info.st_size)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def info(self, path):
        if self.ffprobe:
            try:
                info = path.stat()
                return probe_streams(self.ffprobe, path, info.st_mtime_ns, info.st_size)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        return {}

    def codecs(self, path, demuxer=None, allow_copy=True, audio_only=False):
        mode = "audio" if audio_only else ("1" if allow_copy else "full")
        info = self.info(path)
        streams = info.get("streams", [])
        fmt_names = set(filter(None, info.get("format", {}).get("format_name", "").split(",")))
        video = primary_video_stream(streams)
        audio = primary_audio_stream(streams)
        video_args, _ = self._video_codec_args(video, fmt_names, mode, start=0.0 if allow_copy else 1.0, hls=False)
        audio_args, _ = self._audio_codec_args(audio, fmt_names, mode, start=0.0 if allow_copy else 1.0, hls=False)
        return video_args + audio_args

    def _video_codec_args(self, video, fmt_names, mode, start, hls):
        is_avi = "avi" in fmt_names
        codec_name = video.get("codec_name")
        # ffprobe reports H.264 level as 10x (5.1 -> 51) and HEVC level as 30x (5.1 -> 153).
        max_level = 153 if codec_name == "hevc" else 51
        within_browser_caps = (
            (video.get("level") or 0) <= max_level
            and (video.get("width") or 0) <= 3840
            and (video.get("height") or 0) <= 3840
        )
        copy_video = False
        audio_copy_codecs = ("h264",) if hls else ("hevc", "h264")
        if mode == "audio" and not is_avi and within_browser_caps and codec_name in audio_copy_codecs:
            copy_video = True
            args = ["-c:v", "copy"]
            if codec_name == "hevc" and not hls:
                args += ["-tag:v", "hvc1"]
        elif (mode == "1" and not start and not is_avi and within_browser_caps
              and codec_name == "h264"
              and video.get("pix_fmt") in ("yuv420p", "yuvj420p")
              and video.get("profile") in SAFE_H264_PROFILES
              and video.get("field_order") in SAFE_H264_FIELD_ORDERS):
            copy_video = True
            args = ["-c:v", "copy"]
        else:
            interlaced = video.get("field_order") in INTERLACED_FIELD_ORDERS
            vf = f"yadif=0:-1:1,{SCALE_FILTER}" if interlaced else SCALE_FILTER
            args = ["-vf", vf, "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-threads", "2", "-preset", "veryfast", "-g", "30"]
            if hls:
                args += ["-sc_threshold", "0"]
            else:
                args += ["-vsync", "vfr"]
        return args, copy_video

    def _audio_codec_args(self, audio, fmt_names, mode, start, hls):
        is_avi = "avi" in fmt_names
        copy_audio = False
        if (mode == "1" and not start and not is_avi
                and audio.get("codec_name") == "aac"
                and (audio.get("channels") or 0) <= 2
                and audio.get("profile") in SAFE_AAC_PROFILES):
            copy_audio = True
            args = ["-c:a", "copy"]
            if "mpegts" in fmt_names and not hls:
                args += ["-bsf:a", "aac_adtstoasc"]
        else:
            args = ["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "192k"]
        return args, copy_audio

    def _build_command(self, path, start=0.0, mode="1", *, hls_dir=None, drop_audio=False):
        info = self.info(path)
        streams = info.get("streams", [])
        fmt_info = info.get("format", {})
        fmt_names = set(filter(None, fmt_info.get("format_name", "").split(",")))
        video = primary_video_stream(streams)
        audio = primary_audio_stream(streams)

        try:
            duration = float(fmt_info.get("duration"))
        except (TypeError, ValueError):
            duration = None
        if duration is not None and math.isfinite(duration) and duration > 0 and start >= max(0.0, duration - 0.5):
            start = 0.0

        hls = hls_dir is not None
        if streams:
            video_map = ["-map", f"0:{video['index']}"] if video else ["-vn"]
            has_audio = bool(audio) and not drop_audio
            audio_map = ["-map", f"0:{audio['index']}"] if has_audio else ["-an"]
        else:
            video_map = ["-map", "0:V:0"]
            has_audio = not drop_audio
            audio_map = ["-map", "0:a:0?"] if has_audio else ["-an"]

        if video or not streams:
            video_args, copy_video = self._video_codec_args(video, fmt_names, mode, start, hls)
        else:
            video_args, copy_video = [], False

        if has_audio:
            audio_args, copy_audio = self._audio_codec_args(audio, fmt_names, mode, start, hls)
        else:
            audio_args, copy_audio = [], False

        if start > 0:
            seek = ["-noaccurate_seek", "-ss", f"{start:.3f}"] if copy_video else ["-ss", f"{start:.3f}"]
        else:
            seek = []

        command = [
            self.ffmpeg, "-nostdin", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe", "-format_whitelist", FORMAT_WHITELIST,
            "-fflags", "+genpts+discardcorrupt", "-probesize", "10M", "-analyzeduration", "10M",
            "-threads", "2", *seek, "-i", str(path),
            *video_map, *audio_map, "-dn", "-sn", "-map_chapters", "-1",
            *video_args, *audio_args,
            "-max_muxing_queue_size", "1024", "-avoid_negative_ts", "make_zero",
        ]
        if hls:
            command += [
                "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", "-hls_playlist_type", "event",
                "-hls_flags", "independent_segments+temp_file",
                "-hls_segment_filename", str(hls_dir / "seg%05d.ts"),
                str(hls_dir / "index.m3u8"),
            ]
        else:
            command += [
                "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                "-frag_duration", "1000000", "-f", "mp4", "pipe:1",
            ]
        return command, (copy_video or copy_audio), has_audio

    def _attempts(self, path, start, mode, *, hls_dir=None):
        attempts = []
        cmd1, uses_copy, has_audio = self._build_command(path, start, mode, hls_dir=hls_dir, drop_audio=False)
        attempts.append((cmd1, mode))
        last_has_audio = has_audio
        if uses_copy and mode != "full":
            cmd2, _, has_audio2 = self._build_command(path, start, "full", hls_dir=hls_dir, drop_audio=False)
            if cmd2 != cmd1:
                attempts.append((cmd2, "full"))
                last_has_audio = has_audio2
        if last_has_audio:
            cmd3, _, _ = self._build_command(path, start, "full", hls_dir=hls_dir, drop_audio=True)
            if cmd3 not in [c for c, _ in attempts]:
                attempts.append((cmd3, "full-noaudio"))
        return attempts

    def stream(self, request, path, start=0, audio_only=False, *, mode=None, sid=""):
        if not math.isfinite(start) or start < 0:
            raise RequestError("播放起点无效")
        if mode is None:
            mode = "audio" if audio_only else "1"
        if mode not in ("1", "audio", "full"):
            raise RequestError("请求参数无效")
        if not self.ffmpeg:
            raise RequestError("兼容播放工具 FFmpeg 不可用，请检查服务端安装", 503)
        if request.command == "HEAD":
            request.send_response(200)
            request.send_header("Content-Type", "video/mp4")
            request.send_header("Cache-Control", "no-store")
            request.end_headers()
            return

        self._cleanup_idle_hls()
        sid = _normalize_sid(sid)
        if sid:
            self._cancel_sid(sid)
        if not self.slots.acquire(timeout=4.0):
            raise RequestError("兼容播放器正忙，请稍后重试", 503)

        cancelled = threading.Event()
        current_proc = [None]

        def cancel():
            cancelled.set()
            proc = current_proc[0]
            if proc and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

        if sid:
            with self._lock:
                self._sessions.setdefault(sid, set()).add(cancel)

        try:
            try:
                request.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except OSError:
                pass
            try:
                request.connection.settimeout(180)
            except OSError:
                pass

            attempts = self._attempts(path, start, mode)
            for command, label in attempts:
                if cancelled.is_set() or _client_closed(request.connection):
                    return
                proc = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW,
                )
                current_proc[0] = proc
                err_thread, get_err = _drain_stderr(proc.stderr)
                preflight = bytearray()
                stdout_fd = proc.stdout.fileno()
                ready = False
                preflight_done = threading.Event()
                preflight_aborted = threading.Event()

                def watch_preflight():
                    deadline = time.monotonic() + 25.0
                    while not preflight_done.is_set():
                        if cancelled.is_set() or _client_closed(request.connection):
                            cancelled.set()
                            if proc.poll() is None:
                                try:
                                    proc.kill()
                                except OSError:
                                    pass
                            return
                        if time.monotonic() >= deadline:
                            preflight_aborted.set()
                            if proc.poll() is None:
                                try:
                                    proc.kill()
                                except OSError:
                                    pass
                            return
                        preflight_done.wait(0.2)

                watcher = threading.Thread(target=watch_preflight, daemon=True)
                watcher.start()
                try:
                    while not cancelled.is_set():
                        chunk = os.read(stdout_fd, 32768)
                        if not chunk:
                            break
                        preflight.extend(chunk)
                        if b"moof" in preflight or len(preflight) >= 524288:
                            ready = True
                            break
                    preflight_done.set()
                    watcher.join(timeout=0.3)
                    if cancelled.is_set():
                        return
                    if ready:
                        request.send_response(200)
                        request.send_header("Content-Type", "video/mp4")
                        request.send_header("Cache-Control", "no-store")
                        request.end_headers()
                        request.wfile.write(preflight)
                        while not cancelled.is_set():
                            chunk = os.read(stdout_fd, 32768)
                            if not chunk:
                                break
                            request.wfile.write(chunk)
                        return
                finally:
                    preflight_done.set()
                    watcher.join(timeout=0.3)
                    current_proc[0] = None
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                    _terminate_proc(proc)
                    err_thread.join(timeout=0.5)

                if cancelled.is_set():
                    return
                err_text = get_err()
                if preflight_aborted.is_set():
                    err_text = f"预检超时 (25s) {err_text}".strip()
                print(f"[Flow] 转码尝试失败 ({label}) {path.name}: {err_text}", file=sys.stderr, flush=True)

            if not cancelled.is_set():
                raise RequestError("视频转码失败，无法兼容播放", 502)
        finally:
            if sid:
                with self._lock:
                    group = self._sessions.get(sid)
                    if group:
                        group.discard(cancel)
                        if not group:
                            self._sessions.pop(sid, None)
            self.slots.release()

    def hls_playlist(self, request, video_id, path, start=0, mode="1", sid=""):
        if not math.isfinite(start) or start < 0:
            raise RequestError("播放起点无效")
        if mode not in ("1", "audio", "full"):
            raise RequestError("请求参数无效")
        if not self.ffmpeg:
            raise RequestError("兼容播放工具 FFmpeg 不可用，请检查服务端安装", 503)

        self._cleanup_idle_hls()
        sid = _normalize_sid(sid) or f"anon-{video_id}"
        key = (sid, video_id, mode, round(start, 3))

        with self._lock:
            existing = self._hls_by_key.get(key)
            if existing and not existing.failed:
                existing.last_access = time.monotonic()
            else:
                existing = None
        if existing:
            try:
                payload = existing.render_playlist()
                return request.reply(200, payload, "application/vnd.apple.mpegurl; charset=utf-8")
            except OSError:
                existing.close()
                with self._lock:
                    if self._hls_by_key.get(key) is existing:
                        self._hls_by_key.pop(key, None)
                    if self._hls_by_token.get(existing.token) is existing:
                        self._hls_by_token.pop(existing.token, None)

        self._cancel_sid(sid, keep_hls_key=key)
        if not self.slots.acquire(timeout=4.0):
            raise RequestError("兼容播放器正忙，请稍后重试", 503)

        slot_handed_off = False
        try:
            for attempt_mode, drop_audio in self._hls_attempt_specs(path, start, mode):
                temp_dir = tempfile.TemporaryDirectory(prefix="flow-hls-")
                hls_path = Path(temp_dir.name)
                command, _, _ = self._build_command(path, start, attempt_mode, hls_dir=hls_path, drop_audio=drop_audio)
                proc = subprocess.Popen(
                    command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW,
                )
                err_thread, get_err = _drain_stderr(proc.stderr)
                playlist_path = hls_path / "index.m3u8"
                deadline = time.monotonic() + 15.0
                ready = False
                while time.monotonic() < deadline:
                    if _client_closed(request.connection):
                        _terminate_proc(proc)
                        err_thread.join(timeout=0.5)
                        _cleanup_temp_dir(temp_dir)
                        return
                    if playlist_path.is_file():
                        try:
                            text = playlist_path.read_text(encoding="utf-8")
                            if HLS_SEGMENT_RE.search(text):
                                ready = True
                                break
                        except OSError:
                            pass
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)

                if not ready:
                    _terminate_proc(proc)
                    err_thread.join(timeout=0.5)
                    err_text = get_err()
                    label = attempt_mode + ("-noaudio" if drop_audio else "")
                    print(f"[Flow] HLS 转码尝试失败 ({label}) {path.name}: {err_text}", file=sys.stderr, flush=True)
                    _cleanup_temp_dir(temp_dir)
                    continue

                token = uuid4().hex[:16]
                session = HlsSession(token, key, video_id, temp_dir, proc, get_err, self.slots)
                slot_handed_off = True
                old_session = None
                with self._lock:
                    old_session = self._hls_by_key.get(key)
                    if old_session:
                        self._hls_by_token.pop(old_session.token, None)
                    self._hls_by_key[key] = session
                    self._hls_by_token[token] = session
                self._ensure_hls_reaper()
                threading.Thread(target=session.watch, daemon=True).start()
                if old_session:
                    old_session.close()
                payload = session.render_playlist()
                return request.reply(200, payload, "application/vnd.apple.mpegurl; charset=utf-8")

            raise RequestError("视频转码失败，无法兼容播放", 502)
        finally:
            if not slot_handed_off:
                self.slots.release()

    def _hls_attempt_specs(self, path, start, mode):
        specs = [(mode, False)]
        cmd1, uses_copy, has_audio = self._build_command(path, start, mode, hls_dir=Path("."), drop_audio=False)
        seen = {tuple(cmd1)}
        last_has_audio = has_audio
        if uses_copy and mode != "full":
            cmd2, _, has_audio2 = self._build_command(path, start, "full", hls_dir=Path("."), drop_audio=False)
            if tuple(cmd2) not in seen:
                seen.add(tuple(cmd2))
                specs.append(("full", False))
                last_has_audio = has_audio2
        if last_has_audio:
            cmd3, _, _ = self._build_command(path, start, "full", hls_dir=Path("."), drop_audio=True)
            if tuple(cmd3) not in seen:
                specs.append(("full", True))
        return specs

    def hls_segment(self, request, video_id, token, segment):
        self._cleanup_idle_hls()
        if not HLS_TOKEN_RE.fullmatch(token) or not HLS_SEGMENT_RE.fullmatch(segment):
            raise RequestError("找不到此内容", 404)
        with self._lock:
            session = self._hls_by_token.get(token)
            if not session or session.video_id != video_id:
                raise RequestError("找不到此内容", 404)
            session.last_access = time.monotonic()
            seg_path = Path(session.temp_dir.name) / segment
        if not seg_path.is_file():
            raise RequestError("找不到此内容", 404)
        return stream_file(request, seg_path, content_type="video/mp2t")


SUBTITLE_FORMATS = {".vtt", ".srt", ".ass", ".ssa"}
TEXT_CODECS = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
CHINESE = re.compile(r"(?:^|[._\s-])(?:zh|zho|chi|chs|cht|cmn|chinese)(?:$|[._\s-])|中文|简体|繁体|简中|繁中", re.I)
TIMESTAMP = r"(?:\d+:)?\d{2}:\d{2}[.,]\d{3}"
TIMING = re.compile(rf"({TIMESTAMP})\s+-->\s+({TIMESTAMP})(?:\s+.*)?")


def subtitle_seconds(timestamp):
    value = 0
    for part in timestamp.replace(",", ".").split(":"):
        value = value * 60 + float(part)
    return value


def parse_cues(text, offset=0):
    cues = []
    for block in re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").replace("\r", "\n").strip()):
        lines = block.splitlines()
        for i, line in enumerate(lines[:2]):
            timing = TIMING.fullmatch(line.strip())
            if timing:
                body = "\n".join(lines[i + 1:])
                body = re.sub(r"<br\s*/?>", "\n", body, flags=re.I)
                body = unescape(re.sub(r"<[^>\n]+>|\{\\[^}\n]*\}", "", body)).strip()
                if body:
                    cues.append((subtitle_seconds(timing[1]) + offset, subtitle_seconds(timing[2]) + offset, body))
                break
    return cues


def matching_sidecars(video):
    stem = video.stem.casefold()
    matches = []
    for path in video.parent.iterdir():
        if path.suffix.lower() not in SUBTITLE_FORMATS:
            continue
        name = path.stem.casefold()
        tag = name[len(stem):]
        if not name.startswith(stem) or (tag and not tag.startswith((".", "-", "_", " "))):
            continue
        if path.resolve() == path and path.is_file():
            matches.append((not bool(CHINESE.search(tag)), bool(tag), name, path))
    return [match[-1] for match in sorted(matches)]


def run_subtitle_tool(command, *, data=None, timeout=10):
    return subprocess.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True, timeout=timeout, creationflags=CREATE_NO_WINDOW).stdout


def sidecar_cues(path, ffmpeg):
    with path.open("rb") as file:
        data = file.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        return []
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
    if path.suffix.lower() in (".ass", ".ssa"):
        if not ffmpeg:
            return []
        text = run_subtitle_tool([ffmpeg, "-v", "error", "-protocol_whitelist", "pipe", "-f", "ass", "-i", "pipe:0",
                         "-f", "srt", "pipe:1"], data=text.encode()).decode("utf-8")
    return parse_cues(text)


def embedded_track(streams):
    tracks = []
    for stream in streams:
        if stream.get("codec_type") == "subtitle" and stream.get("codec_name") in TEXT_CODECS:
            tags = stream.get("tags", {})
            label = tags.get("language", "") + " " + tags.get("title", "")
            tracks.append((not bool(CHINESE.search(label)), not stream.get("disposition", {}).get("default"),
                           stream["index"]))
    return min(tracks)[-1] if tracks else None


def subtitle_page(video, transcoder, position):
    for path in matching_sidecars(video):
        try:
            cues = sidecar_cues(path, transcoder.ffmpeg)
        except (OSError, UnicodeError, subprocess.SubprocessError):
            continue
        if cues:
            return {"start": 0, "end": None, "cues": cues}
    if transcoder.ffmpeg and transcoder.ffprobe:
        track = embedded_track(transcoder.info(video).get("streams", []))
        if track is not None:
            # Read a short window from the NAS, including cues crossing its start.
            start = position // 60 * 60
            seek = max(0, start - 10)
            duration = start + 60 - seek
            output = run_subtitle_tool([transcoder.ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                               "-format_whitelist", FORMAT_WHITELIST, "-ss", str(seek), "-t", str(duration),
                               "-i", str(video), "-map", f"0:{track}", "-t", str(duration), "-f", "srt", "pipe:1"],
                              timeout=20)
            return {"start": start, "end": start + 60, "cues": parse_cues(output.decode("utf-8"), seek)}
    return {"start": 0, "end": None, "cues": []}
