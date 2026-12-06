"""FFmpeg command building and execution utilities."""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Optional

from .constants import UHD_MAX_HEIGHT, UHD_MAX_WIDTH, XBOX_MAX_VIDEO_FPS
from .core.plex_activity import PlexStatusError, count_active_plex_playbacks
from .media import (
    XBOX_MAX_VIDEO_KBPS,
    XBOX_SDR_VBV_TAG,
    exceeds_uhd_resolution,
    exceeds_xbox_frame_rate,
    ffmpeg_path,
    ffprobe_path,
    fits_oriented_resolution,
    has_xbox_sdr_vbv_tag,
    is_high_bit_depth_sdr,
    parse_frame_rate,
    run_cmd,
    uses_xbox_hdr10_cap,
)
from .models import MediaInfo

# Encoding settings
CRF_QUALITY = 16
VAAPI_QP = 18
HEVC_PRESET = "slow"

# Audio downmix filter
DOWNMIX_FILTER = (
    "pan=stereo|FL=0.5*FC+0.707*FL+0.707*BL+0.5*LFE|FR=0.5*FC+0.707*FR+0.707*BR+0.5*LFE"
)
MONO_TO_STEREO_FILTER = "pan=stereo|c0=c0|c1=c0"
DV_TO_SDR_FILTER = (
    "zscale=transfer=linear:npl=100,"
    "tonemap=hable,"
    "zscale=transfer=bt709:primaries=bt709:matrix=bt709,"
    "format=yuv420p"
)


def mkvmerge_path() -> str:
    """Return the mkvmerge executable required for timestamp-safe Matroska remuxes."""
    path = shutil.which("mkvmerge")
    if not path:
        raise FileNotFoundError("mkvmerge not found; install MKVToolNix")
    return path


def _add_audio_options(cmd: list[str], info: MediaInfo) -> None:
    """Add per-track audio copy/recode options to an FFmpeg command."""
    for i, track in enumerate(info.audio_tracks):
        if track.needs_recode:
            cmd.extend([f"-c:a:{i}", "aac", f"-ac:a:{i}", "2", f"-b:a:{i}", "256k"])
            if track.channels > 2:
                cmd.extend([f"-filter:a:{i}", DOWNMIX_FILTER])
            elif track.channels == 1:
                cmd.extend([f"-filter:a:{i}", MONO_TO_STEREO_FILTER])
        else:
            cmd.extend([f"-c:a:{i}", "copy"])


def _xbox_video_filters(info: MediaInfo) -> list[str]:
    """Build filters that cap video at the Xbox 4K60 media-app envelope."""
    filters = []
    if exceeds_uhd_resolution(info):
        portrait = bool(
            info.video_width and info.video_height and info.video_height > info.video_width
        )
        max_width = UHD_MAX_HEIGHT if portrait else UHD_MAX_WIDTH
        max_height = UHD_MAX_WIDTH if portrait else UHD_MAX_HEIGHT
        filters.append(
            f"scale={max_width}:{max_height}:"
            "force_original_aspect_ratio=decrease:force_divisible_by=2"
        )
    if exceeds_xbox_frame_rate(info):
        filters.append(f"fps={XBOX_MAX_VIDEO_FPS:g}")
    return filters


def run_ffmpeg_command(
    cmd: list[str],
    pause_for_plex: bool = False,
    plex_poll_seconds: int = 30,
    logger=print,
) -> subprocess.CompletedProcess:
    """Run FFmpeg, pausing its process group during Plex video playback."""
    if not pause_for_plex:
        return subprocess.run(cmd, capture_output=True, text=True)

    with (
        tempfile.TemporaryFile(mode="w+") as stdout_file,
        tempfile.TemporaryFile(mode="w+") as stderr_file,
    ):
        process = subprocess.Popen(
            cmd,
            stdout=stdout_file,
            stderr=stderr_file,
            text=True,
            start_new_session=True,
        )
        paused = False
        try:
            while process.poll() is None:
                try:
                    active_playbacks = count_active_plex_playbacks()
                except PlexStatusError as e:
                    # Fail closed: stop disk-intensive work until process
                    # inspection succeeds again.
                    active_playbacks = 1
                    logger(f"Could not inspect Plex activity; pausing recode: {e}")

                if active_playbacks and not paused:
                    try:
                        os.killpg(process.pid, signal.SIGSTOP)
                        paused = True
                        logger(f"Paused recode for {active_playbacks} active Plex playback(s)")
                    except ProcessLookupError:
                        break
                elif not active_playbacks and paused:
                    try:
                        os.killpg(process.pid, signal.SIGCONT)
                        paused = False
                        logger("Resumed recode after Plex playback completed")
                    except ProcessLookupError:
                        break

                time.sleep(plex_poll_seconds)
        finally:
            if paused and process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass

        returncode = process.wait()
        stdout_file.seek(0)
        stderr_file.seek(0)
        return subprocess.CompletedProcess(
            cmd,
            returncode,
            stdout=stdout_file.read(),
            stderr=stderr_file.read(),
        )


def _hdr10_metadata(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Read coded color signaling and opening HDR10 static metadata."""
    result = run_cmd(
        [
            ffprobe_path(),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-read_intervals",
            "%+#48",
            "-show_streams",
            "-show_frames",
            "-show_entries",
            "stream=color_primaries,color_space:stream_side_data:frame_side_data",
            "-of",
            "json",
            str(path),
        ]
    )
    if result.returncode != 0:
        raise ValueError("Could not read HDR10 metadata")
    data = json.loads(result.stdout)
    stream: dict = next(iter(data.get("streams", [])), {})
    color = {key: stream[key] for key in ("color_primaries", "color_space") if key in stream}
    static = {}
    coords = (
        "green_x",
        "green_y",
        "blue_x",
        "blue_y",
        "red_x",
        "red_y",
        "white_point_x",
        "white_point_y",
    )
    seen = set()
    for unit in [*data.get("frames", []), stream]:
        for side in unit.get("side_data_list", []):
            if side.get("side_data_type") == "Mastering display metadata":
                seen.add("master-display")
                if "master-display" in static or not all(
                    key in side for key in (*coords, "max_luminance", "min_luminance")
                ):
                    continue
                xy = {key: round(Fraction(side[key]) * 50_000) for key in coords}
                maximum = round(Fraction(side["max_luminance"]) * 10_000)
                minimum = round(Fraction(side["min_luminance"]) * 10_000)
                display = (
                    "G({green_x},{green_y})B({blue_x},{blue_y})R({red_x},{red_y})"
                    "WP({white_point_x},{white_point_y})"
                ).format(**xy)
                static["master-display"] = f"{display}L({maximum},{minimum})"
            elif side.get("side_data_type") == "Content light level metadata":
                seen.add("max-cll")
                if "max-cll" not in static and "max_content" in side and "max_average" in side:
                    static["max-cll"] = f"{side['max_content']},{side['max_average']}"
    if seen - static.keys():
        raise ValueError("Incomplete HDR10 static metadata")
    return color, static


def build_ffmpeg_cmd(
    info: MediaInfo,
    output_path: Path,
    use_vaapi: bool = True,
) -> list[str]:
    """Build ffmpeg command for transcoding."""
    cmd = [ffmpeg_path()]
    is_dolby_vision = info.video_hdr_type == "dolby vision"
    cap_hdr10 = info.needs_video_recode and uses_xbox_hdr10_cap(info)
    cap_sdr = info.needs_video_recode and is_high_bit_depth_sdr(info)
    use_vaapi = use_vaapi and not (cap_hdr10 or cap_sdr)

    if info.needs_video_recode and use_vaapi and not is_dolby_vision:
        # Use GPU for both decode and encode to reduce CPU load
        cmd.extend(
            [
                "-hwaccel",
                "vaapi",
                "-hwaccel_output_format",
                "vaapi",
                "-vaapi_device",
                "/dev/dri/renderD128",
            ]
        )

    cmd.extend(["-i", str(info.path)])

    # Map video and ALL audio tracks (subtitles extracted separately)
    cmd.extend(["-map", "0:v:0", "-map", "0:a"])

    # Video handling
    if info.needs_video_recode:
        xbox_filters = _xbox_video_filters(info)
        if is_dolby_vision:
            cmd.extend(
                [
                    "-vf",
                    ",".join([DV_TO_SDR_FILTER, *xbox_filters]),
                    "-c:v",
                    "libx265",
                    "-crf",
                    str(CRF_QUALITY),
                    "-preset",
                    HEVC_PRESET,
                    "-pix_fmt",
                    "yuv420p",
                    "-color_primaries",
                    "bt709",
                    "-color_trc",
                    "bt709",
                    "-colorspace",
                    "bt709",
                    "-tag:v",
                    "hvc1",
                    "-x265-params",
                    "repeat-headers=1",
                ]
            )
        elif use_vaapi:
            cmd.extend(
                [
                    "-c:v",
                    "hevc_vaapi",
                    "-qp",
                    str(VAAPI_QP),
                    "-tag:v",
                    "hvc1",
                ]
            )
        else:
            if xbox_filters:
                cmd.extend(["-vf", ",".join(xbox_filters)])
            x265_params = ["hdr-opt=1", "repeat-headers=1"] if info.video_hdr else []
            cmd.extend(
                [
                    "-c:v",
                    "libx265",
                    "-crf",
                    str(CRF_QUALITY),
                    "-preset",
                    HEVC_PRESET,
                    "-tag:v",
                    "hvc1",
                ]
            )
            if info.video_bit_depth and info.video_bit_depth >= 10 and info.video_hdr:
                cmd.extend(["-pix_fmt", "yuv420p10le"])
                x265_params.append("profile=main10")
            elif cap_sdr and info.video_bit_depth == 10:
                cmd.extend(
                    [
                        "-pix_fmt",
                        "yuv420p10le",
                        "-profile:v",
                        "main10",
                        "-metadata:s:v:0",
                        f"{XBOX_SDR_VBV_TAG}={XBOX_MAX_VIDEO_KBPS}",
                    ]
                )
            elif info.video_bit_depth and info.video_bit_depth >= 10:
                cmd.extend(["-pix_fmt", "yuv420p"])
            if cap_hdr10:
                color, static = _hdr10_metadata(info.path)
                cmd.extend(["-profile:v", "main10", "-color_trc", "smpte2084"])
                for field, option in (
                    ("color_primaries", "-color_primaries"),
                    ("color_space", "-colorspace"),
                ):
                    if field in color:
                        cmd.extend([option, color[field]])
                x265_params.extend(f"{key}={value}" for key, value in static.items())
                x265_params.extend(
                    [
                        "hdr10=1",
                        "level-idc=5.1",
                        "high-tier=0",
                    ]
                )
            if cap_hdr10 or cap_sdr:
                x265_params.extend(
                    [
                        f"vbv-maxrate={XBOX_MAX_VIDEO_KBPS}",
                        f"vbv-bufsize={XBOX_MAX_VIDEO_KBPS}",
                    ]
                )
                for tag in info.video_stat_tags:
                    cmd.extend(["-metadata:s:v:0", f"{tag}="])
            if x265_params:
                cmd.extend(["-x265-params", ":".join(x265_params)])
    else:
        cmd.extend(["-c:v", "copy"])

    # Audio handling — per-track codec decisions
    _add_audio_options(cmd, info)

    # No embedded subtitles - they're extracted to sidecar files
    cmd.extend(["-sn"])

    # Increase muxing queue size for high-bitrate REMUXes
    cmd.extend(["-max_muxing_queue_size", "65536"])

    cmd.extend(["-y", str(output_path)])
    return cmd


def build_audio_ffmpeg_cmd(info: MediaInfo, output_path: Path) -> list[str]:
    """Build an audio-only FFmpeg command for a timestamp-safe mkvmerge pass."""
    cmd = [
        ffmpeg_path(),
        "-copyts",
        "-i",
        str(info.path),
        "-map",
        "0:a",
        "-vn",
        "-sn",
    ]
    _add_audio_options(cmd, info)
    cmd.extend(["-y", str(output_path)])
    return cmd


def build_mkvmerge_cmd(
    input_path: Path,
    output_path: Path,
    audio_path: Optional[Path] = None,
) -> list[str]:
    """Build a Matroska remux command that preserves source video timestamps."""
    cmd = [mkvmerge_path(), "--output", str(output_path), "--no-subtitles"]
    if audio_path:
        cmd.append("--no-audio")
    cmd.append(str(input_path))
    if audio_path:
        cmd.extend(
            [
                "--no-video",
                "--no-subtitles",
                "--no-chapters",
                "--no-attachments",
                "--no-global-tags",
                str(audio_path),
            ]
        )
    return cmd


def remux_with_mkvmerge(
    input_path: Path,
    output_path: Path,
    audio_path: Optional[Path] = None,
    pause_for_plex: bool = False,
    plex_poll_seconds: int = 30,
    logger=print,
) -> tuple[bool, str]:
    """Remux with MKVToolNix so Matroska video timestamps remain intact."""
    try:
        cmd = build_mkvmerge_cmd(input_path, output_path, audio_path)
    except FileNotFoundError as e:
        return False, str(e)

    try:
        proc = run_ffmpeg_command(
            cmd,
            pause_for_plex=pause_for_plex,
            plex_poll_seconds=plex_poll_seconds,
            logger=logger,
        )
    except OSError as e:
        output_path.unlink(missing_ok=True)
        return False, str(e)
    if proc.returncode == 0:
        return True, ""
    output_path.unlink(missing_ok=True)
    return False, proc.stderr or proc.stdout or "mkvmerge failed"


def recode_audio_with_mkvmerge(
    info: MediaInfo,
    output_path: Path,
    pause_for_plex: bool = False,
    plex_poll_seconds: int = 30,
) -> tuple[bool, str]:
    """Recode audio separately, then merge it with the untouched Matroska video."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{output_path.stem}.",
        suffix=".audio.mka",
        dir=output_path.parent,
    )
    os.close(fd)
    audio_path = Path(temp_name)
    try:
        try:
            proc = run_ffmpeg_command(
                build_audio_ffmpeg_cmd(info, audio_path),
                pause_for_plex=pause_for_plex,
                plex_poll_seconds=plex_poll_seconds,
            )
        except OSError as e:
            output_path.unlink(missing_ok=True)
            return False, str(e)
        if proc.returncode != 0:
            output_path.unlink(missing_ok=True)
            return False, proc.stderr or "FFmpeg audio recode failed"

        return remux_with_mkvmerge(
            info.path,
            output_path,
            audio_path=audio_path,
            pause_for_plex=pause_for_plex,
            plex_poll_seconds=plex_poll_seconds,
        )
    finally:
        audio_path.unlink(missing_ok=True)


def get_best_duration(path: Path) -> float:
    """Get the most accurate duration for a media file."""
    # Try video stream duration first (most reliable for content length)
    cmd = [
        ffprobe_path(),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=duration:stream_tags=DURATION",
        "-of",
        "json",
        str(path),
    ]
    res = run_cmd(cmd)
    try:
        data = json.loads(res.stdout)
        stream = data.get("streams", [{}])[0]
        # Try duration entry
        dur = stream.get("duration")
        if dur and dur != "N/A":
            return float(dur)
        # Try DURATION tag (common in MKV)
        dur_tag = stream.get("tags", {}).get("DURATION")
        if dur_tag:
            # Format: HH:MM:SS.mmm
            parts = dur_tag.split(".")
            t = datetime.strptime(parts[0], "%H:%M:%S")
            seconds: float = t.hour * 3600 + t.minute * 60 + t.second
            if len(parts) > 1:
                # Handle fractional seconds (e.g., .607000000)
                frac = parts[1]
                if len(frac) > 0:
                    seconds += float("0." + frac)
            return float(seconds)
    except (json.JSONDecodeError, ValueError, IndexError, KeyError):
        pass

    # Fallback to format duration
    cmd = [
        ffprobe_path(),
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    res = run_cmd(cmd)
    try:
        return float(json.loads(res.stdout).get("format", {}).get("duration", 0))
    except (json.JSONDecodeError, ValueError, TypeError):
        return 0.0


def validate_output(input_info: MediaInfo, output_path: Path) -> tuple[bool, str]:
    """Validate output file is complete."""
    if not output_path.exists():
        return False, "Output file does not exist"

    output_size = output_path.stat().st_size
    input_size = input_info.path.stat().st_size

    if output_size < input_size * 0.1:
        return False, f"Output too small: {output_size} vs {input_size}"

    # Duration check
    out_dur = get_best_duration(output_path)
    in_dur = get_best_duration(input_info.path)

    if in_dur > 0 and out_dur > 0:
        diff = abs(out_dur - in_dur) / in_dur
        if diff > 0.02:
            return False, f"Duration mismatch: {in_dur:.1f}s vs {out_dur:.1f}s"

    # Stream check
    result_streams = run_cmd(
        [
            ffprobe_path(),
            "-v",
            "error",
            "-show_entries",
            (
                "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,"
                "pix_fmt,profile,color_transfer,color_primaries,level"
                f":stream_tags={XBOX_SDR_VBV_TAG}"
            ),
            "-of",
            "json",
            str(output_path),
        ]
    )
    try:
        streams = json.loads(result_streams.stdout).get("streams", [])
        types = [s.get("codec_type") for s in streams]
        if "video" not in types:
            return False, "Output missing video stream"
        output_audio_count = types.count("audio")
        if output_audio_count != len(input_info.audio_tracks):
            return (
                False,
                f"Audio stream count mismatch: {len(input_info.audio_tracks)} vs "
                f"{output_audio_count}",
            )

        video = next(s for s in streams if s.get("codec_type") == "video")
        if input_info.needs_video_recode and video.get("codec_name") != "hevc":
            return False, f"Expected HEVC output, got {video.get('codec_name') or 'unknown'}"

        if input_info.needs_video_recode and uses_xbox_hdr10_cap(input_info):
            if (
                video.get("profile") != "Main 10"
                or video.get("color_transfer") != "smpte2084"
                or video.get("level") != 153
            ):
                return False, "Expected HEVC Main 10 Level 5.1 with HDR10/PQ signaling"
            try:
                source_color, source_static = _hdr10_metadata(input_info.path)
                output_color, output_static = _hdr10_metadata(output_path)
            except (ValueError, KeyError, TypeError, ZeroDivisionError):
                return False, "Could not verify HDR10 metadata retention"
            if source_color != output_color or any(
                output_static.get(key) != value for key, value in source_static.items()
            ):
                return False, "Output changed or lost HDR10 color or static metadata"

        if input_info.needs_video_recode and is_high_bit_depth_sdr(input_info):
            if input_info.video_bit_depth == 10:
                if (
                    video.get("pix_fmt") != "yuv420p10le"
                    or video.get("profile") != "Main 10"
                    or video.get("color_transfer") in {"smpte2084", "arib-std-b67"}
                    or video.get("color_primaries") == "bt2020"
                    or not has_xbox_sdr_vbv_tag(video)
                ):
                    return False, "Expected capped 10-bit SDR HEVC Main 10 output"
            elif video.get("pix_fmt") not in {"yuv420p", "yuvj420p"}:
                return False, "Expected 8-bit 4:2:0 video after SDR conversion"

        output_width = video.get("width")
        output_height = video.get("height")
        if input_info.video_width and input_info.video_height:
            if exceeds_uhd_resolution(input_info):
                if not fits_oriented_resolution(
                    output_width,
                    output_height,
                    UHD_MAX_WIDTH,
                    UHD_MAX_HEIGHT,
                ):
                    return False, f"Output still exceeds 4K: {output_width}x{output_height}"
            elif (output_width, output_height) != (
                input_info.video_width,
                input_info.video_height,
            ):
                return (
                    False,
                    f"Resolution changed: {input_info.video_width}x{input_info.video_height} "
                    f"-> {output_width}x{output_height}",
                )

        output_frame_rate = parse_frame_rate(video.get("avg_frame_rate")) or parse_frame_rate(
            video.get("r_frame_rate")
        )
        if input_info.video_frame_rate and output_frame_rate:
            expected_frame_rate = min(input_info.video_frame_rate, XBOX_MAX_VIDEO_FPS)
            if abs(output_frame_rate - expected_frame_rate) > 0.1:
                return (
                    False,
                    f"Frame rate mismatch: {input_info.video_frame_rate:.3f} -> "
                    f"{output_frame_rate:.3f}",
                )

        if (
            input_info.video_hdr
            and input_info.video_bit_depth
            and input_info.video_bit_depth >= 10
            and "10" not in (video.get("pix_fmt") or "")
        ):
            return False, f"HDR output lost 10-bit pixel format: {video.get('pix_fmt')}"
    except (json.JSONDecodeError, ValueError):
        return False, "Could not parse output stream metadata"

    timestamp_result = run_cmd(
        [
            ffprobe_path(),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-read_intervals",
            "%+10",
            "-show_packets",
            "-show_entries",
            "packet=pts,dts",
            "-of",
            "json",
            str(output_path),
        ]
    )
    if timestamp_result.returncode != 0:
        return False, "Could not probe output video timestamps"
    try:
        packets = json.loads(timestamp_result.stdout).get("packets", [])
        if not packets:
            return False, "Output has no opening video timestamp data"
        for field in ("pts", "dts"):
            timestamps = [
                int(packet[field]) for packet in packets if packet.get(field) not in (None, "N/A")
            ]
            if len(timestamps) < 2:
                return False, f"Output has insufficient video {field.upper()} timestamp data"
            duplicate_pts = field == "pts" and len(timestamps) != len(set(timestamps))
            non_monotonic_dts = field == "dts" and any(
                current <= previous for previous, current in zip(timestamps, timestamps[1:])
            )
            if duplicate_pts or non_monotonic_dts:
                return False, f"Non-monotonic opening video {field.upper()} timestamps"
    except (json.JSONDecodeError, TypeError, ValueError):
        return False, "Could not parse output video timestamps"

    return True, "OK"


def _is_vaapi_error(stderr: Optional[str]) -> bool:
    """Return True if ffmpeg stderr indicates a VAAPI setup/processing failure."""
    if not stderr:
        return False

    stderr_lower = stderr.lower()
    vaapi_errors = [
        "failed setup for format vaapi",
        "hwaccel initialisation returned error",
        "impossible to convert between the formats",
        "error reinitializing filters",
        "failed to inject frame into filter network",
        "failed to initialise vaapi connection",
        "failed to initialize vaapi connection",
        "device creation failed",
        "vaapi_device",
    ]

    return any(err in stderr_lower for err in vaapi_errors)


def run_ffmpeg_with_fallback(
    info: MediaInfo,
    output_path: Path,
    use_hardware: bool = True,
    pause_for_plex: bool = False,
    plex_poll_seconds: int = 30,
) -> tuple[bool, str]:
    """Run ffmpeg with VAAPI hardware acceleration, falling back to software if needed.

    Returns: (success, error_message)
    """
    from .media import can_use_vaapi

    if not info.needs_video_recode:
        return recode_audio_with_mkvmerge(
            info,
            output_path,
            pause_for_plex=pause_for_plex,
            plex_poll_seconds=plex_poll_seconds,
        )

    # First attempt: use VAAPI if eligible.
    # Dolby Vision sources are forced through software with explicit tonemapping
    # because generic HEVC transcodes can preserve broken HDR signaling that Plex
    # on Xbox renders with a magenta cast.
    use_vaapi = can_use_vaapi(info, use_hardware)

    if use_vaapi:
        print("  Attempting VAAPI hardware transcode...")
        cmd = build_ffmpeg_cmd(info, output_path, use_vaapi=True)
        proc = run_ffmpeg_command(
            cmd,
            pause_for_plex=pause_for_plex,
            plex_poll_seconds=plex_poll_seconds,
        )

        if proc.returncode == 0:
            return True, ""

        # Check if error is VAAPI-related (hwaccel/device init or processing failure)
        if _is_vaapi_error(proc.stderr):
            print("  VAAPI failed, falling back to software decode...")
            if output_path.exists():
                output_path.unlink()
        else:
            # Non-VAAPI error, don't retry
            return False, proc.stderr

    # Second attempt: software decode/encode (no hwaccel)
    print("  Using software transcode...")
    try:
        cmd = build_ffmpeg_cmd(info, output_path, use_vaapi=False)
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        return False, "Could not prepare HDR10 metadata for encoding"
    proc = run_ffmpeg_command(
        cmd,
        pause_for_plex=pause_for_plex,
        plex_poll_seconds=plex_poll_seconds,
    )

    if proc.returncode == 0:
        return True, ""
    else:
        return False, proc.stderr
