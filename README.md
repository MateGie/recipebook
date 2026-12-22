# Recipe Book

A local-AI recipe ingestion pipeline paired with a zero-dependency, offline-first static PWA designed for iPhone kitchens and grocery stores.

## Directory & Boundary Architecture

Only `site/` is deployed to your static host. Everything else stays on your computer.

| Location | Scope | Purpose |
| --- | --- | --- |
| `inbox/` | Local only | Drop zone for raw phone photos. Loose images are 1-page recipes; subfolders group multi-page cookbook spreads (name a file `thumb.*` to choose its thumbnail). |
| `archive/` | Local only | Processed originals (and detected duplicates) moved here automatically so nothing is imported twice. |
| `failed/` | Local only | Quarantined items that failed VLM extraction or schema validation, paired with a `.error.txt` log. |
| `ingest.py` | Local only | Single Python CLI that runs the 6-stage ingestion pipeline. |
| `site/` | **Published root** | Complete static PWA: `index.html`, `recipes.json`, `img/*.webp`, `icons/*.png`, `manifest.json`, and `sw.js`. |

## Quick Start

### 1. Install Dependencies

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/):

```bash
uv sync
```

### 2. Ingest New Recipe Photos

Sync phone photos into `inbox/` via AirDrop, iCloud Drive, Syncthing, or LocalSend, then run `ingest.py` against any OpenAI-compatible local VLM server.

**LM Studio (default: `http://localhost:1234/v1`):**
```bash
uv run ingest.py --model qwen2.5-vl-7b-instruct
```

**Ollama (OpenAI-compatible endpoint):**
```bash
uv run ingest.py --api-base http://localhost:11434/v1 --model qwen2.5vl
```

**llama.cpp (`llama-server`):**
```bash
uv run ingest.py --api-base http://localhost:8080/v1 --model local-model
```

You can also configure defaults with environment variables:
- `RECIPEBOOK_VLM_URL` (default: `http://localhost:1234/v1`)
- `RECIPEBOOK_VLM_MODEL` (default: `local-model`)
- `RECIPEBOOK_VLM_API_KEY` (default: `not-needed`)

Useful flags:
- `--dry-run` — run discovery, normalization, extraction, and validation without writing files or moving photos
- `--verbose` — print validated JSON on dry runs and full tracebacks on failures
- `--thumb-max-kb 60` — target upper bound for compressed 500×500 WebP thumbnails
- `--max-dim 1500` — max dimension sent to the VLM

### 3. Review & Publish

1. Inspect the diff on `site/recipes.json` to catch any misread quantities or fractions:
   ```bash
   git diff site/recipes.json
   ```
2. Edit `site/recipes.json` directly if needed.
3. Preview locally:
   ```bash
   python3 -m http.server -d site 8080
   ```
4. Deploy **only `site/`** to Cloudflare Pages or GitHub Pages (automatic HTTPS is required for Service Workers and Screen Wake Lock).

## Recipe Contract & Category Taxonomy

Every recipe in `site/recipes.json` is strictly validated against Pydantic models in `ingest.py`:

- **Fixed Categories** (1 to 3 per recipe, Polish taxonomy): `Śniadania`, `Obiad i kolacja`, `Wypieki`, `Desery`, `Zupy`, `Sałatki`, `Dodatki`, `Przekąski`, `Szybkie`, `Wegetariańskie`.
- **Original Language + Dual Units**: Recipes stay in their original language. Quantities are standardized to metric (`g`, `kg`, `ml`, `l`), while converted non-metric quantities remain visible (and scale live!) via `originalAmount` / `originalUnit`.
- **Temperatures**: Fahrenheit oven/cooking temperatures in steps are formatted as `°C (°F)`.
- **Timers**: Any step with `timerMinutes` gets a 1-tap wall-clock countdown timer in the mobile UI.
- **Deduplication**: `sourceHash` stores the SHA-256 of raw input bytes so re-dropping the same photo skips extraction and archives it.

## iOS Offline Setup & Privacy

1. Open the deployed HTTPS URL in **Safari** on iPhone.
2. Tap **Share → Add to Home Screen**. Standalone mode exempts the cookbook from Safari's 7-day cache eviction.
3. The Service Worker uses split caching:
   - App shell & WebP thumbnails: **cache-first**
   - `recipes.json`: **network-first with immediate cache fallback**
   - Whenever `recipes.json` updates, the Service Worker eagerly precaches new thumbnails and prunes deleted ones.
4. **Optional Privacy**: Place **Cloudflare Access** (free email one-time-code gate) in front of Cloudflare Pages. Once signed in on your phone, the installed Home Screen app continues working offline between syncs.

## Development & Tests

```bash
uv run pytest -v
```
