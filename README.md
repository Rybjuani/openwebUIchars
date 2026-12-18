# openwebUIchars — Arquitectura Unificada Open WebUI + ArliAI (Roleplay & Selfies estilo Kindroid)

Arquitectura local limpia, unificada en **un solo repositorio**, que conecta **Open WebUI** con **ArliAI Plus** garantizando concurrencia estricta **`1/1`** en cola FIFO entre **chat de texto**, **análisis VLM de identidad** y **edición de imágenes SD.Next**.

Reemplaza por completo los hacks del script legacy de navegador (`1.4.1.js`) por un bridge FastAPI + Uvicorn, un importador binario de tarjetas `.card.png` (V1/V2/V3) y Tools/Actions nativos de Open WebUI.

---

## Arquitectura

```mermaid
flowchart LR
    OWUI["Open WebUI (http://127.0.0.1:8080)"]
    Tool["Tool generate_selfie / Botón Action"]
    Importer["scripts/import_png_card.py"]
    Card[".card.png (V1/V2/V3)"]

    subgraph Bridge["Bridge Unificado en bridge/ (http://127.0.0.1:8787)"]
        Lock["asyncio.Lock() Único — Cola FIFO (1/1)"]
        Catalog["Auto-Discovery de Modelos (TTL 120s)"]
        Config["models_config.json (null = defaults nativos)"]
        Cache["bridge/data/ (avatars, identities, outputs)"]
    end

    ArliText["ArliAI Text API (/v1/chat/completions & /v1/models)"]
    ArliImg["ArliAI SD.Next (/sdapi/v1/img2img & /v1/img-models)"]

    Card --> Importer
    Importer -->|"Preset + avatar"| OWUI
    Importer -->|"Ancla PNG"| Cache
    OWUI -->|"Texto: /text/v1 (SSE / JSON / tools)"| Lock
    OWUI -->|"Imagen Edit: /image/v1"| Lock
    Tool -->|"POST /v1/roleplay/selfie"| Lock
    Catalog --> Lock
    Config --> Lock
    Cache --> Lock
    Lock -->|"ARLIAI_TEXT_API_KEY"| ArliText
    Lock -->|"ARLIAI_IMAGE_API_KEY"| ArliImg
```

### Rutas limpias del bridge (para no mezclar modelos en los desplegables)
| Uso en Open WebUI | URL Base | Modelos que devuelve |
|---|---|---|
| **Texto (Chat / Roleplay)** | `http://127.0.0.1:8787/text/v1` | **Solo** modelos de texto de tu cuenta ArliAI |
| **Imagen Edit (Selfies / img2img)** | `http://127.0.0.1:8787/image/v1` | **Solo** modelos SD.Next con `supportsImg2Img=true` |
| **Retrocompatible (ambos)** | `http://127.0.0.1:8787/v1` | Texto + imagen (etiquetados por `capability`) |

Todas las rutas pasan por el **exactamente mismo `asyncio.Lock()`**.

---

## Estructura del Repositorio (`C:\openwebUIchars\`)

```text
openwebUIchars/
├── .gitignore                 # Excluye .env, .venv, data/, *.card.png, *.db, outputs/
├── README.md                  # Esta guía completa en español
├── AGENTS.md                  # Especificación técnica para futuros agentes de IA
├── install_bridge.bat         # Crea bridge\.venv y bridge\.env desde la raíz
├── start_bridge.bat           # Inicia el bridge unificado en http://127.0.0.1:8787
├── bridge/
│   ├── bridge.py              # Bridge v2.1.0 (cola 1/1, auto-discovery, fallbacks)
│   ├── models_config.json     # Overrides opcionales por modelo (null = omitir)
│   ├── .env.example           # Plantilla comentada en español
│   ├── requirements.txt
│   ├── install.bat
│   ├── run.bat
│   ├── .env                   # (NO se sube a git) Tus claves y preferencias
│   ├── .venv/                 # (NO se sube a git) Entorno Python 3.12
│   └── data/                  # (NO se sube a git) avatars/, identities/, outputs/
├── scripts/
│   └── import_png_card.py     # Parser binario PNG (tEXt/iTXt/zTXt) + registrador
├── openwebui_tools/
│   ├── arli_selfie_tool.py    # Tool autónomo generate_selfie con Valves
│   └── arli_selfie_action.py  # Botón "Send Selfie" por mensaje (funciona sin tools)
└── tests/
    ├── test_bridge_and_lock.py  # Health, auto-discovery, fallbacks y prueba 1/1
    ├── test_png_card_parser.py  # Prueba con Bella (.card.png) y V3 sintético
    └── test_live_selfie.py      # Prueba E2E real con Qwen-Image-Edit-2511
```

> [!NOTE]
> El bridge unificado ahora vive y corre directamente desde `C:\openwebUIchars\bridge\`. La carpeta antigua `C:\arliai_sdnext_bridge\` ya no es necesaria (puedes guardarla como respaldo o borrarla cuando quieras).

---

## 1. Qué debes hacer desde `.env` (1 solo archivo)

El único archivo que editas para claves o modelos es **`C:\openwebUIchars\bridge\.env`** (nunca lo subas a git).

Si instalas desde cero:
```powershell
cd C:\openwebUIchars
.\install_bridge.bat
notepad bridge\.env
```

### Variables clave (ya configuradas en tu máquina)
```env
# Claves separadas de ArliAI Plus
ARLIAI_TEXT_API_KEY=<tu_clave_de_texto>
ARLIAI_IMAGE_API_KEY=<tu_clave_de_imagen>
ALLOW_SHARED_ARLIAI_KEY=false

# Secreto local compartido con Open WebUI y el Tool (NO es tu clave de ArliAI)
BRIDGE_API_KEY=<tu_secreto_local>

# URLs
ARLIAI_BASE_URL=https://api.arliai.com
BRIDGE_PUBLIC_URL=http://127.0.0.1:8787

# MODELOS DE TEXTO — "auto" consulta tu cuenta ArliAI en vivo
TEXT_MODELS=auto
DEFAULT_TEXT_MODEL=DeepSeek-V4.1-Flash-1214-WARMIND
TEXT_MODELS_DENY=

# MODELOS DE IMAGEN EDIT — "auto" filtra SOLO engine=sdnext + supportsImg2Img=true
BRIDGE_MODELS=auto
DEFAULT_MODEL=Qwen-Image-Edit-2511
BRIDGE_MODELS_DENY=
```

### Cómo cambiar / agregar / quitar modelos SIN llamar a un agente
- **Modo `auto` (recomendado):** cada 120s (`MODEL_CACHE_TTL_SECONDS`) el bridge consulta ArliAI en vivo:
  - Si ArliAI activa un nuevo modelo de texto, aparece solo en Open WebUI (`/text/v1/models`).
  - Si ArliAI agrega un nuevo modelo de imagen con `engine=sdnext` y `supportsImg2Img=true`, aparece solo en Open WebUI (`/image/v1/models`) y usa **automáticamente los defaults nativos de ArliAI** (sin tocar `models_config.json` ni código).
  - Si ArliAI apaga un modelo, desaparece solo.
- **Modo manual:** si prefieres fijar modelos exactos, ponlos separados por coma:
  ```env
  TEXT_MODELS=DeepSeek-V4.1-Flash-1214-WARMIND, Qwen3.8-27B-Dark-Scarlett-v2.0
  BRIDGE_MODELS=Qwen-Image-Edit-2511, FLUX.2-klein-4B, Z-Image-Turbo
  ```
- **Ocultar uno puntual sin salir de `auto`:** usa `TEXT_MODELS_DENY=...` o `BRIDGE_MODELS_DENY=...`.
- **Refrescar al instante** después de cambiar un modelo en la web de ArliAI (sin reiniciar el bridge):
  ```powershell
  $key = (Get-Content C:\openwebUIchars\bridge\.env | Where-Object { $_ -like 'BRIDGE_API_KEY=*' }).Split('=',2)[1]
  Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8787/v1/models/refresh" -Headers @{ Authorization = "Bearer $key" }
  ```

### Arrancar el bridge unificado
```powershell
cd C:\openwebUIchars
.\start_bridge.bat
```
Verificar estado:
```powershell
Invoke-RestMethod http://127.0.0.1:8787/healthz
```

---

## 2. Qué debes hacer desde Open WebUI (Ajustes)

### Paso A — Conectar Texto (Chat) al Bridge Unificado
1. En Open WebUI ve a **Ajustes → Ajustes de Admin → Conexiones → API de OpenAI**.
2. Edita la conexión existente de ArliAI (o crea una nueva y desactiva la directa a `https://api.arliai.com/v1`):
   - **URL:** `http://127.0.0.1:8787/text/v1`
   - **Clave API:** tu **`BRIDGE_API_KEY`** local (la misma que está en `bridge\.env`, **no** la clave de ArliAI).
   - **IDs de modelo:** deja **vacío** para que cargue automáticamente todos los modelos activos de tu cuenta ArliAI (o filtra los que quieras probar).
3. Pulsa **Guardar** y el botón de recargar/verificar. En el selector de chat verás **solo modelos de texto**.

### Paso B — Conectar Imagen Edit al Bridge Unificado
1. Ve a **Ajustes → Ajustes de Admin → Imágenes → Gestionar Conexiones de Imagen**.
2. Edita la conexión **`ArliAI SD.Next Bridge`**:
   - **Tipo:** `Compatible con OpenAI`
   - **Capacidades:** activa **Editar** (`image_edit: true`). Deja `Generar` desactivado salvo que pongas `ALLOW_GENERATION=true`.
   - **URL:** `http://127.0.0.1:8787/image/v1`
   - **Autorización:** `Portador (Bearer)`
   - **Clave API:** tu **`BRIDGE_API_KEY`** local.
   - **IDs de modelo:** deja vacío (o recarga modelos) para ver automáticamente los modelos SD.Next `supportsImg2Img=true`.
3. Elige `Qwen-Image-Edit-2511` (o el que quieras testear) como **Modelo de Edición Predeterminado**.
4. **Tip importante:** desactiva la conexión directa `ArliAI Image` (`https://api.arliai.com/v1`) para evitar que Open WebUI mande peticiones por fuera de la cola `1/1`.

### Paso C — TTS Nativo (sin hacks JS)
Para reemplazar el TTS del script `1.4.1.js` sin problemas de texto cortado ni chunks perdidos:
1. Ve a **Ajustes → Audio**.
2. **Motor TTS:** `Web API` (Web Speech API).
3. **Voz:** `Google español de Estados Unidos` (o tu voz `es-US` preferida).
4. **Velocidad:** `1.25`.
5. **Reproducción automática:** activa si quieres lectura automática de cada respuesta.

---

## 3. Catálogo de Modelos: cuáles sirven para Image Edit (verificado en vivo)

Consultado directamente contra `GET https://api.arliai.com/v1/img-models`:

### ✅ Elegibles activos hoy en la API (`engine=sdnext`, `supportsImg2Img=true`)
| Modelo | Defaults nativos ArliAI (aplicados automáticamente si `models_config.json` deja `null`) |
|---|---|
| `Qwen-Image-Edit-2511` | `Default` · `30` steps · `CFG 1` *(recomendado para selfies con cambio real de pose/escena)* |
| `Qwen-Image-2512` | `Default` · `30` steps · `CFG 1` |
| `Qwen-Image` | `Default` · `30` steps · `CFG 1` |
| `FLUX.2-klein-4B` | `Euler a` · `4` steps · `CFG 1` *(muy rápido)* |
| `FLUX.2-klein-base-4B` | `Euler a` · `4` steps · `CFG 1` |
| `Z-Image-Turbo` | `Default` · `8` steps · `CFG 1` *(muy rápido)* |
| `Z-Image` | `Default` · `30` steps · `CFG 4` |

### ❌ Filtrados / No aptos para Image Edit (de tu lista candidata)
| Modelo que mencionaste | Razón |
|---|---|
| `Clip-ViT-L-Patch14` | Encoder CLIP (no genera ni edita imágenes). |
| `ESRGAN` | Upscaler de resolución (no edita escena/pose). |
| `4x_foolhardy_Remacri` | Upscaler 4x (no edita escena/pose). |
| `WD EVA02-Large Tagger v3` | Tagger/clasificador de etiquetas (no edita imágenes). |
| `Krea-2-Base`, `Krea-2-Turbo`, `MOSS-Image-SFT`, `Neta-Lumina`, `NetaYume-Lumina-Image-2.0-v40` | No están expuestos hoy en `GET /v1/img-models` de la API (aunque `NetaYume-Lumina` aparece en el selector web de `/v1/img-options`). Con `BRIDGE_MODELS=auto`, en cuanto ArliAI los exponga en la API con `supportsImg2Img=true`, aparecerán solos. |

---

## 4. Guía Anti-Fricción (problemas del antiguo `1.4.1.js` ya resueltos)

1. **Timeouts y cuelgues infinitos:**
   - El bridge usa timeouts independientes: `TEXT_TIMEOUT_SECONDS=120`, `VLM_IDENTITY_TIMEOUT_SECONDS=45`, `IMAGE_TIMEOUT_SECONDS=600` (un edit real de `Qwen-Image-Edit-2511` tarda ~2–3 min).
   - **Sin reintentos automáticos en 429/5xx/timeout**, para no duplicar consumo ni provocar `HTTP 429 (2/1)`.
2. **Imágenes calcadas / sobreingeniería de parámetros:**
   - `DEFAULT_STEPS`, `DEFAULT_CFG`, `DEFAULT_SAMPLER`, `DEFAULT_DENOISING_STRENGTH` y `DEFAULT_NEGATIVE_PROMPT` están desactivados por defecto.
   - `models_config.json` deja todos los campos en `null` → el bridge **omite** esas claves en el JSON enviado a `/sdapi/v1/img2img` para que ArliAI aplique sus defaults nativos reales.
   - Si alguna vez quieres experimentar con un parámetro fijo para un modelo puntual, edita `bridge/models_config.json` (se recarga solo sin reiniciar).
3. **Qué pasa si eliges un modelo de texto SIN visión (no-VLM):**
   - **En el chat (`/text/v1/chat/completions`):** si adjuntas una imagen y ArliAI devuelve `HTTP 400` por falta de visión, el bridge (con `AUTO_STRIP_VISION_ON_400=true`) **elimina los bloques `image_url`, añade una nota `[Imagen omitida...]` y reintenta 1 vez bajo el mismo lock**, devolviendo la cabecera `X-Bridge-Vision-Fallback: stripped-images`.
   - **En selfies (`/v1/roleplay/selfie`):** si `vlm_identity` falla o da timeout (45s), se omite sin romper la selfie y se usa el ancla `img2img` directa (`identity_source: "vlm_fallback_img2img_only"`).
   - Si quieres extracción de identidad VLM aunque tu modelo de roleplay no tenga visión, pon un modelo con visión en `VLM_IDENTITY_MODEL=...` dentro de `bridge\.env`, o desactiva con `ENABLE_VLM_IDENTITY=false`.
4. **Qué pasa si eliges un modelo de texto que rechaza `tools`:**
   - Con `AUTO_STRIP_TOOLS_ON_400=true`, el bridge quita `tools`/`tool_choice` y reintenta 1 vez bajo el mismo lock (`X-Bridge-Tools-Fallback: stripped-tools`).
   - Además, el botón Action (`openwebui_tools/arli_selfie_action.py`) permite sacar selfies con **cualquier** modelo aunque no soporte tool calling.
5. **Problemas de texto vacío o TTS sin leer:**
   - `generate_selfie` le indica al modelo incluir tanto el Markdown de la imagen como su respuesta narrativa en el mismo turno, evitando burbujas vacías.
   - En `vlm_identity` se limpian etiquetas `<think>...</think>` automáticamente.
   - El TTS nativo de Open WebUI no sufre bloqueos de `window.speechSynthesis` ni conflictos con HTML inyectado.

---

## 5. Importar Personajes (`.card.png`) y Activar Selfies

### Importar tarjeta PNG (avatar al bridge + preset en Open WebUI)
```powershell
# Solo extraer y registrar avatar ancla en bridge\data\avatars\
C:\openwebUIchars\bridge\.venv\Scripts\python.exe C:\openwebUIchars\scripts\import_png_card.py `
  "C:\Users\nosom\AppData\Local\Programs\open-webui\Bella _ One More Summer.card.png" `
  --bridge-data-dir "C:\openwebUIchars\bridge\data" `
  --print-summary

# Registrar también como preset dentro de Open WebUI (vía SQLite local)
C:\openwebUIchars\bridge\.venv\Scripts\python.exe C:\openwebUIchars\scripts\import_png_card.py `
  "ruta\a\personaje.card.png" `
  --bridge-data-dir "C:\openwebUIchars\bridge\data" `
  --openwebui-db "$env:APPDATA\open-webui\data\webui.db" `
  --base-model DeepSeek-V4.1-Flash-1214-WARMIND `
  --tool-id arli_selfie_tool
```

### Instalar Tool `generate_selfie` y Botón Action en Open WebUI
1. **Workspace → Tools → + Create Tool**: pega `openwebui_tools/arli_selfie_tool.py`, guarda con ID `arli_selfie_tool`.
2. Abre **Valves** (icono de engranaje) y configura:
   - `BRIDGE_URL`: `http://127.0.0.1:8787`
   - `BRIDGE_API_KEY`: tu secreto local `BRIDGE_API_KEY`
   - `IMAGE_MODEL`: `Qwen-Image-Edit-2511`
3. *(Opcional)* **Workspace → Functions → + New Action**: pega `openwebui_tools/arli_selfie_action.py` para añadir el botón **Send Selfie** en cada respuesta.
4. En el preset del personaje, activa `arli_selfie_tool` (y `function_calling: native` si el modelo soporta tools).

---

## 6. Pruebas Automatizadas

```powershell
cd C:\openwebUIchars
.\bridge\.venv\Scripts\python.exe tests\test_png_card_parser.py
.\bridge\.venv\Scripts\python.exe tests\test_bridge_and_lock.py
# Prueba real (consume 1 generación de imagen en ArliAI):
.\bridge\.venv\Scripts\python.exe tests\test_live_selfie.py
```

---

## 7. Subir a GitHub (`Rybjuani/openwebUIchars`)

```powershell
cd C:\openwebUIchars
git status
git add .
git commit -m "feat: unificar bridge v2.1, auto-discovery de modelos, fallbacks y docs en español"
git push -u origin main
```
