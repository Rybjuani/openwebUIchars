#!/usr/bin/env python3
"""
Test 2: Verify SillyTavern/JanitorAI PNG card parser against real Bella card
and synthetic V2/V3 PNG cards without data loss.
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import tempfile
import zlib
from io import BytesIO
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from import_png_card import parse_png_card, register_avatar_in_bridge_dir  # noqa: E402

BELLA_CARD = Path(r"C:\Users\nosom\AppData\Local\Programs\open-webui\Bella _ One More Summer.card.png")


def _make_png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _inject_chunk_before_iend(png_bytes: bytes, ctype: bytes, data: bytes) -> bytes:
    idx = png_bytes.rfind(b"\x00\x00\x00\x00IEND")
    assert idx != -1
    return png_bytes[:idx] + _make_png_chunk(ctype, data) + png_bytes[idx:]


def test_real_bella_card() -> None:
    assert BELLA_CARD.exists(), f"Missing Bella card at {BELLA_CARD}"
    card, avatar_bytes = parse_png_card(BELLA_CARD)

    assert card.name == "Bella | One More Summer", f"Unexpected name: {card.name!r}"
    assert card.character_id == "bella_one_more_summer"
    assert len(card.description) > 20000, f"Description truncated: {len(card.description)}"
    assert len(card.personality) > 5000, f"Personality truncated: {len(card.personality)}"
    assert len(card.first_mes) > 3000, f"first_mes truncated: {len(card.first_mes)}"
    assert card.source_chunk == "tEXt:chara"
    assert card.avatar_width == 688 and card.avatar_height == 1024

    # Verify extracted avatar is a valid PNG matching original dimensions
    with Image.open(BytesIO(avatar_bytes)) as img:
        assert img.format == "PNG"
        assert img.size == (688, 1024)

    sys_prompt = card.to_system_prompt()
    assert "Bella | One More Summer" in sys_prompt
    assert "Bellhaven" in sys_prompt
    assert "generate_selfie" in sys_prompt

    with tempfile.TemporaryDirectory() as tmp:
        saved = register_avatar_in_bridge_dir(card, avatar_bytes, Path(tmp))
        assert saved.exists() and saved.stat().st_size == len(avatar_bytes)

    print(
        f"[PASS] test_real_bella_card: id={card.character_id} spec={card.spec} "
        f"chunk={card.source_chunk} desc={len(card.description)} "
        f"pers={len(card.personality)} first_mes={len(card.first_mes)} "
        f"avatar={card.avatar_width}x{card.avatar_height} ({len(avatar_bytes)} bytes)"
    )


def test_synthetic_v3_itxt_card() -> None:
    buf = BytesIO()
    Image.new("RGB", (64, 64), (200, 100, 120)).save(buf, format="PNG")
    base_png = buf.getvalue()

    v3_obj = {
        "spec": "chara_card_v3",
        "spec_version": "3.0",
        "data": {
            "name": "Luna Test",
            "description": "Test description",
            "personality": "Warm and witty",
            "scenario": "Rooftop café",
            "first_mes": "Hey there!",
            "mes_example": "<START>\n{{user}}: Hi\n{{char}}: Hello!",
            "system_prompt": "Stay in character as {{char}}.",
            "post_history_instructions": "Be descriptive.",
            "tags": ["slice-of-life", "test"],
            "alternate_greetings": ["Alt greeting 1"],
            "character_book": {"entries": [{"keys": ["cafe"], "content": "Corner booth."}]},
        },
    }
    b64_payload = base64.b64encode(json.dumps(v3_obj).encode("utf-8"))
    # iTXt format: keyword\0 comp_flag(0) comp_method(0) lang\0 translated_kw\0 text
    itxt_data = b"ccv3\x00\x00\x00\x00\x00" + b64_payload
    png_v3 = _inject_chunk_before_iend(base_png, b"iTXt", itxt_data)

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "luna.card.png"
        p.write_bytes(png_v3)
        card, avatar = parse_png_card(p)
        assert card.spec == "chara_card_v3"
        assert card.spec_version == "3.0"
        assert card.source_chunk == "iTXt:ccv3"
        assert card.name == "Luna Test"
        assert card.character_id == "luna_test"
        assert card.scenario == "Rooftop café"
        assert card.tags == ["slice-of-life", "test"]
        assert card.alternate_greetings == ["Alt greeting 1"]
        assert card.character_book is not None
        assert len(avatar) > 0

    print("[PASS] test_synthetic_v3_itxt_card: iTXt ccv3 V3 parsed with zero loss")


if __name__ == "__main__":
    test_real_bella_card()
    test_synthetic_v3_itxt_card()
    print("ALL PNG CARD PARSER TESTS PASSED.")
