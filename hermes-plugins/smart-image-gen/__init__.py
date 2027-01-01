"""Hermes plugin entry point for smart-image-gen.

Registers:
- Tool ``generate_image`` (toolset ``smart_image_gen``): multi-model generation & editing.
- Tool ``image_model_settings`` (toolset ``smart_image_gen``): read/pin/auto model preference.
- Slash command ``/img_model``: instant deterministic preference view/switch without LLM.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict

from . import engine

logger = logging.getLogger(__name__)

TOOLSET_NAME = "smart_image_gen"

GENERATE_IMAGE_SCHEMA: Dict[str, Any] = {
    "name": "generate_image",
    "description": (
        "Generate or edit an image using one of the 3 New API models: "
        "`gpt-image-2.6-flare` (fast, budget, transparent PNG, drafts/icons), "
        "`gpt-image-2.6-sunburst` (highest detail, dense typography/infographics, precise photo edits), "
        "or `gemini-nano-banana-3` (Nano Banana 3: fast photorealism, Cyrillic posters, wide 16:9/21:9/4:1 banners, transparent PNG, conversational scene edits). "
        "Respects the user's pinned default model automatically unless `override_pinned=true` is passed for a one-off request. "
        "Returns `image` and `media_tag` (`MEDIA:/abs/path`) — include the `MEDIA:<path>` line verbatim in your reply so Telegram sends the image natively."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": (
                    "Detailed image generation or editing prompt. Put any exact text/Cyrillic captions in quotes."
                ),
            },
            "model": {
                "type": "string",
                "enum": [
                    "auto",
                    "gpt-image-2.6-flare",
                    "gpt-image-2.6-sunburst",
                    "gemini-nano-banana-3",
                ],
                "description": (
                    "Target model when preference is `auto` (or for one-off override). "
                    "Choose `gpt-image-2.6-flare` for fast/budget/transparent icons, "
                    "`gpt-image-2.6-sunburst` for dense infographics/fine detail/precise edits, "
                    "`gemini-nano-banana-3` for fast photorealism/Cyrillic posters/wide banners (16:9, 21:9, 4:1)/transparent stickers/scene re-lighting."
                ),
            },
            "override_pinned": {
                "type": "boolean",
                "description": (
                    "Set true ONLY when the user explicitly asks to use a different model for THIS single image "
                    "while another model is pinned as default."
                ),
            },
            "aspect_ratio": {
                "type": "string",
                "description": (
                    "Desired aspect ratio: `1:1` (square), `16:9` (landscape), `9:16` (portrait), "
                    "`3:2`, `2:3`, `4:3`, `3:4`, or panoramic `4:1`, `1:4`, `8:1`, `1:8`, `21:9` (panoramic best on gemini-nano-banana-3)."
                ),
            },
            "size": {
                "type": "string",
                "description": (
                    "Optional exact `WIDTHxHEIGHT` for OpenAI models (multiples of 16, up to 3840px, ratio 1:3..3:1, e.g. `1024x1024`, `1536x1024`, `1024x1536`)."
                ),
            },
            "quality": {
                "type": "string",
                "enum": ["auto", "low", "medium", "high", "xhigh", "max"],
                "description": (
                    "Rendering quality for OpenAI models (`flare`/`sunburst`). Use `low` for fast cheap drafts, `high` for dense text/final visuals."
                ),
            },
            "background": {
                "type": "string",
                "enum": ["auto", "opaque", "transparent"],
                "description": (
                    "Use `transparent` for cut-out RGBA PNG icons/stickers (supported on `flare`, `sunburst`, and `gemini-nano-banana-3`)."
                ),
            },
            "reference_images": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Absolute local file path(s) to source/reference images to edit."
                ),
            },
        },
        "required": ["prompt"],
    },
}

IMAGE_MODEL_SETTINGS_SCHEMA: Dict[str, Any] = {
    "name": "image_model_settings",
    "description": (
        "Read or update the user's persistent image generation model preference (`auto` vs pinned default model). "
        "Use when the user asks which image model is active, asks to pin a default model, or asks to return to automatic selection."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["get", "set_pinned", "set_auto"],
                "description": "`get` shows current mode and available models; `set_pinned` pins `model` as default; `set_auto` returns to task-based automatic model selection.",
            },
            "model": {
                "type": "string",
                "description": (
                    "Required for `set_pinned`. Accepts exact ID (`gpt-image-2.6-flare`, `gpt-image-2.6-sunburst`, `gemini-nano-banana-3`) or alias (`flare`, `sunburst`, `nano`)."
                ),
            },
        },
        "required": ["action"],
    },
}


def _check_requirements() -> bool:
    base_url, api_key = engine.resolve_newapi_endpoint()
    return bool(base_url and api_key)


def _handle_generate_image(args: Dict[str, Any]) -> str:
    result = engine.generate_image_request(
        prompt=args.get("prompt", ""),
        model=args.get("model"),
        override_pinned=bool(args.get("override_pinned", False)),
        aspect_ratio=args.get("aspect_ratio"),
        size=args.get("size"),
        quality=args.get("quality"),
        background=args.get("background"),
        reference_images=args.get("reference_images"),
    )
    return json.dumps(result, ensure_ascii=False)


def _handle_image_model_settings(args: Dict[str, Any]) -> str:
    action = str(args.get("action") or "get").strip().lower()
    if action == "get":
        pref = engine.load_preference()
        payload = {
            "success": True,
            "mode": pref["mode"],
            "pinned_model": pref["pinned_model"],
            "updated_at": pref["updated_at"],
            "available_models": [
                {
                    "id": mid,
                    "alias": engine.MODELS[mid].short_alias,
                    "label": engine.MODELS[mid].label,
                    "summary": engine.MODELS[mid].summary,
                    "supports_transparent": engine.MODELS[mid].supports_transparent,
                }
                for mid in engine.MODEL_ORDER
            ],
        }
        return json.dumps(payload, ensure_ascii=False)

    if action == "set_auto":
        state = engine.save_preference("auto")
        return json.dumps({"success": True, **state}, ensure_ascii=False)

    if action == "set_pinned":
        raw_model = args.get("model")
        try:
            state = engine.save_preference("pinned", raw_model)
        except ValueError as exc:
            return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
        spec = engine.MODELS[state["pinned_model"]]
        return json.dumps(
            {"success": True, **state, "model_label": spec.label},
            ensure_ascii=False,
        )

    return json.dumps(
        {"success": False, "error": f"Неизвестное действие: {action!r}. Ожидается get, set_pinned или set_auto."},
        ensure_ascii=False,
    )


def _handle_img_model_cmd(raw_args: str = "") -> str:
    return engine.handle_img_model_command(raw_args)


def register(ctx: Any) -> None:
    """Register smart image generation tools and /img_model slash command."""
    ctx.register_tool(
        name="generate_image",
        toolset=TOOLSET_NAME,
        schema=GENERATE_IMAGE_SCHEMA,
        handler=_handle_generate_image,
        check_fn=_check_requirements,
        requires_env=[],
        is_async=False,
        emoji="🎨",
        default_platforms=("telegram", "cli"),
    )
    ctx.register_tool(
        name="image_model_settings",
        toolset=TOOLSET_NAME,
        schema=IMAGE_MODEL_SETTINGS_SCHEMA,
        handler=_handle_image_model_settings,
        check_fn=_check_requirements,
        requires_env=[],
        is_async=False,
        emoji="⚙️",
        default_platforms=("telegram", "cli"),
    )
    ctx.register_command(
        "img_model",
        handler=_handle_img_model_cmd,
        description="Режим и выбор модели генерации картинок (auto / flare / sunburst / nano)",
        args_hint="[auto|flare|sunburst|nano]",
        argument_mode="options",
    )
    logger.info("smart-image-gen: registered tools (generate_image, image_model_settings) and /img_model")
