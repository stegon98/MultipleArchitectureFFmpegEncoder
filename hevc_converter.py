#!/usr/bin/env python3
"""
HEVC hardware video converter (H.264 -> H.265/HEVC).

Features:
- CLI and GUI (Tkinter)
- Hardware-only encoding (NVENC, AMF, VideoToolbox)
- Resolution-aware tuning (360p..2160p+)
- Target video bitrate ratio (default 50% of source video bitrate)
- MP4 output with hvc1 tag always
"""

from __future__ import annotations

import argparse
import json
import os
import platform as py_platform
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable


VIDEO_EXTENSIONS = {
    ".mp4",
    ".mkv",
    ".avi",
    ".mov",
    ".m4v",
    ".ts",
    ".m2ts",
    ".wmv",
    ".flv",
    ".webm",
}

ENCODER_BY_PLATFORM = {
    "nvidia": "hevc_nvenc",
    "amd": "hevc_amf",
    "apple": "hevc_videotoolbox",
}

QUALITY_LEVELS = ("archive", "quality_plus", "quality", "balanced", "compact")
SUBTITLE_MODES = ("none", "copy", "mov_text")
SCORE_MODES = ("none", "ssim", "psnr", "vmaf", "all")


@dataclass
class VideoInfo:
    path: Path
    codec_name: str
    width: int
    height: int
    fps: float
    duration: float
    video_bitrate: int
    audio_bitrate: int
    bit_depth: int


class ConverterError(RuntimeError):
    pass


def run_command(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise ConverterError(
            f"Command failed ({proc.returncode}): {' '.join(shlex.quote(c) for c in cmd)}\n"
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def ffmpeg_exists(ffmpeg_bin: str) -> bool:
    try:
        run_command([ffmpeg_bin, "-version"], check=True)
        return True
    except Exception:
        return False


def ffprobe_json(ffprobe_bin: str, file_path: Path) -> dict:
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(file_path),
    ]
    proc = run_command(cmd, check=True)
    return json.loads(proc.stdout or "{}")


def _to_float(value: str | None, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _to_int(value: str | None, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _fps_from_fraction(value: str | None) -> float:
    if not value or value == "0/0":
        return 0.0
    if "/" in value:
        n_s, d_s = value.split("/", 1)
        n = _to_float(n_s, 0.0)
        d = _to_float(d_s, 1.0)
        return n / d if d else 0.0
    return _to_float(value, 0.0)


def _estimate_video_bitrate(format_obj: dict, video_stream: dict, audio_streams: list[dict], duration: float) -> int:
    stream_v_bitrate = _to_int(video_stream.get("bit_rate"))
    if stream_v_bitrate > 0:
        return stream_v_bitrate

    fmt_total = _to_int(format_obj.get("bit_rate"))
    if fmt_total <= 0 and duration > 0:
        size_bytes = _to_int(format_obj.get("size"))
        if size_bytes > 0:
            fmt_total = int((size_bytes * 8) / duration)

    audio_sum = sum(_to_int(s.get("bit_rate")) for s in audio_streams)
    if fmt_total > 0:
        candidate = fmt_total - audio_sum
        if candidate > 0:
            return candidate

    # Last-resort conservative fallback.
    height = _to_int(video_stream.get("height"))
    if height <= 480:
        return 900_000
    if height <= 720:
        return 2_200_000
    if height <= 1080:
        return 5_500_000
    if height <= 1440:
        return 9_000_000
    return 14_000_000


def _bit_depth_from_stream(video_stream: dict) -> int:
    bits_raw = _to_int(video_stream.get("bits_per_raw_sample"))
    if bits_raw in (8, 10, 12):
        return bits_raw

    pix_fmt = (video_stream.get("pix_fmt") or "").lower()
    if "10" in pix_fmt:
        return 10
    if "12" in pix_fmt:
        return 12
    return 8


def probe_video(ffprobe_bin: str, path: Path) -> VideoInfo:
    data = ffprobe_json(ffprobe_bin, path)
    streams = data.get("streams", [])
    format_obj = data.get("format", {})
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video_stream:
        raise ConverterError(f"No video stream found in: {path}")

    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    duration = _to_float(video_stream.get("duration"), 0.0)
    if duration <= 0:
        duration = _to_float(format_obj.get("duration"), 0.0)

    v_bitrate = _estimate_video_bitrate(format_obj, video_stream, audio_streams, duration)
    a_bitrate = sum(_to_int(s.get("bit_rate")) for s in audio_streams)

    fps = _fps_from_fraction(video_stream.get("avg_frame_rate"))
    if fps <= 0:
        fps = _fps_from_fraction(video_stream.get("r_frame_rate"))
    if fps <= 0:
        fps = 24.0

    return VideoInfo(
        path=path,
        codec_name=(video_stream.get("codec_name") or "").lower(),
        width=_to_int(video_stream.get("width")),
        height=_to_int(video_stream.get("height")),
        fps=fps,
        duration=duration,
        video_bitrate=v_bitrate,
        audio_bitrate=a_bitrate,
        bit_depth=_bit_depth_from_stream(video_stream),
    )


def find_input_files(input_path: Path, recursive: bool) -> list[Path]:
    if input_path.is_file():
        return [input_path]
    if not input_path.is_dir():
        raise ConverterError(f"Input path not found: {input_path}")

    pattern = "**/*" if recursive else "*"
    files = [p for p in input_path.glob(pattern) if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS]
    return sorted(files)


def encoder_is_available(ffmpeg_bin: str, encoder: str) -> bool:
    cmd = [ffmpeg_bin, "-hide_banner", "-encoders"]
    proc = run_command(cmd, check=True)
    payload = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return re.search(rf"\b{re.escape(encoder)}\b", payload) is not None


def get_encoder_options(ffmpeg_bin: str, encoder: str) -> set[str]:
    proc = run_command([ffmpeg_bin, "-hide_banner", "-h", f"encoder={encoder}"], check=False)
    if proc.returncode != 0:
        return set()
    opts: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        m = re.match(r"\s+-([A-Za-z0-9_.-]+)\s", line)
        if m:
            opts.add(m.group(1))
    return opts


def _windows_gpu_vendor_hint() -> str | None:
    if py_platform.system().lower() != "windows":
        return None
    cmd = [
        "powershell",
        "-NoProfile",
        "-Command",
        "(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join ';'",
    ]
    proc = run_command(cmd, check=False)
    text = ((proc.stdout or "") + " " + (proc.stderr or "")).lower()
    if "amd" in text or "radeon" in text:
        return "amd"
    if "nvidia" in text or "geforce" in text:
        return "nvidia"
    if "apple" in text:
        return "apple"
    return None


def detect_encoder_candidates(ffmpeg_bin: str, user_platform: str) -> list[tuple[str, str]]:
    if user_platform in ENCODER_BY_PLATFORM:
        enc = ENCODER_BY_PLATFORM[user_platform]
        if not encoder_is_available(ffmpeg_bin, enc):
            raise ConverterError(f"Requested encoder not available: {enc}")
        return [(user_platform, enc)]

    # auto
    host = py_platform.system().lower()
    order: list[tuple[str, str]]
    if host == "darwin":
        order = [("apple", "hevc_videotoolbox"), ("nvidia", "hevc_nvenc"), ("amd", "hevc_amf")]
    elif host == "windows":
        hint = _windows_gpu_vendor_hint()
        if hint == "amd":
            order = [("amd", "hevc_amf"), ("nvidia", "hevc_nvenc"), ("apple", "hevc_videotoolbox")]
        elif hint == "nvidia":
            order = [("nvidia", "hevc_nvenc"), ("amd", "hevc_amf"), ("apple", "hevc_videotoolbox")]
        else:
            order = [("amd", "hevc_amf"), ("nvidia", "hevc_nvenc"), ("apple", "hevc_videotoolbox")]
    else:
        order = [("nvidia", "hevc_nvenc"), ("amd", "hevc_amf"), ("apple", "hevc_videotoolbox")]

    candidates: list[tuple[str, str]] = []
    for platform_name, enc in order:
        if encoder_is_available(ffmpeg_bin, enc):
            candidates.append((platform_name, enc))
    if candidates:
        return candidates
    raise ConverterError("No supported hardware HEVC encoder found (NVENC/AMF/VideoToolbox).")


def ffmpeg_filter_exists(ffmpeg_bin: str, filter_name: str) -> bool:
    proc = run_command([ffmpeg_bin, "-hide_banner", "-filters"], check=False)
    payload = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return re.search(rf"\b{re.escape(filter_name)}\b", payload) is not None


def _run_video_metric(
    ffmpeg_bin: str,
    dist_path: Path,
    ref_path: Path,
    metric_filter: str,
    sample_seconds: float,
) -> str:
    cmd: list[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-i",
        str(dist_path),
        "-i",
        str(ref_path),
        "-lavfi",
        metric_filter,
        "-an",
        "-sn",
        "-dn",
    ]
    if sample_seconds > 0:
        cmd += ["-t", f"{sample_seconds:.3f}"]
    cmd += ["-f", "null", "-"]
    proc = run_command(cmd, check=False)
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        raise ConverterError(f"Metric command failed for filter: {metric_filter}\n{output.strip()}")
    return output


def _parse_last_float(pattern: str, text: str) -> float | None:
    matches = re.findall(pattern, text, flags=re.IGNORECASE)
    if not matches:
        return None
    try:
        return float(matches[-1])
    except ValueError:
        return None


def compute_quality_metrics(
    ffmpeg_bin: str,
    ref_path: Path,
    dist_path: Path,
    score_mode: str,
    sample_seconds: float,
    log: Callable[[str], None],
) -> dict[str, float]:
    if score_mode == "none":
        return {}

    want_vmaf = score_mode in ("vmaf", "all")
    want_ssim = score_mode in ("ssim", "all")
    want_psnr = score_mode in ("psnr", "all")

    metrics: dict[str, float] = {}

    if want_vmaf:
        if not ffmpeg_filter_exists(ffmpeg_bin, "libvmaf"):
            log("SCORE: libvmaf filter not available in this ffmpeg build, skipping VMAF.")
            if score_mode == "vmaf":
                want_ssim = True
                want_psnr = True
        else:
            vmaf_json = Path(f".vmaf_{int(time.time() * 1000)}_{os.getpid()}.json")
            try:
                filter_graph = (
                    "[0:v]settb=AVTB,setpts=PTS-STARTPTS[dist0];"
                    "[1:v]settb=AVTB,setpts=PTS-STARTPTS[ref0];"
                    "[dist0][ref0]scale2ref=flags=bicubic[dist][ref];"
                    f"[dist][ref]libvmaf=log_fmt=json:log_path={vmaf_json.as_posix()}"
                )
                _run_video_metric(ffmpeg_bin, dist_path, ref_path, filter_graph, sample_seconds)
                if vmaf_json.exists():
                    payload = json.loads(vmaf_json.read_text(encoding="utf-8"))
                    pooled = payload.get("pooled_metrics", {})
                    vmaf_mean = (((pooled.get("vmaf") or {}).get("mean")))
                    if vmaf_mean is None:
                        frames = payload.get("frames") or []
                        values = [
                            _to_float((f.get("metrics") or {}).get("vmaf"), -1.0)
                            for f in frames
                            if isinstance(f, dict)
                        ]
                        values = [v for v in values if v >= 0]
                        if values:
                            vmaf_mean = sum(values) / len(values)
                    if vmaf_mean is not None:
                        metrics["vmaf"] = float(vmaf_mean)
            finally:
                if vmaf_json.exists():
                    try:
                        vmaf_json.unlink()
                    except OSError:
                        pass

    if want_ssim:
        ssim_graph = (
            "[0:v]settb=AVTB,setpts=PTS-STARTPTS[dist0];"
            "[1:v]settb=AVTB,setpts=PTS-STARTPTS[ref0];"
            "[dist0][ref0]scale2ref=flags=bicubic[dist][ref];"
            "[dist][ref]ssim"
        )
        out = _run_video_metric(ffmpeg_bin, dist_path, ref_path, ssim_graph, sample_seconds)
        ssim_all = _parse_last_float(r"All:\s*([0-9]*\.?[0-9]+)", out)
        if ssim_all is not None:
            metrics["ssim"] = ssim_all

    if want_psnr:
        psnr_graph = (
            "[0:v]settb=AVTB,setpts=PTS-STARTPTS[dist0];"
            "[1:v]settb=AVTB,setpts=PTS-STARTPTS[ref0];"
            "[dist0][ref0]scale2ref=flags=bicubic[dist][ref];"
            "[dist][ref]psnr"
        )
        out = _run_video_metric(ffmpeg_bin, dist_path, ref_path, psnr_graph, sample_seconds)
        psnr_avg = _parse_last_float(r"average:\s*([0-9]*\.?[0-9]+)", out)
        if psnr_avg is not None:
            metrics["psnr"] = psnr_avg

    if "vmaf" in metrics:
        metrics["score"] = metrics["vmaf"]
    elif "ssim" in metrics and "psnr" in metrics:
        ssim_100 = max(0.0, min(100.0, metrics["ssim"] * 100.0))
        psnr_100 = max(0.0, min(100.0, (metrics["psnr"] / 50.0) * 100.0))
        metrics["score"] = (ssim_100 * 0.7) + (psnr_100 * 0.3)
    elif "ssim" in metrics:
        metrics["score"] = max(0.0, min(100.0, metrics["ssim"] * 100.0))
    elif "psnr" in metrics:
        metrics["score"] = max(0.0, min(100.0, (metrics["psnr"] / 50.0) * 100.0))

    return metrics


def _tier_from_height(height: int) -> int:
    if height <= 480:
        return 0
    if height <= 720:
        return 1
    if height <= 1080:
        return 2
    if height <= 1440:
        return 3
    return 4


def _quality_shift(profile: str) -> int:
    # Lower CQ/QP-ish values => higher quality
    return {"archive": -3, "quality_plus": -2, "quality": -1, "balanced": 0, "compact": 1}[profile]


def choose_nvenc_cq(height: int, profile: str) -> int:
    base = [24, 23, 22, 21, 20][_tier_from_height(height)]
    return max(15, min(32, base + _quality_shift(profile)))


def choose_amf_qvbr_quality(height: int, profile: str) -> int:
    base_by_profile = {
        # Lower value = better quality, more bitrate/time.
        "archive": [24, 23, 22, 21, 20],
        "quality_plus": [24, 23, 22, 21, 20],
        "quality": [25, 24, 23, 22, 21],
        "balanced": [26, 25, 24, 23, 22],
        "compact": [28, 27, 26, 25, 24],
    }
    base = base_by_profile[profile][_tier_from_height(height)]
    return max(16, min(40, base))


def min_reasonable_bitrate(height: int) -> int:
    if height <= 480:
        return 450_000
    if height <= 720:
        return 1_000_000
    if height <= 1080:
        return 2_000_000
    if height <= 1440:
        return 3_800_000
    return 7_500_000


def bitrate_to_k(bits_per_sec: int) -> str:
    kbps = max(1, int(round(bits_per_sec / 1000)))
    return f"{kbps}k"


def compute_target_bitrate(source_video_bitrate: int, height: int, ratio: float) -> int:
    target = int(source_video_bitrate * ratio)
    floor = min_reasonable_bitrate(height)
    return max(target, floor)


@dataclass
class EncodePlan:
    cmd: list[str]
    output_path: Path
    encoder: str
    target_bitrate: int


def build_encode_plan(
    ffmpeg_bin: str,
    encoder: str,
    info: VideoInfo,
    output_path: Path,
    quality_profile: str,
    target_ratio: float,
    subtitle_mode: str,
    overwrite: bool,
) -> EncodePlan:
    opts = get_encoder_options(ffmpeg_bin, encoder)
    target = compute_target_bitrate(info.video_bitrate, info.height, target_ratio)
    maxrate = int(target * 1.30)
    bufsize = int(target * 2.0)
    gop = max(24, int(round(info.fps * 2)))
    is_10bit = info.bit_depth >= 10

    cmd: list[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-y" if overwrite else "-n",
        "-i",
        str(info.path),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "0",
        "-map_chapters",
        "0",
    ]

    if subtitle_mode == "copy":
        cmd += ["-map", "0:s?", "-c:s", "copy"]
    elif subtitle_mode == "mov_text":
        cmd += ["-map", "0:s?", "-c:s", "mov_text"]

    cmd += ["-c:a", "copy", "-c:v", encoder]

    if encoder == "hevc_nvenc":
        preset = {
            "archive": "p7",
            "quality_plus": "p7",
            "quality": "p6",
            "balanced": "p5",
            "compact": "p4",
        }[quality_profile]
        if "preset" in opts:
            cmd += ["-preset", preset]
        if "tune" in opts:
            cmd += ["-tune", "hq"]
        if "rc" in opts:
            cmd += ["-rc", "vbr"]
        if "cq" in opts:
            cmd += ["-cq", str(choose_nvenc_cq(info.height, quality_profile))]
        if "multipass" in opts:
            cmd += ["-multipass", "fullres"]
        if "rc-lookahead" in opts:
            lookahead = {"archive": 32, "quality_plus": 30, "quality": 28, "balanced": 20, "compact": 12}[quality_profile]
            cmd += ["-rc-lookahead", str(lookahead)]
        if "spatial_aq" in opts:
            cmd += ["-spatial_aq", "1"]
        if "temporal_aq" in opts:
            cmd += ["-temporal_aq", "1"]
        if "aq-strength" in opts:
            aq = {"archive": 9, "quality_plus": 9, "quality": 8, "balanced": 7, "compact": 6}[quality_profile]
            cmd += ["-aq-strength", str(aq)]
        if "b_ref_mode" in opts:
            cmd += ["-b_ref_mode", "middle"]
        cmd += ["-g", str(gop), "-bf", "4"]
        cmd += ["-b:v", bitrate_to_k(target), "-maxrate", bitrate_to_k(maxrate), "-bufsize", bitrate_to_k(bufsize)]
        if is_10bit:
            cmd += ["-profile:v", "main10", "-pix_fmt", "p010le"]
        else:
            cmd += ["-profile:v", "main", "-pix_fmt", "yuv420p"]

    elif encoder == "hevc_amf":
        if quality_profile == "archive":
            amf_usage = "high_quality"
            amf_quality = "quality"
            amf_rc = "hqvbr"
        elif quality_profile == "quality_plus":
            # Near-archive quality with preanalysis, but lighter RC than archive.
            amf_usage = "high_quality"
            amf_quality = "quality"
            amf_rc = "qvbr"
        elif quality_profile == "quality":
            # Midway profile: visibly better than balanced, much faster than archive.
            amf_usage = "high_quality"
            amf_quality = "quality"
            amf_rc = "qvbr"
        elif quality_profile == "balanced":
            amf_usage = "transcoding"
            amf_quality = "balanced"
            amf_rc = "qvbr"
        else:
            amf_usage = "transcoding"
            amf_quality = "speed"
            amf_rc = "qvbr"

        if "usage" in opts:
            cmd += ["-usage", amf_usage]
        if "quality" in opts:
            cmd += ["-quality", amf_quality]
        if "rc" in opts:
            cmd += ["-rc", amf_rc]
        if "qvbr_quality_level" in opts:
            cmd += ["-qvbr_quality_level", str(choose_amf_qvbr_quality(info.height, quality_profile))]
        if "vbaq" in opts:
            cmd += ["-vbaq", "1"]

        # Preanalysis/PA stack improves quality but can drop 4K throughput a lot.
        if quality_profile == "archive":
            if "preanalysis" in opts:
                cmd += ["-preanalysis", "1"]
            if "pa_paq_mode" in opts:
                cmd += ["-pa_paq_mode", "caq"]
            if "pa_taq_mode" in opts:
                cmd += ["-pa_taq_mode", "1"]
            if "pa_lookahead_buffer_depth" in opts:
                cmd += ["-pa_lookahead_buffer_depth", "32"]
            if "high_motion_quality_boost_enable" in opts:
                cmd += ["-high_motion_quality_boost_enable", "1"]
        elif quality_profile == "quality_plus":
            if "preanalysis" in opts:
                cmd += ["-preanalysis", "1"]
            if "pa_paq_mode" in opts:
                cmd += ["-pa_paq_mode", "caq"]
            if "pa_lookahead_buffer_depth" in opts:
                cmd += ["-pa_lookahead_buffer_depth", "16"]
            if "high_motion_quality_boost_enable" in opts:
                cmd += ["-high_motion_quality_boost_enable", "1"]
        elif quality_profile == "quality":
            if "high_motion_quality_boost_enable" in opts:
                cmd += ["-high_motion_quality_boost_enable", "1"]
        cmd += ["-g", str(gop)]
        cmd += ["-b:v", bitrate_to_k(target), "-maxrate", bitrate_to_k(maxrate), "-bufsize", bitrate_to_k(bufsize)]
        if is_10bit:
            cmd += ["-profile:v", "main10", "-bitdepth", "10", "-pix_fmt", "p010le"]
        else:
            cmd += ["-profile:v", "main", "-bitdepth", "8", "-pix_fmt", "nv12"]

    elif encoder == "hevc_videotoolbox":
        if "allow_sw" in opts:
            cmd += ["-allow_sw", "0"]
        if "realtime" in opts:
            cmd += ["-realtime", "0"]
        if "prio_speed" in opts:
            cmd += ["-prio_speed", "0"]
        if "power_efficient" in opts:
            cmd += ["-power_efficient", "0"]
        cmd += ["-g", str(gop)]
        cmd += ["-b:v", bitrate_to_k(target), "-maxrate", bitrate_to_k(maxrate), "-bufsize", bitrate_to_k(bufsize)]
        if is_10bit:
            cmd += ["-profile:v", "main10", "-pix_fmt", "p010le"]
        else:
            cmd += ["-profile:v", "main", "-pix_fmt", "yuv420p"]

    else:
        raise ConverterError(f"Unsupported encoder: {encoder}")

    cmd += ["-tag:v", "hvc1", "-movflags", "+faststart", "-max_muxing_queue_size", "4096", str(output_path)]
    return EncodePlan(cmd=cmd, output_path=output_path, encoder=encoder, target_bitrate=target)


def _hms_to_seconds(value: str) -> float:
    parts = value.split(":")
    if len(parts) != 3:
        return 0.0
    h = _to_float(parts[0], 0.0)
    m = _to_float(parts[1], 0.0)
    s = _to_float(parts[2], 0.0)
    return h * 3600 + m * 60 + s


def _speed_to_float(speed: str) -> float:
    s = speed.strip().lower()
    if s.endswith("x"):
        s = s[:-1]
    try:
        return float(s)
    except ValueError:
        return 0.0


def _format_eta(seconds: float) -> str:
    if seconds <= 0:
        return "00:00:00"
    s = int(round(seconds))
    h = s // 3600
    m = (s % 3600) // 60
    sec = s % 60
    return f"{h:02d}:{m:02d}:{sec:02d}"


def run_ffmpeg_with_progress(
    cmd: list[str],
    duration_s: float,
    log: Callable[[str], None] | None = None,
) -> None:
    # ffmpeg writes key=value progress to stdout.
    full_cmd = cmd[:-1] + ["-progress", "pipe:1", "-stats_period", "1", "-nostats", cmd[-1]]
    proc = subprocess.Popen(
        full_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        universal_newlines=True,
    )

    speed = "n/a"
    out_seconds = 0.0
    last_reported_pct = -1.0
    last_reported_ts = 0.0
    recent_lines: list[str] = []

    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        if "=" in line:
            key, value = line.split("=", 1)
        else:
            key, value = "", ""

        if key == "speed":
            speed = value
            continue
        if key == "out_time":
            out_seconds = _hms_to_seconds(value)
            continue
        if key == "out_time_ms":
            try:
                out_seconds = int(value) / 1_000_000.0
            except ValueError:
                pass
            continue
        if key == "progress":
            if duration_s > 0:
                pct = max(0.0, min(100.0, (out_seconds / duration_s) * 100.0))
            else:
                pct = 0.0

            now = time.time()
            should_log = (
                value == "end"
                or (pct >= last_reported_pct + 1.0)
                or (now - last_reported_ts >= 5.0)
            )
            if log and should_log:
                sp = _speed_to_float(speed)
                if duration_s > 0 and sp > 0 and value != "end":
                    eta = max(0.0, (duration_s - out_seconds) / sp)
                    log(f"Progress: {pct:5.1f}% | speed={speed} | eta={_format_eta(eta)}")
                elif value == "end":
                    log("Progress: 100.0% | speed=done")
                else:
                    log(f"Progress: {pct:5.1f}% | speed={speed}")
                last_reported_pct = pct
                last_reported_ts = now
            continue

        recent_lines.append(line)
        if len(recent_lines) > 40:
            recent_lines.pop(0)

    ret = proc.wait()
    if ret != 0:
        tail = "\n".join(recent_lines[-20:])
        raise ConverterError(f"ffmpeg exited with code {ret}\n{tail}")


def make_output_path(input_file: Path, input_root: Path, output_dir: Path) -> Path:
    rel_dir = input_file.parent.relative_to(input_root) if input_root.is_dir() else Path(".")
    target_dir = output_dir / rel_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir / f"{input_file.stem}.mp4"


def convert_one(
    ffmpeg_bin: str,
    ffprobe_bin: str,
    encoder_candidates: list[tuple[str, str]],
    input_file: Path,
    input_root: Path,
    output_dir: Path,
    quality_profile: str,
    target_ratio: float,
    subtitle_mode: str,
    overwrite: bool,
    force_non_h264: bool,
    dry_run: bool,
    print_cmd: bool,
    score_mode: str,
    score_sample_seconds: float,
    log: Callable[[str], None],
) -> bool:
    info = probe_video(ffprobe_bin, input_file)
    if info.codec_name != "h264" and not force_non_h264:
        log(f"SKIP (codec={info.codec_name}): {input_file}")
        return False

    computed_target = compute_target_bitrate(info.video_bitrate, info.height, target_ratio)
    if computed_target >= info.video_bitrate:
        log(
            f"SKIP (target>=source): {input_file.name} | "
            f"source_vb={bitrate_to_k(info.video_bitrate)} target_vb={bitrate_to_k(computed_target)}"
        )
        return False

    output_path = make_output_path(input_file, input_root, output_dir)
    if output_path.exists() and not overwrite:
        log(f"SKIP (exists): {output_path}")
        return False

    if not encoder_candidates:
        raise ConverterError("No hardware encoder candidates available.")

    last_error: Exception | None = None
    for idx, (platform_name, encoder) in enumerate(encoder_candidates, start=1):
        plan = build_encode_plan(
            ffmpeg_bin=ffmpeg_bin,
            encoder=encoder,
            info=info,
            output_path=output_path,
            quality_profile=quality_profile,
            target_ratio=target_ratio,
            subtitle_mode=subtitle_mode,
            overwrite=overwrite,
        )
        log(
            f"ENCODE [{idx}/{len(encoder_candidates)}] {input_file.name} | "
            f"platform={platform_name} encoder={encoder} | {info.width}x{info.height} | "
            f"source_vb={bitrate_to_k(info.video_bitrate)} -> target_vb={bitrate_to_k(plan.target_bitrate)}"
        )
        if print_cmd and not dry_run:
            log("CMD: " + " ".join(shlex.quote(c) for c in plan.cmd))
        if dry_run:
            log("DRY-RUN: " + " ".join(shlex.quote(c) for c in plan.cmd))
            return True

        try:
            run_ffmpeg_with_progress(plan.cmd, info.duration, log)
            if output_path.exists():
                in_size = input_file.stat().st_size
                out_size = output_path.stat().st_size
                ratio = (out_size / in_size) if in_size > 0 else 0
                log(f"DONE: {output_path} | size ratio={ratio:.3f}")
                if score_mode != "none":
                    log("SCORE: analyzing encoded video against source...")
                    metrics = compute_quality_metrics(
                        ffmpeg_bin=ffmpeg_bin,
                        ref_path=input_file,
                        dist_path=output_path,
                        score_mode=score_mode,
                        sample_seconds=score_sample_seconds,
                        log=log,
                    )
                    if metrics:
                        msg = (
                            f"SCORE: overall={metrics.get('score', 0.0):.2f}/100"
                            f" | vmaf={metrics.get('vmaf', float('nan')):.3f}"
                            f" | ssim={metrics.get('ssim', float('nan')):.5f}"
                            f" | psnr={metrics.get('psnr', float('nan')):.3f} dB"
                        )
                        msg = msg.replace("nan", "n/a")
                        log(msg)
                    else:
                        log("SCORE: no metric result produced.")
            else:
                log(f"DONE: {output_path}")
            return True
        except Exception as exc:
            last_error = exc
            if output_path.exists():
                try:
                    output_path.unlink()
                except OSError:
                    pass
            if idx < len(encoder_candidates):
                first_line = str(exc).splitlines()[0] if str(exc).strip() else "unknown error"
                log(f"Encoder failed ({encoder}): {first_line} -> trying next candidate")
            else:
                break

    assert last_error is not None
    raise ConverterError(str(last_error))


def convert_batch(
    ffmpeg_bin: str,
    ffprobe_bin: str,
    encoder_candidates: list[tuple[str, str]],
    input_path: Path,
    output_dir: Path,
    recursive: bool,
    quality_profile: str,
    target_ratio: float,
    subtitle_mode: str,
    overwrite: bool,
    force_non_h264: bool,
    dry_run: bool,
    print_cmd: bool,
    score_mode: str,
    score_sample_seconds: float,
    log: Callable[[str], None],
) -> tuple[int, int]:
    files = find_input_files(input_path, recursive=recursive)
    if not files:
        raise ConverterError("No input video files found.")

    input_root = input_path if input_path.is_dir() else input_path.parent
    ok = 0
    skipped = 0
    total = len(files)
    for idx, file_path in enumerate(files, start=1):
        log(f"[{idx}/{total}] {file_path}")
        try:
            changed = convert_one(
                ffmpeg_bin=ffmpeg_bin,
                ffprobe_bin=ffprobe_bin,
                encoder_candidates=encoder_candidates,
                input_file=file_path,
                input_root=input_root,
                output_dir=output_dir,
                quality_profile=quality_profile,
                target_ratio=target_ratio,
                subtitle_mode=subtitle_mode,
                overwrite=overwrite,
                force_non_h264=force_non_h264,
                dry_run=dry_run,
                print_cmd=print_cmd,
                score_mode=score_mode,
                score_sample_seconds=score_sample_seconds,
                log=log,
            )
            if changed:
                ok += 1
            else:
                skipped += 1
        except Exception as exc:
            log(f"ERROR: {file_path}\n{exc}")
            skipped += 1
    return ok, skipped


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Hardware HEVC converter (H.264 -> HEVC) with CLI and GUI.",
    )
    parser.add_argument("--gui", action="store_true", help="Launch GUI.")
    parser.add_argument("-i", "--input", type=Path, help="Input video file or folder.")
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("output_hevc"), help="Output base directory.")
    parser.add_argument("--platform", choices=("auto", "nvidia", "amd", "apple"), default="auto")
    parser.add_argument("--quality", choices=QUALITY_LEVELS, default="balanced")
    parser.add_argument(
        "--target-ratio",
        type=float,
        default=0.50,
        help="Target video bitrate ratio vs source video bitrate (default: 0.50).",
    )
    parser.add_argument("--recursive", action="store_true", help="If input is folder, scan recursively.")
    parser.add_argument("--subs", choices=SUBTITLE_MODES, default="copy", help="Subtitle handling for output MP4.")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--force-non-h264", action="store_true", help="Encode even when source codec is not h264.")
    parser.add_argument("--print-cmd", action="store_true", help="Print ffmpeg command before encoding.")
    parser.add_argument(
        "--score",
        choices=SCORE_MODES,
        default="none",
        help="Compute quality score after encode: vmaf/ssim/psnr/all.",
    )
    parser.add_argument(
        "--score-sample-seconds",
        type=float,
        default=0.0,
        help="Analyze only the first N seconds for scoring (0 = full video).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print commands only.")
    parser.add_argument("--ffmpeg-bin", default="ffmpeg")
    parser.add_argument("--ffprobe-bin", default="ffprobe")
    return parser.parse_args(list(argv))


def run_cli(args: argparse.Namespace) -> int:
    if not args.input:
        raise ConverterError("Missing --input in CLI mode.")
    if not (0.20 <= args.target_ratio <= 0.95):
        raise ConverterError("--target-ratio must be between 0.20 and 0.95")
    if not ffmpeg_exists(args.ffmpeg_bin):
        raise ConverterError(f"ffmpeg not found: {args.ffmpeg_bin}")
    if not ffmpeg_exists(args.ffprobe_bin):
        raise ConverterError(f"ffprobe not found: {args.ffprobe_bin}")
    if args.score_sample_seconds < 0:
        raise ConverterError("--score-sample-seconds must be >= 0")

    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    encoder_candidates = detect_encoder_candidates(args.ffmpeg_bin, args.platform)
    print(
        "Selected candidates: "
        + ", ".join(f"{platform_name}:{enc}" for platform_name, enc in encoder_candidates)
    )

    ok, skipped = convert_batch(
        ffmpeg_bin=args.ffmpeg_bin,
        ffprobe_bin=args.ffprobe_bin,
        encoder_candidates=encoder_candidates,
        input_path=args.input.resolve(),
        output_dir=output_dir,
        recursive=args.recursive,
        quality_profile=args.quality,
        target_ratio=args.target_ratio,
        subtitle_mode=args.subs,
        overwrite=args.overwrite,
        force_non_h264=args.force_non_h264,
        dry_run=args.dry_run,
        print_cmd=args.print_cmd,
        score_mode=args.score,
        score_sample_seconds=args.score_sample_seconds,
        log=print,
    )
    print(f"Finished. Converted={ok}, skipped/failed={skipped}")
    return 0


def launch_gui(default_ffmpeg_bin: str, default_ffprobe_bin: str) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("HEVC Hardware Converter")
    root.geometry("940x620")

    input_var = tk.StringVar()
    output_var = tk.StringVar(value=str((Path.cwd() / "output_hevc").resolve()))
    platform_var = tk.StringVar(value="auto")
    quality_var = tk.StringVar(value="balanced")
    ratio_var = tk.StringVar(value="0.50")
    recursive_var = tk.BooleanVar(value=True)
    overwrite_var = tk.BooleanVar(value=False)
    force_var = tk.BooleanVar(value=False)
    subs_var = tk.StringVar(value="copy")
    ffmpeg_var = tk.StringVar(value=default_ffmpeg_bin)
    ffprobe_var = tk.StringVar(value=default_ffprobe_bin)
    print_cmd_var = tk.BooleanVar(value=False)
    score_var = tk.StringVar(value="none")
    score_seconds_var = tk.StringVar(value="0")

    log_queue: queue.Queue[str] = queue.Queue()
    running = {"value": False}
    compare_state: dict[str, Path | None] = {"input": None, "output": None}
    is_macos = py_platform.system().lower() == "darwin"

    def qlog(msg: str) -> None:
        log_queue.put(msg)

    def poll_logs() -> None:
        while True:
            try:
                msg = log_queue.get_nowait()
            except queue.Empty:
                break
            text_log.insert("end", msg + "\n")
            text_log.see("end")
        root.after(120, poll_logs)

    def pick_input_file() -> None:
        p = filedialog.askopenfilename(title="Select input video")
        if p:
            input_var.set(p)

    def pick_input_folder() -> None:
        p = filedialog.askdirectory(title="Select input folder")
        if p:
            input_var.set(p)

    def pick_output_folder() -> None:
        p = filedialog.askdirectory(title="Select output folder")
        if p:
            output_var.set(p)

    def set_compare_target(input_path: Path | None, output_path: Path | None) -> None:
        compare_state["input"] = input_path
        compare_state["output"] = output_path
        if input_path is not None and output_path is not None:
            compare_btn.configure(state="normal")
        else:
            compare_btn.configure(state="disabled")

    def make_action_button(
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        color_hex: str,
        state: str = "normal",
    ):
        if is_macos:
            return ttk.Button(parent, text=text, command=command, state=state)
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=color_hex,
            fg="white",
            activebackground=color_hex,
            activeforeground="white",
            state=state,
        )

    def launch_side_by_side() -> None:
        input_path = compare_state["input"]
        output_path = compare_state["output"]
        if input_path is None or output_path is None:
            messagebox.showinfo("HEVC Converter", "No single-file conversion output ready yet.")
            return
        cmd = ["video-compare", "-w", "1920x1080", str(input_path), str(output_path)]
        qlog("RUN: " + " ".join(shlex.quote(c) for c in cmd))
        try:
            subprocess.Popen(cmd)
        except FileNotFoundError:
            messagebox.showerror("HEVC Converter", "Command not found: video-compare")
        except Exception as exc:
            messagebox.showerror("HEVC Converter", str(exc))

    def worker() -> None:
        try:
            input_path = Path(input_var.get()).expanduser().resolve()
            output_dir = Path(output_var.get()).expanduser().resolve()
            output_dir.mkdir(parents=True, exist_ok=True)
            ratio = float(ratio_var.get())
            if not (0.20 <= ratio <= 0.95):
                raise ConverterError("Target ratio must be between 0.20 and 0.95.")
            score_seconds = float(score_seconds_var.get())
            if score_seconds < 0:
                raise ConverterError("Score sample seconds must be >= 0.")
            if not ffmpeg_exists(ffmpeg_var.get()):
                raise ConverterError(f"ffmpeg not found: {ffmpeg_var.get()}")
            if not ffmpeg_exists(ffprobe_var.get()):
                raise ConverterError(f"ffprobe not found: {ffprobe_var.get()}")

            encoder_candidates = detect_encoder_candidates(ffmpeg_var.get(), platform_var.get())
            qlog(
                "Selected candidates: "
                + ", ".join(f"{platform_name}:{enc}" for platform_name, enc in encoder_candidates)
            )

            ok, skipped = convert_batch(
                ffmpeg_bin=ffmpeg_var.get(),
                ffprobe_bin=ffprobe_var.get(),
                encoder_candidates=encoder_candidates,
                input_path=input_path,
                output_dir=output_dir,
                recursive=recursive_var.get(),
                quality_profile=quality_var.get(),
                target_ratio=ratio,
                subtitle_mode=subs_var.get(),
                overwrite=overwrite_var.get(),
                force_non_h264=force_var.get(),
                dry_run=False,
                print_cmd=print_cmd_var.get(),
                score_mode=score_var.get(),
                score_sample_seconds=score_seconds,
                log=qlog,
            )
            qlog(f"Finished. Converted={ok}, skipped/failed={skipped}")

            compare_input: Path | None = None
            compare_output: Path | None = None
            if input_path.is_file():
                candidate = make_output_path(input_path, input_path.parent, output_dir)
                if candidate.exists():
                    compare_input = input_path
                    compare_output = candidate
                    qlog(f"Side-by-side ready: {candidate}")
            root.after(0, lambda: set_compare_target(compare_input, compare_output))
        except Exception as exc:
            qlog(f"ERROR: {exc}")
            messagebox.showerror("HEVC Converter", str(exc))
            root.after(0, lambda: set_compare_target(None, None))
        finally:
            running["value"] = False
            start_btn.configure(state="normal")

    def start_conversion() -> None:
        if running["value"]:
            return
        if not input_var.get().strip():
            messagebox.showerror("HEVC Converter", "Select an input file/folder first.")
            return
        set_compare_target(None, None)
        running["value"] = True
        start_btn.configure(state="disabled")
        th = threading.Thread(target=worker, daemon=True)
        th.start()

    pad = {"padx": 8, "pady": 6}
    frm = ttk.Frame(root)
    frm.pack(fill="x")

    ttk.Label(frm, text="Input").grid(row=0, column=0, sticky="w", **pad)
    ttk.Entry(frm, textvariable=input_var, width=90).grid(row=0, column=1, columnspan=5, sticky="we", **pad)
    make_action_button(frm, "File...", pick_input_file, "#3b82f6").grid(row=0, column=6, **pad)
    make_action_button(frm, "Folder...", pick_input_folder, "#0ea5e9").grid(row=0, column=7, **pad)

    ttk.Label(frm, text="Output Dir").grid(row=1, column=0, sticky="w", **pad)
    ttk.Entry(frm, textvariable=output_var, width=90).grid(row=1, column=1, columnspan=5, sticky="we", **pad)
    make_action_button(frm, "Browse...", pick_output_folder, "#14b8a6").grid(row=1, column=6, **pad)

    ttk.Label(frm, text="Platform").grid(row=2, column=0, sticky="w", **pad)
    ttk.Combobox(frm, textvariable=platform_var, values=("auto", "nvidia", "amd", "apple"), width=12).grid(
        row=2, column=1, sticky="w", **pad
    )
    ttk.Label(frm, text="Quality").grid(row=2, column=2, sticky="e", **pad)
    ttk.Combobox(frm, textvariable=quality_var, values=QUALITY_LEVELS, width=12).grid(row=2, column=3, sticky="w", **pad)
    ttk.Label(frm, text="Target Ratio").grid(row=2, column=4, sticky="e", **pad)
    ttk.Entry(frm, textvariable=ratio_var, width=8).grid(row=2, column=5, sticky="w", **pad)

    ttk.Label(frm, text="Subtitles").grid(row=2, column=6, sticky="e", **pad)
    ttk.Combobox(frm, textvariable=subs_var, values=SUBTITLE_MODES, width=10).grid(row=2, column=7, sticky="w", **pad)

    ttk.Checkbutton(frm, text="Recursive", variable=recursive_var).grid(row=3, column=1, sticky="w", **pad)
    ttk.Checkbutton(frm, text="Overwrite", variable=overwrite_var).grid(row=3, column=2, sticky="w", **pad)
    ttk.Checkbutton(frm, text="Force non-h264", variable=force_var).grid(row=3, column=3, sticky="w", **pad)
    ttk.Checkbutton(frm, text="Print ffmpeg cmd", variable=print_cmd_var).grid(row=3, column=4, sticky="w", **pad)
    ttk.Label(frm, text="Score").grid(row=3, column=5, sticky="e", **pad)
    ttk.Combobox(frm, textvariable=score_var, values=SCORE_MODES, width=10).grid(row=3, column=6, sticky="w", **pad)
    ttk.Entry(frm, textvariable=score_seconds_var, width=6).grid(row=3, column=7, sticky="w", **pad)
    ttk.Label(frm, text="sec").grid(row=3, column=8, sticky="w", **pad)

    ttk.Label(frm, text="ffmpeg").grid(row=4, column=0, sticky="w", **pad)
    ttk.Entry(frm, textvariable=ffmpeg_var, width=35).grid(row=4, column=1, columnspan=3, sticky="we", **pad)
    ttk.Label(frm, text="ffprobe").grid(row=4, column=4, sticky="e", **pad)
    ttk.Entry(frm, textvariable=ffprobe_var, width=35).grid(row=4, column=5, columnspan=3, sticky="we", **pad)

    start_btn = make_action_button(frm, "Start Conversion", start_conversion, "#22c55e")
    start_btn.grid(row=5, column=0, columnspan=6, sticky="we", padx=8, pady=10)
    compare_btn = make_action_button(frm, "Open Side-by-Side", launch_side_by_side, "#f59e0b", state="disabled")
    compare_btn.grid(row=5, column=6, columnspan=2, sticky="we", padx=8, pady=10)

    text_log = tk.Text(root, wrap="word")
    text_log.pack(fill="both", expand=True, padx=8, pady=6)

    poll_logs()
    root.mainloop()
    return 0


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    if args.gui:
        return launch_gui(args.ffmpeg_bin, args.ffprobe_bin)
    try:
        return run_cli(args)
    except ConverterError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
