#!/usr/bin/env python3
"""
Boot, QMG & Boot Logo Media Converter Prototype (Linux & Termux)
================================================================
A modular CLI and bot-command prototype supporting:
  - /bootanim : Converts Android bootanimation.zip / shutdownanimation.zip
                (split-frame desc.txt / multi-desc themes like Ready For,
                video bootanimations, or standalone boot audio) into GIF,
                MP4, or transparent WEBM/MOV/GIF via ffmpeg.
  - /qmg      : Inspects and converts Samsung Qmage (.qmg) files into
                PNG, GIF, or MP4 using pluggable decoder strategies.
  - /bootlogo : Inspects and converts Android boot_logo / logo.bin / splash
                images into pictures (PNG/JPG/BMP).

Supports local files, direct URLs, and dumps.tadiphone.dev links.

Requirements:
  - Python 3.8+
  - ffmpeg & ffprobe installed in PATH (pkg install ffmpeg / apt install ffmpeg)
  - Optional: Pillow (pip install pillow) for direct raw/RGB/BMP/PNG handling
  - Optional: lz4 CLI (`lz4`) or python `lz4` for LZ4-compressed splash/logo blocks
  - Optional: Qmage decoder CLI/library bridge (e.g., qmg2png / QM_CODEC_BIN)
"""

import argparse
import io
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from PIL import Image  # type: ignore

    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore
    HAS_PIL = False


# ==============================================================================
# 1. DATA MODELS & EXCEPTIONS
# ==============================================================================

class ConversionError(Exception):
    """Raised when parsing, validation, or encoding/decoding fails."""


@dataclass
class BootAnimPart:
    """Represents a single segment line in Android's desc.txt."""
    part_type: str                  # 'p' (play), 'c' (complete even if boot finishes), 'f' (fade)
    loop_count: int                 # 0 = infinite until boot finishes
    pause_frames: int               # Extra frame-ticks to hold the final frame of this part
    folder_name: str                # Directory inside the ZIP (e.g., 'part0')
    bg_color: Optional[str] = None  # Optional hex RGB background (e.g., '000000')


@dataclass
class BootAnimSpec:
    """Parsed representation of bootanimation.zip / shutdownanimation.zip."""
    width: int
    height: int
    fps: int
    parts: List[BootAnimPart] = field(default_factory=list)
    audio_path: Optional[Path] = None
    variant_name: str = "desc.txt"
    detected_colors: List[str] = field(default_factory=list)


@dataclass
class QmgHeaderInfo:
    """Parsed metadata from a Samsung Qmage (.qmg) file header."""
    magic: str
    version_tag: str
    width: Optional[int]
    height: Optional[int]
    frame_count: int
    is_animated: bool
    file_size: int
    notes: str = ""


@dataclass
class BootLogoCandidate:
    """Represents a detected or decoded picture inside a logo.bin / splash file."""
    index: int
    name: str
    source_format: str
    width: Optional[int]
    height: Optional[int]
    png_bytes: bytes


@dataclass
class BootLogoSummary:
    """Summary of a boot_logo / logo.bin file."""
    container_type: str
    file_size: int
    image_count: int
    notes: str = ""


# ==============================================================================
# 2. SYSTEM, URL & FFMPEG UTILITIES
# ==============================================================================

def check_ffmpeg() -> Tuple[str, str]:
    """Verify ffmpeg and ffprobe are available on Linux/Termux."""
    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    if not ffmpeg_bin:
        raise ConversionError(
            "ffmpeg not found in PATH. Install it first:\n"
            "  - Termux: pkg install ffmpeg\n"
            "  - Debian/Ubuntu: sudo apt install ffmpeg"
        )
    return ffmpeg_bin, ffprobe_bin or ""


def run_cmd(cmd: List[str], timeout: int = 300) -> subprocess.CompletedProcess:
    """Execute a subprocess safely and raise ConversionError on non-zero exit."""
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConversionError(f"Command timed out after {timeout}s: {cmd[0]}") from exc
    except OSError as exc:
        raise ConversionError(f"Failed to execute {cmd[0]}: {exc}") from exc

    if proc.returncode != 0:
        err_tail = "\n".join(proc.stderr.strip().splitlines()[-12:])
        raise ConversionError(f"Command failed ({cmd[0]}):\n{err_tail}")
    return proc


def is_url(value: str) -> bool:
    """Return True if string is an HTTP/HTTPS URL."""
    parsed = urllib.parse.urlparse(value.strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def normalize_tadiphone_url(url: str) -> str:
    """
    Normalize dumps.tadiphone.dev browser/blob URLs into direct raw file URLs
    when possible (e.g. /-/blob/<branch>/<path> -> /-/raw/<branch>/<path>).
    """
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    host = parsed.netloc.lower()
    if "dumps.tadiphone.dev" not in host:
        return cleaned

    path = parsed.path
    if "/-/blob/" in path:
        path = path.replace("/-/blob/", "/-/raw/", 1)
    elif "/blob/" in path:
        path = path.replace("/blob/", "/raw/", 1)

    return urllib.parse.urlunparse((
        parsed.scheme,
        parsed.netloc,
        path,
        parsed.params,
        parsed.query,
        parsed.fragment,
    ))


def _looks_like_html(path: Path) -> bool:
    """Check first 512 bytes for HTML markup when a binary/archive file is expected."""
    try:
        head = path.read_bytes()[:512].lstrip().lower()
    except OSError:
        return False
    return head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<head" in head[:128]


def download_url_to_dir(url: str, dest_dir: Path, timeout: int = 60) -> Path:
    """Download a remote file (including dumps.tadiphone.dev) into dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    effective_url = normalize_tadiphone_url(url)
    parsed = urllib.parse.urlparse(effective_url)
    raw_name = Path(urllib.parse.unquote(parsed.path)).name or "downloaded_asset.bin"
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)
    out_path = dest_dir / safe_name

    req = urllib.request.Request(
        effective_url,
        headers={
            "User-Agent": "BootForge/1.0 (+https://localhost)",
            "Accept": "*/*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, out_path.open("wb") as fp:
            shutil.copyfileobj(resp, fp)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConversionError(f"Failed to download URL '{effective_url}': {exc}") from exc

    if not out_path.exists() or out_path.stat().st_size == 0:
        raise ConversionError(f"Downloaded empty file from URL '{effective_url}'.")

    if out_path.suffix.lower() not in {".html", ".htm", ".txt"} and _looks_like_html(out_path):
        raise ConversionError(
            f"URL '{effective_url}' returned an HTML page instead of raw file bytes.\n"
            "Use the direct raw/file URL from dumps.tadiphone.dev or download the file locally first."
        )

    return out_path


def resolve_inputs(raw_inputs: List[str], download_dir: Path) -> List[Path]:
    """Resolve local file paths and HTTP/HTTPS URLs into local Path objects."""
    resolved: List[Path] = []
    for item in raw_inputs:
        s = item.strip()
        if not s:
            continue
        if is_url(s):
            resolved.append(download_url_to_dir(s, download_dir))
        else:
            p = Path(s)
            if not p.exists():
                raise ConversionError(f"Input file not found: {p}")
            resolved.append(p)
    if not resolved:
        raise ConversionError("No valid input files or URLs provided.")
    return resolved


def encode_frames_to_gif(
    frames_dir: Path,
    fps: int,
    output_gif: Path,
    scale_width: Optional[int] = None,
    loop: int = 0,
    transparent: bool = False,
    timeout: int = 300,
) -> Path:
    """
    Encode numbered PNG frames (frame_%06d.png) into an optimized GIF
    using ffmpeg's two-pass palettegen + paletteuse filtergraph.
    Supports transparent frames when `transparent=True`.
    """
    ffmpeg_bin, _ = check_ffmpeg()
    output_gif.parent.mkdir(parents=True, exist_ok=True)
    input_pattern = str(frames_dir / "frame_%06d.png")

    scale_filter = f"scale={scale_width}:-1:flags=lanczos," if scale_width else ""
    if transparent:
        vf = (
            f"fps={fps},{scale_filter}format=rgba,"
            "split[s0][s1];"
            "[s0]palettegen=max_colors=255:reserve_transparent=1:stats_mode=diff[p];"
            "[s1][p]paletteuse=alpha_threshold=128:dither=bayer:bayer_scale=5:diff_mode=rectangle"
        )
    else:
        vf = (
            f"fps={fps},{scale_filter}"
            "split[s0][s1];"
            "[s0]palettegen=max_colors=256:stats_mode=diff[p];"
            "[s1][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle"
        )

    loop_val = max(0, int(loop))
    cmd = [
        ffmpeg_bin,
        "-y",
        "-framerate", str(fps),
        "-i", input_pattern,
        "-vf", vf,
        "-loop", str(loop_val),
        str(output_gif),
    ]
    run_cmd(cmd, timeout=timeout)
    return output_gif


def encode_video_to_gif(
    video_path: Path,
    output_gif: Path,
    fps: Optional[int] = None,
    scale_width: Optional[int] = None,
    loop: int = 0,
    transparent: bool = False,
    timeout: int = 300,
) -> Path:
    """Convert an existing video file into an optimized GIF."""
    ffmpeg_bin, _ = check_ffmpeg()
    output_gif.parent.mkdir(parents=True, exist_ok=True)

    filters: List[str] = []
    if fps and fps > 0:
        filters.append(f"fps={fps}")
    if scale_width:
        filters.append(f"scale={scale_width}:-1:flags=lanczos")
    if transparent:
        filters.append("format=rgba")
        palette_gen = "palettegen=max_colors=255:reserve_transparent=1:stats_mode=diff"
        palette_use = "paletteuse=alpha_threshold=128:dither=bayer:bayer_scale=5:diff_mode=rectangle"
    else:
        palette_gen = "palettegen=max_colors=256:stats_mode=diff"
        palette_use = "paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle"

    prefix = (",".join(filters) + ",") if filters else ""
    vf = f"{prefix}split[s0][s1];[s0]{palette_gen}[p];[s1][p]{palette_use}"
    loop_val = max(0, int(loop))
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i", str(video_path),
        "-vf", vf,
        "-loop", str(loop_val),
        str(output_gif),
    ]
    run_cmd(cmd, timeout=timeout)
    return output_gif


def encode_frames_to_mp4(
    frames_dir: Path,
    fps: int,
    output_mp4: Path,
    audio_path: Optional[Path] = None,
    bg_hex: str = "000000",
    repeat_count: int = 1,
    transparent: bool = False,
    timeout: int = 300,
) -> Path:
    """
    Encode numbered PNG frames (frame_%06d.png) into MP4 (or transparent WEBM/MOV
    when `transparent=True` and output suffix is .webm or .mov).
    """
    ffmpeg_bin, _ = check_ffmpeg()
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    input_pattern = str(frames_dir / "frame_%06d.png")

    clean_hex = bg_hex.lstrip("#") if bg_hex else "000000"
    if not re.fullmatch(r"[0-9a-fA-F]{6}", clean_hex):
        clean_hex = "000000"

    cmd = [ffmpeg_bin, "-y"]
    repeats = max(1, int(repeat_count))
    if repeats > 1:
        cmd.extend(["-stream_loop", str(repeats - 1)])

    cmd.extend([
        "-framerate", str(fps),
        "-i", input_pattern,
    ])

    if audio_path and audio_path.exists():
        cmd.extend(["-i", str(audio_path)])

    suffix = output_mp4.suffix.lower()
    if transparent and suffix == ".webm":
        cmd.extend([
            "-vf", "format=yuva420p",
            "-c:v", "libvpx-vp9",
            "-pix_fmt", "yuva420p",
            "-b:v", "0",
            "-crf", "24",
            "-auto-alt-ref", "0",
        ])
    elif transparent and suffix == ".mov":
        cmd.extend([
            "-vf", "format=rgba",
            "-c:v", "png",
            "-pix_fmt", "rgba",
        ])
    else:
        vf = f"pad=ceil(iw/2)*2:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2:color=0x{clean_hex},format=yuv420p"
        cmd.extend([
            "-vf", vf,
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "20",
            "-movflags", "+faststart",
        ])

    if audio_path and audio_path.exists():
        audio_codec = "libopus" if suffix == ".webm" else "aac"
        cmd.extend(["-c:a", audio_codec, "-b:a", "192k", "-shortest"])

    cmd.append(str(output_mp4))
    run_cmd(cmd, timeout=timeout)
    return output_mp4


def encode_video_to_mp4(
    video_path: Path,
    output_mp4: Path,
    fps: Optional[int] = None,
    repeat_count: int = 1,
    include_audio: bool = True,
    transparent: bool = False,
    timeout: int = 300,
) -> Path:
    """Normalize a video bootanimation into MP4 (or transparent WEBM/MOV)."""
    ffmpeg_bin, _ = check_ffmpeg()
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    cmd = [ffmpeg_bin, "-y"]
    repeats = max(1, int(repeat_count))
    if repeats > 1:
        cmd.extend(["-stream_loop", str(repeats - 1)])

    cmd.extend(["-i", str(video_path)])

    suffix = output_mp4.suffix.lower()
    if transparent and suffix == ".webm":
        filters = []
        if fps and fps > 0:
            filters.append(f"fps={fps}")
        filters.append("format=yuva420p")
        cmd.extend([
            "-vf", ",".join(filters),
            "-c:v", "libvpx-vp9",
            "-pix_fmt", "yuva420p",
            "-b:v", "0",
            "-crf", "24",
            "-auto-alt-ref", "0",
        ])
    elif transparent and suffix == ".mov":
        filters = []
        if fps and fps > 0:
            filters.append(f"fps={fps}")
        filters.append("format=rgba")
        cmd.extend([
            "-vf", ",".join(filters),
            "-c:v", "png",
            "-pix_fmt", "rgba",
        ])
    else:
        filters = ["pad=ceil(iw/2)*2:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2:color=0x000000"]
        if fps and fps > 0:
            filters.append(f"fps={fps}")
        filters.append("format=yuv420p")
        cmd.extend([
            "-vf", ",".join(filters),
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "20",
            "-movflags", "+faststart",
        ])

    if include_audio:
        audio_codec = "libopus" if suffix == ".webm" else "aac"
        cmd.extend(["-c:a", audio_codec, "-b:a", "192k"])
    else:
        cmd.append("-an")

    cmd.append(str(output_mp4))
    run_cmd(cmd, timeout=timeout)
    return output_mp4


def encode_audio_only_to_mp4(
    audio_path: Path,
    output_mp4: Path,
    width: int = 720,
    height: int = 1280,
    label: str = "Android Boot Audio",
) -> Path:
    """
    Convert a standalone boot/shutdown audio file (WAV/OGG/MP3) into an MP4
    with a dark minimalist background and real-time audio waveform visualization.
    """
    ffmpeg_bin, _ = check_ffmpeg()
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    _ = label
    vf = (
        f"color=c=0x0f111a:s={width}x{height}:r=30[bg];"
        f"[0:a]showwaves=s={width}x{max(160, height // 5)}:mode=cline:colors=0x38bdf8|0x818cf8[waves];"
        f"[bg][waves]overlay=(W-w)/2:(H-h)/2:shortest=1[out]"
    )

    cmd = [
        ffmpeg_bin,
        "-y",
        "-i", str(audio_path),
        "-filter_complex", vf,
        "-map", "[out]",
        "-map", "0:a",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-preset", "fast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "192k",
        "-shortest",
        str(output_mp4),
    ]
    run_cmd(cmd)
    return output_mp4


def concat_videos_to_output(
    video_inputs: List[Path],
    output_file: Path,
    transparent: bool = False,
    loop: int = 0,
    timeout: int = 300,
) -> Path:
    """Concatenate multiple normalized video clips into a single output file."""
    ffmpeg_bin, _ = check_ffmpeg()
    output_file.parent.mkdir(parents=True, exist_ok=True)
    if not video_inputs:
        raise ConversionError("No clips to merge.")
    if len(video_inputs) == 1:
        shutil.copy2(video_inputs[0], output_file)
        return output_file

    with tempfile.TemporaryDirectory(prefix="merge_") as tmp_str:
        list_file = Path(tmp_str) / "inputs.txt"
        lines = [f"file '{p.resolve().as_posix()}'" for p in video_inputs]
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        if output_file.suffix.lower() == ".gif":
            merged_tmp = Path(tmp_str) / "merged.mp4"
            run_cmd([
                ffmpeg_bin, "-y", "-f", "concat", "-safe", "0",
                "-i", str(list_file), "-c", "copy", str(merged_tmp)
            ], timeout=timeout)
            return encode_video_to_gif(merged_tmp, output_file, loop=loop, transparent=transparent, timeout=timeout)

        cmd = [ffmpeg_bin, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file)]
        if output_file.suffix.lower() == ".webm":
            cmd.extend(["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "24", "-c:a", "libopus"])
        else:
            cmd.extend(["-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-c:a", "aac"])
        cmd.append(str(output_file))
        run_cmd(cmd, timeout=timeout)
        return output_file


# ==============================================================================
# 3. /BOOTANIM MODULE (Android bootanimation.zip Split-Frame, Theme/Color & Video)
# ==============================================================================

def _extract_hex_colors(text: str) -> List[str]:
    """Find unique 6-digit hex colors (without leading '#') in text."""
    found: List[str] = []
    for match in re.findall(r"#([0-9a-fA-F]{6})\b", text):
        upper = match.upper()
        if upper not in found:
            found.append(upper)
    return found


def parse_desc_txt(desc_content: str, variant_name: str = "desc.txt") -> BootAnimSpec:
    """
    Parse Android's desc.txt format and extract hex color codes:
      Line 1: WIDTH HEIGHT FPS
      Lines 2+: TYPE COUNT PAUSE PATH [BG_HEX] [CLOCK1] [CLOCK2]
    """
    all_colors = _extract_hex_colors(desc_content)
    lines = [
        line.strip()
        for line in desc_content.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not lines:
        raise ConversionError(f"{variant_name} is empty or missing.")

    header_tokens = lines[0].split()
    if len(header_tokens) < 3:
        raise ConversionError(f"Invalid {variant_name} header: '{lines[0]}'")

    try:
        width = int(header_tokens[0])
        height = int(header_tokens[1])
        fps = int(header_tokens[2])
    except ValueError as exc:
        raise ConversionError(f"Non-integer dimensions/FPS in {variant_name}: '{lines[0]}'") from exc

    if width <= 0 or height <= 0 or fps <= 0:
        raise ConversionError(f"Invalid dimensions/FPS values in {variant_name}: {width}x{height} @ {fps}fps")

    parts: List[BootAnimPart] = []
    for raw_line in lines[1:]:
        tokens = raw_line.split()
        if len(tokens) < 4:
            continue
        part_type = tokens[0].lower()
        if part_type not in {"p", "c", "f"}:
            continue
        try:
            loop_count = int(tokens[1])
            pause_frames = int(tokens[2])
        except ValueError:
            continue
        folder_name = tokens[3].strip("/\\")
        bg_color = None
        for tok in tokens[4:]:
            m = re.fullmatch(r"#?([0-9a-fA-F]{6})", tok)
            if m:
                bg_color = m.group(1).upper()
                if bg_color not in all_colors:
                    all_colors.append(bg_color)
                break

        parts.append(
            BootAnimPart(
                part_type=part_type,
                loop_count=loop_count,
                pause_frames=max(0, pause_frames),
                folder_name=folder_name,
                bg_color=bg_color,
            )
        )

    if not parts:
        raise ConversionError(f"No valid animation parts (p/c/f) found in {variant_name}.")

    return BootAnimSpec(
        width=width,
        height=height,
        fps=fps,
        parts=parts,
        variant_name=variant_name,
        detected_colors=all_colors,
    )


def discover_desc_variants(extract_dir: Path, theme: str = "auto") -> Tuple[Path, BootAnimSpec]:
    """
    Discover desc.txt variants (e.g., desc.txt and desc_dark.txt in Motorola's
    readyforbootanimation.zip) and select the best match based on theme/colors.
    """
    candidates = sorted(
        [p for p in extract_dir.rglob("desc*.txt") if p.is_file()],
        key=lambda p: (0 if p.name.lower() == "desc.txt" else 1, p.name.lower()),
    )
    if not candidates:
        raise ConversionError("No desc.txt found inside archive.")

    parsed: List[Tuple[Path, BootAnimSpec]] = []
    for path in candidates:
        try:
            spec = parse_desc_txt(path.read_text(encoding="utf-8", errors="replace"), variant_name=path.name)
            parsed.append((path, spec))
        except ConversionError:
            continue

    if not parsed:
        raise ConversionError("Found desc*.txt files, but none had valid animation parts.")

    pref = theme.lower().strip()
    if pref == "dark":
        for path, spec in parsed:
            if "dark" in path.name.lower() or "night" in path.name.lower():
                return path, spec
    elif pref == "light":
        for path, spec in parsed:
            if "light" in path.name.lower() or "day" in path.name.lower():
                return path, spec

    return parsed[0]


def safe_extract_zip(zip_path: Path, target_dir: Path) -> None:
    """Safely extract a ZIP archive while preventing Zip Slip path traversal."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (target_dir / member.filename).resolve()
            if not str(member_path).startswith(str(target_dir.resolve())):
                raise ConversionError(f"Unsafe path in ZIP archive: {member.filename}")
        zf.extractall(target_dir)


def find_bundled_video(extract_dir: Path) -> Optional[Path]:
    """Locate a video bootanimation file (e.g. bootanimation.mp4) inside an archive."""
    video_exts = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}
    candidates = [
        p for p in extract_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in video_exts
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda p: (
            0 if any(k in p.stem.lower() for k in ("bootanimation", "shutdownanimation", "boot", "shutdown")) else 1,
            len(str(p)),
        )
    )
    return candidates[0]


def find_bundled_audio(extract_dir: Path) -> Optional[Path]:
    """Locate common Android boot/shutdown audio files inside an extracted archive."""
    audio_exts = {".wav", ".ogg", ".mp3", ".m4a"}
    candidates = [
        p for p in extract_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in audio_exts
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda p: (
            0 if any(k in p.stem.lower() for k in ("boot", "shutdown", "audio")) else 1,
            len(str(p)),
        )
    )
    return candidates[0]


def expand_bootanim_frames(
    extract_dir: Path,
    spec: BootAnimSpec,
    timeline_dir: Path,
    infinite_loops: int = 2,
    loop_cap: int = 10,
    max_total_frames: int = 2400,
) -> int:
    """
    Expand part folders, loop counts (capped by `loop_cap`), and pause delays
    into a linear sequence of PNG files (frame_000000.png, ...) ready for ffmpeg.
    """
    timeline_dir.mkdir(parents=True, exist_ok=True)
    valid_img_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
    frame_idx = 0
    ffmpeg_bin, _ = check_ffmpeg()
    cap = max(1, int(loop_cap))

    for part in spec.parts:
        part_dir = extract_dir / part.folder_name
        if not part_dir.is_dir():
            matches = [
                d for d in extract_dir.iterdir()
                if d.is_dir() and d.name.lower() == part.folder_name.lower()
            ]
            if not matches:
                continue
            part_dir = matches[0]

        raw_frames = sorted(
            [f for f in part_dir.iterdir() if f.is_file() and f.suffix.lower() in valid_img_exts],
            key=lambda p: p.name,
        )
        if not raw_frames:
            continue

        normalized_frames: List[Path] = []
        norm_cache_dir = timeline_dir / f"_norm_{part.folder_name}"
        norm_cache_dir.mkdir(exist_ok=True)

        for i, src_img in enumerate(raw_frames):
            if src_img.suffix.lower() == ".png":
                normalized_frames.append(src_img)
            else:
                dst_png = norm_cache_dir / f"src_{i:05d}.png"
                run_cmd([ffmpeg_bin, "-y", "-i", str(src_img), str(dst_png)])
                normalized_frames.append(dst_png)

        raw_loops = infinite_loops if part.loop_count == 0 else max(1, part.loop_count)
        loops = min(raw_loops, cap)

        for _ in range(loops):
            for img_path in normalized_frames:
                if frame_idx >= max_total_frames:
                    return frame_idx
                dst = timeline_dir / f"frame_{frame_idx:06d}.png"
                os.link(img_path, dst) if hasattr(os, "link") else shutil.copy2(img_path, dst)
                frame_idx += 1

            if part.pause_frames > 0 and normalized_frames:
                last_img = normalized_frames[-1]
                for _ in range(part.pause_frames):
                    if frame_idx >= max_total_frames:
                        return frame_idx
                    dst = timeline_dir / f"frame_{frame_idx:06d}.png"
                    os.link(last_img, dst) if hasattr(os, "link") else shutil.copy2(last_img, dst)
                    frame_idx += 1

    return frame_idx


def _render_single_bootanim_to_temp(
    input_path: Path,
    work_dir: Path,
    out_format: str = "mp4",
    fps_override: Optional[int] = None,
    infinite_loops: int = 2,
    loop_cap: int = 10,
    include_audio: bool = True,
    theme: str = "auto",
    transparent: bool = False,
    bg_override: Optional[str] = None,
) -> Tuple[Path, str, str]:
    """Render a single bootanimation ZIP or audio file to a temporary output path."""
    stem = input_path.stem
    suffix = input_path.suffix.lower()
    cap = max(1, int(loop_cap))
    effective_loops = min(max(1, int(infinite_loops)), cap)

    if suffix in {".wav", ".ogg", ".mp3", ".m4a"}:
        out_file = work_dir / f"{stem}_audio.mp4"
        encode_audio_only_to_mp4(input_path, out_file, label=input_path.name)
        return out_file, "audio-to-video", "Rendered standalone boot audio into MP4"

    if suffix != ".zip":
        raise ConversionError(
            f"Unsupported file type '{suffix}' for /bootanim. Expected .zip or audio file."
        )

    extract_dir = work_dir / f"ext_{stem}"
    timeline_dir = work_dir / f"tl_{stem}"
    extract_dir.mkdir(parents=True, exist_ok=True)
    safe_extract_zip(input_path, extract_dir)

    video_candidate = find_bundled_video(extract_dir)
    spec: Optional[BootAnimSpec] = None
    root_dir = extract_dir
    has_split_frames = False

    try:
        desc_path, spec = discover_desc_variants(extract_dir, theme=theme)
        root_dir = desc_path.parent
        for part in spec.parts:
            p_dir = root_dir / part.folder_name
            if p_dir.is_dir() and any(p_dir.iterdir()):
                has_split_frames = True
                break
    except ConversionError:
        spec = None

    if not has_split_frames and video_candidate is not None:
        ext = "gif" if out_format == "gif" else ("webm" if transparent else "mp4")
        out_file = work_dir / f"{stem}.{ext}"
        if out_format == "gif":
            encode_video_to_gif(
                video_candidate,
                out_file,
                fps=fps_override if (fps_override and fps_override > 0) else None,
                loop=0,
                transparent=transparent,
            )
        else:
            encode_video_to_mp4(
                video_candidate,
                out_file,
                fps=fps_override if (fps_override and fps_override > 0) else None,
                repeat_count=effective_loops,
                include_audio=include_audio,
                transparent=transparent,
            )
        return (
            out_file,
            "bootanimation-video",
            f"auto-detected video '{video_candidate.name}' | loop={effective_loops} (cap={cap}) | transparent={transparent}",
        )

    if not spec:
        raise ConversionError(
            f"No valid desc.txt split frames or video bootanimation found inside {input_path.name}."
        )

    spec.audio_path = find_bundled_audio(root_dir) if include_audio else None
    effective_fps = fps_override if (fps_override and fps_override > 0) else spec.fps
    total_frames = expand_bootanim_frames(
        extract_dir=root_dir,
        spec=spec,
        timeline_dir=timeline_dir,
        infinite_loops=effective_loops,
        loop_cap=cap,
    )
    if total_frames == 0:
        raise ConversionError(f"No valid frames extracted from {input_path.name}.")

    detected_bg = next((p.bg_color for p in spec.parts if p.bg_color), None) or (
        spec.detected_colors[0] if spec.detected_colors else "000000"
    )
    chosen_bg = bg_override.lstrip("#").upper() if bg_override else detected_bg
    colors_str = ",".join(f"#{c}" for c in spec.detected_colors) if spec.detected_colors else "none"

    if out_format == "gif":
        out_file = work_dir / f"{stem}.gif"
        encode_frames_to_gif(
            timeline_dir,
            effective_fps,
            out_file,
            loop=0,
            transparent=transparent,
        )
    else:
        ext = "webm" if transparent else "mp4"
        out_file = work_dir / f"{stem}.{ext}"
        encode_frames_to_mp4(
            timeline_dir,
            effective_fps,
            out_file,
            audio_path=spec.audio_path,
            bg_hex=chosen_bg,
            transparent=transparent,
        )

    details = (
        f"{spec.variant_name} | {spec.width}x{spec.height} @ {effective_fps}fps | "
        f"colors=[{colors_str}] | bg=#{chosen_bg} | loop={effective_loops} (cap={cap}) | "
        f"{total_frames} frames | transparent={transparent}"
    )
    return out_file, "bootanimation-frames", details


def handle_bootanim(
    inputs: List[str],
    output_dir: Path,
    out_format: str = "mp4",
    fps_override: Optional[int] = None,
    infinite_loops: int = 2,
    loop_cap: int = 10,
    include_audio: bool = True,
    theme: str = "auto",
    transparent: bool = False,
    bg_override: Optional[str] = None,
    merge_outputs: bool = False,
) -> List[Dict[str, str]]:
    """
    Main handler for /bootanim:
      - Supports local paths, URLs, and dumps.tadiphone.dev links
      - Supports multiple files sent together (separate outputs or merged into one)
      - Auto-detects desc.txt variants (such as desc.txt & desc_dark.txt) and hex colors
      - Supports split-frame and video bootanimations, loop_cap, and transparent output
    """
    out_format = out_format.lower()
    if out_format not in {"mp4", "gif"}:
        raise ConversionError("Format for /bootanim must be 'mp4' or 'gif'.")

    output_dir.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="bootanim_batch_") as tmp_str:
        tmp_dir = Path(tmp_str)
        resolved_paths = resolve_inputs(inputs, tmp_dir / "downloads")
        rendered_items: List[Tuple[Path, Path, str, str]] = []

        for src_path in resolved_paths:
            temp_out, mode, details = _render_single_bootanim_to_temp(
                input_path=src_path,
                work_dir=tmp_dir / "rendered",
                out_format=out_format,
                fps_override=fps_override,
                infinite_loops=infinite_loops,
                loop_cap=loop_cap,
                include_audio=include_audio,
                theme=theme,
                transparent=transparent,
                bg_override=bg_override,
            )
            rendered_items.append((src_path, temp_out, mode, details))

        if merge_outputs and len(rendered_items) > 1:
            merged_ext = "gif" if out_format == "gif" else ("webm" if transparent else "mp4")
            merged_path = output_dir / f"merged_bootanim.{merged_ext}"
            clip_paths = [item[1] for item in rendered_items]
            concat_videos_to_output(clip_paths, merged_path, transparent=transparent)
            results.append({
                "input": ", ".join(str(p) for p, _, _, _ in rendered_items),
                "output": str(merged_path),
                "mode": "bootanimation-merged",
                "details": f"merged {len(rendered_items)} files | transparent={transparent}",
            })
        else:
            for src_path, temp_out, mode, details in rendered_items:
                final_path = output_dir / temp_out.name
                shutil.copy2(temp_out, final_path)
                results.append({
                    "input": str(src_path),
                    "output": str(final_path),
                    "mode": mode,
                    "details": details,
                })

    return results


# ==============================================================================
# 4. /QMG MODULE (Samsung Qmage Inspection & Pluggable Decoding)
# ==============================================================================

def inspect_qmg_header(qmg_path: Path) -> QmgHeaderInfo:
    """
    Inspect the header bytes of a Samsung Qmage (.qmg) file.
    Common signatures:
      - 'QM' (0x51 0x4D): Classic Qmage v1 / QG 1.x / 2.x container
      - 'QG' (0x51 0x47): Qmage animation / graphics variant
    """
    file_size = qmg_path.stat().st_size
    if file_size < 16:
        raise ConversionError(f"File too small to be a valid QMG ({file_size} bytes).")

    data = qmg_path.read_bytes()[:64]
    magic_2 = data[:2].decode("ascii", errors="replace")

    if magic_2 not in {"QM", "QG"}:
        raise ConversionError(
            f"Unrecognized QMG signature: 0x{data[:4].hex()} ('{magic_2}'). "
            "Expected 'QM' or 'QG' magic bytes."
        )

    version_major = data[2]
    version_minor = data[3]
    version_tag = f"{magic_2} v{version_major}.{version_minor}"

    width: Optional[int] = None
    height: Optional[int] = None
    frame_count = 1

    cand_w, cand_h = struct.unpack_from("<HH", data, 6)
    if 16 <= cand_w <= 4096 and 16 <= cand_h <= 4096:
        width, height = cand_w, cand_h
    else:
        alt_w, alt_h = struct.unpack_from("<HH", data, 4)
        if 16 <= alt_w <= 4096 and 16 <= alt_h <= 4096:
            width, height = alt_w, alt_h

    if len(data) >= 14:
        fc_10 = struct.unpack_from("<H", data, 10)[0]
        fc_12 = struct.unpack_from("<H", data, 12)[0]
        for candidate in (fc_10, fc_12):
            if 1 < candidate <= 2000 and candidate not in (width, height):
                frame_count = candidate
                break

    is_animated = frame_count > 1 or any(
        k in qmg_path.stem.lower() for k in ("bootsamsung", "shutdown", "loop")
    )

    return QmgHeaderInfo(
        magic=magic_2,
        version_tag=version_tag,
        width=width,
        height=height,
        frame_count=frame_count,
        is_animated=is_animated,
        file_size=file_size,
        notes="Samsung proprietary Qmage asset",
    )


def find_external_qmg_decoder() -> Optional[str]:
    """
    Locate an external Qmage decoder binary if installed on Linux/Termux.
    Checks:
      1. Environment variable QM_CODEC_BIN
      2. Known helper binaries in PATH (qmg2png, qmg_decode, qmage-decode)
    """
    env_bin = os.environ.get("QM_CODEC_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin

    for candidate in ("qmg2png", "qmg_decode", "qmage-decode"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def decode_qmg_to_frames(
    qmg_path: Path,
    frames_dir: Path,
    timeout: int = 900,
) -> List[Path]:
    """
    Decode a .qmg file into numbered PNG frames (frame_000000.png, ...).
    Uses an external Qmage codec bridge when configured, and falls back to
    ImageMagick (`magick` / `convert`) if a custom delegate is installed.
    """
    frames_dir.mkdir(parents=True, exist_ok=True)
    decoder_bin = find_external_qmg_decoder()
    effective_timeout = max(60, int(timeout))

    if decoder_bin:
        run_cmd([decoder_bin, str(qmg_path), str(frames_dir)], timeout=effective_timeout)
    else:
        magick_bin = shutil.which("magick") or shutil.which("convert")
        if magick_bin:
            try:
                run_cmd(
                    [magick_bin, str(qmg_path), str(frames_dir / "frame_%06d.png")],
                    timeout=effective_timeout,
                )
            except ConversionError as exc:
                raise ConversionError(
                    "No Qmage decoder bridge found and ImageMagick lacks a QMG delegate.\n"
                    "To enable full .qmg pixel decoding:\n"
                    "  Set QM_CODEC_BIN=/path/to/qmg2png (or place 'qmg2png' in PATH).\n"
                    "  Tip: Use '--inspect-only' to inspect QMG headers without a codec."
                ) from exc
        else:
            raise ConversionError(
                "No Qmage decoder bridge found (QM_CODEC_BIN / qmg2png).\n"
                "Samsung Qmage uses a proprietary codec; link an external decoder CLI via:\n"
                "  export QM_CODEC_BIN=/path/to/qmg2png\n"
                "  Or run with '--inspect-only' to view QMG header metadata."
            )

    raw_pngs = sorted(frames_dir.glob("*.png"), key=lambda p: p.name)
    if not raw_pngs:
        raise ConversionError(f"Qmage decoder produced no PNG frames for {qmg_path.name}.")

    normalized: List[Path] = []
    for idx, png in enumerate(raw_pngs):
        target = frames_dir / f"frame_{idx:06d}.png"
        if png != target:
            png.rename(target)
        normalized.append(target)

    return normalized


def handle_qmg(
    inputs: List[str],
    output_dir: Path,
    out_format: str = "png",
    fps: int = 30,
    loop: int = 0,
    loop_cap: int = 10,
    inspect_only: bool = False,
    timeout: int = 900,
) -> List[Dict[str, str]]:
    """
    Main handler for /qmg:
      - Inspects QMG headers (QM / QG version, dimensions, estimated frame count)
      - Converts decoded QMG frames into PNG(s), GIF, or MP4
    """
    out_format = out_format.lower()
    if out_format not in {"png", "gif", "mp4"}:
        raise ConversionError("Format for /qmg must be 'png', 'gif', or 'mp4'.")

    output_dir.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, str]] = []
    cap = max(1, int(loop_cap))
    effective_loop = min(max(0, int(loop)), cap) if int(loop) > 0 else 0
    decode_timeout = max(60, int(timeout))
    encode_timeout = max(600, decode_timeout)

    with tempfile.TemporaryDirectory(prefix="qmg_batch_") as tmp_str:
        tmp_dir = Path(tmp_str)
        resolved_paths = resolve_inputs(inputs, tmp_dir / "downloads")

        for input_path in resolved_paths:
            info = inspect_qmg_header(input_path)
            dim_str = f"{info.width}x{info.height}" if (info.width and info.height) else "unknown dimensions"
            summary = (
                f"{info.version_tag} | {dim_str} | "
                f"est. frames: {info.frame_count} | {info.file_size} bytes"
            )

            if inspect_only:
                results.append({
                    "input": str(input_path),
                    "output": "(inspect-only)",
                    "mode": "qmg-inspect",
                    "details": summary,
                })
                continue

            stem = input_path.stem
            frames_dir = tmp_dir / f"frames_{stem}"
            frames = decode_qmg_to_frames(input_path, frames_dir, timeout=decode_timeout)

            if out_format == "png":
                if len(frames) == 1:
                    out_file = output_dir / f"{stem}.png"
                    shutil.copy2(frames[0], out_file)
                    out_desc = str(out_file)
                else:
                    seq_dir = output_dir / f"{stem}_frames"
                    seq_dir.mkdir(parents=True, exist_ok=True)
                    for frame in frames:
                        shutil.copy2(frame, seq_dir / frame.name)
                    out_desc = f"{seq_dir} ({len(frames)} PNGs)"
            elif out_format == "gif":
                out_file = output_dir / f"{stem}.gif"
                encode_frames_to_gif(
                    frames_dir,
                    fps,
                    out_file,
                    loop=effective_loop,
                    timeout=encode_timeout,
                )
                out_desc = str(out_file)
            else:
                out_file = output_dir / f"{stem}.mp4"
                mp4_repeats = min(max(1, int(loop)), cap)
                encode_frames_to_mp4(
                    frames_dir,
                    fps,
                    out_file,
                    repeat_count=mp4_repeats,
                    timeout=encode_timeout,
                )
                out_desc = str(out_file)

            results.append({
                "input": str(input_path),
                "output": out_desc,
                "mode": f"qmg-to-{out_format}",
                "details": f"{summary} | loop={effective_loop} (cap={cap}) | decoded {len(frames)} frame(s)",
            })

    return results


# ==============================================================================
# 5. /BOOTLOGO MODULE (Android boot_logo / logo.bin -> Picture)
# ==============================================================================

PNG_SIG = b"\x89PNG\r\n\x1a\n"
PNG_IEND = b"IEND\xaeB`\x82"
JPEG_SOI = b"\xff\xd8\xff"
JPEG_EOI = b"\xff\xd9"
BMP_SIG = b"BM"

COMMON_SCREEN_DIMS: List[Tuple[int, int]] = [
    (1080, 2400),
    (720, 1600),
    (720, 1612),
    (720, 1280),
    (1080, 1920),
    (1080, 2340),
    (1080, 2412),
    (1220, 2712),
    (1440, 3200),
    (480, 854),
    (540, 960),
    (1280, 800),
    (1920, 1200),
]


def _raw_to_png_bytes(
    raw: bytes,
    width: int,
    height: int,
    pixel_format: str = "rgb888",
) -> bytes:
    """Convert a raw pixel buffer into PNG bytes using Pillow or ffmpeg."""
    fmt = pixel_format.lower()
    bpp_map = {
        "rgb565": 2,
        "rgb888": 3,
        "bgr888": 3,
        "rgba8888": 4,
        "bgra8888": 4,
    }
    if fmt not in bpp_map:
        raise ConversionError(f"Unsupported pixel format '{pixel_format}'.")

    expected_len = width * height * bpp_map[fmt]
    if len(raw) < expected_len:
        raise ConversionError(
            f"Raw buffer too small for {width}x{height} {fmt}: "
            f"need {expected_len} bytes, got {len(raw)}."
        )
    buf = raw[:expected_len]

    if HAS_PIL:
        if fmt == "rgb888":
            img = Image.frombytes("RGB", (width, height), buf, "raw", "RGB")
        elif fmt == "bgr888":
            img = Image.frombytes("RGB", (width, height), buf, "raw", "BGR")
        elif fmt == "rgba8888":
            img = Image.frombytes("RGBA", (width, height), buf, "raw", "RGBA")
        elif fmt == "bgra8888":
            img = Image.frombytes("RGBA", (width, height), buf, "raw", "BGRA")
        elif fmt == "rgb565":
            rgb_out = bytearray(width * height * 3)
            for i in range(0, expected_len, 2):
                val = buf[i] | (buf[i + 1] << 8)
                r = ((val >> 11) & 0x1F) * 255 // 31
                g = ((val >> 5) & 0x3F) * 255 // 63
                b = (val & 0x1F) * 255 // 31
                j = (i // 2) * 3
                rgb_out[j] = r
                rgb_out[j + 1] = g
                rgb_out[j + 2] = b
            img = Image.frombytes("RGB", (width, height), bytes(rgb_out), "raw", "RGB")
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()

    ffmpeg_bin, _ = check_ffmpeg()
    ff_pix_map = {
        "rgb565": "rgb565le",
        "rgb888": "rgb24",
        "bgr888": "bgr24",
        "rgba8888": "rgba",
        "bgra8888": "bgra",
    }
    with tempfile.TemporaryDirectory(prefix="bootlogo_raw_") as tmp_str:
        tmp_dir = Path(tmp_str)
        raw_file = tmp_dir / "frame.raw"
        png_file = tmp_dir / "frame.png"
        raw_file.write_bytes(buf)
        run_cmd([
            ffmpeg_bin,
            "-y",
            "-f", "rawvideo",
            "-pixel_format", ff_pix_map[fmt],
            "-video_size", f"{width}x{height}",
            "-i", str(raw_file),
            str(png_file),
        ])
        return png_file.read_bytes()


def _image_bytes_to_png_bytes(img_bytes: bytes) -> Optional[Tuple[bytes, Optional[int], Optional[int]]]:
    """Convert encoded image bytes (PNG/JPG/BMP/etc.) into normalized PNG + dimensions."""
    if HAS_PIL:
        try:
            with Image.open(io.BytesIO(img_bytes)) as im:
                im.load()
                w, h = im.size
                out = io.BytesIO()
                im.save(out, format="PNG")
                return out.getvalue(), w, h
        except Exception:
            return None

    ffmpeg_bin, _ = check_ffmpeg()
    with tempfile.TemporaryDirectory(prefix="bootlogo_img_") as tmp_str:
        tmp_dir = Path(tmp_str)
        src = tmp_dir / "in.bin"
        dst = tmp_dir / "out.png"
        src.write_bytes(img_bytes)
        try:
            run_cmd([ffmpeg_bin, "-y", "-i", str(src), str(dst)])
        except ConversionError:
            return None
        if dst.exists():
            return dst.read_bytes(), None, None
    return None


def _scan_embedded_images(data: bytes) -> List[BootLogoCandidate]:
    """Scan binary blob for embedded PNG, JPEG, or BMP images."""
    found: List[BootLogoCandidate] = []
    idx = 0

    pos = 0
    while True:
        start = data.find(PNG_SIG, pos)
        if start == -1:
            break
        end = data.find(PNG_IEND, start + len(PNG_SIG))
        if end != -1:
            blob = data[start : end + len(PNG_IEND)]
            converted = _image_bytes_to_png_bytes(blob)
            if converted:
                png_bytes, w, h = converted
                found.append(BootLogoCandidate(idx, f"png_0x{start:x}", "embedded-png", w, h, png_bytes))
                idx += 1
            pos = end + len(PNG_IEND)
        else:
            pos = start + len(PNG_SIG)

    pos = 0
    while True:
        start = data.find(JPEG_SOI, pos)
        if start == -1:
            break
        end = data.find(JPEG_EOI, start + len(JPEG_SOI))
        if end != -1:
            blob = data[start : end + len(JPEG_EOI)]
            converted = _image_bytes_to_png_bytes(blob)
            if converted:
                png_bytes, w, h = converted
                found.append(BootLogoCandidate(idx, f"jpg_0x{start:x}", "embedded-jpg", w, h, png_bytes))
                idx += 1
            pos = end + len(JPEG_EOI)
        else:
            pos = start + len(JPEG_SOI)

    pos = 0
    while True:
        start = data.find(BMP_SIG, pos)
        if start == -1 or start + 14 > len(data):
            break
        bmp_size = struct.unpack_from("<I", data, start + 2)[0]
        if 54 <= bmp_size <= len(data) - start:
            blob = data[start : start + bmp_size]
            converted = _image_bytes_to_png_bytes(blob)
            if converted:
                png_bytes, w, h = converted
                found.append(BootLogoCandidate(idx, f"bmp_0x{start:x}", "embedded-bmp", w, h, png_bytes))
                idx += 1
            pos = start + bmp_size
        else:
            pos = start + 2

    return found


def _try_decompress_blocks(data: bytes) -> List[Tuple[str, bytes]]:
    """Attempt zlib decompression across the file if compressed splash data is present."""
    decompressed: List[Tuple[str, bytes]] = []
    for sig in (b"\x78\x9c", b"\x78\xda", b"\x78\x01"):
        start = 0
        while True:
            pos = data.find(sig, start)
            if pos == -1:
                break
            try:
                raw = zlib.decompress(data[pos:])
                if len(raw) >= 1024:
                    decompressed.append((f"zlib@0x{pos:x}", raw))
            except zlib.error:
                pass
            start = pos + 2
    return decompressed


def extract_bootlogo_candidates(
    logo_path: Path,
    width: Optional[int] = None,
    height: Optional[int] = None,
    pixel_format: str = "rgb888",
) -> Tuple[BootLogoSummary, List[BootLogoCandidate]]:
    """
    Inspect and extract picture candidates from a boot_logo / logo.bin / splash file.
    """
    file_size = logo_path.stat().st_size
    if file_size < 32:
        raise ConversionError(f"Logo file too small ({file_size} bytes).")

    data = logo_path.read_bytes()
    container_type = "generic-bin"
    notes_parts: List[str] = []

    if b"LOGO" in data[:32]:
        container_type = "mediatek-logo"
        notes_parts.append("MTK LOGO header detected")
    elif b"SPLASH!!" in data[:32]:
        container_type = "qualcomm-splash"
        notes_parts.append("Qualcomm SPLASH!! header detected")

    candidates = _scan_embedded_images(data)

    if not candidates:
        for tag, raw_block in _try_decompress_blocks(data):
            notes_parts.append(tag)
            candidates.extend(_scan_embedded_images(raw_block))
            if candidates:
                break

    if not candidates:
        bpp_map = {
            "rgb565": 2,
            "rgb888": 3,
            "bgr888": 3,
            "rgba8888": 4,
            "bgra8888": 4,
        }
        bpp = bpp_map.get(pixel_format.lower(), 3)

        offsets = [0, 512, 2048, 4096]
        if width and height:
            for off in offsets:
                if off + width * height * bpp <= len(data):
                    try:
                        png_bytes = _raw_to_png_bytes(data[off:], width, height, pixel_format)
                        candidates.append(
                            BootLogoCandidate(0, f"raw_{width}x{height}_0x{off:x}", f"raw-{pixel_format}", width, height, png_bytes)
                        )
                        break
                    except ConversionError:
                        continue
        else:
            for w, h in COMMON_SCREEN_DIMS:
                frame_bytes = w * h * bpp
                for off in offsets:
                    if len(data) - off >= frame_bytes:
                        rem = len(data) - off
                        if rem == frame_bytes or (rem % frame_bytes < 4096):
                            try:
                                png_bytes = _raw_to_png_bytes(data[off:], w, h, pixel_format)
                                candidates.append(
                                    BootLogoCandidate(0, f"inferred_{w}x{h}_0x{off:x}", f"inferred-{pixel_format}", w, h, png_bytes)
                                )
                                notes_parts.append(f"inferred {w}x{h} {pixel_format}")
                                break
                            except ConversionError:
                                continue
                if candidates:
                    break

    if not candidates:
        raise ConversionError(
            f"Could not extract a picture from '{logo_path.name}' ({file_size} bytes).\n"
            "Try specifying dimensions and pixel format, for example:\n"
            "  /bootlogo logo.bin --width 1080 --height 2400 --pixel-format rgb888\n"
            "Or inspect first with: /bootlogo logo.bin --inspect"
        )

    summary = BootLogoSummary(
        container_type=container_type,
        file_size=file_size,
        image_count=len(candidates),
        notes="; ".join(notes_parts) if notes_parts else "extracted picture payload",
    )
    return summary, candidates


def _save_picture_from_png_bytes(png_bytes: bytes, out_path: Path, out_format: str) -> Path:
    """Write PNG bytes to disk in PNG, JPG, or BMP format."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = out_format.lower()

    if fmt == "png":
        out_path.write_bytes(png_bytes)
        return out_path

    if HAS_PIL:
        with Image.open(io.BytesIO(png_bytes)) as im:
            im.load()
            if fmt in {"jpg", "jpeg"}:
                rgb_im = im.convert("RGB")
                rgb_im.save(out_path, format="JPEG", quality=95)
            elif fmt == "bmp":
                im.convert("RGB").save(out_path, format="BMP")
            else:
                raise ConversionError(f"Unsupported image output format '{out_format}'.")
        return out_path

    ffmpeg_bin, _ = check_ffmpeg()
    with tempfile.TemporaryDirectory(prefix="bootlogo_fmt_") as tmp_str:
        tmp_png = Path(tmp_str) / "src.png"
        tmp_png.write_bytes(png_bytes)
        run_cmd([ffmpeg_bin, "-y", "-i", str(tmp_png), str(out_path)])
    return out_path


def handle_bootlogo(
    inputs: List[str],
    output_dir: Path,
    out_format: str = "png",
    width: Optional[int] = None,
    height: Optional[int] = None,
    pixel_format: str = "rgb888",
    extract_all: bool = False,
    inspect_only: bool = False,
) -> List[Dict[str, str]]:
    """
    Main handler for /bootlogo:
      - Accepts local paths, URLs, and dumps.tadiphone.dev links
      - Inspects boot_logo / logo.bin / splash files
      - Converts primary or all extracted images into PNG, JPG, or BMP
    """
    fmt = out_format.lower()
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in {"png", "jpg", "bmp"}:
        raise ConversionError("Format for /bootlogo must be 'png', 'jpg', or 'bmp'.")

    output_dir.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="bootlogo_batch_") as tmp_str:
        resolved_paths = resolve_inputs(inputs, Path(tmp_str) / "downloads")

        for input_path in resolved_paths:
            try:
                summary, candidates = extract_bootlogo_candidates(
                    logo_path=input_path,
                    width=width,
                    height=height,
                    pixel_format=pixel_format,
                )
            except ConversionError as exc:
                if inspect_only:
                    data = input_path.read_bytes()
                    ascii_head = "".join(chr(b) if 32 <= b < 127 else "." for b in data[:32])
                    results.append({
                        "input": str(input_path),
                        "output": "(inspect-only)",
                        "mode": "bootlogo-inspect-raw",
                        "details": f"{len(data)} bytes | hex[:24]={data[:24].hex()} | ascii[:24]={ascii_head[:24]} | {exc}",
                    })
                    continue
                raise

            first = candidates[0]
            dim_str = f"{first.width}x{first.height}" if (first.width and first.height) else "unknown size"
            details = (
                f"{summary.container_type} | {summary.file_size} bytes | "
                f"{summary.image_count} image(s) | primary: {dim_str} ({first.source_format}) | "
                f"{summary.notes}"
            )

            if inspect_only:
                results.append({
                    "input": str(input_path),
                    "output": "(inspect-only)",
                    "mode": "bootlogo-inspect",
                    "details": details,
                })
                continue

            stem = input_path.stem
            selected = candidates if extract_all else [candidates[0]]

            if len(selected) == 1:
                out_file = output_dir / f"{stem}.{fmt}"
                _save_picture_from_png_bytes(selected[0].png_bytes, out_file, fmt)
                out_desc = str(out_file)
            else:
                out_sub = output_dir / f"{stem}_logos"
                out_sub.mkdir(parents=True, exist_ok=True)
                for cand in selected:
                    img_file = out_sub / f"{stem}_{cand.index:02d}_{cand.name}.{fmt}"
                    _save_picture_from_png_bytes(cand.png_bytes, img_file, fmt)
                out_desc = f"{out_sub} ({len(selected)} {fmt.upper()} files)"

            results.append({
                "input": str(input_path),
                "output": out_desc,
                "mode": f"bootlogo-to-{fmt}",
                "details": details,
            })

    return results


# ==============================================================================
# 6. CLI ENTRYPOINT
# ==============================================================================


def build_command_parser() -> argparse.ArgumentParser:
    """Create the native command-line parser for Linux and Termux."""
    parser = argparse.ArgumentParser(
        prog="bootforge",
        description="Convert and inspect Android boot animations, Samsung QMG files, and boot logos.",
        epilog=(
            "Examples:\n"
            "  bootforge bootanim bootanimation.zip --to mp4\n"
            "  bootforge qmg splash.qmg --inspect\n"
            "  bootforge bootlogo logo.bin --width 1080 --height 2400\n"
            "  bootforge bootanim bootanimation.zip --output-dir ~/BootForge/output"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version="BootForge 0.1.0"
    )
    parser.add_argument(
        "-o", "--output-dir", type=Path, default=Path("./output"),
        help="Directory for converted files (default: ./output)",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add_output_option(subparser: argparse.ArgumentParser) -> None:
        # SUPPRESS preserves a global -o supplied before the subcommand.
        subparser.add_argument(
            "-o", "--output-dir", type=Path, default=argparse.SUPPRESS,
            help="Directory for converted files (default: ./output)",
        )

    p_boot = subparsers.add_parser("bootanim", help="Convert bootanimation.zip or boot audio")
    add_output_option(p_boot)
    p_boot.add_argument("inputs", nargs="+", type=str, help="Input .zip path(s), URL(s), or audio file(s)")
    p_boot.add_argument("--to", dest="out_format", choices=["mp4", "gif"], default="mp4")
    p_boot.add_argument("--fps", type=int, default=None, help="Override desc.txt or video FPS")
    p_boot.add_argument("--loop", "--loops", dest="loops", type=int, default=2,
                        help="Loop count for infinite parts or video bootanimations (default: 2)")
    p_boot.add_argument("--loop-cap", dest="loop_cap", type=int, default=10,
                        help="Maximum allowed loop count per part/file (default: 10)")
    p_boot.add_argument("--theme", choices=["auto", "light", "dark"], default="auto",
                        help="Select a desc.txt variant when multiple exist")
    p_boot.add_argument("--bg", dest="bg_override", type=str, default=None,
                        help="Override background color (six-digit HEX)")
    p_boot.add_argument("--transparent", action="store_true",
                        help="Preserve transparency (GIF output, or WEBM when --to mp4)")
    p_boot.add_argument("--merge", action="store_true", help="Combine multiple inputs into one output")
    p_boot.add_argument("--no-audio", action="store_true", help="Ignore bundled boot audio")

    p_qmg = subparsers.add_parser("qmg", help="Inspect or convert Samsung .qmg files")
    add_output_option(p_qmg)
    p_qmg.add_argument("inputs", nargs="+", type=str, help="Input .qmg file path(s) or URL(s)")
    p_qmg.add_argument("--to", dest="out_format", choices=["png", "gif", "mp4"], default="png")
    p_qmg.add_argument("--fps", type=int, default=30, help="FPS for animated QMG -> GIF/MP4")
    p_qmg.add_argument("--loop", type=int, default=0, help="Loop count (0 = infinite GIF loop)")
    p_qmg.add_argument("--loop-cap", dest="loop_cap", type=int, default=10,
                       help="Maximum allowed loop count (default: 10)")
    p_qmg.add_argument("--timeout", type=int, default=900,
                       help="Decoder timeout in seconds (default: 900)")
    p_qmg.add_argument("--inspect", action="store_true", help="Inspect QMG headers only")

    p_logo = subparsers.add_parser("bootlogo", help="Inspect or convert boot_logo / logo.bin")
    add_output_option(p_logo)
    p_logo.add_argument("inputs", nargs="+", type=str,
                        help="Input logo.bin / boot_logo / splash path(s) or URL(s)")
    p_logo.add_argument("--to", dest="out_format", choices=["png", "jpg", "jpeg", "bmp"], default="png")
    p_logo.add_argument("--width", type=int, default=None, help="Raw framebuffer width in pixels")
    p_logo.add_argument("--height", type=int, default=None, help="Raw framebuffer height in pixels")
    p_logo.add_argument("--pixel-format", choices=["rgb565", "rgb888", "bgr888", "rgba8888", "bgra8888"],
                        default="rgb888", help="Pixel layout for raw logo dumps (default: rgb888)")
    p_logo.add_argument("--all", dest="extract_all", action="store_true", help="Export all found pictures")
    p_logo.add_argument("--inspect", action="store_true", help="Inspect without exporting")

    return parser


def execute_parsed_args(args: argparse.Namespace) -> int:
    """Dispatch a parsed command and return a process-friendly exit status."""
    try:
        if args.command == "bootanim":
            if args.fps is not None and args.fps <= 0:
                raise ConversionError("--fps must be greater than zero.")
            if args.loop_cap < 1 or args.loops < 0:
                raise ConversionError("--loop-cap must be at least 1 and --loop cannot be negative.")
            results = handle_bootanim(
                inputs=args.inputs, output_dir=args.output_dir, out_format=args.out_format,
                fps_override=args.fps, infinite_loops=args.loops, loop_cap=args.loop_cap,
                include_audio=not args.no_audio, theme=args.theme, transparent=args.transparent,
                bg_override=args.bg_override, merge_outputs=args.merge,
            )
        elif args.command == "qmg":
            if args.fps <= 0 or args.loop < 0 or args.loop_cap < 1 or args.timeout <= 0:
                raise ConversionError("QMG FPS and timeout must be positive; loop must be non-negative and loop-cap at least 1.")
            results = handle_qmg(
                inputs=args.inputs, output_dir=args.output_dir, out_format=args.out_format,
                fps=args.fps, loop=args.loop, loop_cap=args.loop_cap,
                inspect_only=args.inspect, timeout=args.timeout,
            )
        elif args.command == "bootlogo":
            if (args.width is not None and args.width <= 0) or (args.height is not None and args.height <= 0):
                raise ConversionError("--width and --height must be positive pixel dimensions.")
            results = handle_bootlogo(
                inputs=args.inputs, output_dir=args.output_dir, out_format=args.out_format,
                width=args.width, height=args.height, pixel_format=args.pixel_format,
                extract_all=args.extract_all, inspect_only=args.inspect,
            )
        else:
            return 0

        for item in results:
            print(f"[OK] {item['mode']}: {item['input']} -> {item['output']}")
            print(f"     {item['details']}")
        return 0
    except ConversionError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_command_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    return execute_parsed_args(args)


if __name__ == "__main__":
    raise SystemExit(main())
