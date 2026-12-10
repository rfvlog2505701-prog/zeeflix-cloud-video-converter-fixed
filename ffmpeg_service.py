"""
ffmpeg_service.py - Local FFmpeg/FFprobe powered video inspection and conversion.

All conversion happens on the server using the locally installed FFmpeg
binary. No external conversion API, no cloud transcoding service, no
GPU/hardware requirement on the client.
"""
import asyncio
import json
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from config import settings

logger = logging.getLogger("zeeflix.ffmpeg")

FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE_BIN = shutil.which("ffprobe") or "ffprobe"


class ProbeError(Exception):
    pass


class ConversionError(Exception):
    pass


@dataclass
class StreamInfo:
    container: str
    duration_seconds: float
    has_video: bool
    has_audio: bool
    video_codec: Optional[str]
    audio_codec: Optional[str]
    width: Optional[int]
    height: Optional[int]
    rotation: int
    frame_rate: Optional[str]
    audio_stream_count: int
    raw: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Capability detection (run once at startup, cached).
# ---------------------------------------------------------------------------
_capabilities_cache: Optional[dict] = None


async def _run_capture(cmd: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


async def detect_capabilities() -> dict:
    """
    Query the actual installed FFmpeg build for which decoders/encoders are
    present. We never claim support for a codec we haven't verified.
    """
    global _capabilities_cache
    if _capabilities_cache is not None:
        return _capabilities_cache

    result = {"ffmpeg_available": False, "ffprobe_available": False,
              "decoders": [], "encoders": [], "version": None}

    try:
        rc, out, _ = await _run_capture([FFMPEG_BIN, "-version"])
        if rc == 0:
            result["ffmpeg_available"] = True
            result["version"] = out.splitlines()[0] if out else None
    except FileNotFoundError:
        logger.error("ffmpeg binary not found on PATH")

    try:
        rc, _, _ = await _run_capture([FFPROBE_BIN, "-version"])
        result["ffprobe_available"] = rc == 0
    except FileNotFoundError:
        logger.error("ffprobe binary not found on PATH")

    if result["ffmpeg_available"]:
        candidates_decode = ["h264", "hevc", "vp8", "vp9", "mpeg2video", "mpeg4",
                             "av1", "aac", "mp3", "opus", "vorbis", "flac", "ac3", "eac3"]
        candidates_encode = ["libx264", "aac"]

        rc, out, _ = await _run_capture([FFMPEG_BIN, "-hide_banner", "-decoders"])
        decoders_text = out
        result["decoders"] = [c for c in candidates_decode if c in decoders_text]

        rc, out, _ = await _run_capture([FFMPEG_BIN, "-hide_banner", "-encoders"])
        encoders_text = out
        result["encoders"] = [c for c in candidates_encode if c in encoders_text]

    _capabilities_cache = result
    return result


# ---------------------------------------------------------------------------
# Probing
# ---------------------------------------------------------------------------
async def probe_file(path: Path) -> StreamInfo:
    cmd = [
        FFPROBE_BIN, "-v", "error",
        "-print_format", "json",
        "-show_format", "-show_streams",
        str(path),
    ]
    rc, out, err = await _run_capture(cmd)
    if rc != 0 or not out.strip():
        raise ProbeError(f"Unable to inspect file (ffprobe failed): {err.strip()[:500]}")

    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise ProbeError(f"ffprobe returned invalid data: {exc}")

    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if video_stream is None and not audio_streams:
        raise ProbeError("No video or audio streams detected — file may be corrupted or unsupported")

    rotation = 0
    if video_stream:
        tags = video_stream.get("tags", {}) or {}
        try:
            rotation = int(tags.get("rotate", 0))
        except (TypeError, ValueError):
            rotation = 0
        # Newer ffprobe exposes rotation via side_data_list
        for sd in video_stream.get("side_data_list", []) or []:
            if "rotation" in sd:
                try:
                    rotation = int(sd["rotation"])
                except (TypeError, ValueError):
                    pass

    try:
        duration = float(fmt.get("duration", 0) or (video_stream or {}).get("duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0.0

    return StreamInfo(
        container=fmt.get("format_name", "unknown"),
        duration_seconds=duration,
        has_video=video_stream is not None,
        has_audio=len(audio_streams) > 0,
        video_codec=video_stream.get("codec_name") if video_stream else None,
        audio_codec=audio_streams[0].get("codec_name") if audio_streams else None,
        width=video_stream.get("width") if video_stream else None,
        height=video_stream.get("height") if video_stream else None,
        rotation=rotation,
        frame_rate=(video_stream or {}).get("r_frame_rate"),
        audio_stream_count=len(audio_streams),
        raw=data,
    )


def select_resolution_ladder(source_height: Optional[int]) -> list[dict]:
    """
    Picks which renditions to generate from the resolution ladder, never
    upscaling past the source. Always includes at least the lowest rung so
    a tiny/low-res source still gets one usable output. Ordered low -> high
    so the smallest, fastest rendition's link is available first.
    """
    ladder = settings.RESOLUTION_LADDER
    if not source_height:
        return [ladder[0]]
    selected = [r for r in ladder if r["height"] <= source_height]
    if not selected:
        selected = [ladder[0]]
    return selected


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------
def _even(dim: Optional[int]) -> Optional[int]:
    """libx264 with yuv420p requires even width/height."""
    if dim is None:
        return None
    return dim if dim % 2 == 0 else dim - 1


def _escape_drawtext(text: str) -> str:
    """Escape characters that are special to FFmpeg's drawtext filter syntax."""
    return (
        text.replace("\\", "\\\\\\\\")
        .replace(":", "\\:")
        .replace("'", "\u2019")  # swap plain apostrophes for a safe glyph
    )


def build_watermark_filter(position: str, text: str, font_size: int = 28) -> str:
    """
    Builds a drawtext filter string that burns an animated text watermark
    into a corner of the video:
      - Fades in over the first 1.5s.
      - Then settles into a slow, subtle opacity "breathing" pulse for the
        rest of the clip (gentle, not distracting).
      - Sits on a semi-transparent rounded box for readability on any
        background.
    """
    margin = 28
    pos_map = {
        "top_left": ("x=%d" % margin, "y=%d" % margin),
        "top_right": ("x=main_w-text_w-%d" % margin, "y=%d" % margin),
        "bottom_left": ("x=%d" % margin, "y=main_h-text_h-%d" % margin),
        "bottom_right": ("x=main_w-text_w-%d" % margin, "y=main_h-text_h-%d" % margin),
    }
    x_expr, y_expr = pos_map.get(position, pos_map["bottom_right"])

    # Opacity animation: 0 -> 1 over 1.5s, then a gentle sine "breathing"
    # pulse between ~0.75 and ~0.95 opacity for the remainder of the video.
    alpha_expr = (
        "if(lt(t,1.5),t/1.5,0.85+0.10*sin(2*PI*(t-1.5)/4))"
    )

    safe_text = _escape_drawtext(text)
    font_option = f"fontfile='{settings.WATERMARK_FONT_FILE}':" if settings.WATERMARK_FONT_FILE else ""

    return (
        f"drawtext={font_option}text='{safe_text}':"
        f"fontsize={font_size}:fontcolor=white:"
        f"alpha='{alpha_expr}':"
        f"box=1:boxcolor=black@0.35:boxborderw=12:"
        f"{x_expr}:{y_expr}"
    )


def build_ffmpeg_command(
    input_path: Path,
    output_path: Path,
    info: StreamInfo,
    quality_profile: str = "balanced",
    video_codec: str = "h264",
    audio_codec: str = "aac",
    watermark_enabled: Optional[bool] = None,
    watermark_position: Optional[str] = None,
    target_height: Optional[int] = None,
    preset_override: Optional[str] = None,
    crf_offset: int = 0,
) -> list[str]:
    """
    target_height: if set, scales the output to this height (never upscales
    past the source), preserving aspect ratio — used for multi-resolution
    renditions. preset_override / crf_offset let the resolution ladder use
    faster presets for smaller renditions without touching the base profile.
    """
    profile = settings.QUALITY_PROFILES.get(quality_profile, settings.QUALITY_PROFILES["balanced"])
    crf = max(0, profile["crf"] + crf_offset)
    preset = preset_override or profile["preset"]
    audio_kbps = profile["audio_bitrate_kbps"]

    cmd = [FFMPEG_BIN, "-y", "-i", str(input_path)]

    use_watermark = settings.WATERMARK_ENABLED_DEFAULT if watermark_enabled is None else watermark_enabled
    position = watermark_position or settings.WATERMARK_POSITION_DEFAULT

    vf_filters = []
    if info.width and info.height:
        w, h = info.width, info.height
        if target_height and target_height < h:
            # Scale down to target height, width computed to preserve aspect
            # ratio and kept even (required by yuv420p/libx264).
            vf_filters.append(f"scale=-2:{target_height}")
        else:
            w2, h2 = _even(w), _even(h)
            if (w2, h2) != (w, h):
                vf_filters.append(f"scale={w2}:{h2}")

    if use_watermark and info.has_video:
        vf_filters.append(build_watermark_filter(position, settings.WATERMARK_TEXT))

    if vf_filters:
        cmd += ["-vf", ",".join(vf_filters)]

    if info.has_video:
        cmd += [
            "-c:v", "libx264" if video_codec == "h264" else video_codec,
            "-preset", preset,
            "-crf", str(crf),
            "-pix_fmt", settings.DEFAULT_PIXEL_FORMAT,
            "-threads", str(settings.FFMPEG_THREADS),
        ]
    else:
        cmd += ["-vn"]

    if info.has_audio:
        cmd += [
            "-c:a", "aac" if audio_codec == "aac" else audio_codec,
            "-b:a", f"{audio_kbps}k",
            "-ar", str(settings.DEFAULT_AUDIO_SAMPLE_RATE),
        ]
    else:
        cmd += ["-an"]

    # Never include subtitle streams in output.
    cmd += ["-sn", "-map_metadata", "-1"]

    # Only map the first video + first audio stream explicitly if present,
    # to safely ignore extra audio/subtitle streams.
    maps = []
    if info.has_video:
        maps += ["-map", "0:v:0"]
    if info.has_audio:
        maps += ["-map", "0:a:0?"]
    cmd += maps

    cmd += [
        "-movflags", "+faststart",
        "-f", "mp4",
        "-progress", "pipe:1",
        "-nostats",
        str(output_path),
    ]
    return cmd


async def convert_video(
    input_path: Path,
    output_path: Path,
    info: StreamInfo,
    quality_profile: str = "balanced",
    video_codec: str = "h264",
    audio_codec: str = "aac",
    watermark_enabled: Optional[bool] = None,
    watermark_position: Optional[str] = None,
    target_height: Optional[int] = None,
    preset_override: Optional[str] = None,
    crf_offset: int = 0,
    on_progress: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> Path:
    """
    Runs FFmpeg, parsing its machine-readable `-progress pipe:1` stream to
    report real percentage progress (never fabricated).
    """
    cmd = build_ffmpeg_command(
        input_path, output_path, info, quality_profile, video_codec, audio_codec,
        watermark_enabled=watermark_enabled, watermark_position=watermark_position,
        target_height=target_height, preset_override=preset_override, crf_offset=crf_offset,
    )
    logger.info("Running ffmpeg: %s", " ".join(cmd))

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    duration = info.duration_seconds or 0.0
    stderr_tail = []

    async def read_progress():
        assert proc.stdout is not None
        current_out_time = 0.0
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode(errors="replace").strip()
            if text.startswith("out_time_ms="):
                try:
                    current_out_time = int(text.split("=", 1)[1]) / 1_000_000.0
                except ValueError:
                    continue
                if duration > 0 and on_progress:
                    pct = min(99.0, max(0.0, (current_out_time / duration) * 100.0))
                    on_progress(pct, "video_encoding")
            elif text.startswith("progress=") and text.endswith("end"):
                if on_progress:
                    on_progress(99.0, "video_encoding")

    async def read_stderr():
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            stderr_tail.append(line.decode(errors="replace"))
            if len(stderr_tail) > 200:
                stderr_tail.pop(0)

    async def watch_cancel():
        if cancel_event is None:
            return
        await cancel_event.wait()
        if proc.returncode is None:
            proc.terminate()

    tasks = [asyncio.create_task(read_progress()), asyncio.create_task(read_stderr())]
    cancel_task = asyncio.create_task(watch_cancel()) if cancel_event else None

    await proc.wait()
    for t in tasks:
        await t
    if cancel_task:
        cancel_task.cancel()

    if cancel_event and cancel_event.is_set():
        raise ConversionError("Job was cancelled")

    if proc.returncode != 0:
        tail = "".join(stderr_tail)[-2000:]
        raise ConversionError(f"FFmpeg exited with code {proc.returncode}: {tail}")

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise ConversionError("FFmpeg reported success but produced no output file")

    # Final verification pass with ffprobe.
    try:
        await probe_file(output_path)
    except ProbeError as exc:
        raise ConversionError(f"Output file failed verification: {exc}")

    if on_progress:
        on_progress(100.0, "completed")

    return output_path


async def build_hls_segments(
    mp4_path: Path,
    output_dir: Path,
    target_segment_mb: int,
) -> list[Path]:
    """
    Splits a finished MP4 into playable HLS (.ts) segments + .m3u8 playlist
    without re-encoding (stream copy), so segments stay well under the
    DropLink per-file upload target.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    playlist_path = output_dir / "playlist.m3u8"

    # Estimate segment duration from target size vs overall bitrate.
    probe = await probe_file(mp4_path)
    size_bytes = mp4_path.stat().st_size
    duration = max(probe.duration_seconds, 1.0)
    bitrate_bps = (size_bytes * 8) / duration
    target_bytes = target_segment_mb * 1024 * 1024
    seg_seconds = max(5, int((target_bytes * 8) / max(bitrate_bps, 1)))

    cmd = [
        FFMPEG_BIN, "-y", "-i", str(mp4_path),
        "-c", "copy",
        "-start_number", "0",
        "-hls_time", str(seg_seconds),
        "-hls_list_size", "0",
        "-hls_segment_type", "mpegts",
        "-hls_segment_filename", str(output_dir / "segment_%05d.ts"),
        "-f", "hls",
        str(playlist_path),
    ]
    rc, out, err = await _run_capture(cmd)
    if rc != 0:
        raise ConversionError(f"HLS packaging failed: {err[-1000:]}")

    segments = sorted(output_dir.glob("segment_*.ts"))
    if not segments:
        raise ConversionError("HLS packaging produced no segments")
    return segments + [playlist_path]
