"""Core logic for the smart-image-gen Hermes plugin.

Supports multi-model image generation and editing via a single New API endpoint:
- OpenAI Images API (/v1/images/generations & /v1/images/edits):
    * gpt-image-2.6-flare
    * gpt-image-2.6-sunburst
- Gemini Chat Completions image output (/v1/chat/completions):
    * gemini-nano-banana-3 (Nano Banana 3)

User preference ("auto" vs pinned model) lives in
$HERMES_HOME/plugin-data/smart-image-gen/state.json so switching never touches
config.yaml and takes effect immediately without restarting the gateway.
"""

from __future__ import annotations

import base64
import ipaddress
import socket
import datetime
import io
import json
import logging
import os
import re
import time
from urllib.parse import urlsplit
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import httpx
from PIL import Image

logger = logging.getLogger(__name__)

PLUGIN_NAME = "smart-image-gen"
DEFAULT_FALLBACK_MODEL = "gpt-image-2.6-flare"
DEFAULT_NEWAPI_BASE_URL = ""
MAX_REF_IMAGE_BYTES = 20 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 180.0

VALID_OPENAI_QUALITIES = ("auto", "low", "medium", "high", "xhigh", "max")
VALID_BACKGROUNDS = ("auto", "opaque", "transparent")

# Aspect ratio mappings
OPENAI_ASPECT_TO_SIZE: Dict[str, str] = {
    "square": "1024x1024",
    "1:1": "1024x1024",
    "landscape": "1536x1024",
    "3:2": "1536x1024",
    "16:9": "1536x1024",
    "4:3": "1536x1024",
    "portrait": "1024x1536",
    "2:3": "1024x1536",
    "9:16": "1024x1536",
    "3:4": "1024x1536",
}

GEMINI_ASPECT_ALIASES: Dict[str, str] = {
    "square": "1:1",
    "landscape": "16:9",
    "portrait": "9:16",
}

GEMINI_VALID_RATIOS = frozenset({
    "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4",
    "9:16", "16:9", "21:9", "1:4", "4:1", "1:8", "8:1",
})

GEMINI_EXTREME_RATIOS = frozenset({"1:4", "4:1", "1:8", "8:1", "21:9"})


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    protocol: str  # "openai_images" | "gemini_chat"
    short_alias: str
    aliases: Tuple[str, ...]
    label: str
    summary: str
    pricing_hint: str
    supports_transparent: bool
    supports_quality: bool
    max_refs: int


MODELS: Dict[str, ModelSpec] = {
    "gpt-image-2.6-flare": ModelSpec(
        model_id="gpt-image-2.6-flare",
        protocol="openai_images",
        short_alias="flare",
        aliases=("flare", "gpt-flare", "2.6-flare", "gpt-image-2.6-flare"),
        label="GPT Image 2.6 Flare (OpenAI)",
        summary="Быстрая и бюджетная: черновики, иллюстрации, иконки и стикеры с прозрачным фоном.",
        pricing_hint="~$0.01–0.02 за стандартную (от ~$0.01 на low)",
        supports_transparent=True,
        supports_quality=True,
        max_refs=16,
    ),
    "gpt-image-2.6-sunburst": ModelSpec(
        model_id="gpt-image-2.6-sunburst",
        protocol="openai_images",
        short_alias="sunburst",
        aliases=("sunburst", "gpt-sunburst", "2.6-sunburst", "gpt-image-2.6-sunburst"),
        label="GPT Image 2.6 Sunburst (OpenAI)",
        summary="Максимум деталей и точные правки: сложная инфографика, плотный текст, аккуратная ретушь.",
        pricing_hint="~$0.015–0.07 (зависит от сложности и правок)",
        supports_transparent=True,
        supports_quality=True,
        max_refs=16,
    ),
    "gemini-nano-banana-3": ModelSpec(
        model_id="gemini-nano-banana-3",
        protocol="gemini_chat",
        short_alias="nano",
        aliases=(
            "nano", "banana", "nb3", "nano-banana-3", "nanobanana3",
            "gemini", "flash-image", "gemini-nano-banana-3",
        ),
        label="Nano Banana 3 (Google Gemini)",
        summary="Быстрая (~9–13 с), сильный фотореализм, афиши с кириллицей, панорамы (16:9 / 21:9 / 4:1), прозрачный PNG и перерисовка фото в диалоге.",
        pricing_hint="~$0.05–0.08 за генерацию",
        supports_transparent=True,
        supports_quality=False,
        max_refs=4,
    ),
}

MODEL_ORDER: Tuple[str, ...] = (
    "gpt-image-2.6-flare",
    "gpt-image-2.6-sunburst",
    "gemini-nano-banana-3",
)

_ALIAS_TO_ID: Dict[str, str] = {}
for _mid, _spec in MODELS.items():
    _ALIAS_TO_ID[_mid.lower()] = _mid
    for _al in _spec.aliases:
        _ALIAS_TO_ID[_al.lower()] = _mid


def resolve_model_id(raw: Optional[str]) -> Optional[str]:
    """Resolve exact model ID or friendly alias to a known model ID, else None."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    return _ALIAS_TO_ID.get(cleaned)


def get_hermes_home_path() -> Path:
    """Resolve active HERMES_HOME safely inside or outside Hermes runtime."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def state_file_path(hermes_home: Optional[Path] = None) -> Path:
    home = hermes_home or get_hermes_home_path()
    return home / "plugin-data" / PLUGIN_NAME / "state.json"


def load_preference(hermes_home: Optional[Path] = None) -> Dict[str, Any]:
    """Load persisted user model preference; defaults cleanly to auto mode."""
    path = state_file_path(hermes_home)
    default = {"mode": "auto", "pinned_model": None, "updated_at": None}
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("%s: could not parse state file %s: %s", PLUGIN_NAME, path, exc)
        return default
    if not isinstance(data, dict):
        return default
    mode = str(data.get("mode") or "auto").strip().lower()
    pinned = resolve_model_id(data.get("pinned_model"))
    if mode == "pinned" and pinned:
        return {
            "mode": "pinned",
            "pinned_model": pinned,
            "updated_at": data.get("updated_at"),
        }
    return {
        "mode": "auto",
        "pinned_model": None,
        "updated_at": data.get("updated_at"),
    }


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(raw, encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def save_preference(
    mode: str,
    pinned_model: Optional[str] = None,
    *,
    hermes_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Persist user preference atomically."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    if mode == "pinned":
        resolved = resolve_model_id(pinned_model)
        if not resolved:
            raise ValueError(
                f"Неизвестная модель: {pinned_model!r}. "
                f"Доступны: {', '.join(MODEL_ORDER)} (алиасы: flare, sunburst, nano)."
            )
        state = {"mode": "pinned", "pinned_model": resolved, "updated_at": now}
    elif mode == "auto":
        state = {"mode": "auto", "pinned_model": None, "updated_at": now}
    else:
        raise ValueError(f"Unsupported mode: {mode!r}")
    _atomic_write_json(state_file_path(hermes_home), state)
    return state


def choose_effective_model(
    *,
    requested_model: Optional[str],
    override_pinned: bool,
    preference: Dict[str, Any],
    aspect_ratio: Optional[str] = None,
    background: Optional[str] = None,
) -> Tuple[str, str, List[str]]:
    """Return (model_id, selection_reason, notes).

    Guarantees that a user-pinned default model is respected unless
    override_pinned=True is explicitly requested.
    """
    notes: List[str] = []
    req_clean = (requested_model or "").strip().lower()
    resolved_req = None if req_clean in ("", "auto") else resolve_model_id(requested_model)
    if req_clean not in ("", "auto") and resolved_req is None:
        notes.append(
            f"Неизвестная запрошенная модель '{requested_model}' — проигнорирована."
        )

    if preference.get("mode") == "pinned" and preference.get("pinned_model") in MODELS:
        pinned = preference["pinned_model"]
        if override_pinned and resolved_req:
            return resolved_req, "one_off_override", notes
        if resolved_req and resolved_req != pinned and not override_pinned:
            notes.append(
                f"Использована закреплённая модель {pinned} "
                f"(для разового переключения нужно override_pinned=true)."
            )
        return pinned, "pinned_default", notes

    # Auto mode
    if resolved_req:
        return resolved_req, "auto_selected", notes

    # Deterministic heuristic fallback when caller passes model="auto" or omits it
    bg = (background or "").strip().lower()
    ar = (aspect_ratio or "").strip().lower()
    if bg == "transparent":
        return "gpt-image-2.6-flare", "auto_fallback_transparent", notes
    if ar in GEMINI_EXTREME_RATIOS:
        return "gemini-nano-banana-3", "auto_fallback_panoramic", notes
    return DEFAULT_FALLBACK_MODEL, "auto_fallback_default", notes


def resolve_newapi_endpoint() -> Tuple[str, str]:
    """Resolve (base_url, api_key) from Hermes config/secrets without printing credentials."""
    base_url = ""
    key_env = "NEWAPI_API_KEY"
    try:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly() or {}
        providers = cfg.get("providers") if isinstance(cfg, dict) else None
        newapi = providers.get("newapi") if isinstance(providers, dict) else None
        if isinstance(newapi, dict):
            base_url = str(newapi.get("api") or newapi.get("base_url") or "").strip()
            if isinstance(newapi.get("key_env"), str) and newapi["key_env"].strip():
                key_env = newapi["key_env"].strip()
        if not base_url:
            model_cfg = cfg.get("model") if isinstance(cfg, dict) else None
            if isinstance(model_cfg, dict) and str(model_cfg.get("provider") or "").strip() == "newapi":
                base_url = str(model_cfg.get("base_url") or "").strip()
    except Exception as exc:
        logger.debug("%s: config read fallback: %s", PLUGIN_NAME, exc)

    if not base_url:
        base_url = _get_secret("NEWAPI_BASE_URL") or DEFAULT_NEWAPI_BASE_URL
    base_url = base_url.rstrip("/")

    api_key = _get_secret(key_env) or _get_secret("NEWAPI_API_KEY") or ""
    return base_url, api_key


def _get_secret(name: str) -> str:
    try:
        from agent.secret_scope import get_secret_str
        val = get_secret_str(name)
        if val:
            return str(val).strip()
    except Exception:
        pass
    return str(os.environ.get(name, "") or "").strip()


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_INTERNAL_SUFFIXES = (".local", ".internal", ".lan", ".netbird.cloud")


def _is_internal_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if addr.is_private or addr.is_loopback or addr.is_link_local:
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return False


def _is_internal_host(hostname: str) -> bool:
    host = hostname.rstrip(".").lower()
    if not host:
        return False
    try:
        return _is_internal_ip(ipaddress.ip_address(host))
    except ValueError:
        pass
    if host == "localhost" or host.endswith(_INTERNAL_SUFFIXES):
        return True
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    addrs = []
    for info in infos:
        try:
            addrs.append(ipaddress.ip_address(info[4][0]))
        except (ValueError, IndexError):
            return False
    return bool(addrs) and all(_is_internal_ip(addr) for addr in addrs)


def _valid_endpoint(base_url: str) -> bool:
    try:
        if not isinstance(base_url, str) or any(c.isspace() or ord(c) < 32 for c in base_url):
            return False
        url = urlsplit(base_url)
        scheme = url.scheme.lower()
        if not (scheme in ("https", "http") and url.hostname and url.port != 0
                and url.username is None and url.password is None
                and not url.query and not url.fragment and "\\" not in base_url):
            return False
        if scheme == "http" and not _is_internal_host(url.hostname):
            return False
        return True
    except ValueError:
        return False


def fetch_available_models(
    base_url: str,
    api_key: str,
    *,
    timeout: float = 4.0,
    client: Optional[httpx.Client] = None,
) -> Optional[set[str]]:
    """Best-effort live check of /models on New API; returns None on network error."""
    if not _valid_endpoint(base_url) or not api_key:
        return None
    owns_client = client is None
    http = client or httpx.Client(trust_env=False, timeout=timeout)
    try:
        resp = http.get(
            f"{base_url}/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            return None
        return {
            str(item.get("id")).strip()
            for item in data
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("id").strip()
        }
    except Exception:
        return None
    finally:
        if owns_client:
            http.close()


def detect_image_mime_and_ext(raw: bytes) -> Tuple[str, str]:
    """Detect image MIME type and canonical extension from magic bytes via Pillow."""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            fmt = (im.format or "").upper()
    except Exception as exc:
        raise ValueError(f"Файл не является валидным изображением: {exc}") from exc

    mapping = {
        "PNG": ("image/png", "png"),
        "JPEG": ("image/jpeg", "jpg"),
        "WEBP": ("image/webp", "webp"),
        "GIF": ("image/gif", "gif"),
    }
    if fmt not in mapping:
        raise ValueError(f"Неподдерживаемый формат изображения: {fmt or 'unknown'}")
    return mapping[fmt]


def load_reference_image(ref: str) -> Tuple[bytes, str, str]:
    """Load (raw_bytes, filename, mime_type) from a local path or safe http(s) URL."""
    ref = str(ref or "").strip()
    if not ref:
        raise ValueError("Пустой путь к исходному изображению.")

    low = ref.lower()
    if low.startswith(("http://", "https://")):
        try:
            from utils.url_safety import create_ssrf_safe_client, is_safe_url
        except Exception as exc:
            raise ValueError("Загрузка внешних URL не поддерживается в этой среде.") from exc
        if not is_safe_url(ref):
            raise ValueError(f"URL отклонён проверкой безопасности (SSRF): {ref}")
        with create_ssrf_safe_client(timeout=30, follow_redirects=True) as http:
            resp = http.get(ref)
            resp.raise_for_status()
            raw = resp.content
        if len(raw) > MAX_REF_IMAGE_BYTES:
            raise ValueError("Исходное изображение превышает лимит 20 МБ.")
        mime, ext = detect_image_mime_and_ext(raw)
        name = ref.split("?", 1)[0].rsplit("/", 1)[-1] or f"reference.{ext}"
        return raw, name, mime

    if low.startswith("data:image/"):
        header, _, b64 = ref.partition(",")
        raw = base64.b64decode(re.sub(r"\s+", "", b64))
        if len(raw) > MAX_REF_IMAGE_BYTES:
            raise ValueError("Исходное изображение превышает лимит 20 МБ.")
        mime, ext = detect_image_mime_and_ext(raw)
        return raw, f"reference.{ext}", mime

    # Local path
    try:
        from agent.file_safety import raise_if_read_blocked
        raise_if_read_blocked(ref)
    except ImportError as exc:
        raise ValueError("Проверка безопасности локальных файлов недоступна.") from exc

    path = Path(ref).expanduser()
    if not path.is_absolute():
        raise ValueError(f"Путь к изображению должен быть абсолютным: {ref}")
    if not path.is_file():
        raise ValueError(f"Файл изображения не найден: {ref}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"Файл изображения пуст: {ref}")
    if size > MAX_REF_IMAGE_BYTES:
        raise ValueError(f"Файл изображения слишком велик ({size} байт, лимит 20 МБ): {ref}")
    raw = path.read_bytes()
    mime, ext = detect_image_mime_and_ext(raw)
    fname = path.name or f"reference.{ext}"
    return raw, fname, mime


def resolve_openai_size(aspect_ratio: Optional[str], size: Optional[str]) -> Tuple[str, Optional[str]]:
    """Resolve OpenAI size string and optional note."""
    if isinstance(size, str) and size.strip():
        cand = size.strip().lower()
        m = re.fullmatch(r"(\d+)x(\d+)", cand)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            ratio = max(w / h, h / w) if min(w, h) > 0 else 999
            if w % 16 == 0 and h % 16 == 0 and w <= 3840 and h <= 3840 and 655360 <= w * h <= 8294400 and ratio <= 3.0:
                return f"{w}x{h}", None
            return "1024x1024", f"Размер {size} вне ограничений OpenAI 2.6 (кратно 16, до 3840px, 1:3..3:1) — использован 1024x1024."
        if cand in OPENAI_ASPECT_TO_SIZE:
            return OPENAI_ASPECT_TO_SIZE[cand], None

    ar = (aspect_ratio or "").strip().lower()
    if not ar:
        return "1024x1024", None
    if ar in OPENAI_ASPECT_TO_SIZE:
        return OPENAI_ASPECT_TO_SIZE[ar], None
    if ar in GEMINI_EXTREME_RATIOS:
        return (
            "1536x1024" if ar in ("4:1", "8:1", "21:9") else "1024x1536",
            f"Модели OpenAI не поддерживают экстремальные пропорции {ar} — использован ближайший формат (для панорам 4:1/8:1 лучше gemini-nano-banana-3).",
        )
    return "1024x1024", f"Нестандартное соотношение {aspect_ratio} для OpenAI — использован 1024x1024."


def resolve_gemini_aspect_ratio(aspect_ratio: Optional[str]) -> Optional[str]:
    """Resolve aspect ratio string supported by Gemini 3.1 Flash Image."""
    ar = (aspect_ratio or "").strip().lower()
    if not ar:
        return None
    if ar in GEMINI_ASPECT_ALIASES:
        return GEMINI_ASPECT_ALIASES[ar]
    if ar in GEMINI_VALID_RATIOS:
        return ar
    return None


def _save_generated_image(
    raw: bytes,
    model_id: str,
    *,
    hermes_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Inspect decoded bytes, save into $HERMES_HOME/cache/generated/images/ and return metadata."""
    with Image.open(io.BytesIO(raw)) as im:
        fmt = (im.format or "PNG").upper()
        width, height = im.width, im.height
        mode = im.mode
        has_alpha = mode in ("RGBA", "LA") or ("transparency" in im.info)
        ext = "jpg" if fmt == "JPEG" else fmt.lower()

    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", model_id).strip("_")
    prefix = f"smart_{slug}"

    if hermes_home is None:
        try:
            from agent import provider_media
            saved = provider_media.save_bytes(
                f"{provider_media.GENERATED_SUBDIR}/images",
                raw,
                prefix=prefix,
                extension=ext,
            )
        except Exception:
            out_dir = get_hermes_home_path() / "cache" / "generated" / "images"
            out_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            saved = out_dir / f"{prefix}_{ts}_{os.urandom(4).hex()}.{ext}"
            saved.write_bytes(raw)
    else:
        out_dir = hermes_home / "cache" / "generated" / "images"
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        saved = out_dir / f"{prefix}_{ts}_{os.urandom(4).hex()}.{ext}"
        saved.write_bytes(raw)

    return {
        "path": str(saved),
        "format": fmt,
        "width": width,
        "height": height,
        "size": f"{width}x{height}",
        "bytes": len(raw),
        "has_alpha": has_alpha,
    }


def _extract_gemini_image_b64(payload: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Extract (b64_data, assistant_text) from OpenAI-compatible chat completion response."""
    assistant_texts: List[str] = []
    b64_found: Optional[str] = None

    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        msg = choice.get("message") or {}
        if not isinstance(msg, dict):
            continue

        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            m = re.search(r"data:image/[^;]+;base64,([A-Za-z0-9+/=\s]+)", content)
            if m and not b64_found:
                b64_found = re.sub(r"\s+", "", m.group(1))
            cleaned_text = re.sub(r"!\[[^\]]*\]\(data:image/[^)]+\)", "", content).strip()
            if cleaned_text and "data:image/" not in cleaned_text:
                assistant_texts.append(cleaned_text)

        for im in msg.get("images") or []:
            if not isinstance(im, dict):
                continue
            url = (im.get("image_url") or {}).get("url") if isinstance(im.get("image_url"), dict) else None
            if isinstance(url, str) and url.startswith("data:image/"):
                m = re.match(r"^data:image/[^;]+;base64,(.+)$", url, re.S)
                if m and not b64_found:
                    b64_found = re.sub(r"\s+", "", m.group(1))

    text_out = "\n".join(assistant_texts).strip() or None
    return b64_found, text_out


def _extract_error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])[:400]
            if isinstance(err, str) and err.strip():
                return err.strip()[:400]
            if body.get("message"):
                return str(body["message"])[:400]
    except Exception:
        pass
    return (resp.text or f"HTTP {resp.status_code}")[:400]


def generate_image_request(
    *,
    prompt: str,
    model: Optional[str] = None,
    override_pinned: bool = False,
    aspect_ratio: Optional[str] = None,
    size: Optional[str] = None,
    quality: Optional[str] = None,
    background: Optional[str] = None,
    reference_images: Optional[List[str]] = None,
    hermes_home: Optional[Path] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Execute image generation or editing against New API and save the image locally."""
    prompt = str(prompt or "").strip()
    if not prompt:
        return {"success": False, "error": "Параметр prompt обязателен и не может быть пустым."}

    if base_url is None or api_key is None:
        resolved_base, resolved_key = resolve_newapi_endpoint()
        base_url = base_url if base_url is not None else resolved_base
        api_key = api_key if api_key is not None else resolved_key

    if not api_key:
        return {"success": False, "error": "Не найден ключ NEWAPI_API_KEY для обращения к New API."}
    if not base_url:
        return {"success": False, "error": "Не задан адрес New API."}
    if not _valid_endpoint(base_url):
        return {"success": False, "error": "Некорректный HTTPS-адрес New API."}
    base_url = base_url.rstrip("/")

    pref = load_preference(hermes_home)
    eff_model, selection_reason, warnings = choose_effective_model(
        requested_model=model,
        override_pinned=bool(override_pinned),
        preference=pref,
        aspect_ratio=aspect_ratio,
        background=background,
    )
    spec = MODELS[eff_model]

    # Load reference images if provided
    refs_raw: List[str] = []
    if isinstance(reference_images, list):
        refs_raw = [str(r).strip() for r in reference_images if isinstance(r, str) and r.strip()]
    elif isinstance(reference_images, str) and reference_images.strip():
        refs_raw = [reference_images.strip()]

    if len(refs_raw) > spec.max_refs:
        warnings.append(
            f"Передано {len(refs_raw)} исходных фото, но {eff_model} принимает до {spec.max_refs} — лишние отброшены."
        )
        refs_raw = refs_raw[:spec.max_refs]

    loaded_refs: List[Tuple[bytes, str, str]] = []
    for ref in refs_raw:
        try:
            loaded_refs.append(load_reference_image(ref))
        except Exception as exc:
            return {
                "success": False,
                "model": eff_model,
                "error": f"Не удалось загрузить исходное изображение ({ref}): {exc}",
            }

    is_edit = bool(loaded_refs)
    bg_clean = (background or "").strip().lower()
    if bg_clean and bg_clean not in VALID_BACKGROUNDS:
        warnings.append(f"Неизвестный параметр background={background!r} — проигнорирован.")
        bg_clean = ""

    qual_clean = (quality or "").strip().lower()
    if qual_clean and qual_clean not in VALID_OPENAI_QUALITIES:
        warnings.append(f"Неизвестный параметр quality={quality!r} — проигнорирован.")
        qual_clean = ""

    owns_client = client is None
    http = client or httpx.Client(trust_env=False, timeout=REQUEST_TIMEOUT_SECONDS)
    t0 = time.monotonic()

    try:
        if spec.protocol == "openai_images":
            req_size, size_note = resolve_openai_size(aspect_ratio, size)
            if size_note:
                warnings.append(size_note)

            headers = {"Authorization": f"Bearer {api_key}"}

            if is_edit:
                form_data: Dict[str, str] = {
                    "model": eff_model,
                    "prompt": prompt,
                    "size": req_size,
                    "response_format": "b64_json",
                }
                if qual_clean and qual_clean != "auto":
                    form_data["quality"] = qual_clean
                if bg_clean in ("transparent", "opaque"):
                    form_data["background"] = bg_clean
                if bg_clean == "transparent":
                    form_data["output_format"] = "png"

                field_name = "image" if len(loaded_refs) == 1 else "image[]"
                files = [
                    (field_name, (fname, raw_bytes, mime))
                    for raw_bytes, fname, mime in loaded_refs
                ]
                resp = http.post(
                    f"{base_url}/images/edits",
                    headers=headers,
                    data=form_data,
                    files=files,
                )
            else:
                payload: Dict[str, Any] = {
                    "model": eff_model,
                    "prompt": prompt,
                    "size": req_size,
                    "response_format": "b64_json",
                }
                if qual_clean and qual_clean != "auto":
                    payload["quality"] = qual_clean
                if bg_clean in ("transparent", "opaque"):
                    payload["background"] = bg_clean
                if bg_clean == "transparent":
                    payload["output_format"] = "png"

                resp = http.post(
                    f"{base_url}/images/generations",
                    headers={**headers, "Content-Type": "application/json"},
                    json=payload,
                )

            latency = round(time.monotonic() - t0, 2)
            req_id = resp.headers.get("X-Oneapi-Request-Id", "")
            if resp.status_code != 200:
                return {
                    "success": False,
                    "model": eff_model,
                    "http_status": resp.status_code,
                    "request_id": req_id,
                    "latency_seconds": latency,
                    "error": f"Ошибка New API ({resp.status_code}): {_extract_error_message(resp)}",
                }

            body = resp.json()
            usage = body.get("usage") if isinstance(body, dict) else None
            _record_usage_best_effort(usage, eff_model, base_url)

            data_list = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data_list, list) or not data_list:
                return {
                    "success": False,
                    "model": eff_model,
                    "request_id": req_id,
                    "error": "Модель вернула пустой ответ без изображения.",
                }
            first = data_list[0] if isinstance(data_list[0], dict) else {}
            b64_data = first.get("b64_json")
            if not isinstance(b64_data, str) or not b64_data.strip():
                return {
                    "success": False,
                    "model": eff_model,
                    "request_id": req_id,
                    "error": "В ответе OpenAI API отсутствует поле b64_json.",
                }
            raw_img = base64.b64decode(b64_data)
            saved = _save_generated_image(raw_img, eff_model, hermes_home=hermes_home)
            assistant_text = None

        elif spec.protocol == "gemini_chat":
            if bg_clean == "transparent" and not spec.supports_transparent:
                warnings.append(
                    f"{eff_model} не поддерживает прозрачный альфа-канал "
                    "(для прозрачного фона выберите gpt-image-2.6-flare или gpt-image-2.6-sunburst)."
                )
            if qual_clean and qual_clean != "auto":
                warnings.append(
                    f"Параметр quality={qual_clean} относится к моделям OpenAI и проигнорирован для {eff_model}."
                )

            gemini_ratio = resolve_gemini_aspect_ratio(aspect_ratio)
            final_prompt = prompt
            if bg_clean == "transparent" and spec.supports_transparent:
                low_p = final_prompt.lower()
                if "transparent background" not in low_p and "прозрачн" not in low_p:
                    final_prompt = (
                        f"{final_prompt}\n\n"
                        "[Isolated on a fully transparent background: true RGBA PNG with alpha transparency, "
                        "no solid backdrop, no painted checkerboard.]"
                    )
            if gemini_ratio and gemini_ratio not in final_prompt:
                final_prompt = f"{final_prompt}\n\n[Требуемое соотношение сторон изображения: {gemini_ratio}.]"

            if is_edit:
                content_parts: Any = [{"type": "text", "text": final_prompt}]
                for raw_bytes, _fname, mime in loaded_refs:
                    b64_in = base64.b64encode(raw_bytes).decode("ascii")
                    content_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64_in}"},
                    })
            else:
                content_parts = final_prompt

            payload = {
                "model": eff_model,
                "modalities": ["image", "text"],
                "messages": [{"role": "user", "content": content_parts}],
            }
            if gemini_ratio:
                payload["image_config"] = {"aspect_ratio": gemini_ratio}

            resp = http.post(
                f"{base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            latency = round(time.monotonic() - t0, 2)
            req_id = resp.headers.get("X-Oneapi-Request-Id", "")
            if resp.status_code != 200:
                return {
                    "success": False,
                    "model": eff_model,
                    "http_status": resp.status_code,
                    "request_id": req_id,
                    "latency_seconds": latency,
                    "error": f"Ошибка New API ({resp.status_code}): {_extract_error_message(resp)}",
                }

            body = resp.json()
            usage = body.get("usage") if isinstance(body, dict) else None
            _record_usage_best_effort(usage, eff_model, base_url)

            b64_data, assistant_text = _extract_gemini_image_b64(body)
            if not b64_data:
                extra_msg = f" Ответ модели: {assistant_text[:200]}" if assistant_text else ""
                return {
                    "success": False,
                    "model": eff_model,
                    "request_id": req_id,
                    "latency_seconds": latency,
                    "error": f"Модель не вернула изображение.{extra_msg}",
                }
            raw_img = base64.b64decode(b64_data)
            saved = _save_generated_image(raw_img, eff_model, hermes_home=hermes_home)

        else:
            return {"success": False, "error": f"Неподдерживаемый протокол: {spec.protocol}"}

        result: Dict[str, Any] = {
            "success": True,
            "image": saved["path"],
            "media_tag": f"MEDIA:{saved['path']}",
            "model": eff_model,
            "model_label": spec.label,
            "preference_mode": pref["mode"],
            "selection_reason": selection_reason,
            "operation": "edit" if is_edit else "generate",
            "size": saved["size"],
            "format": saved["format"],
            "has_alpha": saved["has_alpha"],
            "latency_seconds": latency,
            "request_id": req_id,
            "usage": usage,
        }
        if assistant_text:
            result["assistant_text"] = assistant_text
        if warnings:
            result["warnings"] = warnings
        return result

    except httpx.TimeoutException:
        return {
            "success": False,
            "model": eff_model,
            "error": f"Таймаут ожидания ответа от {eff_model} (более {int(REQUEST_TIMEOUT_SECONDS)} с). Не повторяй автоматически без проверки расхода.",
        }
    except Exception as exc:
        logger.exception("%s: unexpected failure on %s", PLUGIN_NAME, eff_model)
        return {
            "success": False,
            "model": eff_model,
            "error": f"Сбой генерации ({eff_model}): {exc}",
        }
    finally:
        if owns_client:
            http.close()


def _record_usage_best_effort(usage: Any, model_id: str, base_url: str) -> None:
    if not isinstance(usage, dict):
        return
    try:
        from plugins.image_gen._common import record_token_usage
        record_token_usage(usage, model=model_id, provider="newapi", base_url=base_url)
    except Exception:
        pass


def format_status_message(
    preference: Dict[str, Any],
    *,
    available_ids: Optional[set[str]] = None,
) -> str:
    """Format human-readable status and instructions for /img_model."""
    if preference.get("mode") == "pinned" and preference.get("pinned_model") in MODELS:
        pinned = preference["pinned_model"]
        spec = MODELS[pinned]
        header = f"📌 **Режим генерации картинок:** закреплена модель `{pinned}` ({spec.label})"
    else:
        header = "🤖 **Режим генерации картинок:** автовыбор под задачу (`auto`)"

    lines = [header, "", "**Доступные модели:**"]
    for mid in MODEL_ORDER:
        spec = MODELS[mid]
        pin_mark = " *(закреплена)*" if preference.get("pinned_model") == mid else ""
        avail_mark = ""
        if available_ids is not None:
            avail_mark = " ✅" if mid in available_ids else " ⚠️ *(нет в /v1/models)*"
        lines.append(
            f"• `{mid}` (`{spec.short_alias}`){avail_mark}{pin_mark}\n"
            f"  {spec.summary} {spec.pricing_hint}."
        )

    lines.extend([
        "",
        "**Как переключить:**",
        "• `/img_model auto` — вернуть умный автовыбор под задачу",
        "• `/img_model flare` — закрепить `gpt-image-2.6-flare`",
        "• `/img_model sunburst` — закрепить `gpt-image-2.6-sunburst`",
        "• `/img_model nano` — закрепить `gemini-nano-banana-3`",
        "Можно также просто написать в чате: «закрепи sunburst» или «верни автовыбор картинок».",
    ])
    return "\n".join(lines)


def handle_img_model_command(
    raw_args: str = "",
    *,
    hermes_home: Optional[Path] = None,
    check_live_models: bool = True,
    client: Optional[httpx.Client] = None,
) -> str:
    """Deterministic /img_model slash command handler (no LLM call)."""
    arg = str(raw_args or "").strip()
    low = arg.lower()

    if not low or low in ("status", "show", "list", "help"):
        pref = load_preference(hermes_home)
        avail = None
        if check_live_models:
            base_url, api_key = resolve_newapi_endpoint()
            avail = fetch_available_models(base_url, api_key, client=client)
        return format_status_message(pref, available_ids=avail)

    if low in ("auto", "reset", "default", "smart", "авто"):
        save_preference("auto", hermes_home=hermes_home)
        return (
            "🤖 Включён **автовыбор модели под задачу** (`auto`).\n"
            "Бот сам подберёт оптимальную модель (`flare`, `sunburst` или `gemini-nano-banana-3`) для каждого запроса."
        )

    resolved = resolve_model_id(low)
    if resolved:
        save_preference("pinned", resolved, hermes_home=hermes_home)
        spec = MODELS[resolved]
        return (
            f"📌 Закреплена модель по умолчанию: `{resolved}` ({spec.label}).\n"
            f"{spec.summary}\n"
            "Вернуть автовыбор: `/img_model auto`."
        )

    return (
        f"❌ Неизвестный аргумент `{arg}`.\n"
        "Допустимые варианты:\n"
        "• `/img_model` — показать текущий режим\n"
        "• `/img_model auto` — автовыбор под задачу\n"
        "• `/img_model flare` — `gpt-image-2.6-flare`\n"
        "• `/img_model sunburst` — `gpt-image-2.6-sunburst`\n"
        "• `/img_model nano` — `gemini-nano-banana-3`"
    )
