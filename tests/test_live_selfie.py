#!/usr/bin/env python3
"""
Test 4: Live End-to-End Selfie Test against the running local bridge (http://127.0.0.1:8787).
Uses `Bella _ One More Summer.card.png` as the anchor avatar + `Qwen-Image-Edit-2511`
with a clearly different pose and setting (sitting in a café at night) to prove
non-traced scene generation with native ArliAI defaults.

Reads BRIDGE_API_KEY from C:\\arliai_sdnext_bridge\\.env without printing it.
"""

from __future__ import annotations

import base64
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from import_png_card import parse_png_card  # noqa: E402

ENV_PATH = REPO_ROOT / "bridge" / ".env"
LEGACY_ENV_PATH = Path(r"C:\arliai_sdnext_bridge\.env")
BELLA_CARD = Path(r"C:\Users\nosom\AppData\Local\Programs\open-webui\Bella _ One More Summer.card.png")
BRIDGE_URL = "http://127.0.0.1:8787"


def _load_bridge_key() -> str:
    path = ENV_PATH if ENV_PATH.exists() else LEGACY_ENV_PATH
    if not path.exists():
        raise FileNotFoundError(f"Missing {ENV_PATH}")
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith("BRIDGE_API_KEY="):
            return s.split("=", 1)[1].strip()
    raise RuntimeError("BRIDGE_API_KEY not found in bridge .env")


def main() -> int:
    bridge_key = _load_bridge_key()
    card, avatar_bytes = parse_png_card(BELLA_CARD)

    payload = {
        "character_id": card.character_id,
        "character_name": card.name,
        "avatar_b64": base64.b64encode(avatar_bytes).decode("ascii"),
        "model": "Qwen-Image-Edit-2511",
        "size": "1024x1536",
        "scene_prompt": (
            "Keep the exact same woman's face, hair, and identity from the reference image, "
            "but completely change the pose, clothing, and location: she is now sitting relaxed "
            "at a small wooden window table inside a cozy dimly lit café at night, wearing a "
            "casual dark knit sweater, holding a ceramic cup of coffee with both hands, warm "
            "amber pendant lights and rain-speckled glass window with blurred city street bokeh "
            "in the background, natural candid eye-level portrait photography, realistic skin "
            "texture, soft warm lighting, shallow depth of field, slight gentle smile looking at the camera."
        ),
        "use_vlm_identity": True,
        "include_data_url": False,
    }

    req = urllib.request.Request(
        f"{BRIDGE_URL}/v1/roleplay/selfie",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bridge_key}",
        },
    )
    print(f"Sending live selfie request for '{card.name}' ({card.character_id}) via {BRIDGE_URL}...")
    try:
        with urllib.request.urlopen(req, timeout=240) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"[FAIL] HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:800]}")
        return 1

    out_path = Path(result["output_path"])
    assert out_path.exists() and out_path.stat().st_size > 10000, "Output image missing or too small"

    summary = {
        "status": "PASS",
        "character_id": result["character_id"],
        "model": result["model"],
        "dimensions": f"{result['width']}x{result['height']}",
        "bytes": result["bytes"],
        "mime": result["mime"],
        "identity_source": result["identity_source"],
        "payload_keys_sent": result["payload_keys_sent"],
        "image_url": result["image_url"],
        "output_path": result["output_path"],
        "wait_ms": result["wait_ms"],
        "exec_ms": result["exec_ms"],
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
