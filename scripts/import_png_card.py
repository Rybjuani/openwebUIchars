#!/usr/bin/env python3
"""
SillyTavern / JanitorAI PNG Character Card Importer for Open WebUI + ArliAI Bridge.

Supports PNG V1, V2 (`chara`), and V3 (`ccv3`) specs across raw PNG chunks
(`tEXt`, `iTXt`, `zTXt`) — avoids Pillow's `.info` omission bugs on non-standard
or large JanitorAI cards.

Capabilities:
  1. Parse all character lore fields (name, description, personality, scenario,
     first_mes, mes_example, system_prompt, post_history_instructions, tags,
     creator_notes, alternate_greetings, character_book).
  2. Export clean avatar PNG (stripped metadata optional) and register it as the
     character's anchor avatar in the bridge (`POST /v1/roleplay/avatar` or
     direct write into `bridge/data/avatars/`).
  3. Optionally register the character as an Open WebUI Model Preset via:
       - Open WebUI REST API (`--openwebui-url` + `--openwebui-token`), OR
       - Direct SQLite insert/upsert (`--openwebui-db`) when local server is stopped
         or admin prefers offline import.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import re
import sqlite3
import struct
import sys
import time
import zlib
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class CharacterCard:
    character_id: str
    spec: str
    spec_version: str
    name: str
    description: str = ""
    personality: str = ""
    scenario: str = ""
    first_mes: str = ""
    mes_example: str = ""
    system_prompt: str = ""
    post_history_instructions: str = ""
    creator_notes: str = ""
    creator: str = ""
    character_version: str = ""
    tags: list[str] = field(default_factory=list)
    alternate_greetings: list[str] = field(default_factory=list)
    character_book: dict[str, Any] | None = None
    extensions: dict[str, Any] = field(default_factory=dict)
    raw_metadata: dict[str, Any] = field(default_factory=dict)
    source_chunk: str = ""
    source_path: str = ""
    avatar_width: int = 0
    avatar_height: int = 0

    def to_system_prompt(
        self,
        *,
        user_placeholder: str = "{{USER_NAME}}",
        include_selfie_instructions: bool = True,
        strip_html_personality: bool = True,
    ) -> str:
        """Compile card fields into a clean Open WebUI character system prompt."""
        def _clean(val: str) -> str:
            text = (val or "").strip()
            if strip_html_personality and "<" in text and ">" in text:
                text = html.unescape(_TAG_RE.sub("", text))
            text = text.replace("{{char}}", self.name).replace("{{CHAR}}", self.name)
            text = text.replace("{{user}}", user_placeholder).replace("{{USER}}", user_placeholder)
            return re.sub(r"\n{3,}", "\n\n", text).strip()

        sections: list[str] = []
        if self.system_prompt.strip():
            sections.append(_clean(self.system_prompt))
        else:
            sections.append(
                f"You are {self.name} in an immersive roleplay with {user_placeholder}."
            )

        if self.description.strip():
            sections.append(f"## Character Description & Setting\n{_clean(self.description)}")
        if self.personality.strip():
            sections.append(f"## Personality & Voice\n{_clean(self.personality)}")
        if self.scenario.strip():
            sections.append(f"## Scenario\n{_clean(self.scenario)}")
        if self.mes_example.strip():
            sections.append(f"## Example Dialogue\n{_clean(self.mes_example)}")
        if self.post_history_instructions.strip():
            sections.append(f"## Roleplay Guidelines\n{_clean(self.post_history_instructions)}")
        if include_selfie_instructions:
            sections.append(
                "## Visual Selfies (generate_selfie tool)\n"
                f"You have the `generate_selfie` tool anchored to your avatar (`character_id`: `{self.character_id}`). "
                "Call it when the user asks or subtly hints to see you/a photo/selfie, OR spontaneously "
                "when the narrative moment naturally calls for showing your expression, outfit, pose, or setting. "
                "Write `scene_prompt` (and optional `negative_prompt`) in English. "
                "At most ONE selfie per turn. Do NOT call it on ordinary turns."
            )
        return "\n\n".join(s for s in sections if s).strip()


def slugify(text: str) -> str:
    slug = _SAFE_SLUG_RE.sub("_", (text or "").strip().lower()).strip("._-")
    slug = re.sub(r"_+", "_", slug)
    return slug[:80] or "character"


def read_png_text_chunks(png_bytes: bytes) -> list[tuple[str, str, str]]:
    """
    Parse raw PNG binary chunks and extract all (chunk_type, keyword, text) entries
    from `tEXt`, `zTXt`, and `iTXt` chunks.
    """
    if not png_bytes.startswith(PNG_SIGNATURE):
        raise ValueError("Input file is not a valid PNG (bad signature)")

    found: list[tuple[str, str, str]] = []
    pos = len(PNG_SIGNATURE)
    total = len(png_bytes)

    while pos + 8 <= total:
        length, ctype = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        cname = ctype.decode("latin-1", errors="replace")
        data_start = pos + 8
        data_end = data_start + length
        if data_end + 4 > total:
            break
        cdata = png_bytes[data_start:data_end]
        pos = data_end + 4  # skip CRC32

        if cname == "tEXt" and b"\x00" in cdata:
            kw_b, val_b = cdata.split(b"\x00", 1)
            found.append((cname, kw_b.decode("latin-1"), val_b.decode("latin-1")))
        elif cname == "zTXt" and b"\x00" in cdata:
            kw_b, rest = cdata.split(b"\x00", 1)
            if len(rest) >= 1 and rest[0] == 0:
                try:
                    val_b = zlib.decompress(rest[1:])
                    found.append((cname, kw_b.decode("latin-1"), val_b.decode("utf-8", errors="replace")))
                except zlib.error:
                    pass
        elif cname == "iTXt" and b"\x00" in cdata:
            kw_b, rest = cdata.split(b"\x00", 1)
            if len(rest) >= 2:
                comp_flag = rest[0]
                comp_method = rest[1]
                after = rest[2:]
                parts = after.split(b"\x00", 2)
                if len(parts) == 3:
                    text_b = parts[2]
                    if comp_flag == 1 and comp_method == 0:
                        try:
                            text_b = zlib.decompress(text_b)
                        except zlib.error:
                            continue
                    found.append((cname, kw_b.decode("latin-1"), text_b.decode("utf-8", errors="replace")))
        elif cname == "IEND":
            break

    return found


def _decode_card_payload(raw_b64: str) -> dict[str, Any]:
    cleaned = "".join(raw_b64.split())
    # Pad missing base64 '=' if needed
    pad = (-len(cleaned)) % 4
    if pad:
        cleaned += "=" * pad
    decoded = base64.b64decode(cleaned)
    obj = json.loads(decoded.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("Decoded character card JSON is not an object")
    return obj


def _export_clean_avatar_png(png_bytes: bytes) -> tuple[bytes, int, int]:
    """Extract clean pixel-only PNG avatar (strips huge embedded lore chunks)."""
    with Image.open(BytesIO(png_bytes)) as img:
        img.load()
        width, height = img.size
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue(), width, height


def parse_png_card(path: Path | str, *, character_id: str | None = None) -> tuple[CharacterCard, bytes]:
    """
    Parse a V1/V2/V3 PNG character card.
    Prefers `ccv3` (V3) if present, otherwise `chara` (V1/V2).
    Returns (CharacterCard, clean_avatar_png_bytes).
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Card file not found: {p}")
    png_bytes = p.read_bytes()
    chunks = read_png_text_chunks(png_bytes)

    chosen: tuple[str, str, str] | None = None
    for wanted in ("ccv3", "chara"):
        for c in chunks:
            if c[1].lower() == wanted:
                chosen = c
                break
        if chosen:
            break

    if not chosen:
        raise ValueError(
            f"No 'ccv3' or 'chara' chunk found in {p.name} "
            f"(found keywords: {[c[1] for c in chunks]})"
        )

    payload = _decode_card_payload(chosen[2])
    spec = str(payload.get("spec") or "chara_card_v1")
    spec_version = str(payload.get("spec_version") or "1.0")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

    name = str(data.get("name") or p.stem).strip()
    cid = slugify(character_id) if character_id else slugify(name)
    avatar_bytes, width, height = _export_clean_avatar_png(png_bytes)

    raw_tags = data.get("tags")
    tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
    raw_alt = data.get("alternate_greetings")
    alt_greetings = [str(g) for g in raw_alt] if isinstance(raw_alt, list) else []

    card = CharacterCard(
        character_id=cid,
        spec=spec,
        spec_version=spec_version,
        name=name,
        description=str(data.get("description") or ""),
        personality=str(data.get("personality") or ""),
        scenario=str(data.get("scenario") or ""),
        first_mes=str(data.get("first_mes") or ""),
        mes_example=str(data.get("mes_example") or ""),
        system_prompt=str(data.get("system_prompt") or ""),
        post_history_instructions=str(data.get("post_history_instructions") or ""),
        creator_notes=str(data.get("creator_notes") or ""),
        creator=str(data.get("creator") or ""),
        character_version=str(data.get("character_version") or ""),
        tags=tags,
        alternate_greetings=alt_greetings,
        character_book=data.get("character_book") if isinstance(data.get("character_book"), dict) else None,
        extensions=data.get("extensions") if isinstance(data.get("extensions"), dict) else {},
        raw_metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
        source_chunk=f"{chosen[0]}:{chosen[1]}",
        source_path=str(p.resolve()),
        avatar_width=width,
        avatar_height=height,
    )
    return card, avatar_bytes


def register_avatar_in_bridge_dir(card: CharacterCard, avatar_bytes: bytes, bridge_data_dir: Path) -> Path:
    avatars_dir = bridge_data_dir / "avatars"
    avatars_dir.mkdir(parents=True, exist_ok=True)
    out = avatars_dir / f"{card.character_id}.png"
    out.write_bytes(avatar_bytes)
    return out


def register_avatar_via_bridge_api(
    card: CharacterCard,
    avatar_bytes: bytes,
    *,
    bridge_url: str,
    bridge_api_key: str,
) -> dict[str, Any]:
    import urllib.request

    url = f"{bridge_url.rstrip('/')}/v1/roleplay/avatar"
    body = json.dumps(
        {
            "character_id": card.character_id,
            "character_name": card.name,
            "avatar_b64": base64.b64encode(avatar_bytes).decode("ascii"),
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bridge_api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def register_model_in_openwebui_api(
    card: CharacterCard,
    avatar_bytes: bytes,
    *,
    openwebui_url: str,
    openwebui_token: str,
    base_model_id: str,
    tool_ids: list[str] | None = None,
) -> dict[str, Any]:
    import urllib.request

    avatar_data_url = f"data:image/png;base64,{base64.b64encode(avatar_bytes).decode('ascii')}"
    system_prompt = card.to_system_prompt()
    payload = {
        "id": card.character_id,
        "base_model_id": base_model_id,
        "name": card.name,
        "params": {
            "system": system_prompt,
            "function_calling": "native",
        },
        "meta": {
            "profile_image_url": avatar_data_url,
            "description": (card.creator_notes or card.personality or card.description)[:240],
            "tags": [{"name": t} for t in card.tags[:12]],
            "capabilities": {
                "vision": True,
                "file_upload": True,
                "image_generation": True,
                "citations": False,
                "builtin_tools": True,
            },
            "toolIds": tool_ids or [],
            "character_card": {
                "character_id": card.character_id,
                "spec": card.spec,
                "first_mes": card.first_mes,
                "alternate_greetings": card.alternate_greetings,
                "scenario": card.scenario,
            },
        },
        "is_active": True,
    }

    url = f"{openwebui_url.rstrip('/')}/api/v1/models/create"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {openwebui_token}",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def register_model_in_openwebui_db(
    card: CharacterCard,
    avatar_bytes: bytes,
    *,
    db_path: Path,
    base_model_id: str,
    user_id: str | None = None,
    tool_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Upsert a character model preset directly into Open WebUI's SQLite DB."""
    if not db_path.exists():
        raise FileNotFoundError(f"Open WebUI DB not found: {db_path}")

    avatar_data_url = f"data:image/png;base64,{base64.b64encode(avatar_bytes).decode('ascii')}"
    system_prompt = card.to_system_prompt()
    now = int(time.time())

    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        if not user_id:
            row = cur.execute(
                "SELECT id FROM user WHERE role='admin' ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            if not row:
                row = cur.execute("SELECT id FROM user LIMIT 1").fetchone()
            if not row:
                raise RuntimeError("No user found in Open WebUI database")
            user_id = str(row[0])

        params = {
            "system": system_prompt,
            "function_calling": "native",
        }
        meta = {
            "profile_image_url": avatar_data_url,
            "description": (card.creator_notes or card.scenario or f"Roleplay character: {card.name}")[:240],
            "capabilities": {
                "vision": True,
                "file_upload": True,
                "image_generation": True,
                "citations": False,
                "builtin_tools": True,
            },
            "tags": [{"name": t} for t in card.tags[:12]],
            "toolIds": tool_ids or [],
            "character_card": {
                "character_id": card.character_id,
                "spec": card.spec,
                "first_mes": card.first_mes,
                "alternate_greetings": card.alternate_greetings,
                "scenario": card.scenario,
            },
        }
        existing = cur.execute("SELECT id FROM model WHERE id = ?", (card.character_id,)).fetchone()
        if existing:
            cur.execute(
                "UPDATE model SET base_model_id=?, name=?, params=?, meta=?, updated_at=?, is_active=1 WHERE id=?",
                (
                    base_model_id,
                    card.name,
                    json.dumps(params, ensure_ascii=False),
                    json.dumps(meta, ensure_ascii=False),
                    now,
                    card.character_id,
                ),
            )
            action = "updated"
        else:
            cur.execute(
                "INSERT INTO model (id, user_id, base_model_id, name, params, meta, updated_at, created_at, is_active) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    card.character_id,
                    user_id,
                    base_model_id,
                    card.name,
                    json.dumps(params, ensure_ascii=False),
                    json.dumps(meta, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            action = "inserted"
        conn.commit()
        return {"action": action, "id": card.character_id, "name": card.name, "base_model_id": base_model_id}
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parse SillyTavern/JanitorAI PNG character cards (V1/V2/V3) for Open WebUI + ArliAI Bridge."
    )
    parser.add_argument("card_png", type=Path, help="Path to the .card.png file")
    parser.add_argument("--character-id", help="Override sanitized character slug ID")
    parser.add_argument("--export-json", type=Path, help="Write parsed character JSON to this path")
    parser.add_argument("--export-avatar", type=Path, help="Write clean extracted avatar PNG to this path")
    parser.add_argument(
        "--bridge-data-dir",
        type=Path,
        help="Copy clean avatar directly into <bridge_data_dir>/avatars/{character_id}.png",
    )
    parser.add_argument("--bridge-url", help="Bridge base URL (e.g. http://127.0.0.1:8787)")
    parser.add_argument("--bridge-api-key", help="Bridge bearer token for POST /v1/roleplay/avatar")
    parser.add_argument("--openwebui-url", help="Open WebUI URL (e.g. http://127.0.0.1:8080)")
    parser.add_argument("--openwebui-token", help="Open WebUI API Bearer token")
    parser.add_argument("--openwebui-db", type=Path, help="Direct path to Open WebUI webui.db SQLite file")
    parser.add_argument(
        "--base-model",
        default="DeepSeek-V4.1-Flash-1214-WARMIND",
        help="Base text model ID for the created Open WebUI preset",
    )
    parser.add_argument(
        "--tool-id",
        action="append",
        dest="tool_ids",
        help="Tool ID(s) to attach to the Open WebUI character preset (repeatable)",
    )
    parser.add_argument("--print-summary", action="store_true", help="Print parsed summary JSON")
    args = parser.parse_args(argv)

    card, avatar_bytes = parse_png_card(args.card_png, character_id=args.character_id)

    if args.export_avatar:
        args.export_avatar.parent.mkdir(parents=True, exist_ok=True)
        args.export_avatar.write_bytes(avatar_bytes)
        print(f"Exported clean avatar: {args.export_avatar} ({len(avatar_bytes)} bytes)")

    if args.export_json:
        args.export_json.parent.mkdir(parents=True, exist_ok=True)
        data = asdict(card)
        data["compiled_system_prompt"] = card.to_system_prompt()
        args.export_json.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Exported character JSON: {args.export_json}")

    if args.bridge_data_dir:
        out = register_avatar_in_bridge_dir(card, avatar_bytes, args.bridge_data_dir)
        print(f"Registered anchor avatar in bridge dir: {out}")

    if args.bridge_url and args.bridge_api_key:
        res = register_avatar_via_bridge_api(
            card, avatar_bytes, bridge_url=args.bridge_url, bridge_api_key=args.bridge_api_key
        )
        print(f"Registered anchor avatar via bridge API: {res.get('avatar_url')}")

    if args.openwebui_url and args.openwebui_token:
        res = register_model_in_openwebui_api(
            card,
            avatar_bytes,
            openwebui_url=args.openwebui_url,
            openwebui_token=args.openwebui_token,
            base_model_id=args.base_model,
            tool_ids=args.tool_ids,
        )
        print(f"Registered character in Open WebUI API: id={res.get('id')}")

    if args.openwebui_db:
        res = register_model_in_openwebui_db(
            card,
            avatar_bytes,
            db_path=args.openwebui_db,
            base_model_id=args.base_model,
            tool_ids=args.tool_ids,
        )
        print(f"Registered character in Open WebUI DB ({res['action']}): id={res['id']}")

    if args.print_summary or not any(
        [
            args.export_avatar,
            args.export_json,
            args.bridge_data_dir,
            args.bridge_url,
            args.openwebui_url,
            args.openwebui_db,
        ]
    ):
        summary = {
            "character_id": card.character_id,
            "name": card.name,
            "spec": card.spec,
            "spec_version": card.spec_version,
            "source_chunk": card.source_chunk,
            "avatar_dimensions": f"{card.avatar_width}x{card.avatar_height}",
            "avatar_clean_bytes": len(avatar_bytes),
            "field_lengths": {
                "description": len(card.description),
                "personality": len(card.personality),
                "scenario": len(card.scenario),
                "first_mes": len(card.first_mes),
                "mes_example": len(card.mes_example),
                "system_prompt": len(card.system_prompt),
                "post_history_instructions": len(card.post_history_instructions),
            },
            "tags": card.tags,
            "alternate_greetings_count": len(card.alternate_greetings),
            "has_character_book": card.character_book is not None,
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    sys.exit(main())
