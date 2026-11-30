"""Rendering pipeline built around FFmpeg."""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
import textwrap
import time
import unicodedata
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import unquote, urlparse

import requests

from app.media_ai_policy import asset_path_ai_status, write_media_provenance
from app.tts import TTSConfigurationError, synthesize_azure, synthesize_xtts

DEFAULT_PRESET = os.getenv("DEFAULT_PRESET", "medium")
DEFAULT_CRF = int(os.getenv("DEFAULT_CRF", "18"))
DEFAULT_FPS = int(os.getenv("DEFAULT_FPS", "30"))
DEFAULT_MIN_SHOT = float(os.getenv("DEFAULT_MIN_SHOT", "2.5"))
DEFAULT_MAX_SHOT = float(os.getenv("DEFAULT_MAX_SHOT", "8.0"))
DEFAULT_TTS_VOICE = os.getenv("XTTS_VOICE") or os.getenv("DEFAULT_TTS_VOICE") or "p263"
DEFAULT_TTS_LANGUAGE = (
    os.getenv("XTTS_LANGUAGE")
    or os.getenv("DEFAULT_TTS_LANGUAGE")
    or "en"
)
DEFAULT_TTS_API = os.getenv("DEFAULT_TTS_API", "xtts").lower()
DEFAULT_LEADER_TEMPLATE = os.getenv("LEADER_TEMPLATE_PATH", "")
DEFAULT_LOGO_IMAGE = os.getenv("LOGO_IMAGE_PATH", "")
DEFAULT_LOGO_WIDTH = int(os.getenv("LOGO_WIDTH", "360"))
AZURE_VOICE_API_URL = os.getenv("AZURE_VOICE_API_URL", "http://host.docker.internal:8013")
AZURE_VOICE_API_TOKEN = os.getenv("AZURE_VOICE_API_TOKEN", "")
AZURE_VOICE_TIMEOUT_SECONDS = float(os.getenv("AZURE_VOICE_TIMEOUT_SECONDS", "120"))
VIBEVOICE_API_URL = os.getenv("VIBEVOICE_API_URL", "http://host.docker.internal:8011")
VIBEVOICE_API_TOKEN = os.getenv("VIBEVOICE_API_TOKEN", "")
VIBEVOICE_TIMEOUT_SECONDS = float(os.getenv("VIBEVOICE_TIMEOUT_SECONDS", "300"))
VIBEVOICE_POLL_INTERVAL_SECONDS = float(os.getenv("VIBEVOICE_POLL_INTERVAL_SECONDS", "2"))
VIBEVOICE_DEFAULT_SPEAKER = os.getenv("VIBEVOICE_DEFAULT_SPEAKER", "Carter")
VIBEVOICE_DEFAULT_CFG_SCALE = float(os.getenv("VIBEVOICE_DEFAULT_CFG_SCALE", "1.5"))
VOICE_GATEWAY_URL = os.getenv("VOICE_GATEWAY_URL", "http://fortress.lan:8133")
VOICE_GATEWAY_TIMEOUT_SECONDS = float(os.getenv("VOICE_GATEWAY_TIMEOUT_SECONDS", "300"))
VOICE_GATEWAY_REQUEST_TIMEOUT_SECONDS = float(
    os.getenv("VOICE_GATEWAY_REQUEST_TIMEOUT_SECONDS", "90")
)
HYPERFRAMES_PROJECT_DIR = Path(os.getenv("HYPERFRAMES_PROJECT_DIR", "/srv/hyperframes"))
HYPERFRAMES_COMPOSITIONS = {
    "lecrown-lead-card": "compositions/lecrown-lead-card.html",
    "lecrown-scene-transition": "compositions/lecrown-scene-transition.html",
}
_HYPERFRAMES_IMAGE_VARIABLES = {"image", "outgoing_image", "incoming_image"}

_FONT_ENV_VAR = "TITLE_FONT_FILE"
_DEFAULT_FONT_RELATIVE = Path("media") / "EB_Garamond" / "EBGaramond-VariableFont_wght.ttf"
_DEFAULT_LEADER_RELATIVE = Path("media") / "leader.png"
_DEFAULT_LOGO_RELATIVE = Path("media") / "brand" / "logophone.png"
_BRAND_MEDIA_RELATIVE = Path("media") / "brand"
# Only these exact shipped graphics have established ordinary brand-art origin.
# Replacing their bytes requires fresh provenance instead of trusting a name.
_BUNDLED_BRAND_ARTWORK_SHA256 = {
    "ad580a300e4a1e5382f410163ac98a181b27ddd1c49e8246f54eb0bb35e976f2",  # leader.png
    "1004aa235cc4891cc2cf01293033708922979ae5520887a18a08e708c899402d",  # logophone.png
    "4f94d44e8dba9838ff88e7bfea7309fd168d07985799371237efd8aff4fff40c",  # logo3.png
}
_BUNDLED_FONT_FILES = {
    "ebgaramond": Path("EB_Garamond/static/EBGaramond-Regular.ttf"),
    "ebgaramondmedium": Path("EB_Garamond/static/EBGaramond-Medium.ttf"),
    "ebgaramondsemibold": Path("EB_Garamond/static/EBGaramond-SemiBold.ttf"),
    "ebgaramondbold": Path("EB_Garamond/static/EBGaramond-Bold.ttf"),
    "ebgaramonditalic": Path("EB_Garamond/static/EBGaramond-Italic.ttf"),
    "cinzel": Path("Cinzel/static/Cinzel-Regular.ttf"),
    "cinzelmedium": Path("Cinzel/static/Cinzel-Medium.ttf"),
    "cinzelsemibold": Path("Cinzel/static/Cinzel-SemiBold.ttf"),
    "cinzelbold": Path("Cinzel/static/Cinzel-Bold.ttf"),
    "cinzelextrabold": Path("Cinzel/static/Cinzel-ExtraBold.ttf"),
    "cinzelblack": Path("Cinzel/static/Cinzel-Black.ttf"),
}


@lru_cache(maxsize=1)
def _resolve_title_font() -> Path:
    """Locate the Garamond font used for scene titles."""

    env_override = os.getenv(_FONT_ENV_VAR)
    candidates: List[Path]
    if env_override:
        override_path = Path(env_override).expanduser().resolve()
        candidates = [override_path]
    else:
        base = Path(__file__).resolve()
        candidates = [
            base.parents[2] / _DEFAULT_FONT_RELATIVE,
            base.parents[1] / _DEFAULT_FONT_RELATIVE,
        ]

    for candidate in candidates:
        if candidate.exists():
            return candidate

    searched = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        "Unable to locate Garamond font for scene titles. "
        f"Checked: {searched}. Set {_FONT_ENV_VAR} to an accessible TTF file."
    )


def _ffmpeg_escape(value: str) -> str:
    """Escape a value for safe inclusion in FFmpeg filter arguments."""
    return value.replace("\\", "\\\\").replace("'", r"\'")


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() not in {"", "0", "false", "off", "no", "none"}


@lru_cache(maxsize=1)
def _font_search_roots() -> List[Path]:
    """Return directories to scan for font files."""
    base = Path(__file__).resolve()
    candidates = [
        base.parents[2] / "media",
        base.parents[1] / "media",
    ]
    roots: List[Path] = []
    for candidate in candidates:
        if candidate.exists() and candidate not in roots:
            roots.append(candidate)
    return roots


@lru_cache(maxsize=1)
def _available_fonts() -> List[Path]:
    """Cache discovered font files for reuse."""
    fonts: List[Path] = []
    for root in _font_search_roots():
        fonts.extend(sorted(root.rglob("*.ttf")))
    return fonts


@lru_cache(maxsize=32)
def _find_font_by_family(font_family: str) -> Optional[Path]:
    """Attempt to locate a font based on a provided family name."""
    target = "".join(ch for ch in font_family.lower() if ch.isalnum())
    if not target:
        return None
    bundled_relative = _BUNDLED_FONT_FILES.get(target)
    if bundled_relative:
        for root in _font_search_roots():
            candidate = root / bundled_relative
            if candidate.exists():
                return candidate
    try:
        matched = subprocess.run(
            ["fc-match", "--format=%{file}", font_family],
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout.strip()
    except (FileNotFoundError, subprocess.SubprocessError):
        matched = ""
    if matched:
        candidate = Path(matched)
        if candidate.exists():
            return candidate
    for font_path in _available_fonts():
        normalized = "".join(ch for ch in font_path.stem.lower() if ch.isalnum())
        if target in normalized:
            return font_path
    return None


def _format_alpha(alpha: float) -> str:
    clamped = max(0.0, min(1.0, alpha))
    return f"{clamped:.2f}".rstrip("0").rstrip(".") or "0"


def _normalize_color(value: Optional[str], default_alpha: Optional[float] = None) -> Optional[str]:
    """Normalize hex and named colors for FFmpeg drawtext usage."""
    if value is None:
        return None
    color = str(value).strip()
    if not color:
        return None

    if color.startswith("#"):
        hex_body = color[1:].strip()
        rgb = ""
        alpha_override: Optional[float] = None
        if len(hex_body) == 3:
            rgb = "".join(ch * 2 for ch in hex_body)
        elif len(hex_body) == 4:
            rgb = "".join(ch * 2 for ch in hex_body[:3])
            alpha_override = int(hex_body[3] * 2, 16) / 255.0
        elif len(hex_body) == 6:
            rgb = hex_body
        elif len(hex_body) == 8:
            rgb = hex_body[:6]
            alpha_override = int(hex_body[6:], 16) / 255.0
        else:
            rgb = hex_body

        rgb_value = f"#{rgb.lower()}"
        if alpha_override is not None:
            return f"{rgb_value}@{_format_alpha(alpha_override)}"
        if default_alpha is not None and "@" not in color:
            return f"{rgb_value}@{_format_alpha(default_alpha)}"
        return rgb_value

    if default_alpha is not None and "@" not in color:
        return f"{color}@{_format_alpha(default_alpha)}"
    return color


def _title_coordinates(position: Optional[str]) -> tuple[str, str]:
    margin_y = "h*0.08"
    margin_x = "w*0.08"
    default_x = "(w-text_w)/2"
    default_y = margin_y

    if not position:
        return default_x, default_y

    tokens = (
        str(position)
        .strip()
        .lower()
        .replace("_", "-")
        .split("-")
    )
    vertical = next((tok for tok in tokens if tok in {"top", "bottom", "middle", "center"}), None)
    horizontal = next((tok for tok in tokens if tok in {"left", "right", "middle", "center"}), None)

    if vertical in {"middle", "center"}:
        y_expr = "(h-text_h)/2"
    elif vertical == "bottom":
        y_expr = f"h-text_h-{margin_y}"
    else:
        y_expr = default_y

    if horizontal in {"left"}:
        x_expr = margin_x
    elif horizontal == "right":
        x_expr = f"w-text_w-{margin_x}"
    elif horizontal in {"middle", "center"}:
        x_expr = default_x
    else:
        x_expr = default_x

    return x_expr, y_expr


def _resolve_title_font_from_style(
    style: Dict[str, Any],
    project_root: Path,
    log: Optional[LogFunc],
) -> Path:
    """Resolve a font path based on optional title style hints."""
    font_file = style.get("fontFile")
    if isinstance(font_file, str) and font_file.strip():
        candidates = []
        font_path = Path(font_file.strip()).expanduser()
        if font_path.is_absolute():
            candidates.append(font_path)
        else:
            candidates.extend(
                [
                    project_root / font_path,
                    project_root / "input" / font_path,
                    Path(__file__).resolve().parents[2] / font_path,
                ]
            )
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except FileNotFoundError:
                continue
            if resolved.exists():
                return resolved
        _log(log, f"Title style fontFile '{font_file}' not found; using default font.")

    font_family = style.get("fontFamily")
    if isinstance(font_family, str) and font_family.strip():
        match = _find_font_by_family(font_family)
        if match:
            return match
        _log(log, f"Title style font '{font_family}' not found; using default font.")

    return _resolve_title_font()


def _timeline_durations(
    scene: Dict[str, Any],
    images: List[str],
    fps: int,
    audio_duration: float,
    scene_label: str,
    log: Optional[LogFunc],
) -> Optional[List[float]]:
    """Extract per-image durations from a scene timeline if possible."""
    timeline = scene.get("timeline")
    if not isinstance(timeline, list) or not timeline:
        return None

    entries: List[tuple[str, float]] = []
    for raw in timeline:
        if isinstance(raw, dict):
            image_name = raw.get("image")
            duration_value = raw.get("duration")
        else:
            image_name = getattr(raw, "image", None)
            duration_value = getattr(raw, "duration", None)

        if not image_name:
            _log(log, f"Scene {scene_label}: timeline entry missing image; falling back to defaults.")
            return None
        try:
            duration = float(duration_value)
        except (TypeError, ValueError):
            _log(log, f"Scene {scene_label}: timeline entry for {image_name} has invalid duration; falling back to defaults.")
            return None
        if duration <= 0:
            _log(log, f"Scene {scene_label}: timeline duration for {image_name} <= 0; falling back to defaults.")
            return None
        entries.append((str(image_name), duration))

    remaining = entries.copy()
    ordered: List[float] = []
    for image in images:
        match_index = next((idx for idx, (name, _) in enumerate(remaining) if name == image), None)
        if match_index is None:
            _log(log, f"Scene {scene_label}: timeline missing entry for {image}; falling back to defaults.")
            return None
        _, duration = remaining.pop(match_index)
        ordered.append(duration)

    if remaining:
        _log(log, f"Scene {scene_label}: timeline has extra entries; falling back to defaults.")
        return None

    timeline_total = sum(ordered)
    scene_duration_raw = scene.get("duration")
    try:
        explicit_duration = float(scene_duration_raw) if scene_duration_raw is not None else 0.0
    except (TypeError, ValueError):
        explicit_duration = 0.0
    target_total = max(timeline_total, explicit_duration, audio_duration)
    if ordered:
        delta = target_total - timeline_total
        if delta > 1e-3:
            ordered[-1] += delta

    min_duration = 1.0 / max(1, fps)
    for idx, duration in enumerate(ordered):
        if duration < min_duration:
            ordered[idx] = min_duration

    return ordered


def _timeline_headers(scene: Dict[str, Any], images: List[str]) -> Dict[str, str]:
    timeline = scene.get("timeline")
    if not isinstance(timeline, list) or not timeline:
        return {}

    headers: Dict[str, str] = {}
    image_set = set(images)
    for raw in timeline:
        if isinstance(raw, dict):
            image_name = raw.get("image")
            header = raw.get("header")
            show_label = raw.get("showLabel")
        else:
            image_name = getattr(raw, "image", None)
            header = getattr(raw, "header", None)
            show_label = getattr(raw, "showLabel", None)
        if image_name in image_set and header is not None and show_label is not False:
            cleaned = str(header).strip()
            if cleaned:
                headers[str(image_name)] = cleaned
    return headers


def _timeline_videos(scene: Dict[str, Any], images: List[str]) -> Dict[str, str]:
    timeline = scene.get("timeline")
    if not isinstance(timeline, list):
        return {}
    videos: Dict[str, str] = {}
    for raw in timeline:
        if isinstance(raw, dict) and raw.get("image") in images and raw.get("video"):
            videos[str(raw["image"])] = str(raw["video"])
    return videos


def _record_media_asset(
    inputs: List[Dict[str, Any]],
    input_dir: Path,
    path: Path,
    kind: str,
    generation: Optional[Dict[str, Any]] = None,
    *,
    stock_artwork: bool = False,
) -> None:
    """Freeze origin evidence for a file that this render actually consumes."""
    try:
        relative_name = path.relative_to(input_dir).as_posix()
    except ValueError:
        relative_name = path.name
    try:
        provenance = json.loads((input_dir / "asset_provenance.json").read_text("utf-8"))
    except (OSError, ValueError):
        provenance = {}
    record = provenance.get(relative_name, provenance.get(path.name)) if isinstance(provenance, dict) else None
    if generation:
        record = {**(record if isinstance(record, dict) else {}), **generation}
    assessment = asset_path_ai_status(path, provenance=record)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    checksum = digest.hexdigest()
    if stock_artwork and assessment.get("isAigc") is None and checksum in _BUNDLED_BRAND_ARTWORK_SHA256:
        assessment = {
            "status": "original", "isAigc": False,
            "reasons": [f"Selected brand artwork {path.name} matches the exact bundled graphic."],
        }
    inputs.append({
        "filename": relative_name,
        "kind": kind,
        "sha256": checksum,
        **assessment,
    })


def _timeline_image_entry(scene: Dict[str, Any], image_name: str) -> Dict[str, Any]:
    timeline = scene.get("timeline")
    if not isinstance(timeline, list):
        return {}
    return next((entry for entry in reversed(timeline) if isinstance(entry, dict) and entry.get("image") == image_name), {})


def _write_render_media_provenance(final_path: Path, inputs: List[Dict[str, Any]]) -> None:
    # Only completed output files receive provenance.
    if not final_path.is_file():
        return
    statuses = [item.get("isAigc") for item in inputs]
    ai_generated = True if True in statuses else (False if statuses and all(value is False for value in statuses) else None)
    reasons = list(dict.fromkeys(reason for item in inputs for reason in item.get("reasons", [])))
    if not reasons:
        reasons = ["The rendered media has no established origin evidence."]
    write_media_provenance(final_path, ai_generated=ai_generated, reasons=reasons, inputs=inputs)


def _default_image_durations(
    scene: Dict[str, Any],
    image_count: int,
    min_shot: float,
    audio_duration: float,
) -> List[float]:
    scene_duration_raw = scene.get("duration")
    try:
        explicit_duration = float(scene_duration_raw) if scene_duration_raw is not None else 0.0
    except (TypeError, ValueError):
        explicit_duration = 0.0

    target_total = max(audio_duration + 0.25, explicit_duration, min_shot * max(1, image_count))
    per_image = target_total / max(1, image_count)
    return [per_image] * max(1, image_count)


def _overlay_title(
    source: Path,
    destination: Path,
    title_text: str,
    title_file: Path,
    title_font_path: Path,
    title_style: Dict[str, Any],
    preset: str,
    crf: str,
    log: Optional["LogFunc"],
) -> None:
    try:
        font_size_candidate = float(title_style.get("fontSize")) if title_style.get("fontSize") is not None else 72.0
    except (TypeError, ValueError):
        font_size_candidate = 72.0
    font_size = max(1, int(round(font_size_candidate)))
    if str(title_style.get("position") or "").lower().startswith("bottom"):
        wrap_width = max(28, min(52, int(2500 / max(1, font_size))))
        title_text = "\n".join(
            textwrap.fill(line, width=wrap_width, break_long_words=False, break_on_hyphens=False)
            for line in title_text.splitlines()
        )
    title_file.write_text(title_text, encoding="utf-8")
    font_color = _normalize_color(title_style.get("fill")) or "white"
    border_color = _normalize_color(title_style.get("outline"), default_alpha=0.65) or "black@0.65"
    x_expr, y_expr = _title_coordinates(title_style.get("position"))
    draw_segments = [
        f"drawtext=fontfile='{_ffmpeg_escape(str(title_font_path))}'",
        f"textfile='{_ffmpeg_escape(str(title_file))}'",
        f"fontsize={font_size}",
        f"fontcolor={font_color}",
        "line_spacing=6",
        "borderw=2",
        f"bordercolor={border_color}",
        "box=1",
        "boxcolor=black@0.35",
        "boxborderw=20",
        f"x={x_expr}",
        f"y={y_expr}",
    ]
    video_filter = ":".join(draw_segments) + ",setsar=1"
    run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(source),
            "-vf",
            video_filter,
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            crf,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            str(destination),
        ],
        log,
    )


LogFunc = Callable[[str], None]
ProgressFunc = Callable[[str, float], None]


def _write_hyperframes_manifest(
    output_dir: Path,
    output_name: str,
    binding: Any,
) -> Optional[Path]:
    """Persist the composition-to-video binding alongside its rendered output."""
    if not isinstance(binding, dict) or not binding:
        return None

    manifest_path = output_dir / f"{Path(output_name).stem}.hyperframes.json"
    manifest_path.write_text(
        json.dumps(
            {
                "compositionProject": binding.get("projectId"),
                "output": output_name,
                "slots": {
                    "intro": binding.get("leadCard"),
                    "betweenSceneSections": binding.get("sceneTransition"),
                },
                "modes": {
                    "intro": binding.get("leadCardMode", "hyperframes"),
                    "betweenSceneSections": binding.get("sceneTransitionMode", "hyperframes"),
                },
                "transitionTitles": binding.get("transitionTitles", {}),
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return manifest_path


def _stage_hyperframes_image_variables(variables: Dict[str, str]) -> tuple[Dict[str, str], Optional[Path]]:
    """Expose project images as root-relative HyperFrames assets for headless Chromium."""
    staged_variables = dict(variables)
    staging_dir: Optional[Path] = None
    for name in _HYPERFRAMES_IMAGE_VARIABLES:
        value = str(staged_variables.get(name) or "")
        if not value.startswith("file://"):
            continue
        source = Path(unquote(urlparse(value).path))
        if not source.is_file():
            raise FileNotFoundError(f"HyperFrames image source is missing: {source}")
        if staging_dir is None:
            staging_dir = HYPERFRAMES_PROJECT_DIR / "assets" / "render" / uuid.uuid4().hex
            staging_dir.mkdir(parents=True, exist_ok=True)
        destination = staging_dir / f"{name}{source.suffix.lower() or '.jpg'}"
        shutil.copy2(source, destination)
        staged_variables[name] = destination.relative_to(HYPERFRAMES_PROJECT_DIR).as_posix()
    return staged_variables, staging_dir


def _render_hyperframes_clip(
    composition_id: str,
    variables: Dict[str, str],
    destination: Path,
    fps: int,
    preset: str,
    crf: int,
    log: Optional[LogFunc],
) -> Path:
    """Render an approved HyperFrames composition and give it a silent audio track."""
    composition = HYPERFRAMES_COMPOSITIONS.get(composition_id)
    if not composition:
        raise ValueError(f"Unsupported HyperFrames composition: {composition_id}")
    if not HYPERFRAMES_PROJECT_DIR.exists():
        raise RuntimeError(
            "HyperFrames renderer is unavailable: the packaged composition project is missing"
        )

    render_variables, staging_dir = _stage_hyperframes_image_variables(variables)
    silent_destination = destination.with_name(f"{destination.stem}.silent.mp4")
    command = [
        str(HYPERFRAMES_PROJECT_DIR / "node_modules/.bin/hyperframes"),
        "render",
        str(HYPERFRAMES_PROJECT_DIR),
        "--composition",
        composition,
        "--output",
        str(silent_destination),
        "--fps",
        str(fps),
        "--quality",
        "standard",
        "--workers",
        "1",
        "--low-memory-mode",
        "--no-browser-gpu",
        "--variables",
        json.dumps(render_variables, ensure_ascii=False),
    ]
    try:
        _log(log, f"Rendering HyperFrames composition {composition_id}")
        run(command, log)
        if not silent_destination.exists():
            raise RuntimeError(f"HyperFrames did not produce {silent_destination.name}")

        run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(silent_destination),
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-c:v",
                "libx264",
                "-preset",
                preset,
                "-crf",
                str(crf),
                "-c:a",
                "aac",
                "-shortest",
                str(destination),
            ],
            log,
        )
    finally:
        if staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)
    return destination


def _log(log: Optional[LogFunc], message: str) -> None:
    if log:
        log(message)


def run(cmd: List[str], log: Optional[LogFunc] = None) -> None:
    """Run a subprocess and raise RuntimeError on failure."""
    _log(log, f"$ {' '.join(cmd)}")
    process = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    if process.stdout:
        _log(log, process.stdout.rstrip())
    if process.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{process.stdout}")


def render_tiktok_variant(
    source: Path,
    destination: Path,
    log: Optional[LogFunc] = None,
    *,
    captions_enabled: bool = False,
    project_id: Optional[str] = None,
    language: Optional[str] = None,
    framing_mode: str = "fill",
) -> Path:
    """Recompose the full saved video, keeping one uninterrupted master track."""
    from app.full_variant import carry_framing_manifest, framing_caption_windows, render_full_variant, retire_variant_captions, variant_output_transaction

    source, destination = Path(source), Path(destination)
    if not source.exists() or not source.is_file():
        raise FileNotFoundError(f"Video file not found: {source}")
    if captions_enabled and not project_id:
        raise ValueError("A project is required to add captions to a TikTok variant")
    with variant_output_transaction(destination, project_id) as transaction:
        if project_id and (captions_enabled or source.with_suffix(".captions.json").is_file()):
            from app.caption_variants import apply_derivative_captions, prepare_derivative_captions, verify_derivative_source
            from app.storage import p_work

            prepared = prepare_derivative_captions(project_id, source, enabled=captions_enabled, language=language)
            if prepared is None and captions_enabled:
                raise ValueError("Captions were requested, but no verified caption source was available")
            if prepared is not None:
                # Render clean approved pixels before burning portrait subtitles.
                # Keep the project and framing mode through the recursive call.
                with tempfile.TemporaryDirectory(prefix=".tiktok-captions-", dir=p_work(project_id), ignore_cleanup_errors=True) as temporary:
                    framed = Path(temporary) / destination.name
                    render_tiktok_variant(prepared.clean_source, framed, log, project_id=project_id,
                                          language=language, framing_mode=framing_mode)
                    if captions_enabled:
                        caption_targets = [destination, *[destination.with_suffix(suffix) for suffix in (".captions.json", ".srt", ".ass")],
                                           p_work(project_id) / f"uncaptioned_{destination.name}"]
                        transaction.assert_unchanged(caption_targets)
                        body_windows = framing_caption_windows(framed)
                        apply_derivative_captions(prepared, framed, destination, windows=body_windows, log=log)
                        transaction.record(caption_targets)
                    else:
                        verify_derivative_source(prepared)
                        transaction.assert_unchanged([destination])
                        transaction.expect({destination: {"size": framed.stat().st_size, "mtimeNs": str(framed.stat().st_mtime_ns),
                            "sha256": hashlib.sha256(framed.read_bytes()).hexdigest()}})
                        os.replace(framed, destination)
                    transaction.assert_unchanged([destination.with_suffix(".framing.json")])
                    carry_framing_manifest(framed, destination, source, before_publish=transaction.expect)
                    if not captions_enabled:
                        retire_variant_captions(destination, transaction)
                return destination
        result = render_full_variant(source, destination, project_id=project_id, framing_mode=framing_mode,
                                     language=language, log=log, run_command=run, before_publish=transaction.expect)
        retire_variant_captions(destination, transaction)
        return result


def ffprobe_duration(path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=nw=1:nk=1",
        str(path),
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def estimate_seconds(text: str, wpm: int = 165, floor: float = 5.0) -> float:
    words = max(1, len(text.strip().split()))
    return max(floor, (words / wpm) * 60.0)


def _write_silence(destination: Path, duration: float, log: Optional[LogFunc]) -> None:
    run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-t",
            f"{duration:.3f}",
            str(destination),
        ],
        log,
    )


def _resolve_leader_template(input_dir: Path, requested: Optional[str], log: Optional[LogFunc]) -> Path:
    candidates: List[Path] = []
    if requested:
        requested_path = Path(str(requested).strip())
        if requested_path.is_absolute():
            candidates.append(requested_path)
        else:
            candidates.extend(
                [
                    input_dir / "leader" / requested_path.name,
                    input_dir / requested_path,
                ]
            )
    if DEFAULT_LEADER_TEMPLATE:
        candidates.append(Path(DEFAULT_LEADER_TEMPLATE).expanduser())

    base = Path(__file__).resolve()
    candidates.extend(
        [
            base.parents[2] / _DEFAULT_LEADER_RELATIVE,
            base.parents[1] / _DEFAULT_LEADER_RELATIVE,
            Path("/srv") / _DEFAULT_LEADER_RELATIVE,
        ]
    )

    for candidate in candidates:
        if candidate.exists():
            return candidate

    searched = ", ".join(str(c) for c in candidates)
    _log(log, f"Leader template not found. Checked: {searched}")
    raise FileNotFoundError("Leader template image is missing")


def _resolve_logo_image(input_dir: Path, requested: Optional[str], log: Optional[LogFunc]) -> Path:
    candidates: List[Path] = []
    if requested:
        requested_path = Path(str(requested).strip())
        if requested_path.is_absolute():
            candidates.append(requested_path)
        else:
            base = Path(__file__).resolve()
            candidates.extend(
                [
                    input_dir / "logo" / requested_path.name,
                    input_dir / requested_path,
                    base.parents[2] / _BRAND_MEDIA_RELATIVE / requested_path.name,
                    base.parents[1] / _BRAND_MEDIA_RELATIVE / requested_path.name,
                    Path("/srv") / _BRAND_MEDIA_RELATIVE / requested_path.name,
                ]
            )
    if DEFAULT_LOGO_IMAGE:
        candidates.append(Path(DEFAULT_LOGO_IMAGE).expanduser())

    base = Path(__file__).resolve()
    candidates.extend(
        [
            base.parents[2] / _DEFAULT_LOGO_RELATIVE,
            base.parents[1] / _DEFAULT_LOGO_RELATIVE,
            Path("/srv") / _DEFAULT_LOGO_RELATIVE,
        ]
    )

    for candidate in candidates:
        if candidate.exists():
            return candidate

    searched = ", ".join(str(c) for c in candidates)
    _log(log, f"Logo image not found. Checked: {searched}")
    raise FileNotFoundError("Logo image is missing")


def _logo_overlay_xy(corner: str, margin: int) -> tuple[str, str]:
    normalized = str(corner or "top-right").strip().lower().replace("_", "-")
    margin_expr = str(max(0, margin))
    if normalized in {"top-left", "left-top"}:
        return margin_expr, margin_expr
    if normalized in {"bottom-left", "left-bottom"}:
        return margin_expr, f"H-h-{margin_expr}"
    if normalized in {"bottom-right", "right-bottom"}:
        return f"W-w-{margin_expr}", f"H-h-{margin_expr}"
    return f"W-w-{margin_expr}", margin_expr


def _fit_image_frame_filter(input_label: str = "0:v", output_label: str = "v") -> str:
    return (
        f"[{input_label}]"
        "scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=black,"
        "setsar=1,format=yuv420p"
        f"[{output_label}]"
    )


def _normalized_concat_filter(input_count: int, fps: int) -> str:
    """Normalize mixed intro/scene time bases before final concatenation."""
    normalized: List[str] = []
    labels: List[str] = []
    for index in range(input_count):
        normalized.extend([
            f"[{index}:v]fps={fps},settb=AVTB,setpts=PTS-STARTPTS[v{index}]",
            (
                f"[{index}:a]aresample=48000,"
                "aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"asetpts=PTS-STARTPTS[a{index}]"
            ),
        ])
        labels.append(f"[v{index}][a{index}]")
    normalized.append("".join(labels) + f"concat=n={input_count}:v=1:a=1[v][a]")
    return ";".join(normalized)


def _footage_has_audio(source: Path) -> bool:
    """Return whether a source clip has an audio stream without decoding it."""

    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            str(source),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _extract_footage_poster(source: Path, destination: Path, log: Optional[LogFunc]) -> Path:
    """Write one stable opening frame for leader cards and HyperFrames variables."""

    run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(source),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(destination),
        ],
        log,
    )
    return destination


def _footage_canvas_size(source: Path) -> tuple[int, int]:
    """Return the standard canvas matching a source clip's orientation."""

    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(source),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    try:
        width, height = (int(value) for value in result.stdout.strip().split(",", 1))
    except (TypeError, ValueError):
        return 1920, 1080
    return (1080, 1920) if height > width else (1920, 1080)


def _prepare_footage_clip(
    source: Path,
    destination: Path,
    fps: int,
    preset: str,
    crf: str,
    log: Optional[LogFunc],
    canvas_width: int = 1920,
    canvas_height: int = 1080,
) -> Path:
    """Normalize creator footage for deterministic concat while retaining its audio."""

    command = ["ffmpeg", "-y", "-i", str(source)]
    audio_input = "0:a:0"
    if not _footage_has_audio(source):
        command.extend(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"])
        audio_input = "1:a:0"
        _log(log, f"Footage {source.name} has no audio; adding a silent track")
    command.extend(
        [
            "-vf",
            (
                f"scale={canvas_width}:{canvas_height}:force_original_aspect_ratio=decrease,"
                f"pad={canvas_width}:{canvas_height}:(ow-iw)/2:(oh-ih)/2:color=black,"
                "setsar=1,format=yuv420p"
            ),
            "-r",
            str(fps),
            "-map",
            "0:v:0",
            "-map",
            audio_input,
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            crf,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            str(destination),
        ]
    )
    run(command, log)
    return destination


def _overlay_logo_on_video(
    source: Path,
    destination: Path,
    logo_path: Path,
    corner: str,
    margin: int,
    preset: str,
    crf: str,
    log: Optional[LogFunc],
) -> None:
    x_expr, y_expr = _logo_overlay_xy(corner, margin)
    logo_width = max(1, DEFAULT_LOGO_WIDTH)
    filter_complex = (
        f"[1:v]scale='min({logo_width},iw)':-1[logo];"
        f"[0:v][logo]overlay={x_expr}:{y_expr},setsar=1[v]"
    )
    _log(log, f"Overlaying logo {logo_path.name} at {corner} with {margin}px margin")
    run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(source),
            "-i",
            str(logo_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "[v]",
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            crf,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(destination),
        ],
        log,
    )


def _intro_text_width(value: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1 for char in value)


def _split_intro_token(token: str, max_line_width: int) -> List[str]:
    chunks: List[str] = []
    current = ""
    for char in token:
        if current and _intro_text_width(current + char) > max_line_width:
            chunks.append(current)
            current = char
        else:
            current += char
    if current:
        chunks.append(current)
    return chunks


def _wrap_intro_line(line: str, max_line_width: int) -> List[str]:
    words = line.strip().split()
    if not words:
        return []

    lines: List[str] = []
    current = ""
    for word in words:
        if _intro_text_width(word) > max_line_width:
            if current:
                lines.append(current)
                current = ""
            chunks = _split_intro_token(word, max_line_width)
            lines.extend(chunks[:-1])
            current = chunks[-1]
            continue

        proposed = f"{current} {word}".strip()
        if current and _intro_text_width(proposed) > max_line_width:
            lines.append(current)
            current = word
        else:
            current = proposed
    if current:
        lines.append(current)
    return lines


def _wrap_intro_title(title: str, max_line_chars: int = 22, max_lines: int = 5) -> str:
    lines: List[str] = []
    for explicit_line in title.splitlines() or [title]:
        lines.extend(_wrap_intro_line(explicit_line, max_line_chars))
    return "\n".join(lines[:max_lines])


def _intro_title_drawtext_filter(
    *,
    title_lines: List[str],
    title_dir: Path,
    title_font_path: Path,
    input_label: str,
    output_label: str,
) -> str:
    if not title_lines:
        return f"[{input_label}]null[{output_label}]"

    safe_font = _ffmpeg_escape(str(title_font_path))
    filters: List[str] = []
    previous_label = input_label
    line_gap = 88
    y_offset = (len(title_lines) - 1) * (line_gap // 2)
    for index, line in enumerate(title_lines):
        line_file = title_dir / f"intro_title_{index + 1}.txt"
        line_file.write_text(line, encoding="utf-8")
        next_label = output_label if index == len(title_lines) - 1 else f"intro_text_{index}"
        safe_line_file = _ffmpeg_escape(str(line_file))
        y_expr = f"h*0.42-{y_offset}+{index * line_gap}"
        filters.append(
            f"[{previous_label}]"
            f"drawtext=fontfile='{safe_font}':"
            f"textfile='{safe_line_file}':"
            "fontsize=74:fontcolor=white:line_spacing=0:borderw=2:bordercolor=black@0.45:"
            f"x=(w-text_w)/2:y={y_expr}"
            f"[{next_label}]"
        )
        previous_label = next_label
    return ";".join(filters)


def _create_intro_card_assets(
    *,
    background_image: Path,
    leader_template: Optional[Path],
    title: str,
    work_dir: Path,
    output_dir: Path,
    fps: int,
    duration: float,
    title_font_path: Path,
    preset: str,
    crf: str,
    log: Optional[LogFunc],
    thumbnail_enabled: bool,
) -> tuple[Path, Optional[Path]]:
    intro_dir = work_dir / "intro"
    intro_dir.mkdir(parents=True, exist_ok=True)
    title_file = intro_dir / "intro_title.txt"
    wrapped_title = _wrap_intro_title(title)
    title_file.write_text(wrapped_title, encoding="utf-8")
    title_lines = [line for line in wrapped_title.splitlines() if line.strip()]
    intro_video = intro_dir / "intro.mp4"
    intro_still = intro_dir / "intro-card.png"
    thumbnail_path = output_dir / "thumbnail.jpg"
    frames = max(1, round(duration * fps))
    leader_height = 864
    title_filter = _intro_title_drawtext_filter(
        title_lines=title_lines,
        title_dir=intro_dir,
        title_font_path=title_font_path,
        input_label="card",
        output_label="v",
    )
    if leader_template:
        card_filter = (
            f"{_fit_image_frame_filter('0:v', 'bg')};"
            f"[1:v]scale=-2:{leader_height},format=rgba[leader];"
            "[bg][leader]overlay=(W-w)/2:(H-h)/2[card];"
            f"{title_filter}"
        )
        intro_inputs = ["-loop", "1", "-i", str(background_image), "-loop", "1", "-i", str(leader_template)]
        audio_input_index = 2
        still_inputs = ["-i", str(background_image), "-i", str(leader_template)]
        _log(log, f"Creating 1.0s leader intro from {leader_template.name} over {background_image.name}")
    else:
        card_filter = f"{_fit_image_frame_filter('0:v', 'card')};{title_filter}"
        intro_inputs = ["-loop", "1", "-i", str(background_image)]
        audio_input_index = 1
        still_inputs = ["-i", str(background_image)]
        _log(log, f"Creating 1.0s subject title card from {background_image.name} without a brand template")
    run(
        [
            "ffmpeg",
            "-y",
            *intro_inputs,
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-filter_complex",
            card_filter,
            "-map",
            "[v]",
            "-map",
            f"{audio_input_index}:a",
            "-t",
            f"{duration:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            crf,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            str(intro_video),
        ],
        log,
    )

    still_filter = card_filter.replace(f":d={frames}:s=1920x1080:fps={fps}", f":d=1:s=1920x1080:fps={fps}")
    run(
        [
            "ffmpeg",
            "-y",
            *still_inputs,
            "-filter_complex",
            still_filter,
            "-map",
            "[v]",
            "-frames:v",
            "1",
            str(intro_still),
        ],
        log,
    )

    if not thumbnail_enabled:
        return intro_video, None

    generated_thumbnail = _generate_youtube_thumbnail(intro_video, thumbnail_path, log)

    return intro_video, generated_thumbnail


def _generate_youtube_thumbnail(
    source_video: Path,
    thumbnail_path: Path,
    log: Optional[LogFunc],
    *,
    seek_seconds: float = 0.250,
) -> Optional[Path]:
    """Sample a YouTube-sized thumbnail from the supplied video."""
    generated_thumbnail: Optional[Path] = None
    for quality in range(3, 22, 2):
        run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{max(0.0, seek_seconds):.3f}",
                "-i",
                str(source_video),
                "-vf",
                "scale=1280:720",
                "-frames:v",
                "1",
                "-q:v",
                str(quality),
                str(thumbnail_path),
            ],
            log,
        )
        if thumbnail_path.exists() and thumbnail_path.stat().st_size <= 2_000_000:
            generated_thumbnail = thumbnail_path
            break
    if generated_thumbnail is None and thumbnail_path.exists():
        generated_thumbnail = thumbnail_path
        _log(log, f"Thumbnail is {thumbnail_path.stat().st_size} bytes, above the 2 MB target")
    elif generated_thumbnail is not None:
        _log(log, f"Generated YouTube thumbnail {generated_thumbnail.name} ({generated_thumbnail.stat().st_size} bytes)")

    return generated_thumbnail


def _synthesize_flite(text: str, destination: Path, voice: Optional[str], log: Optional[LogFunc]) -> None:
    text_path = destination.with_suffix(".txt")
    text_path.write_text(text, encoding="utf-8")
    requested_voice = (voice or os.getenv("FLITE_VOICE") or "kal").strip() or "kal"
    flite_voice = requested_voice if requested_voice in {"kal", "awb", "rms", "slt"} else "kal"
    run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"flite=textfile={text_path}:voice={flite_voice}",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(destination),
        ],
        log,
    )


def _synthesize_azure_voice_proxy(
    text: str,
    destination: Path,
    *,
    project_id: str,
    voice: Optional[str],
    language: Optional[str],
    log: Optional[LogFunc],
) -> None:
    if not AZURE_VOICE_API_URL:
        raise TTSConfigurationError("AZURE_VOICE_API_URL is not configured")

    base_url = AZURE_VOICE_API_URL.rstrip("/")
    headers = {"Content-Type": "application/json"}
    if AZURE_VOICE_API_TOKEN:
        headers["Authorization"] = f"Bearer {AZURE_VOICE_API_TOKEN}"

    payload = {
        "project_id": project_id,
        "speaker_name": voice or os.getenv("AZURE_TTS_VOICE") or "en-US-AdamMultilingualNeural",
        "language": language or os.getenv("AZURE_TTS_LANGUAGE") or "en-US",
        "turns": [{"speaker": "narrator", "text": text}],
        "output_subdir": "audio/azure-voice",
    }
    url = f"{base_url}/v1/tts/jobs"
    _log(log, f"Azure Voice proxy POST {url} voice={payload['speaker_name']!r}")
    try:
        response = requests.post(url, json=payload, headers=headers, timeout=AZURE_VOICE_TIMEOUT_SECONDS)
        response.raise_for_status()
        job = response.json()
    except requests.RequestException as exc:
        raise TTSConfigurationError(f"Azure Voice proxy request failed: {exc}") from exc
    except ValueError as exc:
        raise TTSConfigurationError("Azure Voice proxy returned invalid JSON") from exc

    status = str(job.get("status") or "").lower()
    if status not in {"completed", "succeeded", "success"}:
        detail = job.get("detail") or job.get("error") or job
        raise TTSConfigurationError(f"Azure Voice proxy job did not complete: {detail}")

    audio_url = str(job.get("audio_url") or "").strip()
    if not audio_url:
        raise TTSConfigurationError("Azure Voice proxy job did not return audio_url")
    download_url = audio_url if audio_url.startswith(("http://", "https://")) else f"{base_url}/{audio_url.lstrip('/')}"
    try:
        audio_response = requests.get(download_url, headers=headers, timeout=AZURE_VOICE_TIMEOUT_SECONDS)
        audio_response.raise_for_status()
    except requests.RequestException as exc:
        raise TTSConfigurationError(f"Azure Voice proxy audio download failed: {exc}") from exc

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(audio_response.content)


def _vibevoice_speaker_name(voice: Optional[str]) -> str:
    requested = (voice or "").strip()
    if not requested:
        return VIBEVOICE_DEFAULT_SPEAKER
    if "neural" in requested.lower():
        return VIBEVOICE_DEFAULT_SPEAKER
    return requested


def _synthesize_vibevoice_proxy(
    text: str,
    destination: Path,
    *,
    project_id: str,
    voice: Optional[str],
    log: Optional[LogFunc],
) -> None:
    if not VIBEVOICE_API_URL:
        raise TTSConfigurationError("VIBEVOICE_API_URL is not configured")

    base_url = VIBEVOICE_API_URL.rstrip("/")
    headers = {"Content-Type": "application/json"}
    if VIBEVOICE_API_TOKEN:
        headers["Authorization"] = f"Bearer {VIBEVOICE_API_TOKEN}"

    speaker_name = _vibevoice_speaker_name(voice)
    payload = {
        "project_id": project_id,
        "mode": "single",
        "speaker_name": speaker_name,
        "turns": [{"speaker": "narrator", "text": text}],
        "cfg_scale": VIBEVOICE_DEFAULT_CFG_SCALE,
        "output_subdir": "audio/vibevoice",
    }
    create_url = f"{base_url}/v1/tts/jobs"
    _log(log, f"Fortress Voice API POST {create_url} speaker={speaker_name!r}")
    try:
        response = requests.post(create_url, json=payload, headers=headers, timeout=30)
        response.raise_for_status()
        job = response.json()
    except requests.RequestException as exc:
        raise TTSConfigurationError(f"Fortress Voice API request failed: {exc}") from exc
    except ValueError as exc:
        raise TTSConfigurationError("Fortress Voice API returned invalid JSON") from exc

    job_id = str(job.get("job_id") or job.get("jobId") or "").strip()
    status = str(job.get("status") or "").lower()
    deadline = time.monotonic() + VIBEVOICE_TIMEOUT_SECONDS
    while job_id and status not in {"completed", "succeeded", "success", "failed", "error"}:
        if time.monotonic() >= deadline:
            raise TTSConfigurationError(f"Fortress Voice API job timed out: {job_id}")
        time.sleep(max(0.25, VIBEVOICE_POLL_INTERVAL_SECONDS))
        try:
            poll_response = requests.get(f"{base_url}/v1/tts/jobs/{job_id}", headers=headers, timeout=30)
            poll_response.raise_for_status()
            job = poll_response.json()
        except requests.RequestException as exc:
            raise TTSConfigurationError(f"Fortress Voice API poll failed: {exc}") from exc
        except ValueError as exc:
            raise TTSConfigurationError("Fortress Voice API poll returned invalid JSON") from exc
        status = str(job.get("status") or "").lower()

    if status not in {"completed", "succeeded", "success"}:
        detail = job.get("detail") or job.get("error") or job
        raise TTSConfigurationError(f"Fortress Voice API job did not complete: {detail}")

    audio_url = str(job.get("audio_url") or "").strip()
    if not audio_url:
        raise TTSConfigurationError("Fortress Voice API job did not return audio_url")
    download_url = audio_url if audio_url.startswith(("http://", "https://")) else f"{base_url}/{audio_url.lstrip('/')}"
    try:
        audio_response = requests.get(download_url, headers=headers, timeout=VIBEVOICE_TIMEOUT_SECONDS)
        audio_response.raise_for_status()
    except requests.RequestException as exc:
        raise TTSConfigurationError(f"Fortress Voice API audio download failed: {exc}") from exc

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(audio_response.content)


def _synthesize_voice_gateway(
    text: str,
    destination: Path,
    *,
    project_id: str,
    voice: Optional[str],
    language: Optional[str],
    log: Optional[LogFunc],
) -> None:
    """Request narration through the Fortress-owned provider gateway."""
    if not VOICE_GATEWAY_URL:
        raise TTSConfigurationError("VOICE_GATEWAY_URL is not configured")

    base_url = VOICE_GATEWAY_URL.rstrip("/")
    payload = {
        "project_id": project_id,
        "mode": "single",
        "speaker_name": voice or VIBEVOICE_DEFAULT_SPEAKER,
        "language": language or DEFAULT_TTS_LANGUAGE,
        "turns": [{"speaker": "narrator", "text": text}],
        "cfg_scale": VIBEVOICE_DEFAULT_CFG_SCALE,
        "output_subdir": "audio/voice-gateway",
    }
    create_url = f"{base_url}/v1/tts/jobs"
    _log(log, f"Fortress Voice Gateway POST {create_url} voice={payload['speaker_name']!r}")
    for attempt in range(2):
        try:
            response = requests.post(
                create_url,
                json=payload,
                timeout=VOICE_GATEWAY_REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            job = response.json()
            break
        except requests.RequestException as exc:
            if attempt == 0:
                _log(log, "Fortress Voice Gateway was unavailable; retrying the selected voice once")
                time.sleep(2)
                continue
            raise TTSConfigurationError(f"Fortress Voice Gateway request failed: {exc}") from exc
        except ValueError as exc:
            raise TTSConfigurationError("Fortress Voice Gateway returned invalid JSON") from exc

    job_id = str(job.get("job_id") or job.get("jobId") or "").strip()
    status = str(job.get("status") or "").lower()
    deadline = time.monotonic() + VOICE_GATEWAY_TIMEOUT_SECONDS
    while job_id and status not in {"completed", "succeeded", "success", "failed", "error"}:
        if time.monotonic() >= deadline:
            raise TTSConfigurationError(f"Fortress Voice Gateway job timed out: {job_id}")
        time.sleep(max(0.25, VIBEVOICE_POLL_INTERVAL_SECONDS))
        try:
            poll_response = requests.get(f"{base_url}/v1/tts/jobs/{job_id}", timeout=30)
            poll_response.raise_for_status()
            job = poll_response.json()
        except requests.RequestException as exc:
            raise TTSConfigurationError(f"Fortress Voice Gateway poll failed: {exc}") from exc
        except ValueError as exc:
            raise TTSConfigurationError("Fortress Voice Gateway poll returned invalid JSON") from exc
        status = str(job.get("status") or "").lower()

    if status not in {"completed", "succeeded", "success"}:
        detail = job.get("detail") or job.get("error") or job
        raise TTSConfigurationError(f"Fortress Voice Gateway job did not complete: {detail}")

    audio_url = str(job.get("audio_url") or "").strip()
    if not audio_url:
        raise TTSConfigurationError("Fortress Voice Gateway job did not return audio_url")
    download_url = audio_url if audio_url.startswith(("http://", "https://")) else f"{base_url}/{audio_url.lstrip('/')}"
    try:
        audio_response = requests.get(download_url, timeout=VOICE_GATEWAY_TIMEOUT_SECONDS)
        audio_response.raise_for_status()
    except requests.RequestException as exc:
        raise TTSConfigurationError(f"Fortress Voice Gateway audio download failed: {exc}") from exc

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(audio_response.content)


def _resolve_project_root(pid: str, storage_root: Path) -> Path:
    """Locate the on-disk project directory, honoring meta indirection."""

    projects_root = storage_root / "projects"
    meta_path = projects_root / f"{pid}.meta.json"

    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
        except (json.JSONDecodeError, OSError):
            meta = {}
        directory = meta.get("directory")
        if directory:
            return projects_root / directory

    return projects_root / pid


def _generate_selected_thumbnail(input_dir, output_dir, work_dir, scenes_doc, opts, output_name, log):
    """Apply the independent thumbnail choice after the finished video exists."""
    if not _truthy(opts.get("thumbnailEnabled", True)):
        return
    state_path = input_dir / "project_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    style = opts.get("thumbnailStyle") or state.get("thumbnailStyle")
    if style not in {"black-agent-card", "first-frame"}:
        return
    from app.thumbnail_styles import generate_project_thumbnail
    generate_project_thumbnail(
        input_dir, output_dir, work_dir, scenes_doc,
        {**state, "outputName": output_name}, style, log,
    )


def _retire_spoken_caption_sidecars(destination: Path) -> None:
    """A successful captions-off replacement must not advertise old subtitles."""
    if destination.with_suffix(".captions.json").is_file():
        from app.caption_variants import retire_caption_sidecars

        retire_caption_sidecars(destination)


def _caption_content_windows(scene_files: List[Path], content_files: List[Path]) -> List[tuple[float, float]]:
    """Locate recorded clips on the assembled clock, excluding inserted cards."""
    content = set(content_files)
    windows: List[tuple[float, float]] = []
    cursor = 0.0
    for clip in scene_files:
        duration = ffprobe_duration(clip)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError(f"Cannot time captions: rendered clip {clip.name} has no duration")
        if clip in content:
            windows.append((cursor, cursor + duration))
        cursor += duration
    return windows


def _apply_spoken_captions(
    source: Path,
    destination: Path,
    work_dir: Path,
    scene_files: List[Path],
    *,
    narration_scripts: Optional[Dict[Path, tuple[str, Optional[float]]]],
    language: Optional[str],
    fps: int,
    preset: str,
    crf: str,
    log: Optional[LogFunc],
    progress: Optional[ProgressFunc],
    content_windows: Optional[List[tuple[float, float]]] = None,
    width: int = 1920,
    height: int = 1080,
) -> None:
    """Caption recorded speech or the exact narration used by photo scenes."""
    from app.video_captions import burn_captions, script_cues, transcribe_video

    def update(stage: str, value: float) -> None:
        if progress:
            progress(stage, value)

    if narration_scripts is None:
        update("CAPTION_TRANSCRIBE", 0.90)
        cues = transcribe_video(
            source,
            work_dir,
            language=language,
            content_windows=content_windows,
            progress_cb=lambda fraction: update(
                "CAPTION_TRANSCRIBE", 0.90 + min(1.0, max(0.0, float(fraction))) * 0.03
            ),
        )
    else:
        update("CAPTION_TIMING", 0.90)
        cues = []
        cursor = 0.0
        for scene_file in scene_files:
            duration = ffprobe_duration(scene_file)
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError(f"Cannot time captions: rendered clip {scene_file.name} has no duration")
            narration = narration_scripts.get(scene_file)
            if narration:
                text, speech_duration = narration
                cue_duration = min(duration, speech_duration) if speech_duration is not None else duration
                cues.extend(script_cues(text, cue_duration, start=cursor))
            # Intro and transition cards advance time without displaying speech.
            cursor += duration
    if not cues:
        raise ValueError("Captions were requested, but no speech or narration text was available")
    update("CAPTION_BURN", 0.94)
    burn_captions(
        source,
        destination,
        cues,
        width=width,
        height=height,
        sidecar_base=destination.with_suffix(""),
        fps=fps,
        preset=preset,
        crf=crf,
        log=log,
        source_kind="whisper" if narration_scripts is None else "script",
        content_windows=content_windows,
    )


def _render_source_footage_project(
    pid: str,
    input_dir: Path,
    work_dir: Path,
    output_dir: Path,
    footage: List[Dict[str, Any]],
    opts: Dict[str, Any],
    scenes_doc: Dict[str, Any],
    output_name: str,
    log: Optional[LogFunc],
    progress: Optional[ProgressFunc],
) -> Path:
    """Render ordered source clips with the standard MediaStudio brand treatment."""

    def update(stage: str, value: float) -> None:
        if progress:
            progress(stage, value)

    fps = int(opts.get("fps", DEFAULT_FPS))
    preset = str(opts.get("preset", DEFAULT_PRESET))
    crf = str(opts.get("crf", DEFAULT_CRF))
    captions_enabled = _truthy(opts.get("captionsEnabled"))
    raw_title_style = opts.get("titleStyle")
    if hasattr(raw_title_style, "model_dump"):
        raw_title_style = raw_title_style.model_dump()
    title_style = dict(raw_title_style) if isinstance(raw_title_style, dict) else {}
    title_font_path = _resolve_title_font_from_style(title_style, input_dir.parent, log)
    info_meta = scenes_doc.get("info") if isinstance(scenes_doc.get("info"), dict) else {}
    intro_enabled = _truthy(opts.get("introEnabled") or opts.get("intro_enabled"))
    intro_title = str(opts.get("introTitle") or opts.get("intro_title") or info_meta.get("name") or pid).strip()
    intro_leader_image = opts.get("introLeaderImage") or opts.get("intro_leader_image")
    intro_background_image = opts.get("introBackgroundImage") or opts.get("intro_background_image")
    intro_leader_enabled = _truthy(opts.get("introLeaderEnabled", opts.get("intro_leader_enabled", True)))
    try:
        intro_duration = max(0.1, float(opts.get("introDuration") or opts.get("intro_duration") or 1.0))
    except (TypeError, ValueError):
        intro_duration = 1.0
    thumbnail_enabled = _truthy(opts.get("thumbnailEnabled", True))
    logo_enabled = _truthy(opts.get("logoEnabled", True))
    logo_image = opts.get("logoImage") or opts.get("logo_image")
    logo_corner = str(opts.get("logoCorner") or opts.get("logo_corner") or "top-right")
    try:
        logo_margin = max(0, int(opts.get("logoMargin") or opts.get("logo_margin") or 24))
    except (TypeError, ValueError):
        logo_margin = 24
    hyperframes_binding = opts.get("hyperframes") or scenes_doc.get("hyperframes") or {}
    if not isinstance(hyperframes_binding, dict):
        hyperframes_binding = {}
    lead_card_mode = str(hyperframes_binding.get("leadCardMode") or "traditional").strip().lower()
    transition_mode = str(hyperframes_binding.get("sceneTransitionMode") or "traditional").strip().lower()

    supported_extensions = {".mov", ".mp4", ".m4v", ".webm"}
    first_footage_name = Path(str(footage[0].get("filename") or "")).name if footage else ""
    first_footage_path = input_dir / "footage" / first_footage_name
    canvas_width, canvas_height = _footage_canvas_size(first_footage_path)
    _log(log, f"Preserving source-footage orientation on {canvas_width}x{canvas_height} canvas")
    prepared_clips: List[Path] = []
    posters: List[Path] = []
    normalized_footage: List[Dict[str, Any]] = []
    media_inputs: List[Dict[str, Any]] = []
    for index, item in enumerate(footage):
        filename = Path(str(item.get("filename") or "")).name
        if not filename or Path(filename).suffix.lower() not in supported_extensions:
            raise ValueError(f"Unsupported source-footage filename: {filename or '<missing>'}")
        source = input_dir / "footage" / filename
        if not source.is_file():
            raise FileNotFoundError(f"Missing source footage: {filename}")
        _record_media_asset(media_inputs, input_dir, source, "source-footage")
        clip_dir = work_dir / "footage"
        clip_dir.mkdir(parents=True, exist_ok=True)
        prepared = _prepare_footage_clip(
            source,
            clip_dir / f"clip_{index:02d}.mp4",
            fps,
            preset,
            crf,
            log,
            canvas_width,
            canvas_height,
        )
        title = str(item.get("title") or "").strip()
        if title and _truthy(item.get("showTitle")):
            titled = clip_dir / f"clip_{index:02d}_titled.mp4"
            _overlay_title(
                prepared,
                titled,
                title,
                clip_dir / f"clip_{index:02d}_title.txt",
                title_font_path,
                title_style,
                preset,
                crf,
                log,
            )
            prepared = titled
        prepared_clips.append(prepared)
        posters.append(_extract_footage_poster(source, clip_dir / f"clip_{index:02d}.jpg", log))
        normalized_footage.append({"filename": filename, "title": title})
        update(f"FOOTAGE_PREP[{index:02d}]", 0.1 + ((index + 1) / len(footage)) * 0.55)

    if not prepared_clips:
        raise ValueError("No source footage is available to render")

    intro_file: Optional[Path] = None
    thumbnail_file: Optional[Path] = None
    if intro_enabled:
        intro_background = posters[0]
        if intro_background_image:
            requested_background = input_dir / "leader" / Path(str(intro_background_image)).name
            if requested_background.exists():
                intro_background = requested_background
                _record_media_asset(media_inputs, input_dir, intro_background, "intro-background")
        if lead_card_mode == "hyperframes":
            intro_file = _render_hyperframes_clip(
                str(hyperframes_binding.get("leadCard") or "lecrown-lead-card"),
                {
                    "image": intro_background.resolve().as_uri(),
                    "title": intro_title.split("\n", 1)[0] or pid,
                    "detail": " · ".join(line for line in intro_title.splitlines()[1:3] if line.strip()),
                    "micro": " · ".join(line for line in intro_title.splitlines()[3:] if line.strip()),
                    "lead_card_right_1": str(hyperframes_binding.get("leadCardRight1") or "Brokerage: LeCrown Properties"),
                    "lead_card_right_2": str(hyperframes_binding.get("leadCardRight2") or "Broker Jie Huang"),
                },
                work_dir / "hyperframes_intro.mp4",
                fps,
                preset,
                crf,
                log,
            )
            if thumbnail_enabled:
                thumbnail_file = _generate_youtube_thumbnail(
                    intro_file,
                    output_dir / "thumbnail.jpg",
                    log,
                    seek_seconds=1.35,
                )
        else:
            leader_template = _resolve_leader_template(input_dir, str(intro_leader_image) if intro_leader_image else None, log) if intro_leader_enabled else None
            if leader_template:
                _record_media_asset(media_inputs, input_dir, leader_template, "leader-template", stock_artwork=True)
            intro_file, thumbnail_file = _create_intro_card_assets(
                background_image=intro_background,
                leader_template=leader_template,
                title=intro_title,
                work_dir=work_dir,
                output_dir=output_dir,
                fps=fps,
                duration=intro_duration,
                title_font_path=title_font_path,
                preset=preset,
                crf=crf,
                log=log,
                thumbnail_enabled=thumbnail_enabled,
            )

    scene_files = list(prepared_clips)
    if transition_mode == "hyperframes" and len(prepared_clips) > 1:
        transition_titles = hyperframes_binding.get("transitionTitles") or {}
        interspersed: List[Path] = []
        for index, clip in enumerate(prepared_clips):
            interspersed.append(clip)
            if index >= len(prepared_clips) - 1:
                continue
            transition_file = _render_hyperframes_clip(
                str(hyperframes_binding.get("sceneTransition") or "lecrown-scene-transition"),
                {
                    "outgoing_image": posters[index].resolve().as_uri(),
                    "incoming_image": posters[index + 1].resolve().as_uri(),
                    "transition_title": str(
                        transition_titles.get(str(index))
                        or transition_titles.get(index)
                        or normalized_footage[index + 1].get("title")
                        or f"Clip {index + 2}"
                    ),
                },
                work_dir / f"hyperframes_footage_transition_{index:02d}.mp4",
                fps,
                preset,
                crf,
                log,
            )
            interspersed.append(transition_file)
        scene_files = interspersed
    if intro_file:
        scene_files.insert(0, intro_file)

    update("CONCAT", 0.8)
    final_path = output_dir / output_name
    assembled_path = final_path
    if captions_enabled:
        assembled_path = work_dir / f"uncaptioned_{Path(output_name).name}"
    elif final_path.with_suffix(".captions.json").is_file():
        assembled_path = work_dir / f"caption_off_{Path(output_name).name}"
    concat_output_path = work_dir / f"pre_logo_{Path(output_name).name}" if logo_enabled else assembled_path
    concat_inputs = [value for clip in scene_files for value in ("-i", str(clip))]
    run(
        [
            "ffmpeg", "-y", *concat_inputs, "-filter_complex", _normalized_concat_filter(len(scene_files), fps),
            "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", preset,
            "-crf", crf, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", str(concat_output_path),
        ],
        log,
    )
    if logo_enabled:
        resolved_logo = _resolve_logo_image(input_dir, str(logo_image) if logo_image else None, log)
        _record_media_asset(media_inputs, input_dir, resolved_logo, "logo-overlay", stock_artwork=True)
        _overlay_logo_on_video(
            concat_output_path,
            assembled_path,
            resolved_logo,
            logo_corner,
            logo_margin,
            preset,
            crf,
            log,
        )
    if captions_enabled:
        video_meta = scenes_doc.get("video") or scenes_doc.get("vid") or {}
        _apply_spoken_captions(
            assembled_path, final_path, work_dir, scene_files,
            narration_scripts=None,
            language=opts.get("ttsLanguage") or video_meta.get("language") or video_meta.get("lang"),
            fps=fps, preset=preset, crf=crf, log=log, progress=progress,
            content_windows=_caption_content_windows(scene_files, prepared_clips),
            width=canvas_width,
            height=canvas_height,
        )
    else:
        if assembled_path != final_path:
            os.replace(assembled_path, final_path)
        _retire_spoken_caption_sidecars(final_path)
    if thumbnail_file:
        _log(log, f"Thumbnail ready: {thumbnail_file}")
    manifest = _write_hyperframes_manifest(output_dir, output_name, hyperframes_binding)
    if manifest:
        _log(log, f"HyperFrames render map: {manifest.name}")
    _generate_selected_thumbnail(input_dir, output_dir, work_dir, scenes_doc, opts, output_name, log)
    _write_render_media_provenance(final_path, media_inputs)
    update("FINALIZE", 0.98)
    return final_path


def render_project(
    pid: str,
    storage_root: Path,
    opts: dict,
    output_name: str,
    log: Optional[LogFunc] = None,
    progress: Optional[ProgressFunc] = None,
) -> Path:
    """Render a project into an MP4 file."""

    def update(stage: str, value: float) -> None:
        if progress:
            progress(stage, value)

    project_root = _resolve_project_root(pid, storage_root)
    input_dir = project_root / "input"
    work_dir = project_root / "work"
    output_dir = project_root / "output"
    project_root.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    scenes_path = input_dir / "scenes.json"
    if not scenes_path.exists():
        raise FileNotFoundError(f"Scenes file missing: {scenes_path}")

    scenes_doc = json.loads(scenes_path.read_text("utf-8"))
    scenes = scenes_doc.get("scenes", [])
    source_footage = scenes_doc.get("sourceFootage", [])
    if not isinstance(source_footage, list):
        source_footage = []
    if source_footage:
        return _render_source_footage_project(
            pid, input_dir, work_dir, output_dir, source_footage, opts, scenes_doc,
            output_name, log, progress,
        )
    if not scenes:
        raise ValueError("No scenes or source footage defined in scenes.json")

    video_meta = scenes_doc.get("video") or scenes_doc.get("vid") or {}

    fps = int(opts.get("fps", DEFAULT_FPS))
    min_shot = float(opts.get("minShot", DEFAULT_MIN_SHOT))
    max_shot = float(opts.get("maxShot", DEFAULT_MAX_SHOT))
    preset = opts.get("preset", DEFAULT_PRESET)
    crf = str(opts.get("crf", DEFAULT_CRF))
    raw_title_style = opts.get("titleStyle")
    if hasattr(raw_title_style, "model_dump"):
        raw_title_style = raw_title_style.model_dump()
    title_style = dict(raw_title_style) if isinstance(raw_title_style, dict) else {}
    scripture_caption_enabled = _truthy(opts.get("scriptureCaptionEnabled"))
    captions_enabled = _truthy(opts.get("captionsEnabled"))
    voice_dir = opts.get("voiceDir")
    tts_api = (
        opts.get("ttsApi")
        or opts.get("tts_api")
        or video_meta.get("tts_api")
        or video_meta.get("api")
        or DEFAULT_TTS_API
    )
    tts_api = str(tts_api).lower() if tts_api else DEFAULT_TTS_API
    if tts_api in {"none", "off", "silent", "silence"}:
        tts_api = "none"
    elif tts_api in {"voice-gateway", "fortress-voice-gateway"}:
        tts_api = "voice-gateway"
    elif tts_api in {"azure-proxy", "azure_voice", "azure-voice"}:
        tts_api = "azure-proxy"
    elif tts_api in {"vibevoice-proxy", "vibevoice", "fortress-voice", "local-voice-api"}:
        tts_api = "vibevoice-proxy"
    elif tts_api not in {"xtts", "azure", "flite", "local"}:
        _log(log, f"Unknown TTS api '{tts_api}', falling back to local voice")
        tts_api = "flite"
    elif tts_api == "local":
        tts_api = "flite"
    def _sanitize(value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip().strip("'\"")

    azure_env_voice = _sanitize(os.getenv("AZURE_TTS_VOICE"))
    if tts_api == "azure":
        tts_voice_default = azure_env_voice
    elif tts_api == "flite":
        tts_voice_default = "kal"
    elif tts_api in {"voice-gateway", "vibevoice-proxy"}:
        tts_voice_default = VIBEVOICE_DEFAULT_SPEAKER
    else:
        tts_voice_default = DEFAULT_TTS_VOICE
    tts_voice = opts.get("tts") or video_meta.get("voice") or tts_voice_default
    if tts_api == "azure":
        azure_fallback = azure_env_voice or tts_voice_default or "en-US-AriaNeural"
        if not tts_voice or "-" not in str(tts_voice):
            if tts_voice:
                _log(
                    log,
                    "Azure TTS overriding non-Azure voice %r with %r"
                    % (tts_voice, azure_fallback),
                )
            tts_voice = azure_fallback
    tts_language = (
        opts.get("ttsLanguage")
        or video_meta.get("language")
        or video_meta.get("lang")
        or DEFAULT_TTS_LANGUAGE
    )
    if str(tts_language).lower().startswith("zh"):
        title_style.setdefault("fontFamily", "Noto Sans CJK SC")
    title_font_path = _resolve_title_font_from_style(title_style, project_root, log)
    intro_enabled = _truthy(opts.get("introEnabled") or opts.get("intro_enabled"))
    hyperframes_binding = opts.get("hyperframes") or scenes_doc.get("hyperframes")
    if not isinstance(hyperframes_binding, dict):
        hyperframes_binding = {}
    lead_card_mode = str(hyperframes_binding.get("leadCardMode") or "traditional").strip().lower()
    transition_mode = str(hyperframes_binding.get("sceneTransitionMode") or "traditional").strip().lower()
    info_meta = scenes_doc.get("info") if isinstance(scenes_doc.get("info"), dict) else {}
    if "introTitle" in opts or "intro_title" in opts:
        raw_intro_title = opts.get("introTitle") if "introTitle" in opts else opts.get("intro_title")
        intro_title = str(raw_intro_title or "").strip()
    else:
        intro_title = str(info_meta.get("name") or pid).strip()
    intro_leader_image = opts.get("introLeaderImage") or opts.get("intro_leader_image")
    intro_background_image = opts.get("introBackgroundImage") or opts.get("intro_background_image")
    intro_leader_enabled = _truthy(opts.get("introLeaderEnabled", opts.get("intro_leader_enabled", True)))
    try:
        intro_duration = float(opts.get("introDuration") or opts.get("intro_duration") or 1.0)
    except (TypeError, ValueError):
        intro_duration = 1.0
    intro_duration = max(0.1, intro_duration)
    thumbnail_enabled = _truthy(opts.get("thumbnailEnabled", True))
    logo_enabled = _truthy(opts.get("logoEnabled", True))
    logo_image = opts.get("logoImage") or opts.get("logo_image")
    logo_corner = str(opts.get("logoCorner") or opts.get("logo_corner") or "top-right")
    try:
        logo_margin = int(opts.get("logoMargin") or opts.get("logo_margin") or 24)
    except (TypeError, ValueError):
        logo_margin = 24
    logo_margin = max(0, logo_margin)
    _log(
        log,
        "Selected TTS api=%s voice=%s language=%s"
        % (tts_api, tts_voice or "<auto>", tts_language or "<default>"),
    )

    update("VALIDATE", 0.05)

    scene_files = []
    narration_scripts: Dict[Path, tuple[str, Optional[float]]] = {}
    media_inputs: List[Dict[str, Any]] = []

    for index, scene in enumerate(scenes):
        idx = f"{index:02d}"
        images = scene.get("images") or []
        if not images:
            raise ValueError(f"Scene {idx} has no images")

        voice_text = scene.get("VO", "")
        voice_path: Optional[Path] = None
        if voice_dir:
            candidates = [
                input_dir / voice_dir / f"{idx}.wav",
                input_dir / voice_dir / f"{idx}.mp3",
                input_dir / voice_dir / f"scene_{idx}.wav",
                input_dir / voice_dir / f"scene_{idx}.mp3",
            ]
            voice_path = next((c for c in candidates if c.exists()), None)

        audio_wav = work_dir / f"scene_{idx}.wav"
        synthesized_provider: Optional[str] = None
        update("AUDIO_PREP", 0.1 + index * 0.02)
        if voice_path is None:
            if tts_api == "none":
                duration = estimate_seconds(voice_text)
                _log(log, f"Scene {idx}: TTS disabled; generating {duration:.1f}s silence")
                _write_silence(audio_wav, duration, log)
            elif voice_text.strip():
                try:
                    if tts_api == "flite":
                        _synthesize_flite(voice_text, audio_wav, tts_voice, log)
                    elif tts_api == "voice-gateway":
                        _synthesize_voice_gateway(
                            voice_text,
                            audio_wav,
                            project_id=pid,
                            voice=tts_voice or None,
                            language=tts_language,
                            log=log,
                        )
                    elif tts_api == "azure-proxy":
                        _synthesize_azure_voice_proxy(
                            voice_text,
                            audio_wav,
                            project_id=pid,
                            voice=tts_voice or None,
                            language=tts_language,
                            log=log,
                        )
                    elif tts_api == "vibevoice-proxy":
                        _synthesize_vibevoice_proxy(
                            voice_text,
                            audio_wav,
                            project_id=pid,
                            voice=tts_voice or None,
                            log=log,
                        )
                    elif tts_api == "azure":
                        synthesize_azure(
                            voice_text,
                            audio_wav,
                            voice=tts_voice or None,
                            language=tts_language,
                            log=log,
                        )
                    else:
                        synthesize_xtts(
                            voice_text,
                            audio_wav,
                            voice=tts_voice or DEFAULT_TTS_VOICE,
                            language=tts_language,
                            log=log,
                        )
                    synthesized_provider = tts_api
                except TTSConfigurationError as exc:
                    if tts_api in {"voice-gateway", "vibevoice-proxy", "azure-proxy"}:
                        raise RuntimeError(
                            f"{tts_api} failed for scene {idx}; refusing to mix a fallback voice into this render: {exc}"
                        ) from exc
                    _log(
                        log,
                        f"Scene {idx}: {exc}; falling back to local voice",
                    )
                    try:
                        _synthesize_flite(voice_text, audio_wav, tts_voice, log)
                        synthesized_provider = "flite"
                    except Exception as flite_exc:  # noqa: BLE001
                        duration = estimate_seconds(voice_text)
                        _log(
                            log,
                            f"Scene {idx}: local voice failed ({flite_exc}); generating {duration:.1f}s timed silence",
                        )
                        _write_silence(audio_wav, duration, log)
                except Exception as exc:  # noqa: BLE001
                    api_label = tts_api.upper() if tts_api else "TTS"
                    raise RuntimeError(
                        f"{api_label} synthesis failed for scene {idx}: {exc}"
                    ) from exc
            else:
                if voice_text.strip():
                    _log(
                        log,
                        f"Scene {idx}: no TTS voice configured; generating silence",
                    )
                duration = estimate_seconds(voice_text)
                _write_silence(audio_wav, duration, log)
        else:
            _record_media_asset(media_inputs, input_dir, voice_path, "prerecorded-narration")
            run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(voice_path),
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    str(audio_wav),
                ],
                log,
            )

        if synthesized_provider:
            media_inputs.append({
                "filename": f"work/{audio_wav.name}",
                "kind": "synthesized-narration",
                "provider": synthesized_provider,
                "status": "ai",
                "isAigc": True,
                "reasons": [f"Narration for scene {idx} was synthesized with {synthesized_provider}."],
                "sha256": hashlib.sha256(audio_wav.read_bytes()).hexdigest() if audio_wav.is_file() else None,
            })

        audio_duration = ffprobe_duration(audio_wav) or estimate_seconds(voice_text)
        timeline_durations = _timeline_durations(
            scene,
            images,
            fps,
            audio_duration,
            idx,
            log,
        )
        if timeline_durations:
            per_image_durations = timeline_durations
            _log(
                log,
                "Scene %s: using timeline durations (total %.3fs)"
                % (idx, sum(per_image_durations)),
            )
        else:
            per_image_durations = _default_image_durations(
                scene,
                len(images),
                min_shot,
                audio_duration,
            )
            _log(
                log,
                (
                    "Scene %s: using narration-matched durations "
                    "(audio %.3fs, visual %.3fs across %d image%s)"
                )
                % (
                    idx,
                    audio_duration,
                    sum(per_image_durations),
                    len(images),
                    "" if len(images) == 1 else "s",
                ),
            )
        image_headers = _timeline_headers(scene, images)
        image_videos = _timeline_videos(scene, images)

        temp_dir = work_dir / f"scene_{idx}"
        temp_dir.mkdir(exist_ok=True)
        segment_paths = []

        for img_index, (image_name, duration_seconds) in enumerate(zip(images, per_image_durations)):
            image_path = input_dir / "images" / image_name
            if not image_path.exists():
                raise FileNotFoundError(f"Missing image for scene {idx}: {image_name}")
            frames = max(1, round(duration_seconds * fps))
            segment = temp_dir / f"seg_{img_index:02d}.mp4"
            motion_name = image_videos.get(image_name)
            timeline_entry = _timeline_image_entry(scene, image_name)
            if motion_name:
                motion_path = input_dir / "motion" / motion_name
                if not motion_path.exists():
                    raise FileNotFoundError(f"Missing motion clip for scene {idx}: {motion_name}")
                generation = {"motionGeneration": timeline_entry["motionGeneration"]} if timeline_entry.get("video") == motion_name and timeline_entry.get("motionGeneration") else None
                _record_media_asset(media_inputs, input_dir, motion_path, "scene-motion", generation)
                motion_duration = ffprobe_duration(motion_path)
                visual_duration = max(duration_seconds, motion_duration)
                speed_factor = visual_duration / motion_duration if motion_duration > 0 else 1.0
                motion_filter = _fit_image_frame_filter("0:v", "v").replace(
                    ",setsar=1",
                    f",setpts={speed_factor:.8f}*PTS,setsar=1",
                )
                _log(
                    log,
                    (
                        "Scene %s: playing motion once and stretching %.3fs to %.3fs "
                        "so its final frame becomes the next scene handoff"
                    )
                    % (idx, motion_duration, visual_duration),
                )
                run([
                    "ffmpeg", "-y", "-i", str(motion_path),
                    "-t", f"{visual_duration:.3f}", "-filter_complex", motion_filter,
                    "-map", "[v]", "-an", "-c:v", "libx264", "-preset", preset, "-crf", crf,
                    "-pix_fmt", "yuv420p", str(segment),
                ], log)
                duration_seconds = visual_duration
            else:
                generation = {"imageGeneration": timeline_entry["imageGeneration"]} if timeline_entry.get("imageGeneration") else None
                _record_media_asset(media_inputs, input_dir, image_path, "scene-image", generation)
                filter_complex = _fit_image_frame_filter("0:v", "v")
                run(
                    [
                        "ffmpeg", "-y", "-loop", "1", "-i", str(image_path),
                        "-filter_complex", filter_complex, "-frames:v", str(frames), "-map", "[v]",
                        "-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p", str(segment),
                    ],
                    log,
                )
            image_header = image_headers.get(image_name, "")
            if scripture_caption_enabled:
                reference = str(scene.get("title") or image_header).strip()
                verse_text = str(scene.get("VO") or scene.get("description") or "").strip()
                image_header = "\n".join(part for part in (reference, verse_text) if part)
            if image_header:
                titled_segment = temp_dir / f"seg_{img_index:02d}_titled.mp4"
                header_file = temp_dir / f"seg_{img_index:02d}_header.txt"
                _log(log, f"Scene {idx}: overlaying image header '{image_header}' on {image_name}")
                _overlay_title(
                    segment,
                    titled_segment,
                    image_header,
                    header_file,
                    title_font_path,
                    title_style,
                    preset,
                    crf,
                    log,
                )
                segment = titled_segment
            _log(
                log,
                (
                    "Scene {idx}: added segment {name} from {image} "
                    "({seconds:.3f}s, {frames} frames)"
                ).format(
                    idx=idx,
                    name=segment.name,
                    image=image_name,
                    seconds=duration_seconds,
                    frames=frames,
                ),
            )
            segment_paths.append(segment)

        update(f"SCENE_BUILD[{idx}]", 0.2 + (index / max(1, len(scenes))) * 0.6)
        silent_scene = temp_dir / "scene_silent.mp4"
        concat_list = temp_dir / "segments.txt"
        concat_lines = []
        for seg in segment_paths:
            escaped = str(seg.resolve()).replace("'", "'\\''")
            concat_lines.append(f"file '{escaped}'")
            duration = ffprobe_duration(seg)
            _log(
                log,
                (
                    "Scene {idx}: appending {name} to concat list "
                    "({seconds:.3f}s)"
                ).format(
                    idx=idx,
                    name=seg.name,
                    seconds=duration,
                ),
            )
        concat_list.write_text("\n".join(concat_lines), encoding="utf-8")

        run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                "-c:v",
                "libx264",
                "-preset",
                preset,
                "-crf",
                crf,
                "-pix_fmt",
                "yuv420p",
                str(silent_scene),
            ],
            log,
        )

        scene_file = work_dir / f"scene_{idx}.mp4"
        title_text = str(scene.get("title", "")).strip()
        titled_scene_source = silent_scene
        if title_text and not image_headers and _truthy(scene.get("showTitle", True)):
            title_file = temp_dir / "title.txt"
            titled_scene = temp_dir / "scene_titled.mp4"
            _log(log, f"Scene {idx}: overlaying title '{title_text}'")
            if title_style:
                tracked = {key: title_style.get(key) for key in ("fontFamily", "fontSize", "fill", "outline", "position") if title_style.get(key) is not None}
                if tracked:
                    _log(log, f"Scene {idx}: title style overrides {tracked}")
            _overlay_title(
                silent_scene,
                titled_scene,
                title_text,
                title_file,
                title_font_path,
                title_style,
                preset,
                crf,
                log,
            )
            titled_scene_source = titled_scene

        run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(titled_scene_source),
                "-i",
                str(audio_wav),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-af",
                "apad",
                "-shortest",
                str(scene_file),
            ],
            log,
        )
        scene_files.append(scene_file)
        if captions_enabled:
            narration_scripts[scene_file] = (
                voice_text,
                audio_duration if voice_path is not None or synthesized_provider else None,
            )

    update("CONCAT", 0.9)
    thumbnail_file: Optional[Path] = None
    intro_file: Optional[Path] = None
    if intro_enabled and scenes:
        first_images = scenes[0].get("images") or []
        first_image_name = first_images[0] if first_images else None
        if first_image_name:
            first_image = input_dir / "images" / first_image_name
            intro_background = first_image
            if intro_background_image:
                requested_background = input_dir / "leader" / Path(str(intro_background_image)).name
                if requested_background.exists():
                    intro_background = requested_background
                else:
                    _log(log, f"Requested intro background {requested_background.name} is missing; using first scene")
            generation = _timeline_image_entry(scenes[0], first_image_name).get("imageGeneration") if intro_background == first_image else None
            _record_media_asset(media_inputs, input_dir, intro_background, "intro-background", {"imageGeneration": generation} if generation else None)
            if lead_card_mode == "hyperframes":
                intro_file = _render_hyperframes_clip(
                    str(hyperframes_binding.get("leadCard") or "lecrown-lead-card"),
                    {
                        "image": intro_background.resolve().as_uri(),
                        "title": intro_title.split("\n", 1)[0] or pid,
                        "detail": " · ".join(line for line in intro_title.splitlines()[1:3] if line.strip()),
                        "micro": " · ".join(line for line in intro_title.splitlines()[3:] if line.strip()),
                        "lead_card_right_1": str(hyperframes_binding.get("leadCardRight1") or "Brokerage: LeCrown Properties"),
                        "lead_card_right_2": str(hyperframes_binding.get("leadCardRight2") or "Broker Jie Huang"),
                    },
                    work_dir / "hyperframes_intro.mp4",
                    fps,
                    preset,
                    crf,
                    log,
                )
                if thumbnail_enabled:
                    thumbnail_file = _generate_youtube_thumbnail(
                        intro_file,
                        output_dir / "thumbnail.jpg",
                        log,
                        seek_seconds=1.35,
                    )
            else:
                leader_template = (
                    _resolve_leader_template(input_dir, str(intro_leader_image) if intro_leader_image else None, log)
                    if intro_leader_enabled
                    else None
                )
                if leader_template:
                    _record_media_asset(media_inputs, input_dir, leader_template, "leader-template", stock_artwork=True)
                intro_file, thumbnail_file = _create_intro_card_assets(
                    background_image=intro_background,
                    leader_template=leader_template,
                    title=intro_title,
                    work_dir=work_dir,
                    output_dir=output_dir,
                    fps=fps,
                    duration=intro_duration,
                    title_font_path=title_font_path,
                    preset=preset,
                    crf=crf,
                    log=log,
                    thumbnail_enabled=thumbnail_enabled,
                )
            scene_files.insert(0, intro_file)
            if thumbnail_file:
                _log(log, f"Thumbnail ready: {thumbnail_file}")
        else:
            _log(log, "Intro card requested, but first scene has no image; skipping intro")

    if transition_mode == "hyperframes" and len(scenes) > 1:
        rendered_scene_files: List[Path] = []
        transition_titles = hyperframes_binding.get("transitionTitles") or {}
        content_scene_files = scene_files[1:] if intro_file else scene_files
        for index, scene_file in enumerate(content_scene_files):
            rendered_scene_files.append(scene_file)
            if index >= len(scenes) - 1:
                continue
            current_images = scenes[index].get("images") or []
            next_images = scenes[index + 1].get("images") or []
            if not current_images or not next_images:
                raise ValueError(f"Cannot render HyperFrames transition after scene {index:02d}: missing adjacent image")
            for adjacent_scene, adjacent_name in ((scenes[index], current_images[-1]), (scenes[index + 1], next_images[0])):
                generation = _timeline_image_entry(adjacent_scene, adjacent_name).get("imageGeneration")
                _record_media_asset(media_inputs, input_dir, input_dir / "images" / adjacent_name, "transition-image", {"imageGeneration": generation} if generation else None)
            transition_file = _render_hyperframes_clip(
                str(hyperframes_binding.get("sceneTransition") or "lecrown-scene-transition"),
                {
                    "outgoing_image": (input_dir / "images" / current_images[-1]).resolve().as_uri(),
                    "incoming_image": (input_dir / "images" / next_images[0]).resolve().as_uri(),
                    "transition_title": str(
                        transition_titles.get(str(index))
                        or transition_titles.get(index)
                        or scenes[index + 1].get("title")
                        or f"Scene {index + 2}"
                    ),
                },
                work_dir / f"hyperframes_transition_{index:02d}.mp4",
                fps,
                preset,
                crf,
                log,
            )
            rendered_scene_files.append(transition_file)
        scene_files = ([intro_file] if intro_file else []) + rendered_scene_files

    final_path = output_dir / output_name
    assembled_path = final_path
    if captions_enabled:
        assembled_path = work_dir / f"uncaptioned_{Path(output_name).name}"
    elif final_path.with_suffix(".captions.json").is_file():
        assembled_path = work_dir / f"caption_off_{Path(output_name).name}"
    concat_output_path = assembled_path
    if logo_enabled:
        concat_output_path = work_dir / f"pre_logo_{Path(output_name).name}"
    concat_inputs: List[str] = []
    for scene_file in scene_files:
        concat_inputs.extend(["-i", str(scene_file)])

    concat_filter = _normalized_concat_filter(len(scene_files), fps)

    run(
        [
            "ffmpeg",
            "-y",
            *concat_inputs,
            "-filter_complex",
            concat_filter,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            crf,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(concat_output_path),
        ],
        log,
    )

    if logo_enabled:
        logo_path = _resolve_logo_image(input_dir, str(logo_image) if logo_image else None, log)
        _record_media_asset(media_inputs, input_dir, logo_path, "logo-overlay", stock_artwork=True)
        _overlay_logo_on_video(
            concat_output_path,
            assembled_path,
            logo_path,
            logo_corner,
            logo_margin,
            preset,
            crf,
            log,
        )

    if captions_enabled:
        _apply_spoken_captions(
            assembled_path, final_path, work_dir, scene_files,
            narration_scripts=narration_scripts,
            language=tts_language,
            fps=fps, preset=preset, crf=crf, log=log, progress=progress,
        )
    else:
        if assembled_path != final_path:
            os.replace(assembled_path, final_path)
        _retire_spoken_caption_sidecars(final_path)

    hyperframes_manifest = _write_hyperframes_manifest(output_dir, output_name, hyperframes_binding)
    if hyperframes_manifest:
        _log(log, f"HyperFrames render map: {hyperframes_manifest.name}")

    _generate_selected_thumbnail(input_dir, output_dir, work_dir, scenes_doc, opts, output_name, log)
    _write_render_media_provenance(final_path, media_inputs)
    update("FINALIZE", 0.98)
    return final_path
