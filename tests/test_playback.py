import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flow.api import Handler
from flow.library import Library
from flow.media import media_tool

FFMPEG = media_tool("ffmpeg")
FFPROBE = media_tool("ffprobe")


pytestmark = pytest.mark.skipif(not FFMPEG or not FFPROBE, reason="FFmpeg/ffprobe 不可用")


def run_ffmpeg(*args):
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def probe_bytes(data):
    result = subprocess.run(
        [
            FFPROBE, "-v", "error",
            "-show_entries", "stream=codec_type,codec_name,width,height,pix_fmt,field_order,nb_read_frames,start_time",
            "-count_frames", "-of", "json", "-i", "pipe:0",
        ],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return json.loads(result.stdout)["streams"]


def wait_for_videos(base_url, expected_count):
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with urllib.request.urlopen(f"{base_url}/api/status") as resp:
            status = json.loads(resp.read())
        if status["sources"] and status["sources"][0]["state"] == "ready":
            break
        time.sleep(0.05)
    with urllib.request.urlopen(f"{base_url}/api/videos") as resp:
        items = json.loads(resp.read())
    assert len(items) == expected_count
    return {item["name"]: item["id"] for item in items}


def http_request(url, method="GET", headers=None):
    req = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers, err.read()


@pytest.fixture(scope="module")
def playback_env():
    with tempfile.TemporaryDirectory(prefix="flow-test-") as td:
        base = Path(td)
        media = base / "media"
        data = base / "data"
        media.mkdir()
        data.mkdir()

        # 1. Extension-container mismatches
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-f", "matroska", str(media / "mkv_as_mp4.mp4"),
        )
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-f", "mpegts", str(media / "ts_as_mp4.mp4"),
        )
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "flv", "-c:a", "libmp3lame",
            "-f", "flv", str(media / "flv_as_mp4.mp4"),
        )
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-f", "mp4", str(media / "mp4_as_ts.ts"),
        )
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "mpeg2video", "-c:a", "mp2",
            "-f", "mpeg", str(media / "mpegps_as_ts.ts"),
        )

        # 2. Security whitelist rejection files
        (media / "evil_hls.mp4").write_text(
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
            "#EXTINF:3.0,\nmkv_as_mp4.mp4\n#EXT-X-ENDLIST\n",
            encoding="utf-8",
        )
        (media / "evil_concat.mp4").write_text(
            "ffconcat version 1.0\nfile 'mkv_as_mp4.mp4'\n",
            encoding="utf-8",
        )

        # 3. Cover art / attached_pic in MP4 and MKV
        cover = base / "cover.jpg"
        run_ffmpeg("-f", "lavfi", "-i", "color=red:s=100x100:d=1", "-frames:v", "1", str(cover))
        run_ffmpeg(
            "-i", str(cover),
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-map", "0:v", "-map", "1:v", "-map", "2:a",
            "-c:v:0", "copy", "-disposition:v:0", "attached_pic",
            "-c:v:1", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(media / "cover_art.mp4"),
        )
        run_ffmpeg(
            "-i", str(cover),
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-map", "0:v", "-map", "1:v", "-map", "2:a",
            "-c:v:0", "copy", "-disposition:v:0", "attached_pic",
            "-c:v:1", "libx265", "-pix_fmt", "yuv420p10le", "-c:a", "ac3",
            str(media / "cover_art.mkv"),
        )

        # 4. AVI with ADTS AAC (tag 0x1610)
        adts = base / "a.aac"
        run_ffmpeg("-f", "lavfi", "-i", "sine=f=440:d=3", "-c:a", "aac", "-f", "adts", str(adts))
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-i", str(adts), "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-tag:a", "0x1610",
            str(media / "adts.avi"),
        )

        # 5. Audio-only MP4
        run_ffmpeg("-f", "lavfi", "-i", "sine=f=440:d=3", "-c:a", "aac", str(media / "audio_only.mp4"))

        # 6. HEVC + AC-3 MKV (6s) for audio-only remux + seek tests + HLS
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=6:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=6",
            "-c:v", "libx265", "-g", "125", "-pix_fmt", "yuv420p", "-c:a", "ac3",
            str(media / "hevc_ac3.mkv"),
        )

        # 7. Interlaced H.264 TS
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "libx264", "-flags", "+ilme+ildct", "-x264opts", "tff=1",
            "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-f", "mpegts", str(media / "interlaced.ts"),
        )

        # 8. Plain H.264 + AAC MP4
        run_ffmpeg(
            "-f", "lavfi", "-i", "testsrc=d=3:s=320x240:r=25",
            "-f", "lavfi", "-i", "sine=f=440:d=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(media / "normal.mp4"),
        )

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.library = Library(data, [media])
            server.image_library = Library(data, [media], images=True)
            host, port = server.server_address
            base_url = f"http://{host}:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"{base_url}/api/sources",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    data=json.dumps({"path": str(media)}).encode("utf-8"),
                )
                with urllib.request.urlopen(req) as resp:
                    assert resp.status == 200
                videos = wait_for_videos(base_url, 14)
                yield base_url, videos, server.library.transcoder
            finally:
                server.library.transcoder.close()
                server.shutdown()
                thread.join(timeout=5)


@pytest.mark.parametrize("name", [
    "mkv_as_mp4.mp4",
    "ts_as_mp4.mp4",
    "flv_as_mp4.mp4",
    "mp4_as_ts.ts",
    "mpegps_as_ts.ts",
])
def test_extension_container_mismatch(playback_env, name):
    base_url, videos, _ = playback_env
    vid = videos[name]
    status, _, body = http_request(f"{base_url}/media/{vid}/info")
    assert status == 200
    info = json.loads(body)
    assert info["has_video"] is True
    assert info["video"]
    assert float(info["duration"]) > 1

    status, headers, data = http_request(f"{base_url}/media/{vid}?compatible=1&sid=mismatch")
    assert status == 200
    assert headers.get_content_type() == "video/mp4"
    assert b"moof" in data
    streams = probe_bytes(data)
    assert any(s["codec_type"] == "video" for s in streams)
    assert any(s["codec_type"] == "audio" for s in streams)


@pytest.mark.parametrize("name", ["evil_hls.mp4", "evil_concat.mp4"])
def test_whitelist_blocks_dangerous_containers(playback_env, name):
    base_url, videos, _ = playback_env
    vid = videos[name]
    status, _, body = http_request(f"{base_url}/media/{vid}/info")
    assert status == 200
    info = json.loads(body)
    assert info["video"] is None
    assert info["audio"] is None

    status, _, _ = http_request(f"{base_url}/media/{vid}?compatible=1&sid=evil")
    assert status == 502


@pytest.mark.parametrize("name", ["cover_art.mp4", "cover_art.mkv"])
def test_cover_art_skipped_for_main_video(playback_env, name):
    base_url, videos, _ = playback_env
    vid = videos[name]
    status, _, data = http_request(f"{base_url}/media/{vid}?compatible=1&sid=cover")
    assert status == 200
    assert b"moof" in data
    streams = probe_bytes(data)
    video = next(s for s in streams if s["codec_type"] == "video")
    assert video["width"] == 320
    assert video["height"] == 240
    assert int(video["nb_read_frames"]) >= 50


def test_avi_adts_aac_succeeds(playback_env):
    base_url, videos, _ = playback_env
    vid = videos["adts.avi"]
    status, _, data = http_request(f"{base_url}/media/{vid}?compatible=1&sid=adts")
    assert status == 200
    assert b"moof" in data
    streams = probe_bytes(data)
    assert {s["codec_type"] for s in streams} == {"video", "audio"}


def test_audio_only_mp4(playback_env):
    base_url, videos, _ = playback_env
    vid = videos["audio_only.mp4"]
    status, _, body = http_request(f"{base_url}/media/{vid}/info")
    assert status == 200
    info = json.loads(body)
    assert info["has_video"] is False
    assert info["audio"] == "aac"

    status, _, data = http_request(f"{base_url}/media/{vid}?compatible=1&sid=audioonly")
    assert status == 200
    assert b"moof" in data
    streams = probe_bytes(data)
    assert [s["codec_type"] for s in streams] == ["audio"]


def test_modes_and_seek_edge_cases(playback_env):
    base_url, videos, _ = playback_env
    hevc_id = videos["hevc_ac3.mkv"]
    status, _, data = http_request(f"{base_url}/media/{hevc_id}?compatible=audio&start=2.0&sid=modes")
    assert status == 200
    assert b"moof" in data
    streams = probe_bytes(data)
    v = next(s for s in streams if s["codec_type"] == "video")
    a = next(s for s in streams if s["codec_type"] == "audio")
    assert v["codec_name"] == "hevc"
    assert a["codec_name"] == "aac"
    assert abs(float(v["start_time"]) - float(a["start_time"])) < 0.5

    normal_id = videos["normal.mp4"]
    status, _, data = http_request(f"{base_url}/media/{normal_id}?compatible=full&sid=modes")
    assert status == 200
    assert b"moof" in data
    streams = probe_bytes(data)
    assert any(s["codec_name"] == "h264" for s in streams)
    assert any(s["codec_name"] == "aac" for s in streams)

    # Start past EOF clamps cleanly to 0
    status, _, data = http_request(f"{base_url}/media/{normal_id}?compatible=1&start=999&sid=modes")
    assert status == 200
    assert b"moof" in data
    streams = probe_bytes(data)
    v = next(s for s in streams if s["codec_type"] == "video")
    assert int(v["nb_read_frames"]) >= 50

    # Interlaced TS transcodes to progressive yuv420p
    interlaced_id = videos["interlaced.ts"]
    status, _, data = http_request(f"{base_url}/media/{interlaced_id}?compatible=full&sid=modes")
    assert status == 200
    assert b"moof" in data
    streams = probe_bytes(data)
    v = next(s for s in streams if s["codec_type"] == "video")
    assert v["pix_fmt"] == "yuv420p"
    assert v.get("field_order") in (None, "progressive", "unknown")


def test_session_preemption_and_head(playback_env):
    base_url, videos, _ = playback_env
    vid = videos["hevc_ac3.mkv"]
    status, headers, body = http_request(f"{base_url}/media/{vid}?compatible=1&sid=headtest", method="HEAD")
    assert status == 200
    assert headers.get_content_type() == "video/mp4"
    assert body == b""

    for _ in range(3):
        status, _, data = http_request(f"{base_url}/media/{vid}?compatible=1&sid=preempt1")
        assert status == 200
        assert b"moof" in data


def test_hls_endpoints_and_cleanup(playback_env):
    base_url, videos, transcoder = playback_env
    hevc_id = videos["hevc_ac3.mkv"]
    normal_id = videos["normal.mp4"]

    status, headers, body = http_request(f"{base_url}/media/{hevc_id}/hls.m3u8?compatible=1&sid=safari1")
    assert status == 200
    assert "application/vnd.apple.mpegurl" in headers.get_content_type()
    playlist1 = body.decode("utf-8")
    assert "#EXTM3U" in playlist1
    match1 = re.search(rf"/media/{hevc_id}/hls/([0-9a-f]{{16}})/(seg\d{{5}}\.ts)", playlist1)
    assert match1
    token1, seg1 = match1.group(1), match1.group(2)

    # Re-fetch reuses the same session token
    status, _, body2 = http_request(f"{base_url}/media/{hevc_id}/hls.m3u8?compatible=1&sid=safari1")
    assert status == 200
    assert f"/media/{hevc_id}/hls/{token1}/" in body2.decode("utf-8")

    # Segment supports byte Range requests (required by iOS/macOS Safari)
    status, headers, seg_bytes = http_request(
        f"{base_url}/media/{hevc_id}/hls/{token1}/{seg1}",
        headers={"Range": "bytes=0-1"},
    )
    assert status == 206
    assert headers.get_content_type() == "video/mp2t"
    assert headers.get("Content-Range", "").startswith("bytes 0-1/")
    assert len(seg_bytes) == 2

    # Record temp dir to verify cleanup after switching video with same sid
    session_dir = Path(transcoder._hls_by_token[token1].temp_dir.name)
    assert session_dir.exists()

    # Switching video with same sid invalidates previous token and deletes temp dir
    status, _, body3 = http_request(f"{base_url}/media/{normal_id}/hls.m3u8?compatible=1&sid=safari1")
    assert status == 200
    assert "#EXTM3U" in body3.decode("utf-8")
    assert not session_dir.exists()

    status, _, _ = http_request(f"{base_url}/media/{hevc_id}/hls/{token1}/{seg1}")
    assert status == 404

    # Invalid token / traversal rejected
    status, _, _ = http_request(f"{base_url}/media/{normal_id}/hls/badtoken/seg00000.ts")
    assert status == 404
    status, _, _ = http_request(f"{base_url}/media/{normal_id}/hls/{token1}/../index.m3u8")
    assert status == 404


def test_stream_file_range_handling(playback_env):
    base_url, videos, _ = playback_env
    vid = videos["normal.mp4"]

    status, headers, data = http_request(f"{base_url}/media/{vid}", headers={"Range": "bytes=0-99"})
    assert status == 206
    assert len(data) == 100
    assert headers.get("Content-Range", "").startswith("bytes 0-99/")

    # Malformed / multi-range header falls back to 200 full content (not 416)
    status, headers, data = http_request(f"{base_url}/media/{vid}", headers={"Range": "bytes=0-10, 20-30"})
    assert status == 200
    assert len(data) > 100

    # Valid unsatisfiable range still returns 416
    status, headers, _ = http_request(f"{base_url}/media/{vid}", headers={"Range": "bytes=99999999-"})
    assert status == 416


def test_static_frontend_served(playback_env):
    base_url, _, _ = playback_env
    status, headers, body = http_request(f"{base_url}/")
    assert status == 200
    assert "text/html" in headers.get_content_type()
    assert b"app.js" in body

    status, headers, body = http_request(f"{base_url}/app.js")
    assert status == 200
    assert "text/javascript" in headers.get_content_type()
    assert b"useHlsCompatible" in body
    assert b"escalateCompatible" in body
