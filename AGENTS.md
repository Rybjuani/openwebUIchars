# AGENTS.md — Technical Handoff Specification

This document gives any future AI coding agent (Antigravity, Codex, Claude Code) complete technical context to maintain or extend **openwebUIchars** with zero context loss.

---

## 1. Environment & Paths (Windows)

| Component | Path | Notes |
|---|---|---|
| Unified Git Repository (single source of truth) | `C:\openwebUIchars\` | Remote: `https://github.com/Rybjuani/openwebUIchars.git`. Contains `bridge/`, `scripts/`, `openwebui_tools/`, `tests/`, `start_bridge.bat`, `install_bridge.bat`. |
| Unified Bridge Runtime | `C:\openwebUIchars\bridge\` | Contains live `.env`, `.venv/`, `data/` (all gitignored). Runs on `http://127.0.0.1:8787` (v2.1.0). |
| Legacy Bridge Backup | `C:\arliai_sdnext_bridge\` | Old standalone folder — no longer active (stopped). Do not edit or launch. |
| Open WebUI Electron App Root | `C:\Users\nosom\AppData\Local\Programs\open-webui\` | Contains `fail script 1.4.1.js` (legacy reference only) and `Bella _ One More Summer.card.png`. Do **not** store project files or git repos here. |
| Open WebUI Data Dir & SQLite | `C:\Users\nosom\AppData\Roaming\open-webui\data\` | `webui.db` (key-value `config` table + `model`, `tool`, `function`, `file`, `chat`). |
| Open WebUI Local Server | `http://127.0.0.1:8080` | Health: `GET /health` -> `{"status":true}`. |

> [!CAUTION]
> Always edit and run the bridge inside `C:\openwebUIchars\bridge\`. Never print, log, or commit `.env`, API keys, `data/`, `.venv/`, or `*.card.png`.

---

## 2. Hard Upstream Constraints (ArliAI Plus)

1. **Global Concurrency Limit = `1/1`:** ArliAI Plus allows **1 simultaneous API call across ALL endpoints combined** (text chat + VLM + image edit). Concurrent calls return `HTTP 429 (2/1)`.
2. **Single Shared Lock:** `bridge.py` defines a module-level `request_lock = asyncio.Lock()`. Every upstream HTTP call passes through `_acquire_slot()` / `_release_slot()`:
   - `POST /v1/chat/completions` (`stream: false` and `stream: true` SSE). For SSE streams, the lock is held from before upstream connect until the async generator completes or errors (`finally` with idempotent `released` flag).
   - `POST /v1/images/edits` -> `POST {ARLIAI_BASE_URL}/sdapi/v1/img2img`.
   - `POST /v1/images/generations` -> `POST {ARLIAI_BASE_URL}/sdapi/v1/txt2img` (gated by `ALLOW_GENERATION`).
   - `POST /v1/roleplay/selfie` -> optional 1-time VLM identity call (`/v1/chat/completions`, acquires/releases lock independently) followed by `/sdapi/v1/img2img` (acquires/releases lock).
3. **Separate Text vs Image Keys:** On this user's ArliAI account, Open WebUI's Text API key and ArliAI Image API key are **distinct 36-char UUID keys**.
   - `ARLIAI_IMAGE_API_KEY` (fallback: `ARLIAI_API_KEY`) is used for `/sdapi/v1/*`.
   - `ARLIAI_TEXT_API_KEY` is used for `/v1/chat/completions` and VLM identity extraction (only falls back to image key if `ALLOW_SHARED_ARLIAI_KEY=true`).
   - `vlm_identity` uses its own short timeout (`VLM_IDENTITY_TIMEOUT_SECONDS=45`) so a slow/misconfigured VLM never stalls the `1/1` lock.
4. **Allowed SD.Next Edit Models (7):**
   `Qwen-Image-Edit-2511`, `Qwen-Image-2512`, `Qwen-Image`, `FLUX.2-klein-4B`, `FLUX.2-klein-base-4B`, `Z-Image-Turbo`, `Z-Image`.
5. **No Over-Engineered Parameter Guessing:** `models_config.json` is the single source of truth for per-model overrides. Precedence in `_build_sdnext_payload()`:
   `request parameter` -> `models_config.json[model]` (**explicit `null` omits key!**) -> `.env` `DEFAULT_*` fallback -> **omit key**.
   Omitting `steps`, `cfg_scale`, `sampler_name`, `denoising_strength`, and `negative_prompt` lets ArliAI apply its native server-side defaults (essential for `Qwen-Image-Edit-2511` to re-pose instead of tracing the anchor avatar).

---

## 3. Bridge API Reference (`http://127.0.0.1:8787`)

All `/v1/*` endpoints require `Authorization: Bearer <BRIDGE_API_KEY>`. `/healthz`, `/outputs/{filename}`, and `/avatars/{filename}` are local loopback routes.

| Method & Path | Purpose |
|---|---|
| `GET /healthz` | Liveness, version (`2.1.0`), `image_models_mode`/`text_models_mode`, active models, key booleans, `lock_busy`, `queue_waiting`. |
| `GET /v1/models` | Lists image + text models (optional `?scope=image|text` and `?refresh=true`). |
| `GET /text/v1/models` / `GET /v1/text/models` | Text models only (for Open WebUI Text connection URL `http://127.0.0.1:8787/text/v1`). |
| `GET /image/v1/models` / `GET /v1/images/models` | Eligible SD.Next `supportsImg2Img=true` models only (for Open WebUI Image connection URL `http://127.0.0.1:8787/image/v1`). |
| `POST /v1/models/refresh` | Forces immediate refresh of live ArliAI text & image catalogs. |
| `GET /v1/roleplay/catalog` | Returns live filtered image catalog, raw catalog details (engine/supportsImg2Img/defaults), and text models. |
| `GET /v1/roleplay/models-config` | Returns active `models_config.json` (hot-reloaded by mtime). |
| `GET /v1/roleplay/queue` | Returns `lock_busy`, `waiting`, `current_in_flight`, `max_concurrency_observed`, `total_serialized`, `recent[]` timestamps. |
| `POST /v1/chat/completions` (alias `/text/v1/chat/completions`) | Transparent proxy to ArliAI `/v1/chat/completions` (JSON or SSE `stream: true`). Supports `AUTO_STRIP_VISION_ON_400=true` and `AUTO_STRIP_TOOLS_ON_400=true` (1-shot downgrade under the same lock). |
| `POST /v1/images/edits` (alias `/image/v1/images/edits`) | OpenAI-compatible multipart/JSON adapter (`n=1` enforced) -> `/sdapi/v1/img2img`. |
| `POST /v1/images/generations` (alias `/image/v1/images/generations`) | Disabled (`501`) unless `ALLOW_GENERATION=true`. |
| `POST /v1/roleplay/avatar` | Registers/updates anchor avatar at `data/avatars/{character_id}.{ext}` and optional manual identity JSON. |
| `GET /v1/roleplay/identities/{character_id}` | Inspects cached identity JSON (`data/identities/{character_id}.json`). |
| `POST /v1/roleplay/selfie` | Full Kindroid-style selfie orchestration. |
| `GET /outputs/{filename}` | Serves generated selfie image from `data/outputs/` (path-traversal protected). |
| `GET /avatars/{filename}` | Serves anchor avatar from `data/avatars/` (path-traversal protected). |
| `GET /cards` | Local dark-mode drag-and-drop character card importer. |
| `POST /api/cards/import` | Imports one or more `.card.png` files, stores avatars and upserts Open WebUI character presets. |
| `POST /api/cards/switch-text-model` | Changes the base text model for every imported character. |

### `POST /v1/roleplay/selfie` Schema
Request JSON:
```json
{
  "character_id": "bella_one_more_summer",
  "character_name": "Bella | One More Summer",
  "avatar_b64": "optional base64 or data URL (if omitted, loads data/avatars/{character_id}.*)",
  "scene_prompt": "required English visual prompt describing pose, expression, outfit, setting, lighting",
  "negative_prompt": "optional extra negative terms merged & deduplicated",
  "model": "Qwen-Image-Edit-2511",
  "size": "1024x1536",
  "seed": null,
  "steps": null,
  "cfg_scale": null,
  "sampler_name": null,
  "denoising_strength": null,
  "avatar_description": "optional override; bypasses VLM and caches if cache_identity=true",
  "use_vlm_identity": true,
  "include_data_url": false
}
```
Response JSON (200):
```json
{
  "created": 1700000000,
  "character_id": "bella_one_more_summer",
  "character_name": "Bella | One More Summer",
  "model": "Qwen-Image-Edit-2511",
  "width": 1024,
  "height": 1536,
  "bytes": 350000,
  "mime": "image/jpeg",
  "identity_cached": false,
  "identity_source": "cache|request|vlm_extracted|vlm_fallback_img2img_only|none",
  "identity_used": "...",
  "prompt_used": "...",
  "payload_keys_sent": ["batch_size", "height", "prompt", "sd_model_checkpoint", "width"],
  "image_url": "http://127.0.0.1:8787/outputs/bella_one_more_summer_...jpg",
  "markdown": "![Bella | One More Summer selfie](http://127.0.0.1:8787/outputs/...)",
  "output_file": "...",
  "output_path": "...",
  "wait_ms": 0.1,
  "exec_ms": 12450.2
}
```

---

## 4. Environment Variables (`.env`)

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `ARLIAI_IMAGE_API_KEY` | Yes (or `ARLIAI_API_KEY`) | — | ArliAI Image key for `/sdapi/v1/*` |
| `ARLIAI_TEXT_API_KEY` | Yes for chat/VLM | — | ArliAI Text key for `/v1/chat/completions` |
| `ARLIAI_API_KEY` | Fallback | — | Backward-compat alias if separate keys unset |
| `BRIDGE_API_KEY` | Yes | — | Local bearer secret for bridge auth |
| `ARLIAI_BASE_URL` | No | `https://api.arliai.com` | Upstream ArliAI base URL |
| `BRIDGE_PUBLIC_URL` | No | `http://127.0.0.1:8787` | Base URL emitted in `image_url`/`avatar_url` |
| `DEFAULT_MODEL` | No | `Qwen-Image-Edit-2511` | Default SD.Next model |
| `BRIDGE_MODELS` | No | All 7 allowed models | Comma-separated allowlist |
| `TEXT_MODELS` | No | `DeepSeek-V4.1-Flash-1214-WARMIND` | Optional text models listed in `GET /v1/models` |
| `DEFAULT_TEXT_MODEL` | No | First of `TEXT_MODELS` | Fallback text model if request omits `model` |
| `MODELS_CONFIG_PATH` | No | `models_config.json` | Per-model optional override JSON |
| `DATA_DIR` | No | `data` | Root for `avatars/`, `identities/`, `outputs/` |
| `MAX_IMAGE_PIXELS` | No | `3000000` | Input downscale & output clamp pixel cap |
| `ENABLE_VLM_IDENTITY` | No | `true` | Enable 1-time VLM identity extraction |
| `VLM_IDENTITY_MODEL` | No | `DEFAULT_TEXT_MODEL` | Optional dedicated vision model ID |
| `ALLOW_GENERATION` | No | `false` | Gate for `/v1/images/generations` |
| `UPSTREAM_TIMEOUT_SECONDS` | No | `600` | Upstream HTTP timeout (no auto-retry!) |

---

## 5. Character Card Importer & Web Workflow

Pillow's `Image.info` returns `{}` for `Bella _ One More Summer.card.png` even though the file contains a valid 44.5 KB `tEXt` chunk (`chara`). Therefore `scripts/import_png_card.py` parses raw PNG binary chunks (`tEXt`, `zTXt`, `iTXt`) directly using `struct`. It prefers `ccv3` (V3) over `chara` (V1/V2).

Import cards at `http://127.0.0.1:8787/cards` by dragging one or more `.card.png` files into the page. The bridge stores each clean anchor avatar under `bridge/data/avatars/` and upserts the Open WebUI SQLite character preset with `arli_selfie_tool` attached. Use **Switch Active Text Model for All Characters** to update every imported character's base text model without re-importing cards.

For automatic import, put `.card.png` files in `C:\openwebUIchars\cards_inbox\`; the bridge imports them in the background and moves successfully processed files to `cards_inbox/imported/`.



---

## 6. Open WebUI DB Schema Notes (v0.8+)

- `config` table is key-value: columns `['key', 'value', 'updated_at']` (`value` is JSON-encoded).
- `model` table columns: `['id', 'user_id', 'base_model_id', 'name', 'params', 'meta', 'updated_at', 'created_at', 'is_active', 'version_id']`.
- `tool` table columns: `['id', 'user_id', 'name', 'content', 'specs', 'meta', 'valves', 'updated_at', 'created_at', 'version_id', 'is_active']`.
- `images.connections` stores OpenAI-compatible image edit connections with per-connection `capabilities: {image_generation, image_edit}`.
- Open WebUI native TTS replaces legacy JS hacks: `Settings -> Audio -> Web API -> Google español de Estados Unidos`, rate `1.25`.

---

## 7. Verification Commands

```powershell
# Parse Bella PNG card & verify zero data loss
C:\arliai_sdnext_bridge\.venv\Scripts\python.exe C:\openwebUIchars\tests\test_png_card_parser.py

# Health, models, models_config null-omission, and strict 1/1 concurrency lock proof
C:\arliai_sdnext_bridge\.venv\Scripts\python.exe C:\openwebUIchars\tests\test_bridge_and_lock.py

# Restart live bridge cleanly (if bridge.py or .env updated)
# Stop existing uvicorn process, then run C:\arliai_sdnext_bridge\run.bat
Invoke-RestMethod http://127.0.0.1:8787/healthz

# Live E2E selfie generation test (1 ArliAI image request)
C:\arliai_sdnext_bridge\.venv\Scripts\python.exe C:\openwebUIchars\tests\test_live_selfie.py
```
