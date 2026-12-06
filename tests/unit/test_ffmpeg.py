"""Tests for ffmpeg command generation."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from xbox_media_utils.ffmpeg import (
    _hdr10_metadata,
    _is_vaapi_error,
    build_audio_ffmpeg_cmd,
    build_ffmpeg_cmd,
    build_mkvmerge_cmd,
    recode_audio_with_mkvmerge,
    run_ffmpeg_command,
    run_ffmpeg_with_fallback,
    validate_output,
)
from xbox_media_utils.media import can_use_vaapi
from xbox_media_utils.models import AudioTrack, MediaInfo


@pytest.fixture(autouse=True)
def stub_static_ffmpeg(monkeypatch):
    monkeypatch.setattr("xbox_media_utils.ffmpeg.ffmpeg_path", lambda: "ffmpeg")


def test_hdr10_metadata_prefers_complete_frame_record(monkeypatch):
    kind = "Mastering display metadata"
    partial = {"side_data_type": kind, "max_luminance": "1000/1"}
    complete = {
        **partial,
        "min_luminance": "1/200",
        **{
            f"{point}_{axis}": "1/2"
            for point in ("green", "blue", "red", "white_point")
            for axis in "xy"
        },
    }
    data = {
        "streams": [{"side_data_list": [partial]}],
        "frames": [{"side_data_list": [complete]}],
    }
    monkeypatch.setattr("xbox_media_utils.ffmpeg.ffprobe_path", lambda: "ffprobe")
    monkeypatch.setattr(
        "xbox_media_utils.ffmpeg.run_cmd",
        lambda cmd: subprocess.CompletedProcess(cmd, 0, json.dumps(data), ""),
    )

    assert _hdr10_metadata(Path("movie.mkv"))[1]["master-display"].endswith("L(10000000,50)")
    data["frames"] = []
    with pytest.raises(ValueError, match="Incomplete HDR10 static metadata"):
        _hdr10_metadata(Path("movie.mkv"))


def test_build_ffmpeg_cmd_caps_uhd_hdr10_while_preserving_main10(monkeypatch):
    monkeypatch.setattr(
        "xbox_media_utils.ffmpeg._hdr10_metadata",
        lambda path: ({"color_primaries": "bt2020"}, {"max-cll": "596,160"}),
    )
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="hevc",
        video_profile="main 10",
        video_width=3840,
        video_height=2160,
        video_bit_depth=10,
        video_hdr=True,
        video_hdr_type="hdr10",
        needs_video_recode=True,
        video_bitrate_bps=48_000_000,
        video_stat_tags=("BPS-eng", "NUMBER_OF_BYTES"),
    )

    cmd = build_ffmpeg_cmd(info, Path("output.mkv"), use_vaapi=True)

    assert "-hwaccel" not in cmd
    assert cmd[cmd.index("-c:v") + 1] == "libx265"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    assert cmd[cmd.index("-profile:v") + 1] == "main10"
    params = cmd[cmd.index("-x265-params") + 1].split(":")
    expected = {"hdr10=1", "level-idc=5.1", "high-tier=0", "vbv-maxrate=40000", "vbv-bufsize=40000"}
    assert set(params) >= expected
    assert "max-cll=596,160" in params
    assert "bt2020" in cmd
    for rate in (40_000_000, 39_999_999, None):
        info.video_bitrate_bps = rate
        other_recode = build_ffmpeg_cmd(info, Path("output.mkv"), use_vaapi=False)
        assert "vbv-maxrate=" not in " ".join(other_recode)
    assert "BPS-eng=" in cmd
    assert "NUMBER_OF_BYTES=" in cmd


def test_build_ffmpeg_cmd_uses_mono_duplication_filter_for_mono_recode():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="h264",
        audio_tracks=[AudioTrack(index=1, codec="aac", channels=1, needs_recode=True)],
    )

    cmd = build_ffmpeg_cmd(info, Path("movie.xbox.mkv"), use_vaapi=False)

    assert "-c:a:0" in cmd
    assert "aac" in cmd
    assert "-filter:a:0" in cmd
    assert "pan=stereo|c0=c0|c1=c0" in cmd


def test_build_ffmpeg_cmd_uses_downmix_filter_for_multichannel_audio():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="h264",
        audio_tracks=[AudioTrack(index=1, codec="dts", channels=6, needs_recode=True)],
    )

    cmd = build_ffmpeg_cmd(info, Path("movie.xbox.mkv"), use_vaapi=False)

    assert "-filter:a:0" in cmd
    assert any("pan=stereo|FL=" in part for part in cmd)


def test_build_ffmpeg_cmd_recodes_incompatible_stereo_audio_without_pan_filter():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="h264",
        audio_tracks=[AudioTrack(index=1, codec="opus", channels=2, needs_recode=True)],
    )

    cmd = build_ffmpeg_cmd(info, Path("movie.xbox.mkv"), use_vaapi=False)

    assert "-c:a:0" in cmd
    assert "aac" in cmd
    assert "-filter:a:0" not in cmd


def test_build_audio_ffmpeg_cmd_excludes_video_when_recoding_audio():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="hevc",
        audio_tracks=[AudioTrack(index=1, codec="eac3", channels=6, needs_recode=True)],
    )

    cmd = build_audio_ffmpeg_cmd(info, Path("movie.audio.mka"))

    assert "-copyts" in cmd
    assert cmd.index("-copyts") < cmd.index("-i")
    assert cmd[cmd.index("-map") + 1] == "0:a"
    assert "-vn" in cmd
    assert "aac" in cmd
    assert "pan=stereo" in cmd[cmd.index("-filter:a:0") + 1]


def test_build_mkvmerge_cmd_takes_video_from_source_and_audio_from_temp(monkeypatch):
    monkeypatch.setattr("xbox_media_utils.ffmpeg.mkvmerge_path", lambda: "mkvmerge")

    cmd = build_mkvmerge_cmd(
        Path("movie.mkv"),
        Path("movie.xbox.mkv"),
        Path("movie.audio.mka"),
    )

    assert cmd[:3] == ["mkvmerge", "--output", "movie.xbox.mkv"]
    assert cmd.index("--no-audio") < cmd.index("movie.mkv")
    assert cmd.index("--no-video") < cmd.index("movie.audio.mka")
    assert "--no-subtitles" in cmd


def test_recode_audio_with_mkvmerge_cleans_up_temporary_audio(monkeypatch, tmp_path):
    source = tmp_path / "movie.mkv"
    output = tmp_path / "movie.xbox.mkv"
    source.write_text("source")
    info = MediaInfo(
        path=source,
        video_codec="hevc",
        audio_tracks=[AudioTrack(index=1, codec="eac3", channels=6, needs_recode=True)],
    )
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        Path(cmd[-1]).write_text("audio")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_remux(input_path, output_path, audio_path=None, **kwargs):
        assert input_path == source
        assert audio_path is not None and audio_path.exists()
        output_path.write_text("merged")
        return True, ""

    monkeypatch.setattr("xbox_media_utils.ffmpeg.run_ffmpeg_command", fake_run)
    monkeypatch.setattr("xbox_media_utils.ffmpeg.remux_with_mkvmerge", fake_remux)

    assert recode_audio_with_mkvmerge(info, output) == (True, "")
    assert len(calls) == 1
    assert list(tmp_path.glob("*.audio.mka")) == []


def test_build_ffmpeg_cmd_tonemaps_dolby_vision_to_sdr_bt709():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="hevc",
        video_hdr=True,
        video_hdr_type="dolby vision",
        needs_video_recode=True,
        dovi_profile=5,
    )

    cmd = build_ffmpeg_cmd(info, Path("movie.xbox.mkv"), use_vaapi=True)

    assert "-hwaccel" not in cmd
    assert "-vf" in cmd
    vf = cmd[cmd.index("-vf") + 1]
    assert "tonemap=hable" in vf
    assert "zscale=transfer=bt709:primaries=bt709:matrix=bt709" in vf
    assert "format=yuv420p" in vf
    assert "libx265" in cmd
    assert "-pix_fmt" in cmd
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"
    assert cmd[cmd.index("-color_primaries") + 1] == "bt709"
    assert cmd[cmd.index("-color_trc") + 1] == "bt709"
    assert cmd[cmd.index("-colorspace") + 1] == "bt709"


@pytest.mark.parametrize("video_bitrate_bps", [None, 24_000_000, 48_000_000])
def test_build_ffmpeg_cmd_caps_10bit_sdr_hevc_while_retaining_10bit(video_bitrate_bps):
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="hevc",
        video_bit_depth=10,
        video_hdr=False,
        needs_video_recode=True,
        video_bitrate_bps=video_bitrate_bps,
        video_stat_tags=("BPS-eng",),
    )

    cmd = build_ffmpeg_cmd(info, Path("movie.xbox.mkv"), use_vaapi=True)

    assert "-hwaccel" not in cmd
    assert cmd[cmd.index("-c:v") + 1] == "libx265"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    assert cmd[cmd.index("-profile:v") + 1] == "main10"
    assert "XBOX_SDR_VBV_KBPS=40000" in cmd
    assert cmd[cmd.index("-x265-params") + 1].split(":") == [
        "vbv-maxrate=40000",
        "vbv-bufsize=40000",
    ]
    assert "BPS-eng=" in cmd
    assert "smpte2084" not in cmd


def test_build_ffmpeg_cmd_keeps_10bit_for_hdr_hevc_recode():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="hevc",
        video_bit_depth=10,
        video_hdr=True,
        needs_video_recode=True,
    )

    cmd = build_ffmpeg_cmd(info, Path("movie.xbox.mkv"), use_vaapi=False)

    assert "libx265" in cmd
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    assert "profile=main10" in cmd[cmd.index("-x265-params") + 1]


def test_build_ffmpeg_cmd_preserves_2160p24_h264_geometry_on_vaapi_recode():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="h264",
        video_profile="high",
        video_bit_depth=8,
        video_width=3840,
        video_height=2160,
        video_frame_rate=23.976,
        needs_video_recode=True,
    )

    cmd = build_ffmpeg_cmd(info, Path("movie.xbox.mkv"), use_vaapi=True)

    assert "hevc_vaapi" in cmd
    assert "-vf" not in cmd


def test_build_ffmpeg_cmd_downscales_and_caps_frame_rate_only_above_4k60():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="hevc",
        video_profile="main",
        video_bit_depth=8,
        video_width=7680,
        video_height=4320,
        video_frame_rate=120.0,
        needs_video_recode=True,
    )

    cmd = build_ffmpeg_cmd(info, Path("movie.xbox.mkv"), use_vaapi=False)

    vf = cmd[cmd.index("-vf") + 1]
    assert "scale=3840:2160" in vf
    assert "force_original_aspect_ratio=decrease" in vf
    assert "fps=60" in vf


def test_can_use_vaapi_returns_false_when_video_needs_dimension_filter():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="hevc",
        video_bit_depth=8,
        video_width=7680,
        video_height=4320,
        video_frame_rate=24.0,
        needs_video_recode=True,
    )

    assert can_use_vaapi(info) is False


@pytest.mark.parametrize(
    ("input_bit_depth", "output_pix_fmt", "transfer", "tags", "ok"),
    [
        (8, "yuv420p", "bt709", {}, True),
        (12, "yuvj420p", "bt709", {}, True),
        (12, "yuv420p10le", "bt709", {}, False),
        (10, "yuv420p", "bt709", {"XBOX_SDR_VBV_KBPS": "40000"}, False),
        (10, "yuv420p10le", "bt709", {"XBOX_SDR_VBV_KBPS": "40000"}, True),
        (10, "yuv420p10le", "smpte2084", {"XBOX_SDR_VBV_KBPS": "40000"}, False),
        (10, "yuv420p10le", "bt709", {}, False),
    ],
)
def test_validate_output_checks_sdr_recode_bit_depth(
    tmp_path, monkeypatch, input_bit_depth, output_pix_fmt, transfer, tags, ok
):
    source = tmp_path / "movie.mkv"
    output = tmp_path / "movie.xbox.mkv"
    source.write_bytes(b"x" * 100)
    output.write_bytes(b"x" * 50)
    info = MediaInfo(
        path=source,
        video_codec="h264",
        video_bit_depth=input_bit_depth,
        video_width=3840,
        video_height=2160,
        video_frame_rate=23.976,
        needs_video_recode=True,
    )
    stream_data = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 3840,
                "height": 2160,
                "avg_frame_rate": "24000/1001",
                "pix_fmt": output_pix_fmt,
                "profile": "Main 10" if output_pix_fmt == "yuv420p10le" else "Main",
                "color_transfer": transfer,
                "tags": tags,
            }
        ]
    }
    monkeypatch.setattr("xbox_media_utils.ffmpeg.get_best_duration", lambda path: 60.0)
    monkeypatch.setattr("xbox_media_utils.ffmpeg.ffprobe_path", lambda: "ffprobe")

    def fake_run(cmd):
        data = (
            {"packets": [{"pts": 0, "dts": 0}, {"pts": 1, "dts": 1}]}
            if "-show_packets" in cmd
            else stream_data
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data), stderr="")

    monkeypatch.setattr("xbox_media_utils.ffmpeg.run_cmd", fake_run)

    assert validate_output(info, output)[0] is ok


def test_validate_output_rejects_unrequested_resolution_loss(tmp_path, monkeypatch):
    source = tmp_path / "movie.mkv"
    output = tmp_path / "movie.xbox.mkv"
    source.write_bytes(b"x" * 100)
    output.write_bytes(b"x" * 50)
    info = MediaInfo(
        path=source,
        video_codec="h264",
        video_width=3840,
        video_height=2160,
        video_frame_rate=24.0,
        needs_video_recode=True,
    )
    stream_data = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 1920,
                "height": 1080,
                "avg_frame_rate": "24/1",
                "pix_fmt": "yuv420p",
            }
        ]
    }
    monkeypatch.setattr("xbox_media_utils.ffmpeg.get_best_duration", lambda path: 60.0)
    monkeypatch.setattr("xbox_media_utils.ffmpeg.ffprobe_path", lambda: "ffprobe")
    monkeypatch.setattr(
        "xbox_media_utils.ffmpeg.run_cmd",
        lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(stream_data), stderr=""),
    )

    valid, message = validate_output(info, output)

    assert valid is False
    assert message == "Resolution changed: 3840x2160 -> 1920x1080"


def test_validate_output_rejects_duplicate_opening_video_timestamps(tmp_path, monkeypatch):
    source = tmp_path / "movie.mkv"
    output = tmp_path / "movie.xbox.mkv"
    source.write_bytes(b"x" * 100)
    output.write_bytes(b"x" * 50)
    info = MediaInfo(
        path=source,
        video_codec="hevc",
        video_width=3840,
        video_height=2160,
        video_frame_rate=24.0,
    )
    stream_data = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 3840,
                "height": 2160,
                "avg_frame_rate": "24/1",
                "pix_fmt": "yuv420p10le",
            }
        ]
    }
    packet_data = {
        "packets": [
            {"pts": 0, "dts": 0},
            {"pts": 167},
            {"pts": 83},
            {"pts": 83},
            {"pts": 125},
            {"pts": 333, "dts": 83},
            {"pts": 250, "dts": 83},
        ]
    }

    def fake_run(cmd):
        data = packet_data if "-show_packets" in cmd else stream_data
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data), stderr="")

    monkeypatch.setattr("xbox_media_utils.ffmpeg.get_best_duration", lambda path: 60.0)
    monkeypatch.setattr("xbox_media_utils.ffmpeg.ffprobe_path", lambda: "ffprobe")
    monkeypatch.setattr("xbox_media_utils.ffmpeg.run_cmd", fake_run)

    assert validate_output(info, output) == (
        False,
        "Non-monotonic opening video PTS timestamps",
    )


def test_validate_output_rejects_non_monotonic_opening_video_dts(tmp_path, monkeypatch):
    source = tmp_path / "movie.mkv"
    output = tmp_path / "movie.xbox.mkv"
    source.write_bytes(b"x" * 100)
    output.write_bytes(b"x" * 50)
    info = MediaInfo(path=source, video_codec="hevc")
    stream_data = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "avg_frame_rate": "24/1",
                "pix_fmt": "yuv420p10le",
            }
        ]
    }
    packet_data = {
        "packets": [
            {"pts": 0, "dts": 0},
            {"pts": 167},
            {"pts": 83},
            {"pts": 42},
            {"pts": 125},
            {"pts": 333, "dts": 83},
            {"pts": 250, "dts": 83},
        ]
    }

    def fake_run(cmd):
        data = packet_data if "-show_packets" in cmd else stream_data
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data), stderr="")

    monkeypatch.setattr("xbox_media_utils.ffmpeg.get_best_duration", lambda path: 60.0)
    monkeypatch.setattr("xbox_media_utils.ffmpeg.ffprobe_path", lambda: "ffprobe")
    monkeypatch.setattr("xbox_media_utils.ffmpeg.run_cmd", fake_run)

    assert validate_output(info, output) == (
        False,
        "Non-monotonic opening video DTS timestamps",
    )


def test_can_use_vaapi_returns_false_for_dolby_vision_recode():
    info = MediaInfo(
        path=Path("movie.mkv"),
        video_codec="hevc",
        video_hdr=True,
        video_hdr_type="dolby vision",
        needs_video_recode=True,
        dovi_profile=5,
    )

    assert can_use_vaapi(info) is False


def test_vaapi_device_initialization_error_is_fallback_eligible():
    stderr = """
    [VAAPI @ 0x562663f611c0] Failed to initialise VAAPI connection: -1 (unknown libva error).
    Device creation failed: -5.
    Failed to set value '/dev/dri/renderD128' for option 'vaapi_device': Input/output error
    Error parsing global options: Input/output error
    """

    assert _is_vaapi_error(stderr) is True


def test_run_ffmpeg_with_fallback_retries_vaapi_device_init_failure(monkeypatch, tmp_path):
    info = MediaInfo(
        path=Path("episode.mkv"),
        video_codec="vc1",
        video_bit_depth=8,
        needs_video_recode=True,
        audio_tracks=[AudioTrack(index=1, codec="ac3", channels=6, needs_recode=True)],
    )
    output = tmp_path / "episode.mkv"
    calls = []

    def fake_run(cmd, capture_output, text):
        calls.append(cmd)
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                cmd,
                1,
                stderr="Failed to set value '/dev/dri/renderD128' for option 'vaapi_device'",
            )
        return subprocess.CompletedProcess(cmd, 0, stderr="")

    monkeypatch.setattr("xbox_media_utils.ffmpeg.subprocess.run", fake_run)

    success, error = run_ffmpeg_with_fallback(info, output, use_hardware=True)

    assert success is True
    assert error == ""
    assert len(calls) == 2
    assert "hevc_vaapi" in calls[0]
    assert "libx265" in calls[1]


def test_run_ffmpeg_command_pauses_and_resumes_for_plex_playback(monkeypatch):
    readings = iter([1, 0, 0])
    monkeypatch.setattr(
        "xbox_media_utils.ffmpeg.count_active_plex_playbacks",
        lambda: next(readings, 0),
    )
    messages = []

    result = run_ffmpeg_command(
        [sys.executable, "-c", "import time; time.sleep(0.2); print('done')"],
        pause_for_plex=True,
        plex_poll_seconds=0.01,
        logger=messages.append,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "done"
    assert any("Paused recode" in message for message in messages)
    assert any("Resumed recode" in message for message in messages)
