from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from PIL import Image, UnidentifiedImageError

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
load_dotenv()  # Also respect CWD .env if started from elsewhere

APP_NAME = "ArliAI Unified Roleplay & SD.Next Bridge"
APP_VERSION = "2.1.0"

ARLIAI_BASE_URL = os.getenv("ARLIAI_BASE_URL", "https://api.arliai.com").rstrip("/")
BRIDGE_PUBLIC_URL = os.getenv("BRIDGE_PUBLIC_URL", "http://127.0.0.1:8787").rstrip("/")

# Separate ArliAI Image vs Text keys (ArliAI Plus scopes them separately).
# Set ARLIAI_TEXT_API_KEY explicitly for /v1/chat/completions & VLM identity extraction.
# For legacy single-key accounts, set ALLOW_SHARED_ARLIAI_KEY=true.
ARLIAI_IMAGE_API_KEY = (
    os.getenv("ARLIAI_IMAGE_API_KEY", "").strip()
    or os.getenv("ARLIAI_API_KEY", "").strip()
)
ALLOW_SHARED_ARLIAI_KEY = os.getenv("ALLOW_SHARED_ARLIAI_KEY", "false").lower() in {
    "1",
    "true",
    "yes",
    "on",
}
ARLIAI_TEXT_API_KEY = os.getenv("ARLIAI_TEXT_API_KEY", "").strip() or (
    ARLIAI_IMAGE_API_KEY if ALLOW_SHARED_ARLIAI_KEY else ""
)
BRIDGE_API_KEY = os.getenv("BRIDGE_API_KEY", "").strip()

DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "Qwen-Image-Edit-2511").strip()
DEFAULT_TEXT_MODEL = os.getenv("DEFAULT_TEXT_MODEL", "").strip()

# Model list mode:
#   - "auto" or "*" -> dynamically discover from ArliAI API and filter eligible models
#   - comma-separated IDs -> strict explicit allowlist from .env
_raw_bridge_models = os.getenv("BRIDGE_MODELS", "auto").strip()
IMAGE_MODELS_AUTO = _raw_bridge_models.lower() in {"", "auto", "*"}
STATIC_BRIDGE_MODELS = (
    []
    if IMAGE_MODELS_AUTO
    else [m.strip() for m in _raw_bridge_models.split(",") if m.strip()]
)
BRIDGE_MODELS_DENY = {
    m.strip() for m in os.getenv("BRIDGE_MODELS_DENY", "").split(",") if m.strip()
}

_raw_text_models = os.getenv("TEXT_MODELS", "auto").strip()
TEXT_MODELS_AUTO = _raw_text_models.lower() in {"", "auto", "*"}
STATIC_TEXT_MODELS = (
    []
    if TEXT_MODELS_AUTO
    else [m.strip() for m in _raw_text_models.split(",") if m.strip()]
)
TEXT_MODELS_DENY = {
    m.strip() for m in os.getenv("TEXT_MODELS_DENY", "").split(",") if m.strip()
}

MODEL_CACHE_TTL_SECONDS = float(os.getenv("MODEL_CACHE_TTL_SECONDS", "120"))

_models_cfg_raw = os.getenv("MODELS_CONFIG_PATH", "models_config.json").strip()
MODELS_CONFIG_PATH = (
    Path(_models_cfg_raw)
    if Path(_models_cfg_raw).is_absolute()
    else BASE_DIR / _models_cfg_raw
)

_data_dir_raw = os.getenv("DATA_DIR", "data").strip()
DATA_DIR = (
    Path(_data_dir_raw) if Path(_data_dir_raw).is_absolute() else BASE_DIR / _data_dir_raw
)
AVATARS_DIR = DATA_DIR / "avatars"
IDENTITIES_DIR = DATA_DIR / "identities"
OUTPUTS_DIR = DATA_DIR / "outputs"
CARDS_INBOX_DIR = BASE_DIR.parent / "cards_inbox"
OPENWEBUI_DB_PATH = Path(
    os.getenv(
        "OPENWEBUI_DB_PATH",
        str(Path(os.getenv("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "open-webui" / "data" / "webui.db"),
    )
)
CARD_TOOL_IDS = ["arli_selfie_tool"]

MAX_IMAGE_PIXELS = int(os.getenv("MAX_IMAGE_PIXELS", "3000000"))
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(20 * 1024 * 1024)))
DEFAULT_SIZE = os.getenv("DEFAULT_SIZE", "1024x1536").strip()


def _opt_int_env(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    return int(raw)


def _opt_float_env(name: str) -> float | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    return float(raw)


def _opt_str_env(name: str) -> str | None:
    raw = os.getenv(name, "").strip()
    return raw or None


DEFAULT_STEPS = _opt_int_env("DEFAULT_STEPS")
DEFAULT_CFG = _opt_float_env("DEFAULT_CFG")
DEFAULT_SAMPLER = _opt_str_env("DEFAULT_SAMPLER")
DEFAULT_DENOISING_STRENGTH = _opt_float_env("DEFAULT_DENOISING_STRENGTH")
DEFAULT_NEGATIVE_PROMPT = _opt_str_env("DEFAULT_NEGATIVE_PROMPT")

ENABLE_VLM_IDENTITY = os.getenv("ENABLE_VLM_IDENTITY", "true").lower() in {
    "1",
    "true",
    "yes",
    "on",
}
VLM_IDENTITY_MODEL = os.getenv("VLM_IDENTITY_MODEL", "").strip()

AUTO_STRIP_VISION_ON_400 = os.getenv("AUTO_STRIP_VISION_ON_400", "true").lower() in {
    "1",
    "true",
    "yes",
    "on",
}
AUTO_STRIP_TOOLS_ON_400 = os.getenv("AUTO_STRIP_TOOLS_ON_400", "true").lower() in {
    "1",
    "true",
    "yes",
    "on",
}
ALLOW_GENERATION = os.getenv("ALLOW_GENERATION", "false").lower() in {
    "1",
    "true",
    "yes",
    "on",
}

UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT_SECONDS", "600"))
IMAGE_TIMEOUT = float(os.getenv("IMAGE_TIMEOUT_SECONDS", str(UPSTREAM_TIMEOUT)))
TEXT_TIMEOUT = float(os.getenv("TEXT_TIMEOUT_SECONDS", "120"))
VLM_IDENTITY_TIMEOUT = float(os.getenv("VLM_IDENTITY_TIMEOUT_SECONDS", "45"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("arliai_sdnext_bridge")

# ---------------------------------------------------------------------------
# Unified 1/1 concurrency scheduler shared across ALL text + image endpoints
# ---------------------------------------------------------------------------
request_lock = asyncio.Lock()

_queue_stats: dict[str, Any] = {
    "waiting": 0,
    "active": None,
    "total_serialized": 0,
    "max_concurrency_observed": 0,
    "current_in_flight": 0,
    "recent": deque(maxlen=50),
}

_models_config_cache: dict[str, Any] = {"mtime": None, "models": {}}
_live_catalog_cache: dict[str, Any] = {
    "image_fetched_at": 0.0,
    "image_models": [],
    "image_details": [],
    "image_error": None,
    "text_fetched_at": 0.0,
    "text_models": [],
    "text_error": None,
}

_IDENTITY_SYSTEM_PROMPT = (
    "You extract permanent visual identity traits for consistent photorealistic "
    "character selfies. Answer in English as ONE concise paragraph (50-110 words). "
    "Include ONLY permanent traits: apparent adult age, face shape, eyes, eyebrows, "
    "nose, lips, hair color/length/style/parting, skin tone, freckles/moles/distinctive "
    "marks, and natural build. NEVER mention clothing, pose, expression, background, "
    "lighting, or camera style. Output ONLY the description."
)

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_VISION_ERR_RE = re.compile(
    r"(image|vision|multimodal|image_url|content.+list|unsupported.+content|media)",
    re.IGNORECASE,
)
_TOOL_ERR_RE = re.compile(
    r"(tool|function|schema|tool_choice|functions)",
    re.IGNORECASE,
)


def _ensure_dirs() -> None:
    for d in (AVATARS_DIR, IDENTITIES_DIR, OUTPUTS_DIR, CARDS_INBOX_DIR, CARDS_INBOX_DIR / "imported"):
        d.mkdir(parents=True, exist_ok=True)


def _card_parser():
    scripts_dir = BASE_DIR.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import import_png_card

    return import_png_card


def _import_card_file(path: Path) -> dict[str, Any]:
    parser = _card_parser()
    card, avatar_bytes = parser.parse_png_card(path)
    avatar_path = parser.register_avatar_in_bridge_dir(card, avatar_bytes, DATA_DIR)
    text_models = _live_catalog_cache.get("text_models") or STATIC_TEXT_MODELS
    base_model_id = DEFAULT_TEXT_MODEL or (text_models[0] if text_models else "")
    result = parser.register_model_in_openwebui_db(
        card,
        avatar_bytes,
        db_path=OPENWEBUI_DB_PATH,
        base_model_id=base_model_id,
        tool_ids=CARD_TOOL_IDS,
    )
    return {**result, "avatar_path": str(avatar_path), "source": path.name}


async def _import_inbox_loop() -> None:
    while True:
        for card_path in CARDS_INBOX_DIR.glob("*"):
            if not card_path.is_file() or not card_path.name.lower().endswith(".card.png"):
                continue
            try:
                result = await asyncio.to_thread(_import_card_file, card_path)
                dest = CARDS_INBOX_DIR / "imported" / card_path.name
                if dest.exists():
                    dest = dest.with_name(f"{dest.stem}_{int(time.time())}{dest.suffix}")
                shutil.move(str(card_path), str(dest))
                logger.info("Imported inbox character %s (%s)", result["id"], dest.name)
            except Exception as exc:
                logger.warning("Card inbox import failed for %s: %s", card_path.name, exc)
        await asyncio.sleep(3)


def _require_config() -> None:
    missing = []
    if not ARLIAI_IMAGE_API_KEY and not ARLIAI_TEXT_API_KEY:
        missing.append("ARLIAI_API_KEY (or ARLIAI_IMAGE_API_KEY / ARLIAI_TEXT_API_KEY)")
    if not BRIDGE_API_KEY:
        missing.append("BRIDGE_API_KEY")
    if missing:
        raise RuntimeError("Missing required environment variables: " + ", ".join(missing))


def _load_models_config() -> dict[str, dict[str, Any]]:
    if not MODELS_CONFIG_PATH.exists():
        return {}
    try:
        mtime = MODELS_CONFIG_PATH.stat().st_mtime
        if _models_config_cache["mtime"] == mtime:
            return _models_config_cache["models"]
        raw = json.loads(MODELS_CONFIG_PATH.read_text(encoding="utf-8"))
        models_map = raw.get("models", raw) if isinstance(raw, dict) else {}
        if not isinstance(models_map, dict):
            return {}
        cleaned = {
            str(k).strip(): v
            for k, v in models_map.items()
            if isinstance(v, dict) and not str(k).startswith("_")
        }
        _models_config_cache["mtime"] = mtime
        _models_config_cache["models"] = cleaned
        return cleaned
    except Exception as exc:
        logger.warning("Failed to load models_config.json: %s", exc)
        return _models_config_cache.get("models", {})


# ---------------------------------------------------------------------------
# Live Catalog Discovery (auto-filters SD.Next supportsImg2Img=true models)
# ---------------------------------------------------------------------------
def _extract_model_list(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "models"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


async def _get_live_image_models(request: Request, *, force: bool = False) -> list[str]:
    if not IMAGE_MODELS_AUTO:
        return [m for m in STATIC_BRIDGE_MODELS if m not in BRIDGE_MODELS_DENY]

    now = time.time()
    age = now - _live_catalog_cache["image_fetched_at"]
    if not force and _live_catalog_cache["image_models"] and age < MODEL_CACHE_TTL_SECONDS:
        return [m for m in _live_catalog_cache["image_models"] if m not in BRIDGE_MODELS_DENY]

    if not ARLIAI_IMAGE_API_KEY:
        return [DEFAULT_MODEL] if DEFAULT_MODEL else []

    try:
        resp = await request.app.state.http.get(
            f"{ARLIAI_BASE_URL}/v1/img-models",
            headers={"Authorization": f"Bearer {ARLIAI_IMAGE_API_KEY}"},
            timeout=httpx.Timeout(20.0, connect=10.0),
        )
        if resp.is_error:
            raise RuntimeError(f"HTTP {resp.status_code}")
        payload = resp.json()
        entries = _extract_model_list(payload)
        eligible: list[str] = []
        details: list[dict[str, Any]] = []
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            mid = str(raw.get("model_name") or raw.get("id") or raw.get("title") or "").strip()
            engine = str(raw.get("engine") or "").strip().lower()
            supports_i2i = bool(raw.get("supportsImg2Img") or raw.get("supports_img2img"))
            if not mid:
                continue
            details.append(
                {
                    "id": mid,
                    "engine": engine or "unknown",
                    "modelType": raw.get("modelType"),
                    "supportsImg2Img": supports_i2i,
                    "supportsInpaint": bool(raw.get("supportsInpaint")),
                    "defaults": raw.get("defaults"),
                    "eligible": (engine == "sdnext" and supports_i2i and mid not in BRIDGE_MODELS_DENY),
                }
            )
            if engine == "sdnext" and supports_i2i and mid not in eligible:
                eligible.append(mid)
        _live_catalog_cache["image_fetched_at"] = now
        _live_catalog_cache["image_models"] = eligible
        _live_catalog_cache["image_details"] = details
        _live_catalog_cache["image_error"] = None
        logger.info("Live image catalog refreshed: %d eligible SD.Next img2img models", len(eligible))
    except Exception as exc:
        _live_catalog_cache["image_error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("Failed to refresh live /v1/img-models (%s); using fallback cache", exc)

    cached = _live_catalog_cache["image_models"]
    if cached:
        return [m for m in cached if m not in BRIDGE_MODELS_DENY]
    # Safe fallback if upstream catalog is temporarily unreachable
    cfg_models = list(_load_models_config().keys())
    return [m for m in (cfg_models or [DEFAULT_MODEL]) if m and m not in BRIDGE_MODELS_DENY]


async def _get_live_text_models(request: Request, *, force: bool = False) -> list[str]:
    if not TEXT_MODELS_AUTO:
        return [m for m in STATIC_TEXT_MODELS if m not in TEXT_MODELS_DENY]

    now = time.time()
    age = now - _live_catalog_cache["text_fetched_at"]
    if not force and _live_catalog_cache["text_models"] and age < MODEL_CACHE_TTL_SECONDS:
        return [m for m in _live_catalog_cache["text_models"] if m not in TEXT_MODELS_DENY]

    if not ARLIAI_TEXT_API_KEY:
        return [DEFAULT_TEXT_MODEL] if DEFAULT_TEXT_MODEL else []

    try:
        resp = await request.app.state.http.get(
            f"{ARLIAI_BASE_URL}/v1/models",
            headers={"Authorization": f"Bearer {ARLIAI_TEXT_API_KEY}"},
            timeout=httpx.Timeout(20.0, connect=10.0),
        )
        if resp.is_error:
            raise RuntimeError(f"HTTP {resp.status_code}")
        payload = resp.json()
        entries = _extract_model_list(payload)
        found: list[str] = []
        for raw in entries:
            mid = str(raw.get("id") if isinstance(raw, dict) else raw).strip()
            if mid and mid not in found:
                found.append(mid)
        _live_catalog_cache["text_fetched_at"] = now
        _live_catalog_cache["text_models"] = found
        _live_catalog_cache["text_error"] = None
        logger.info("Live text catalog refreshed: %d models", len(found))
    except Exception as exc:
        _live_catalog_cache["text_error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("Failed to refresh live /v1/models (%s); using fallback cache", exc)

    cached = _live_catalog_cache["text_models"]
    if cached:
        return [m for m in cached if m not in TEXT_MODELS_DENY]
    return [DEFAULT_TEXT_MODEL] if DEFAULT_TEXT_MODEL else []


async def _ensure_image_model_allowed(request: Request, model: str | None) -> str:
    chosen = (model or DEFAULT_MODEL).strip()
    if not chosen:
        raise HTTPException(status_code=400, detail="No image model configured")
    allowed = await _get_live_image_models(request, force=False)
    if chosen not in allowed and IMAGE_MODELS_AUTO:
        # Refresh once in case ArliAI just enabled a brand-new img2img model.
        allowed = await _get_live_image_models(request, force=True)
    if chosen not in allowed:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Model '{chosen}' is not enabled/eligible on this bridge. "
                f"Available SD.Next img2img models: {', '.join(allowed)}"
            ),
        )
    return chosen


def _sanitize_slug(raw: str, label: str = "character_id") -> str:
    cleaned = _SAFE_ID_RE.sub("_", (raw or "").strip()).strip("._-")
    if not cleaned or len(cleaned) > 120:
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return cleaned


def _safe_child_path(base_dir: Path, filename: str) -> Path:
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    resolved_base = base_dir.resolve()
    candidate = (resolved_base / filename).resolve()
    if candidate.parent != resolved_base:
        raise HTTPException(status_code=400, detail="Invalid path")
    return candidate


def _auth(request: Request) -> None:
    authorization = request.headers.get("authorization", "")
    expected = f"Bearer {BRIDGE_API_KEY}"
    if not BRIDGE_API_KEY or authorization != expected:
        raise HTTPException(status_code=401, detail="Invalid bridge API key")


def _clean_think_tags(text: str) -> str:
    return re.sub(r"<think>[\s\S]*?</think>", "", text or "", flags=re.IGNORECASE).strip()


def _merge_negative_prompts(*parts: str | None) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for raw in parts:
        if not raw:
            continue
        for item in str(raw).split(","):
            clean = item.strip()
            if not clean:
                continue
            key = clean.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(clean)
    return ", ".join(out)


def _body_has_vision_parts(body: dict[str, Any]) -> bool:
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return False
    for m in msgs:
        if isinstance(m, dict) and isinstance(m.get("content"), list):
            for part in m["content"]:
                if isinstance(part, dict) and part.get("type") in {"image_url", "input_image"}:
                    return True
    return False


def _strip_vision_parts(body: dict[str, Any]) -> dict[str, Any]:
    new_body = dict(body)
    new_msgs: list[Any] = []
    for m in body.get("messages", []):
        if isinstance(m, dict) and isinstance(m.get("content"), list):
            texts: list[str] = []
            had_img = False
            for part in m["content"]:
                if isinstance(part, dict):
                    if part.get("type") == "text" and isinstance(part.get("text"), str):
                        texts.append(part["text"])
                    elif part.get("type") in {"image_url", "input_image"}:
                        had_img = True
                elif isinstance(part, str):
                    texts.append(part)
            joined = "\n".join(t for t in texts if t.strip()).strip()
            if had_img:
                note = "[Imagen omitida: el modelo de texto seleccionado no soporta visión]"
                joined = f"{joined}\n{note}".strip() if joined else note
            nm = dict(m)
            nm["content"] = joined
            new_msgs.append(nm)
        else:
            new_msgs.append(m)
    new_body["messages"] = new_msgs
    return new_body


def _decode_data_image(value: str) -> bytes:
    raw = value.strip()
    if raw.startswith("data:"):
        try:
            raw = raw.split(",", 1)[1]
        except IndexError as exc:
            raise HTTPException(status_code=400, detail="Malformed data URL") from exc
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Image is not valid Base64") from exc
    if not data:
        raise HTTPException(status_code=400, detail="Empty image")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Image exceeds MAX_UPLOAD_BYTES")
    return data


def _inspect_or_downscale(data: bytes, max_pixels: int | None = None) -> tuple[bytes, int, int, str]:
    cap = max_pixels or MAX_IMAGE_PIXELS
    try:
        with Image.open(BytesIO(data)) as image:
            image.load()
            width, height = image.size
            image_format = (image.format or "PNG").upper()
            if width <= 0 or height <= 0:
                raise HTTPException(status_code=400, detail="Invalid image dimensions")
            if width * height > cap:
                scale = math.sqrt(cap / (width * height))
                new_width = max(1, int(width * scale))
                new_height = max(1, int(height * scale))
                image.thumbnail((new_width, new_height), Image.Resampling.LANCZOS)
                output = BytesIO()
                save_format = image_format if image_format in {"PNG", "JPEG", "WEBP"} else "PNG"
                if save_format == "JPEG" and image.mode not in {"RGB", "L"}:
                    image = image.convert("RGB")
                if save_format == "JPEG":
                    image.save(output, format=save_format, quality=95)
                else:
                    image.save(output, format=save_format)
                data = output.getvalue()
                width, height = image.size
                logger.info("Downscaled image to %sx%s to respect pixel cap", width, height)
            return data, width, height, image_format
    except UnidentifiedImageError as exc:
        raise HTTPException(status_code=400, detail="Uploaded file is not a supported image") from exc
    except OSError as exc:
        raise HTTPException(status_code=400, detail="Could not decode uploaded image") from exc


def _sniff_format_ext(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return "image/png", "png"


def _parse_size(value: str | None, input_size: tuple[int, int] | None = None) -> tuple[int, int]:
    selected = (value or "").strip().lower()
    width = height = 0
    if not selected or selected == "auto":
        if input_size:
            width, height = input_size
        else:
            selected = DEFAULT_SIZE.lower()
    if selected and selected != "auto":
        match = re.fullmatch(r"(\d{2,5})\s*x\s*(\d{2,5})", selected)
        if not match:
            raise HTTPException(
                status_code=400,
                detail="size must be WIDTHxHEIGHT (for example 1024x1536) or auto",
            )
        width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise HTTPException(status_code=400, detail="Invalid output dimensions")
    if width * height > MAX_IMAGE_PIXELS:
        factor = math.sqrt(MAX_IMAGE_PIXELS / (width * height))
        width = max(64, int(width * factor))
        height = max(64, int(height * factor))
        logger.info("Clamped requested output dimensions to %sx%s", width, height)
    return width, height


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _extract_images(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="ArliAI returned an unexpected response")
    images = payload.get("images")
    if not isinstance(images, list) or not images:
        raise HTTPException(status_code=502, detail="ArliAI response contained no images")
    result: list[str] = []
    for item in images:
        if not isinstance(item, str) or not item:
            continue
        if item.startswith("data:"):
            item = item.split(",", 1)[-1]
        result.append(item)
    if not result:
        raise HTTPException(status_code=502, detail="ArliAI response contained no usable image data")
    return result


def _coerce_optional_int(value: Any, name: str) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{name} must be an integer") from exc


def _coerce_optional_float(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{name} must be a number") from exc


def _build_sdnext_payload(
    *,
    model: str,
    prompt: str,
    init_image_bytes: bytes | None,
    input_size: tuple[int, int] | None,
    requested_size: str | None = None,
    steps: Any = None,
    cfg_scale: Any = None,
    sampler_name: Any = None,
    denoising_strength: Any = None,
    negative_prompt: Any = None,
    seed: Any = None,
) -> tuple[dict[str, Any], int, int]:
    """
    Build SD.Next payload strictly omitting any unset/null parameter so ArliAI
    uses the model's native server-side defaults. Unknown/new ArliAI models
    automatically inherit omitted defaults (zero over-engineering).
    """
    model_cfg = _load_models_config().get(model, {})

    effective_size = requested_size or model_cfg.get("size")
    width, height = _parse_size(
        str(effective_size) if effective_size not in (None, "") else None,
        input_size,
    )

    body: dict[str, Any] = {
        "sd_model_checkpoint": model,
        "prompt": prompt,
        "width": width,
        "height": height,
        "batch_size": 1,
    }
    if init_image_bytes is not None:
        body["init_images"] = [_b64(init_image_bytes)]

    # Precedence: request param -> models_config.json (explicit null = omit) -> env default.
    def _pick(req_val: Any, key: str, env_default: Any) -> Any:
        if req_val not in (None, ""):
            return req_val
        if key in model_cfg:
            return model_cfg[key]
        return env_default

    eff_steps = _coerce_optional_int(_pick(steps, "steps", DEFAULT_STEPS), "steps")
    if eff_steps is not None:
        body["steps"] = eff_steps

    eff_cfg = _coerce_optional_float(_pick(cfg_scale, "cfg_scale", DEFAULT_CFG), "cfg_scale")
    if eff_cfg is not None:
        body["cfg_scale"] = eff_cfg

    eff_sampler_raw = _pick(sampler_name, "sampler_name", DEFAULT_SAMPLER)
    if eff_sampler_raw not in (None, ""):
        body["sampler_name"] = str(eff_sampler_raw).strip()

    eff_strength = _coerce_optional_float(
        _pick(denoising_strength, "denoising_strength", DEFAULT_DENOISING_STRENGTH),
        "denoising_strength",
    )
    if eff_strength is not None:
        body["denoising_strength"] = eff_strength

    merged_neg = _merge_negative_prompts(
        DEFAULT_NEGATIVE_PROMPT,
        model_cfg.get("negative_prompt"),
        str(negative_prompt) if negative_prompt not in (None, "") else None,
    )
    if merged_neg:
        body["negative_prompt"] = merged_neg

    eff_seed = _coerce_optional_int(seed, "seed")
    if eff_seed is not None:
        body["seed"] = eff_seed

    return body, width, height


# ---------------------------------------------------------------------------
# Queue / Lock helpers
# ---------------------------------------------------------------------------
async def _acquire_slot(endpoint: str, req_id: str) -> dict[str, Any]:
    enqueued_at = time.time()
    _queue_stats["waiting"] += 1
    logger.info("[queue] wait endpoint=%s req_id=%s waiting=%d", endpoint, req_id, _queue_stats["waiting"])
    try:
        await request_lock.acquire()
    finally:
        _queue_stats["waiting"] = max(0, _queue_stats["waiting"] - 1)

    acquired_at = time.time()
    _queue_stats["current_in_flight"] += 1
    if _queue_stats["current_in_flight"] > _queue_stats["max_concurrency_observed"]:
        _queue_stats["max_concurrency_observed"] = _queue_stats["current_in_flight"]
    slot = {
        "req_id": req_id,
        "endpoint": endpoint,
        "enqueued_at": enqueued_at,
        "acquired_at": acquired_at,
        "wait_ms": round((acquired_at - enqueued_at) * 1000, 1),
        "released": False,
    }
    _queue_stats["active"] = {
        "req_id": req_id,
        "endpoint": endpoint,
        "acquired_at": acquired_at,
    }
    logger.info(
        "[queue] acquired endpoint=%s req_id=%s wait_ms=%.1f in_flight=%d",
        endpoint,
        req_id,
        slot["wait_ms"],
        _queue_stats["current_in_flight"],
    )
    return slot


def _release_slot(slot: dict[str, Any], status: int | str = "ok") -> None:
    if slot.get("released"):
        return
    slot["released"] = True
    released_at = time.time()
    exec_ms = round((released_at - slot["acquired_at"]) * 1000, 1)
    _queue_stats["current_in_flight"] = max(0, _queue_stats["current_in_flight"] - 1)
    _queue_stats["active"] = None
    _queue_stats["total_serialized"] += 1
    _queue_stats["recent"].append(
        {
            "req_id": slot["req_id"],
            "endpoint": slot["endpoint"],
            "enqueued_at": round(slot["enqueued_at"], 4),
            "acquired_at": round(slot["acquired_at"], 4),
            "released_at": round(released_at, 4),
            "wait_ms": slot["wait_ms"],
            "exec_ms": exec_ms,
            "status": status,
        }
    )
    logger.info(
        "[queue] released endpoint=%s req_id=%s status=%s exec_ms=%.1f wait_ms=%.1f",
        slot["endpoint"],
        slot["req_id"],
        status,
        exec_ms,
        slot["wait_ms"],
    )
    if request_lock.locked():
        request_lock.release()


def _req_id_from(request: Request) -> str:
    return (request.headers.get("x-bridge-request-id") or "").strip()[:64] or uuid.uuid4().hex[:10]


# ---------------------------------------------------------------------------
# Upstream HTTP helpers (no secrets ever logged or forwarded downstream)
# ---------------------------------------------------------------------------
def _extract_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = {"error": response.text[:2000]}
    detail = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message") or str(detail)
    if not detail and isinstance(payload, dict):
        detail = payload.get("detail")
    if isinstance(detail, (dict, list)):
        detail = str(detail)
    return str(detail or f"ArliAI returned HTTP {response.status_code}")[:2000]


async def _upstream_post_json(
    request: Request,
    path: str,
    body: dict[str, Any],
    *,
    api_key: str,
    endpoint_label: str,
    req_id: str,
    timeout_seconds: float | None = None,
    allow_chat_fallbacks: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail=f"Missing upstream API key for {endpoint_label} (set ARLIAI_TEXT_API_KEY or ARLIAI_IMAGE_API_KEY in .env)",
        )
    url = f"{ARLIAI_BASE_URL}{path}"
    req_timeout = httpx.Timeout(timeout_seconds, connect=15.0) if timeout_seconds else None
    slot = await _acquire_slot(endpoint_label, req_id)
    status_label: int | str = "error"
    fallbacks: list[str] = []
    cur_body = body
    try:
        for attempt in range(3):
            try:
                post_kwargs: dict[str, Any] = {
                    "headers": {
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    "json": cur_body,
                }
                if req_timeout is not None:
                    post_kwargs["timeout"] = req_timeout
                response = await request.app.state.http.post(url, **post_kwargs)
            except httpx.TimeoutException as exc:
                status_label = 504
                raise HTTPException(
                    status_code=504,
                    detail=f"ArliAI request timed out ({endpoint_label}); no automatic retry was performed",
                ) from exc
            except httpx.HTTPError as exc:
                status_label = 502
                raise HTTPException(
                    status_code=502,
                    detail=f"Could not reach ArliAI: {type(exc).__name__}",
                ) from exc

            status_label = response.status_code
            if response.is_error:
                detail = _extract_error_detail(response)
                # Graceful capability downgrade ONLY on HTTP 400 under the same lock
                if allow_chat_fallbacks and response.status_code == 400 and attempt < 2:
                    if (
                        AUTO_STRIP_TOOLS_ON_400
                        and "tools" not in fallbacks
                        and ("tools" in cur_body or "tool_choice" in cur_body)
                        and _TOOL_ERR_RE.search(detail)
                    ):
                        cur_body = {k: v for k, v in cur_body.items() if k not in {"tools", "tool_choice"}}
                        fallbacks.append("stripped-tools")
                        logger.warning("[%s] HTTP 400 rejected tools; retrying once without tools", req_id)
                        continue
                    if (
                        AUTO_STRIP_VISION_ON_400
                        and "vision" not in fallbacks
                        and _body_has_vision_parts(cur_body)
                        and _VISION_ERR_RE.search(detail)
                    ):
                        cur_body = _strip_vision_parts(cur_body)
                        fallbacks.append("stripped-images")
                        logger.warning("[%s] HTTP 400 rejected vision; retrying once text-only", req_id)
                        continue
                raise HTTPException(status_code=response.status_code, detail=detail)

            try:
                payload = response.json()
            except ValueError as exc:
                raise HTTPException(status_code=502, detail="ArliAI returned invalid JSON") from exc
            if not isinstance(payload, dict):
                raise HTTPException(status_code=502, detail="ArliAI returned a non-object JSON response")
            timing = {
                "req_id": req_id,
                "wait_ms": slot["wait_ms"],
                "exec_ms": round((time.time() - slot["acquired_at"]) * 1000, 1),
                "fallbacks": fallbacks,
            }
            return payload, timing
        raise HTTPException(status_code=502, detail="Unexpected retry exhaustion")
    finally:
        _release_slot(slot, status_label)


# ---------------------------------------------------------------------------
# Avatar & Identity storage helpers
# ---------------------------------------------------------------------------
def _find_cached_avatar(character_id: str) -> Path | None:
    for ext in ("png", "jpg", "jpeg", "webp"):
        candidate = AVATARS_DIR / f"{character_id}.{ext}"
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def _save_avatar(character_id: str, raw_bytes: bytes) -> tuple[Path, str]:
    _ensure_dirs()
    _, ext = _sniff_format_ext(raw_bytes)
    for old_ext in ("png", "jpg", "jpeg", "webp"):
        old = AVATARS_DIR / f"{character_id}.{old_ext}"
        if old.exists() and old_ext != ext:
            try:
                old.unlink()
            except OSError:
                pass
    target = _safe_child_path(AVATARS_DIR, f"{character_id}.{ext}")
    target.write_bytes(raw_bytes)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return target, digest


def _load_identity(character_id: str) -> dict[str, Any] | None:
    path = _safe_child_path(IDENTITIES_DIR, f"{character_id}.json")
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_identity(
    character_id: str,
    *,
    character_name: str,
    avatar_sha256: str,
    avatar_description: str,
    model_used: str,
) -> dict[str, Any]:
    _ensure_dirs()
    record = {
        "character_id": character_id,
        "character_name": character_name,
        "avatar_sha256": avatar_sha256,
        "avatar_description": avatar_description.strip(),
        "model": model_used,
        "updated_at": int(time.time()),
    }
    path = _safe_child_path(IDENTITIES_DIR, f"{character_id}.json")
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return record


async def _extract_identity_with_vlm(
    request: Request,
    *,
    character_name: str,
    avatar_bytes: bytes,
    req_id: str,
) -> tuple[str, str]:
    vlm_bytes, _, _, _ = _inspect_or_downscale(avatar_bytes, max_pixels=1_200_000)
    mime, _ = _sniff_format_ext(vlm_bytes)
    data_url = f"data:{mime};base64,{_b64(vlm_bytes)}"

    vlm_model = VLM_IDENTITY_MODEL or DEFAULT_TEXT_MODEL
    if not vlm_model:
        live_txt = await _get_live_text_models(request, force=False)
        vlm_model = live_txt[0] if live_txt else ""
    if not vlm_model:
        raise HTTPException(status_code=400, detail="No text/VLM model configured for identity extraction")

    body: dict[str, Any] = {
        "model": vlm_model,
        "stream": False,
        "messages": [
            {"role": "system", "content": _IDENTITY_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"Describe the permanent visual identity of {character_name} in this avatar.",
                    },
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ],
    }
    payload, _ = await _upstream_post_json(
        request,
        "/v1/chat/completions",
        body,
        api_key=ARLIAI_TEXT_API_KEY,
        endpoint_label="vlm_identity",
        req_id=f"{req_id}-id",
        timeout_seconds=VLM_IDENTITY_TIMEOUT,
        allow_chat_fallbacks=False,
    )
    choices = payload.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            content = msg["content"]
    desc = _clean_think_tags(content)
    if len(desc) < 20 or len(desc) > 2000:
        raise HTTPException(status_code=502, detail="VLM returned an unusable identity description")
    return desc, vlm_model


# ---------------------------------------------------------------------------
# FastAPI Lifecycle & Middleware
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    _require_config()
    _ensure_dirs()
    app.state.http = httpx.AsyncClient(
        timeout=httpx.Timeout(max(IMAGE_TIMEOUT, TEXT_TIMEOUT), connect=20.0),
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
    )
    app.state.card_inbox_task = asyncio.create_task(_import_inbox_loop())
    logger.info(
        "Bridge v%s started; upstream=%s; image_mode=%s; text_mode=%s; image_key=%s; text_key=%s",
        APP_VERSION,
        ARLIAI_BASE_URL,
        "auto" if IMAGE_MODELS_AUTO else ",".join(STATIC_BRIDGE_MODELS),
        "auto" if TEXT_MODELS_AUTO else ",".join(STATIC_TEXT_MODELS),
        bool(ARLIAI_IMAGE_API_KEY),
        bool(ARLIAI_TEXT_API_KEY),
    )
    yield
    app.state.card_inbox_task.cancel()
    try:
        await app.state.card_inbox_task
    except asyncio.CancelledError:
        pass
    await app.state.http.aclose()


app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

CARDS_PAGE_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Character Cards</title><style>
:root{color-scheme:dark;font:16px system-ui,Segoe UI,sans-serif;background:#101319;color:#edf0f6}*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:28px}.wrap{width:min(720px,100%)}h1{font-size:28px;margin:0 0 8px}.sub{color:#9ba5b5;margin:0 0 24px}.drop{border:2px dashed #46536a;border-radius:18px;background:#171c25;padding:54px 24px;text-align:center;transition:.15s}.drop.over{border-color:#7aa2ff;background:#1b2435}.drop strong{display:block;font-size:19px;margin-bottom:8px}.drop span,.hint{color:#9ba5b5}.button{display:inline-block;border:0;border-radius:10px;background:#527df2;color:white;padding:11px 16px;font:inherit;font-weight:650;cursor:pointer;margin-top:16px}.controls{margin-top:28px;padding:20px;border:1px solid #293140;border-radius:14px;background:#151a22}.controls label{display:block;font-weight:650;margin-bottom:10px}select{width:100%;padding:11px;border:1px solid #394354;border-radius:9px;background:#10151d;color:#edf0f6;font:inherit}.controls .button{margin-top:12px}.status{white-space:pre-wrap;color:#b9c5d8;margin-top:18px;min-height:24px}.hint{font-size:13px;margin-top:18px}input[type=file]{display:none}
</style></head><body><main class="wrap"><h1>Character Cards</h1><p class="sub">Drop one or more SillyTavern or JanitorAI .card.png files to import them into Open WebUI.</p>
<section id="drop" class="drop"><strong>Drag character cards here</strong><span>or choose files from your computer</span><br><button id="browse" class="button" type="button">Choose cards</button><input id="files" type="file" accept=".png,image/png" multiple></section>
<section class="controls"><label for="model">Text model for imported characters</label><select id="model"><option>Loading models…</option></select><button id="switch" class="button" type="button">Switch Active Text Model for All Characters</button><div class="hint">This updates every imported character at once. You do not need to re-import cards.</div></section>
<div id="status" class="status" role="status"></div><p class="hint">You can also place .card.png files in the repository's cards_inbox folder. The bridge imports them automatically.</p>
</main><script>
const drop=document.getElementById('drop'), input=document.getElementById('files'), status=document.getElementById('status'), select=document.getElementById('model');
document.getElementById('browse').onclick=()=>input.click();input.onchange=()=>upload(input.files);
for(const event of ['dragenter','dragover'])drop.addEventListener(event,e=>{e.preventDefault();drop.classList.add('over')});for(const event of ['dragleave','drop'])drop.addEventListener(event,e=>{e.preventDefault();drop.classList.remove('over')});drop.addEventListener('drop',e=>upload(e.dataTransfer.files));
function readFile(file){return new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve({name:file.name,data_base64:String(r.result).split(',',2)[1]});r.onerror=reject;r.readAsDataURL(file)})}
async function upload(files){const cards=[...files].filter(f=>f.name.toLowerCase().endsWith('.card.png'));if(!cards.length){status.textContent='Choose one or more files ending in .card.png.';return}status.textContent=`Importing ${cards.length} card(s)…`;try{const res=await fetch('/api/cards/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({files:await Promise.all(cards.map(readFile))})});const body=await res.json();status.textContent=(body.results||[]).map(x=>x.error?`✗ ${x.name}: ${x.error}`:`✓ ${x.source}: ${x.action} ${x.name}`).join('\n')}catch(e){status.textContent=`Import failed: ${e}`}}
async function loadModels(){try{const r=await fetch('/api/cards/text-models');const body=await r.json();const models=(body.data||[]).map(x=>x.id).filter(Boolean);select.replaceChildren(...models.map(id=>{const o=document.createElement('option');o.value=id;o.textContent=id;return o}));if(!models.length)select.innerHTML='<option value="">No text models available</option>'}catch(e){select.innerHTML='<option value="">Could not load text models</option>'}}
document.getElementById('switch').onclick=async()=>{if(!select.value){status.textContent='Select a text model first.';return}status.textContent='Switching imported characters…';try{const r=await fetch('/api/cards/switch-text-model',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:select.value})});const body=await r.json();if(!r.ok)throw Error(body.detail||'Request failed');status.textContent=`Updated ${body.updated} character(s) to ${body.model}.`}catch(e){status.textContent=`Model switch failed: ${e}`}};
loadModels();
</script></body></html>"""


# ---------------------------------------------------------------------------
# Health & Discovery Endpoints
# ---------------------------------------------------------------------------
@app.get("/healthz")
async def healthz(request: Request):
    img_models = await _get_live_image_models(request, force=False)
    txt_models = await _get_live_text_models(request, force=False)
    return {
        "status": "ok",
        "service": APP_NAME,
        "version": APP_VERSION,
        "upstream": ARLIAI_BASE_URL,
        "default_model": DEFAULT_MODEL,
        "default_text_model": DEFAULT_TEXT_MODEL or (txt_models[0] if txt_models else ""),
        "image_models_mode": "auto" if IMAGE_MODELS_AUTO else "static",
        "text_models_mode": "auto" if TEXT_MODELS_AUTO else "static",
        "models": img_models,
        "text_models": txt_models,
        "image_key_configured": bool(ARLIAI_IMAGE_API_KEY),
        "text_key_configured": bool(ARLIAI_TEXT_API_KEY),
        "auto_strip_vision_on_400": AUTO_STRIP_VISION_ON_400,
        "auto_strip_tools_on_400": AUTO_STRIP_TOOLS_ON_400,
        "unified_lock": True,
        "lock_busy": request_lock.locked(),
        "queue_waiting": _queue_stats["waiting"],
        "models_config_loaded": MODELS_CONFIG_PATH.exists(),
    }


async def _build_models_response(request: Request, scope: str = "all", refresh: bool = False) -> dict[str, Any]:
    now = int(time.time())
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    if scope in {"all", "image"}:
        for model in await _get_live_image_models(request, force=refresh):
            if model in seen:
                continue
            seen.add(model)
            items.append(
                {
                    "id": model,
                    "object": "model",
                    "created": now,
                    "owned_by": "arliai-sdnext-bridge",
                    "capability": "image",
                }
            )
    if scope in {"all", "text"}:
        for model in await _get_live_text_models(request, force=refresh):
            if model in seen:
                continue
            seen.add(model)
            items.append(
                {
                    "id": model,
                    "object": "model",
                    "created": now,
                    "owned_by": "arliai-text-proxy",
                    "capability": "chat",
                }
            )
    return {"object": "list", "data": items}


@app.get("/v1/models")
async def models(request: Request, scope: str = "all", refresh: bool = False):
    _auth(request)
    return await _build_models_response(request, scope=scope, refresh=refresh)


@app.get("/v1/images/models")
@app.get("/image/v1/models")
async def image_models(request: Request, refresh: bool = False):
    _auth(request)
    return await _build_models_response(request, scope="image", refresh=refresh)


@app.get("/v1/text/models")
@app.get("/text/v1/models")
async def text_models(request: Request, refresh: bool = False):
    _auth(request)
    return await _build_models_response(request, scope="text", refresh=refresh)


@app.get("/cards", response_class=HTMLResponse)
async def cards_page():
    return HTMLResponse(CARDS_PAGE_HTML)


@app.get("/api/cards/text-models")
async def cards_text_models(request: Request):
    models = await _get_live_text_models(request)
    return {"object": "list", "data": [{"id": model} for model in models]}


@app.post("/api/cards/import")
async def import_cards(request: Request):
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Expected JSON with a files array") from exc
    files = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(files, list) or not files:
        raise HTTPException(status_code=400, detail="files must be a non-empty array")
    upload_dir = DATA_DIR / "card_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for item in files:
        name = str(item.get("name", "")) if isinstance(item, dict) else ""
        encoded = item.get("data_base64") if isinstance(item, dict) else None
        if not name.lower().endswith(".card.png") or not isinstance(encoded, str):
            results.append({"name": name, "error": "Expected a .card.png file with data_base64"})
            continue
        try:
            raw = encoded.split(",", 1)[-1]
            content = base64.b64decode(raw, validate=True)
            if len(content) > MAX_UPLOAD_BYTES:
                raise ValueError(f"File exceeds {MAX_UPLOAD_BYTES} bytes")
            temp_path = upload_dir / f"{uuid.uuid4().hex}.card.png"
            temp_path.write_bytes(content)
            try:
                result = await asyncio.to_thread(_import_card_file, temp_path)
                result["source"] = name
                results.append(result)
            finally:
                temp_path.unlink(missing_ok=True)
        except Exception as exc:
            results.append({"name": name, "error": str(exc)})
    return JSONResponse({"results": results}, status_code=200 if all("error" not in r for r in results) else 207)


@app.post("/api/cards/switch-text-model")
async def switch_card_text_model(request: Request):
    try:
        payload = await request.json()
        model_id = str(payload.get("model", "")).strip()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Expected JSON containing model") from exc
    if not model_id:
        raise HTTPException(status_code=400, detail="model is required")
    if not OPENWEBUI_DB_PATH.exists():
        raise HTTPException(status_code=404, detail=f"Open WebUI DB not found: {OPENWEBUI_DB_PATH}")
    conn = sqlite3.connect(str(OPENWEBUI_DB_PATH), timeout=10)
    try:
        cur = conn.cursor()
        rows = cur.execute("SELECT id, meta FROM model").fetchall()
        character_ids = []
        for row_id, meta_raw in rows:
            try:
                meta = json.loads(meta_raw or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if CARD_TOOL_IDS[0] in (meta.get("toolIds") or []):
                character_ids.append(row_id)
        if character_ids:
            cur.executemany(
                "UPDATE model SET base_model_id=?, updated_at=? WHERE id=?",
                [(model_id, int(time.time()), row_id) for row_id in character_ids],
            )
        conn.commit()
        return {"model": model_id, "updated": len(character_ids)}
    finally:
        conn.close()


@app.post("/v1/models/refresh")
async def refresh_models(request: Request):
    _auth(request)
    img_models = await _get_live_image_models(request, force=True)
    txt_models = await _get_live_text_models(request, force=True)
    return {
        "image_models": img_models,
        "text_models": txt_models,
        "image_error": _live_catalog_cache["image_error"],
        "text_error": _live_catalog_cache["text_error"],
    }


@app.get("/v1/roleplay/catalog")
async def get_catalog(request: Request, refresh: bool = False):
    _auth(request)
    img_models = await _get_live_image_models(request, force=refresh)
    txt_models = await _get_live_text_models(request, force=refresh)
    return {
        "image_models_mode": "auto" if IMAGE_MODELS_AUTO else "static",
        "text_models_mode": "auto" if TEXT_MODELS_AUTO else "static",
        "eligible_image_models": img_models,
        "raw_image_catalog": _live_catalog_cache["image_details"],
        "text_models": txt_models,
        "image_error": _live_catalog_cache["image_error"],
        "text_error": _live_catalog_cache["text_error"],
    }


@app.get("/v1/roleplay/models-config")
async def get_models_config(request: Request):
    _auth(request)
    img_models = await _get_live_image_models(request, force=False)
    return {
        "path": str(MODELS_CONFIG_PATH),
        "default_model": DEFAULT_MODEL,
        "allowed_models": img_models,
        "models": _load_models_config(),
    }


@app.get("/v1/roleplay/queue")
async def get_queue_status(request: Request):
    _auth(request)
    return {
        "lock_busy": request_lock.locked(),
        "waiting": _queue_stats["waiting"],
        "current_in_flight": _queue_stats["current_in_flight"],
        "max_concurrency_observed": _queue_stats["max_concurrency_observed"],
        "total_serialized": _queue_stats["total_serialized"],
        "active": _queue_stats["active"],
        "recent": list(_queue_stats["recent"]),
    }


# ---------------------------------------------------------------------------
# Unified Text Chat Proxy (SSE + Non-Streaming, tools/vision fallbacks)
# ---------------------------------------------------------------------------
@app.post("/v1/chat/completions")
@app.post("/text/v1/chat/completions")
async def chat_completions(request: Request):
    _auth(request)
    req_id = _req_id_from(request)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    if "messages" not in body or not isinstance(body["messages"], list):
        raise HTTPException(status_code=400, detail="messages array is required")

    if not body.get("model"):
        if DEFAULT_TEXT_MODEL:
            body["model"] = DEFAULT_TEXT_MODEL
        else:
            live_txt = await _get_live_text_models(request, force=False)
            if live_txt:
                body["model"] = live_txt[0]

    stream = bool(body.get("stream", False))
    if not stream:
        payload, timing = await _upstream_post_json(
            request,
            "/v1/chat/completions",
            body,
            api_key=ARLIAI_TEXT_API_KEY,
            endpoint_label="/v1/chat/completions",
            req_id=req_id,
            timeout_seconds=TEXT_TIMEOUT,
            allow_chat_fallbacks=True,
        )
        headers = {
            "X-Bridge-Request-Id": req_id,
            "X-Bridge-Wait-Ms": str(timing["wait_ms"]),
            "X-Bridge-Exec-Ms": str(timing["exec_ms"]),
        }
        if "stripped-tools" in timing["fallbacks"]:
            headers["X-Bridge-Tools-Fallback"] = "stripped-tools"
        if "stripped-images" in timing["fallbacks"]:
            headers["X-Bridge-Vision-Fallback"] = "stripped-images"
        return JSONResponse(content=payload, headers=headers)

    # Streaming SSE: hold the shared lock from upstream connect until stream finishes/closes.
    if not ARLIAI_TEXT_API_KEY:
        raise HTTPException(
            status_code=500,
            detail="Missing ARLIAI_TEXT_API_KEY in .env for /v1/chat/completions",
        )

    slot = await _acquire_slot("/v1/chat/completions[stream]", req_id)
    url = f"{ARLIAI_BASE_URL}/v1/chat/completions"
    fallbacks: list[str] = []
    cur_body = body
    upstream_resp: httpx.Response | None = None

    for attempt in range(3):
        upstream_req = request.app.state.http.build_request(
            "POST",
            url,
            headers={
                "Authorization": f"Bearer {ARLIAI_TEXT_API_KEY}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
            json=cur_body,
            timeout=httpx.Timeout(TEXT_TIMEOUT, connect=15.0),
        )
        try:
            upstream_resp = await request.app.state.http.send(upstream_req, stream=True)
        except httpx.TimeoutException as exc:
            _release_slot(slot, 504)
            raise HTTPException(
                status_code=504,
                detail="ArliAI streaming request timed out; no automatic retry was performed",
            ) from exc
        except httpx.HTTPError as exc:
            _release_slot(slot, 502)
            raise HTTPException(
                status_code=502,
                detail=f"Could not reach ArliAI: {type(exc).__name__}",
            ) from exc

        if upstream_resp.is_error:
            await upstream_resp.aread()
            detail = _extract_error_detail(upstream_resp)
            status_code = upstream_resp.status_code
            await upstream_resp.aclose()
            if status_code == 400 and attempt < 2:
                if (
                    AUTO_STRIP_TOOLS_ON_400
                    and "stripped-tools" not in fallbacks
                    and ("tools" in cur_body or "tool_choice" in cur_body)
                    and _TOOL_ERR_RE.search(detail)
                ):
                    cur_body = {k: v for k, v in cur_body.items() if k not in {"tools", "tool_choice"}}
                    fallbacks.append("stripped-tools")
                    logger.warning("[%s] stream HTTP 400 rejected tools; retrying once without tools", req_id)
                    continue
                if (
                    AUTO_STRIP_VISION_ON_400
                    and "stripped-images" not in fallbacks
                    and _body_has_vision_parts(cur_body)
                    and _VISION_ERR_RE.search(detail)
                ):
                    cur_body = _strip_vision_parts(cur_body)
                    fallbacks.append("stripped-images")
                    logger.warning("[%s] stream HTTP 400 rejected vision; retrying once text-only", req_id)
                    continue
            _release_slot(slot, status_code)
            raise HTTPException(status_code=status_code, detail=detail)
        break

    assert upstream_resp is not None
    media_type = upstream_resp.headers.get("content-type", "text/event-stream")
    resp_headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "X-Bridge-Request-Id": req_id,
        "X-Bridge-Wait-Ms": str(slot["wait_ms"]),
    }
    if "stripped-tools" in fallbacks:
        resp_headers["X-Bridge-Tools-Fallback"] = "stripped-tools"
    if "stripped-images" in fallbacks:
        resp_headers["X-Bridge-Vision-Fallback"] = "stripped-images"

    async def sse_generator():
        status_label: int | str = upstream_resp.status_code
        try:
            async for chunk in upstream_resp.aiter_raw():
                if chunk:
                    yield chunk
        except httpx.HTTPError as exc:
            status_label = "stream_error"
            logger.warning("[stream] upstream error req_id=%s err=%s", req_id, type(exc).__name__)
        finally:
            await upstream_resp.aclose()
            _release_slot(slot, status_label)

    return StreamingResponse(
        sse_generator(),
        status_code=upstream_resp.status_code,
        media_type=media_type,
        headers=resp_headers,
    )


# ---------------------------------------------------------------------------
# Backward-Compatible OpenAI Images Endpoints (+ /image/v1 alias)
# ---------------------------------------------------------------------------
@app.post("/v1/images/edits")
@app.post("/image/v1/images/edits")
async def edit_image(request: Request):
    _auth(request)
    req_id = _req_id_from(request)
    content_type = request.headers.get("content-type", "").lower()
    form_fields: dict[str, Any] = {}
    image_bytes: bytes | None = None

    if "multipart/form-data" in content_type:
        try:
            form = await request.form(max_files=4, max_fields=40)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Could not parse multipart image edit request") from exc
        uploaded = form.getlist("image") + form.getlist("image[]")
        files = [item for item in uploaded if hasattr(item, "read")]
        if len(files) > 1:
            raise HTTPException(status_code=400, detail="Bridge accepts one reference image per edit")
        if not files:
            raise HTTPException(status_code=400, detail="No image file was provided (expected image or image[])")
        image_bytes = await files[0].read()
        if len(image_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Image exceeds MAX_UPLOAD_BYTES")
        form_fields = {
            key: value for key, value in form.multi_items() if key not in {"image", "image[]"}
        }
    elif "application/json" in content_type:
        try:
            raw = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")
        candidate = raw.get("image") or raw.get("images") or raw.get("init_images")
        if isinstance(candidate, list):
            if len(candidate) != 1:
                raise HTTPException(status_code=400, detail="Bridge accepts one reference image per edit")
            candidate = candidate[0]
        if not isinstance(candidate, str):
            raise HTTPException(status_code=400, detail="JSON edit requires image, images or init_images Base64")
        image_bytes = _decode_data_image(candidate)
        form_fields = raw
    else:
        raise HTTPException(status_code=415, detail="Expected multipart/form-data or application/json")

    prompt = str(form_fields.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    model = await _ensure_image_model_allowed(request, str(form_fields.get("model") or DEFAULT_MODEL))
    image_bytes, input_width, input_height, _ = _inspect_or_downscale(image_bytes or b"")
    requested_size = form_fields.get("size")
    if not requested_size and form_fields.get("width") and form_fields.get("height"):
        requested_size = f"{form_fields.get('width')}x{form_fields.get('height')}"

    n = int(form_fields.get("n", "1") or 1)
    if n != 1:
        raise HTTPException(status_code=400, detail="Bridge enforces n=1 to avoid accidental multi-image usage")

    body, _, _ = _build_sdnext_payload(
        model=model,
        prompt=prompt,
        init_image_bytes=image_bytes,
        input_size=(input_width, input_height),
        requested_size=str(requested_size) if requested_size else None,
        steps=form_fields.get("num_inference_steps") or form_fields.get("steps"),
        cfg_scale=form_fields.get("guidance_scale") or form_fields.get("cfg_scale"),
        sampler_name=form_fields.get("sampler_name"),
        denoising_strength=form_fields.get("strength") or form_fields.get("denoising_strength"),
        negative_prompt=form_fields.get("negative_prompt"),
        seed=form_fields.get("seed"),
    )

    payload, timing = await _upstream_post_json(
        request,
        "/sdapi/v1/img2img",
        body,
        api_key=ARLIAI_IMAGE_API_KEY,
        endpoint_label="/v1/images/edits",
        req_id=req_id,
        timeout_seconds=IMAGE_TIMEOUT,
    )
    images = _extract_images(payload)
    return JSONResponse(
        content={"created": int(time.time()), "data": [{"b64_json": image} for image in images[:1]]},
        headers={
            "X-Bridge-Request-Id": req_id,
            "X-Bridge-Wait-Ms": str(timing["wait_ms"]),
            "X-Bridge-Exec-Ms": str(timing["exec_ms"]),
        },
    )


@app.post("/v1/images/generations")
@app.post("/image/v1/images/generations")
async def generate_image(request: Request):
    _auth(request)
    req_id = _req_id_from(request)
    if not ALLOW_GENERATION:
        raise HTTPException(status_code=501, detail="Text-to-image is disabled on this bridge")
    try:
        raw = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    prompt = str(raw.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    model = await _ensure_image_model_allowed(request, str(raw.get("model") or DEFAULT_MODEL))
    n = int(raw.get("n", 1) or 1)
    if n != 1:
        raise HTTPException(status_code=400, detail="Bridge enforces n=1 to avoid accidental multi-image usage")

    body, _, _ = _build_sdnext_payload(
        model=model,
        prompt=prompt,
        init_image_bytes=None,
        input_size=None,
        requested_size=raw.get("size"),
        steps=raw.get("num_inference_steps") or raw.get("steps"),
        cfg_scale=raw.get("guidance_scale") or raw.get("cfg_scale"),
        sampler_name=raw.get("sampler_name"),
        negative_prompt=raw.get("negative_prompt"),
        seed=raw.get("seed"),
    )
    payload, timing = await _upstream_post_json(
        request,
        "/sdapi/v1/txt2img",
        body,
        api_key=ARLIAI_IMAGE_API_KEY,
        endpoint_label="/v1/images/generations",
        req_id=req_id,
        timeout_seconds=IMAGE_TIMEOUT,
    )
    images = _extract_images(payload)
    return JSONResponse(
        content={"created": int(time.time()), "data": [{"b64_json": image} for image in images[:1]]},
        headers={
            "X-Bridge-Request-Id": req_id,
            "X-Bridge-Wait-Ms": str(timing["wait_ms"]),
            "X-Bridge-Exec-Ms": str(timing["exec_ms"]),
        },
    )


# ---------------------------------------------------------------------------
# Roleplay Avatar, Identity Cache & Kindroid-Style Selfie Endpoints
# ---------------------------------------------------------------------------
@app.post("/v1/roleplay/avatar")
async def register_avatar(request: Request):
    _auth(request)
    try:
        raw = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    character_id = _sanitize_slug(str(raw.get("character_id") or ""))
    character_name = str(raw.get("character_name") or character_id).strip()
    avatar_b64 = raw.get("avatar_b64")
    if not isinstance(avatar_b64, str) or not avatar_b64.strip():
        raise HTTPException(status_code=400, detail="avatar_b64 is required")

    avatar_bytes = _decode_data_image(avatar_b64)
    avatar_bytes, width, height, _ = _inspect_or_downscale(avatar_bytes)
    avatar_path, digest = _save_avatar(character_id, avatar_bytes)

    identity_saved = False
    desc = raw.get("avatar_description")
    if isinstance(desc, str) and desc.strip():
        _save_identity(
            character_id,
            character_name=character_name,
            avatar_sha256=digest,
            avatar_description=desc.strip(),
            model_used="manual",
        )
        identity_saved = True

    return {
        "character_id": character_id,
        "character_name": character_name,
        "avatar_file": avatar_path.name,
        "avatar_url": f"{BRIDGE_PUBLIC_URL}/avatars/{avatar_path.name}",
        "avatar_sha256": digest,
        "width": width,
        "height": height,
        "identity_saved": identity_saved,
    }


@app.get("/v1/roleplay/identities/{character_id}")
async def get_identity(character_id: str, request: Request):
    _auth(request)
    slug = _sanitize_slug(character_id)
    record = _load_identity(slug)
    if not record:
        raise HTTPException(status_code=404, detail=f"No cached identity for '{slug}'")
    avatar = _find_cached_avatar(slug)
    record["avatar_cached"] = avatar is not None
    record["avatar_file"] = avatar.name if avatar else None
    return record


@app.post("/v1/roleplay/selfie")
async def generate_selfie(request: Request):
    _auth(request)
    req_id = _req_id_from(request)
    try:
        raw = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    character_id = _sanitize_slug(str(raw.get("character_id") or ""))
    character_name = str(raw.get("character_name") or character_id).strip()
    scene_prompt = str(raw.get("scene_prompt") or raw.get("photo_prompt") or "").strip()
    if not scene_prompt:
        raise HTTPException(status_code=400, detail="scene_prompt is required")

    model = await _ensure_image_model_allowed(request, str(raw.get("model") or DEFAULT_MODEL))

    avatar_b64 = raw.get("avatar_b64")
    if isinstance(avatar_b64, str) and avatar_b64.strip():
        avatar_bytes = _decode_data_image(avatar_b64)
        avatar_bytes, input_w, input_h, _ = _inspect_or_downscale(avatar_bytes)
        _, avatar_sha = _save_avatar(character_id, avatar_bytes)
    else:
        cached_avatar = _find_cached_avatar(character_id)
        if not cached_avatar:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"No cached anchor avatar found for '{character_id}'. "
                    "Provide avatar_b64 or register via POST /v1/roleplay/avatar."
                ),
            )
        avatar_bytes = cached_avatar.read_bytes()
        avatar_bytes, input_w, input_h, _ = _inspect_or_downscale(avatar_bytes)
        avatar_sha = hashlib.sha256(avatar_bytes).hexdigest()

    identity_text = ""
    identity_source = "none"
    identity_cached = False
    explicit_desc = raw.get("avatar_description")
    if isinstance(explicit_desc, str) and explicit_desc.strip():
        identity_text = explicit_desc.strip()
        identity_source = "request"
        if raw.get("cache_identity", True):
            _save_identity(
                character_id,
                character_name=character_name,
                avatar_sha256=avatar_sha,
                avatar_description=identity_text,
                model_used="request",
            )
    else:
        cached_id = _load_identity(character_id)
        if (
            cached_id
            and cached_id.get("avatar_description")
            and cached_id.get("avatar_sha256") == avatar_sha
        ):
            identity_text = str(cached_id["avatar_description"]).strip()
            identity_source = "cache"
            identity_cached = True
        elif (
            bool(raw.get("use_vlm_identity", True))
            and ENABLE_VLM_IDENTITY
            and ARLIAI_TEXT_API_KEY
        ):
            try:
                identity_text, vlm_model = await _extract_identity_with_vlm(
                    request,
                    character_name=character_name,
                    avatar_bytes=avatar_bytes,
                    req_id=req_id,
                )
                _save_identity(
                    character_id,
                    character_name=character_name,
                    avatar_sha256=avatar_sha,
                    avatar_description=identity_text,
                    model_used=vlm_model,
                )
                identity_source = "vlm_extracted"
            except HTTPException as exc:
                logger.warning(
                    "VLM identity extraction skipped for '%s' (HTTP %s): %s",
                    character_id,
                    exc.status_code,
                    exc.detail,
                )
                identity_source = "vlm_fallback_img2img_only"

    prompt_parts = [p for p in (identity_text, scene_prompt) if p]
    combined_prompt = ", ".join(prompt_parts)

    body, out_w, out_h = _build_sdnext_payload(
        model=model,
        prompt=combined_prompt,
        init_image_bytes=avatar_bytes,
        input_size=(input_w, input_h),
        requested_size=raw.get("size"),
        steps=raw.get("steps"),
        cfg_scale=raw.get("cfg_scale"),
        sampler_name=raw.get("sampler_name"),
        denoising_strength=raw.get("denoising_strength"),
        negative_prompt=raw.get("negative_prompt"),
        seed=raw.get("seed"),
    )

    payload, timing = await _upstream_post_json(
        request,
        "/sdapi/v1/img2img",
        body,
        api_key=ARLIAI_IMAGE_API_KEY,
        endpoint_label="/v1/roleplay/selfie",
        req_id=req_id,
        timeout_seconds=IMAGE_TIMEOUT,
    )
    images = _extract_images(payload)
    out_b64 = images[0]
    try:
        out_bytes = base64.b64decode(out_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=502, detail="ArliAI returned invalid Base64 image") from exc

    mime, ext = _sniff_format_ext(out_bytes)
    _ensure_dirs()
    out_name = f"{character_id}_{int(time.time())}_{req_id[:6]}.{ext}"
    out_path = _safe_child_path(OUTPUTS_DIR, out_name)
    out_path.write_bytes(out_bytes)

    image_url = f"{BRIDGE_PUBLIC_URL}/outputs/{out_name}"
    include_data_url = bool(raw.get("include_data_url", False))
    data_url = f"data:{mime};base64,{out_b64}" if include_data_url else None

    resp_body: dict[str, Any] = {
        "created": int(time.time()),
        "character_id": character_id,
        "character_name": character_name,
        "model": model,
        "width": out_w,
        "height": out_h,
        "bytes": len(out_bytes),
        "mime": mime,
        "identity_cached": identity_cached,
        "identity_source": identity_source,
        "identity_used": identity_text,
        "prompt_used": combined_prompt,
        "payload_keys_sent": sorted(k for k in body.keys() if k != "init_images"),
        "image_url": image_url,
        "markdown": f"![{character_name} selfie]({image_url})",
        "output_file": out_name,
        "output_path": str(out_path),
        "wait_ms": timing["wait_ms"],
        "exec_ms": timing["exec_ms"],
    }
    if data_url is not None:
        resp_body["data_url"] = data_url

    return JSONResponse(
        content=resp_body,
        headers={
            "X-Bridge-Request-Id": req_id,
            "X-Bridge-Wait-Ms": str(timing["wait_ms"]),
            "X-Bridge-Exec-Ms": str(timing["exec_ms"]),
        },
    )


@app.get("/outputs/{filename}")
async def serve_output(filename: str):
    path = _safe_child_path(OUTPUTS_DIR, filename)
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Output image not found")
    return FileResponse(path)


@app.get("/avatars/{filename}")
async def serve_avatar(filename: str):
    path = _safe_child_path(AVATARS_DIR, filename)
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Avatar image not found")
    return FileResponse(path)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"message": exc.detail, "type": "bridge_error"}},
    )
