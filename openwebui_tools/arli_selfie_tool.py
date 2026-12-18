"""
title: ArliAI Kindroid-Style Selfie Tool
author: openwebUIchars
description: Generate contextual character selfies anchored to the character's avatar through the unified 1/1-locked ArliAI local bridge (POST /v1/roleplay/selfie).
required_open_webui_version: 0.5.0
version: 2.0.0
license: MIT
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any, Awaitable, Callable, Optional

from pydantic import BaseModel, Field

_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _slugify(value: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("_", (value or "").strip().lower()).strip("._-")
    cleaned = re.sub(r"_+", "_", cleaned)
    return cleaned[:80] or "character"


class Tools:
    class Valves(BaseModel):
        BRIDGE_URL: str = Field(
            default="http://127.0.0.1:8787",
            description="Base URL of the unified ArliAI bridge (no trailing slash).",
        )
        BRIDGE_API_KEY: str = Field(
            default="",
            description="Local BRIDGE_API_KEY configured in the bridge .env (NOT your ArliAI key).",
        )
        DEFAULT_CHARACTER_ID: str = Field(
            default="",
            description="Fallback character_id slug if Open WebUI does not pass active model metadata.",
        )
        IMAGE_MODEL: str = Field(
            default="Qwen-Image-Edit-2511",
            description=(
                "SD.Next image edit model: Qwen-Image-Edit-2511, Qwen-Image-2512, "
                "Qwen-Image, FLUX.2-klein-4B, FLUX.2-klein-base-4B, Z-Image-Turbo, or Z-Image."
            ),
        )
        DEFAULT_SIZE: str = Field(
            default="",
            description="Optional WIDTHxHEIGHT (e.g. 1024x1536). Leave blank for avatar/bridge default.",
        )
        DEFAULT_NEGATIVE_PROMPT: str = Field(
            default="",
            description="Optional extra negative prompt terms appended to model config defaults.",
        )
        USE_VLM_IDENTITY: bool = Field(
            default=True,
            description="Extract & cache permanent avatar identity traits on first selfie if bridge has ARLIAI_TEXT_API_KEY.",
        )
        INCLUDE_DATA_URL: bool = Field(
            default=False,
            description="Return inline base64 DataURL instead of http://127.0.0.1:8787/outputs/... URL.",
        )
        TIMEOUT_SECONDS: int = Field(
            default=240,
            description="HTTP timeout for the serialized selfie request.",
        )

    def __init__(self) -> None:
        self.valves = self.Valves()

    def _resolve_character(self, __model__: Optional[dict[str, Any]] = None) -> tuple[str, str]:
        if isinstance(__model__, dict):
            meta = __model__.get("info", {}).get("meta", {}) if isinstance(__model__.get("info"), dict) else {}
            card_meta = meta.get("character_card") if isinstance(meta, dict) else {}
            if isinstance(card_meta, dict) and card_meta.get("character_id"):
                cid = _slugify(str(card_meta["character_id"]))
                cname = str(__model__.get("name") or cid)
                return cid, cname
            model_id = str(__model__.get("id") or "").strip()
            model_name = str(__model__.get("name") or model_id).strip()
            if model_id:
                return _slugify(model_id), model_name
        fallback = _slugify(self.valves.DEFAULT_CHARACTER_ID)
        return fallback, self.valves.DEFAULT_CHARACTER_ID or fallback

    async def generate_selfie(
        self,
        scene_prompt: str,
        pose_expression: str = "",
        wardrobe_setting: str = "",
        negative_prompt: str = "",
        model: str = "",
        character_id: str = "",
        __model__: Optional[dict[str, Any]] = None,
        __event_emitter__: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ) -> str:
        """
        Generate ONE contextual Kindroid-style selfie photo of yourself anchored to your
        permanent character avatar. Call this when: (1) the user asks or hints for a photo/selfie
        (or uses /selfie); OR (2) spontaneously when the narrative moment naturally calls for
        showing your expression, outfit, pose, or new setting. Do NOT call on ordinary turns.
        At most ONE selfie per turn.

        :param scene_prompt: Photographic scene description in English (lighting, framing, action, mood).
        :param pose_expression: Optional pose, camera angle, and facial expression in English.
        :param wardrobe_setting: Optional current outfit and environment/location in English.
        :param negative_prompt: Optional extra negative prompt terms in English.
        :param model: Optional SD.Next model override (defaults to Valves.IMAGE_MODEL).
        :param character_id: Optional explicit character_id slug (auto-detected from active Open WebUI model).
        :return: Markdown image ready for inline display.
        """
        if not self.valves.BRIDGE_API_KEY:
            return (
                "Error: `BRIDGE_API_KEY` is not set in the ArliAI Selfie Tool Valves. "
                "Open Workspace -> Tools -> ArliAI Kindroid-Style Selfie Tool -> Valves and set your local BRIDGE_API_KEY."
            )

        auto_cid, auto_name = self._resolve_character(__model__)
        eff_cid = _slugify(character_id) if character_id.strip() else auto_cid
        eff_model = model.strip() or self.valves.IMAGE_MODEL.strip() or "Qwen-Image-Edit-2511"

        parts = [p.strip() for p in (scene_prompt, pose_expression, wardrobe_setting) if p and p.strip()]
        full_scene = ", ".join(parts)
        if not full_scene:
            return "Error: `scene_prompt` cannot be empty."

        neg_parts = [
            p.strip()
            for p in (self.valves.DEFAULT_NEGATIVE_PROMPT, negative_prompt)
            if p and p.strip()
        ]
        merged_neg = ", ".join(neg_parts) if neg_parts else None

        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {
                        "description": f"Generating selfie for {auto_name} via {eff_model} (queued 1/1)...",
                        "done": False,
                    },
                }
            )

        payload: dict[str, Any] = {
            "character_id": eff_cid,
            "character_name": auto_name,
            "scene_prompt": full_scene,
            "model": eff_model,
            "use_vlm_identity": self.valves.USE_VLM_IDENTITY,
            "include_data_url": self.valves.INCLUDE_DATA_URL,
        }
        if self.valves.DEFAULT_SIZE.strip():
            payload["size"] = self.valves.DEFAULT_SIZE.strip()
        if merged_neg:
            payload["negative_prompt"] = merged_neg

        url = f"{self.valves.BRIDGE_URL.rstrip('/')}/v1/roleplay/selfie"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.valves.BRIDGE_API_KEY}",
            },
        )
        try:
            import asyncio

            def _do_post() -> dict[str, Any]:
                with urllib.request.urlopen(req, timeout=self.valves.TIMEOUT_SECONDS) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            result = await asyncio.to_thread(_do_post)
        except urllib.error.HTTPError as exc:
            body_text = exc.read().decode("utf-8", errors="replace")[:500]
            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": f"Selfie failed (HTTP {exc.code})", "done": True},
                    }
                )
            return f"Selfie bridge error (HTTP {exc.code}): {body_text}"
        except Exception as exc:
            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": f"Selfie failed: {type(exc).__name__}", "done": True},
                    }
                )
            return f"Selfie bridge error: {type(exc).__name__}: {exc}"

        img_src = result.get("data_url") if self.valves.INCLUDE_DATA_URL and result.get("data_url") else result.get("image_url")
        markdown = f"![{auto_name} selfie]({img_src})"

        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {
                        "description": (
                            f"Selfie ready ({result.get('width')}x{result.get('height')} · "
                            f"{result.get('model')} · identity={result.get('identity_source')})"
                        ),
                        "done": True,
                    },
                }
            )

        return (
            f"{markdown}\n\n"
            f"Selfie generated successfully (`{result.get('model')}`, "
            f"{result.get('width')}x{result.get('height')}, "
            f"identity={result.get('identity_source')}). "
            "Include the markdown image above verbatim in your reply so the user sees it."
        )
