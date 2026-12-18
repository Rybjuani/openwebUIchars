"""
title: Send Selfie Button (ArliAI Bridge)
author: openwebUIchars
description: Open WebUI Action button that turns the selected assistant message into a Kindroid-style selfie via the unified 1/1-locked bridge.
required_open_webui_version: 0.5.0
version: 2.0.0
license: MIT
"""

from __future__ import annotations

import asyncio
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


class Action:
    class Valves(BaseModel):
        BRIDGE_URL: str = Field(
            default="http://127.0.0.1:8787",
            description="Base URL of the unified ArliAI bridge.",
        )
        BRIDGE_API_KEY: str = Field(
            default="",
            description="Local BRIDGE_API_KEY configured in the bridge .env.",
        )
        DEFAULT_CHARACTER_ID: str = Field(
            default="",
            description="Fallback character_id slug if model metadata has no character_card.",
        )
        IMAGE_MODEL: str = Field(
            default="Qwen-Image-Edit-2511",
            description="SD.Next model ID for selfie editing.",
        )
        DEFAULT_SIZE: str = Field(
            default="",
            description="Optional WIDTHxHEIGHT (e.g. 1024x1536). Leave blank for avatar/bridge default.",
        )
        TIMEOUT_SECONDS: int = Field(default=240)

    def __init__(self) -> None:
        self.valves = self.Valves()

    def _resolve_character(self, model_info: Optional[dict[str, Any]]) -> tuple[str, str]:
        if isinstance(model_info, dict):
            meta = model_info.get("info", {}).get("meta", {}) if isinstance(model_info.get("info"), dict) else {}
            card_meta = meta.get("character_card") if isinstance(meta, dict) else {}
            if isinstance(card_meta, dict) and card_meta.get("character_id"):
                cid = _slugify(str(card_meta["character_id"]))
                return cid, str(model_info.get("name") or cid)
            if model_info.get("id"):
                return _slugify(str(model_info["id"])), str(model_info.get("name") or model_info["id"])
        fallback = _slugify(self.valves.DEFAULT_CHARACTER_ID)
        return fallback, self.valves.DEFAULT_CHARACTER_ID or fallback

    async def action(
        self,
        body: dict[str, Any],
        __model__: Optional[dict[str, Any]] = None,
        __event_emitter__: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ) -> Optional[dict[str, Any]]:
        if not self.valves.BRIDGE_API_KEY:
            if __event_emitter__:
                await __event_emitter__(
                    {"type": "status", "data": {"description": "Set BRIDGE_API_KEY in Action Valves.", "done": True}}
                )
            return None

        messages = body.get("messages") or []
        last_text = ""
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("content"):
                last_text = str(msg["content"]).strip()
                break
        if not last_text:
            return None

        character_id, character_name = self._resolve_character(__model__)
        scene_prompt = (
            f"candid photorealistic selfie portrait matching this roleplay moment: {last_text[:400]}, "
            "natural lighting, realistic skin texture, eye-level camera"
        )

        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {
                        "description": f"Generating selfie for {character_name} ({self.valves.IMAGE_MODEL})...",
                        "done": False,
                    },
                }
            )

        payload: dict[str, Any] = {
            "character_id": character_id,
            "character_name": character_name,
            "scene_prompt": scene_prompt,
            "model": self.valves.IMAGE_MODEL,
            "use_vlm_identity": True,
            "include_data_url": False,
        }
        if self.valves.DEFAULT_SIZE.strip():
            payload["size"] = self.valves.DEFAULT_SIZE.strip()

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
            def _do_post() -> dict[str, Any]:
                with urllib.request.urlopen(req, timeout=self.valves.TIMEOUT_SECONDS) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            result = await asyncio.to_thread(_do_post)
            markdown = result.get("markdown") or f"![{character_name} selfie]({result.get('image_url')})"
            if __event_emitter__:
                await __event_emitter__({"type": "message", "data": {"content": f"\n\n{markdown}"}})
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": f"Selfie ready ({result.get('model')})", "done": True},
                    }
                )
            return {"content": f"\n\n{markdown}"}
        except urllib.error.HTTPError as exc:
            if __event_emitter__:
                await __event_emitter__(
                    {"type": "status", "data": {"description": f"Selfie HTTP {exc.code}", "done": True}}
                )
            return None
        except Exception as exc:
            if __event_emitter__:
                await __event_emitter__(
                    {"type": "status", "data": {"description": f"Selfie error: {exc}", "done": True}}
                )
            return None
