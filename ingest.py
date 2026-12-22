#!/usr/bin/env python3
"""Local-AI recipe photo ingestion pipeline.

Discovers loose images and multi-page subfolders in `inbox/`, deduplicates by
SHA-256 raw byte hash, normalizes orientation/images, extracts structured recipe
data via an OpenAI-compatible local VLM server, validates against the strict
Recipe Contract, atomically updates `site/recipes.json`, writes compressed WebP
thumbnails to `site/img/`, and moves originals to `archive/` or `failed/`.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import traceback
from typing import Any
import unicodedata

import httpx
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    pass


CATEGORIES: tuple[str, ...] = (
    "Śniadania",
    "Obiad i kolacja",
    "Wypieki",
    "Desery",
    "Zupy",
    "Sałatki",
    "Dodatki",
    "Przekąski",
    "Szybkie",
    "Wegetariańskie",
)
CATEGORY_SET: frozenset[str] = frozenset(CATEGORIES)

SUPPORTED_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".heic",
        ".heif",
        ".tif",
        ".tiff",
        ".bmp",
    }
)

UNICODE_FRACTIONS: dict[str, str] = {
    "½": "1/2",
    "⅓": "1/3",
    "⅔": "2/3",
    "¼": "1/4",
    "¾": "3/4",
    "⅕": "1/5",
    "⅖": "2/5",
    "⅗": "3/5",
    "⅘": "4/5",
    "⅙": "1/6",
    "⅚": "5/6",
    "⅐": "1/7",
    "⅛": "1/8",
    "⅜": "3/8",
    "⅝": "5/8",
    "⅞": "7/8",
    "⅑": "1/9",
    "⅒": "1/10",
}

RANGE_RE = re.compile(r"^\s*\d+(?:[.,]\d+)?\s*[-–—]\s*\d+(?:[.,]\d+)?\s*$")
MIXED_FRACTION_RE = re.compile(r"^(\d+)\s+(\d+)\s*/\s*(\d+)$")
SIMPLE_FRACTION_RE = re.compile(r"^(\d+)\s*/\s*(\d+)$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

DEFAULT_THUMB_QUALITIES: tuple[int, ...] = (82, 75, 68, 60, 52, 44, 36, 28)
FALLBACK_THUMB_SIZES: tuple[int, ...] = (450, 400, 350, 300)


# ---------------------------------------------------------------------------
# Normalization & Data Contract (Pydantic v2)
# ---------------------------------------------------------------------------


def _clean_number(value: float) -> int | float:
    rounded = round(float(value), 4)
    if rounded.is_integer():
        return int(rounded)
    # Trim floating-point noise while keeping precision like 0.125 or 2.25
    return float(f"{rounded:.4f}".rstrip("0").rstrip("."))


def normalize_quantity(value: Any) -> int | float | str | None:
    """Normalize numeric values, unicode/mixed/simple fractions, and commas."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid quantity")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value:  # NaN
            return None
        return _clean_number(value)

    if not isinstance(value, str):
        return str(value).strip() or None

    text = value.strip()
    if not text:
        return None

    # Expand unicode fractions such as "1½" -> "1 1/2" and "½" -> "1/2"
    expanded_parts: list[str] = []
    for ch in text:
        if ch in UNICODE_FRACTIONS:
            if expanded_parts and expanded_parts[-1].isdigit():
                expanded_parts.append(" ")
            expanded_parts.append(UNICODE_FRACTIONS[ch])
        else:
            expanded_parts.append(ch)
    text = re.sub(r"\s+", " ", "".join(expanded_parts)).strip()

    # Keep ranges like "1-2" or "2–3" as clean strings
    if RANGE_RE.match(text):
        normalized = text.replace(",", ".")
        normalized = re.sub(r"\s*[-–—]\s*", "-", normalized)
        return normalized

    mixed = MIXED_FRACTION_RE.match(text)
    if mixed:
        whole, num, den = (int(mixed.group(1)), int(mixed.group(2)), int(mixed.group(3)))
        if den != 0:
            return _clean_number(whole + float(Fraction(num, den)))

    simple = SIMPLE_FRACTION_RE.match(text)
    if simple:
        num, den = int(simple.group(1)), int(simple.group(2))
        if den != 0:
            return _clean_number(float(Fraction(num, den)))

    # European decimal comma (only when no dot is present and single comma)
    candidate = text
    if "," in candidate and "." not in candidate and candidate.count(",") == 1:
        candidate = candidate.replace(",", ".")

    try:
        num_val = float(candidate)
        return _clean_number(num_val)
    except ValueError:
        return text


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class Ingredient(BaseModel):
    model_config = ConfigDict(extra="ignore")

    amount: int | float | str | None = None
    unit: str = ""
    item: str
    notes: str | None = None
    originalAmount: int | float | str | None = None
    originalUnit: str | None = None

    @field_validator("amount", "originalAmount", mode="before")
    @classmethod
    def _norm_amount(cls, v: Any) -> int | float | str | None:
        return normalize_quantity(v)

    @field_validator("unit", mode="before")
    @classmethod
    def _norm_unit(cls, v: Any) -> str:
        if v is None:
            return ""
        return str(v).strip()

    @field_validator("item", mode="before")
    @classmethod
    def _norm_item(cls, v: Any) -> str:
        if v is None:
            raise ValueError("Ingredient item is required")
        text = str(v).strip()
        if not text:
            raise ValueError("Ingredient item cannot be empty")
        return text

    @field_validator("notes", "originalUnit", mode="before")
    @classmethod
    def _norm_optional_text(cls, v: Any) -> str | None:
        return _optional_str(v)

    @model_validator(mode="after")
    def _dedupe_original_unit(self) -> Ingredient:
        if not self.originalUnit:
            self.originalAmount = None
            self.originalUnit = None
            return self

        if self.originalUnit.casefold() == self.unit.casefold() and self.originalAmount == self.amount:
            self.originalAmount = None
            self.originalUnit = None
        return self


class Step(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str
    timerMinutes: int | float | None = None

    @field_validator("text", mode="before")
    @classmethod
    def _norm_text(cls, v: Any) -> str:
        if v is None:
            raise ValueError("Step text is required")
        text = str(v).strip()
        if not text:
            raise ValueError("Step text cannot be empty")
        return text

    @field_validator("timerMinutes", mode="before")
    @classmethod
    def _norm_timer(cls, v: Any) -> int | float | None:
        if v is None or v == "":
            return None
        if isinstance(v, bool):
            raise ValueError("timerMinutes cannot be a boolean")
        val = float(v)
        if val <= 0:
            return None
        return _clean_number(val)


class ExtractedRecipe(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str
    categories: list[str] = Field(min_length=1, max_length=3)
    servings: int | float | None = None
    prepMinutes: int | None = None
    cookMinutes: int | None = None
    ingredients: list[Ingredient] = Field(min_length=1)
    steps: list[Step] = Field(min_length=1)

    @field_validator("title", mode="before")
    @classmethod
    def _norm_title(cls, v: Any) -> str:
        if v is None:
            raise ValueError("Recipe title is required")
        text = str(v).strip()
        if not text:
            raise ValueError("Recipe title cannot be empty")
        return text

    @field_validator("categories", mode="before")
    @classmethod
    def _validate_categories(cls, v: Any) -> list[str]:
        if not isinstance(v, list):
            raise ValueError("categories must be a list")
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in v:
            cat = str(raw).strip()
            if cat not in CATEGORY_SET:
                raise ValueError(
                    f"Invalid category {cat!r}. Allowed categories: {', '.join(CATEGORIES)}"
                )
            if cat not in seen:
                seen.add(cat)
                cleaned.append(cat)
        if not (1 <= len(cleaned) <= 3):
            raise ValueError("categories must contain between 1 and 3 unique valid values")
        return cleaned

    @field_validator("servings", mode="before")
    @classmethod
    def _norm_servings(cls, v: Any) -> int | float | None:
        if v is None or v == "":
            return None
        if isinstance(v, bool):
            raise ValueError("servings cannot be a boolean")
        val = float(v)
        if val <= 0:
            return None
        return _clean_number(val)

    @field_validator("prepMinutes", "cookMinutes", mode="before")
    @classmethod
    def _norm_minutes(cls, v: Any) -> int | None:
        if v is None or v == "":
            return None
        if isinstance(v, bool):
            raise ValueError("Minutes value cannot be a boolean")
        val = int(round(float(v)))
        if val < 0:
            raise ValueError("Minutes value cannot be negative")
        return val


class Recipe(ExtractedRecipe):
    id: str
    thumbnail: str
    sourceHash: str
    addedAt: str

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        if not SLUG_RE.match(v):
            raise ValueError(f"Invalid URL-safe slug id: {v!r}")
        return v

    @field_validator("thumbnail")
    @classmethod
    def _validate_thumbnail(cls, v: str) -> str:
        if not v.startswith("img/") or not v.endswith(".webp"):
            raise ValueError(f"thumbnail must be a relative path 'img/<slug>.webp', got {v!r}")
        return v

    @field_validator("sourceHash")
    @classmethod
    def _validate_hash(cls, v: str) -> str:
        if not SHA256_RE.match(v):
            raise ValueError(f"sourceHash must be a 64-char lowercase SHA-256 hex digest, got {v!r}")
        return v

    @field_validator("addedAt")
    @classmethod
    def _validate_added_at(cls, v: str) -> str:
        datetime.fromisoformat(v.replace("Z", "+00:00"))
        return v


def build_vlm_json_schema() -> dict[str, Any]:
    """Build an OpenAI strict-mode compatible JSON Schema for ExtractedRecipe."""
    nullable_quantity: dict[str, Any] = {
        "anyOf": [
            {"type": "number"},
            {"type": "string"},
            {"type": "null"},
        ]
    }
    nullable_string: dict[str, Any] = {
        "anyOf": [
            {"type": "string"},
            {"type": "null"},
        ]
    }
    nullable_number: dict[str, Any] = {
        "anyOf": [
            {"type": "number"},
            {"type": "null"},
        ]
    }
    nullable_integer: dict[str, Any] = {
        "anyOf": [
            {"type": "integer"},
            {"type": "null"},
        ]
    }

    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "title",
            "categories",
            "servings",
            "prepMinutes",
            "cookMinutes",
            "ingredients",
            "steps",
        ],
        "properties": {
            "title": {"type": "string"},
            "categories": {
                "type": "array",
                "items": {"type": "string", "enum": list(CATEGORIES)},
                "minItems": 1,
                "maxItems": 3,
            },
            "servings": nullable_number,
            "prepMinutes": nullable_integer,
            "cookMinutes": nullable_integer,
            "ingredients": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "amount",
                        "unit",
                        "item",
                        "notes",
                        "originalAmount",
                        "originalUnit",
                    ],
                    "properties": {
                        "amount": nullable_quantity,
                        "unit": {"type": "string"},
                        "item": {"type": "string"},
                        "notes": nullable_string,
                        "originalAmount": nullable_quantity,
                        "originalUnit": nullable_string,
                    },
                },
            },
            "steps": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["text", "timerMinutes"],
                    "properties": {
                        "text": {"type": "string"},
                        "timerMinutes": nullable_number,
                    },
                },
            },
        },
    }


def build_system_prompt() -> str:
    categories_text = ", ".join(f'"{c}"' for c in CATEGORIES)
    return (
        "You are a precise cookbook digitization assistant. Extract a single recipe from the "
        "provided photo(s) into strict JSON matching the requested schema.\n\n"
        "Rules:\n"
        "1. Preserve the recipe's ORIGINAL language (title, ingredient items, notes, and steps). "
        "Do NOT translate a Polish, English, German, French, etc. recipe into another language.\n"
        f"2. Choose 1 to 3 categories STRICTLY from this fixed Polish list: [{categories_text}]. "
        "Never invent, translate, or alter category names.\n"
        "3. Standardize ingredient weights and volumes to metric units: g, kg, ml, l "
        "(use tsp/tbsp only if a tiny non-metric spoon amount has no clean metric conversion, or "
        "convert volume spoons to ml where sensible). Keep countable items (e.g. eggs, cloves) "
        "with unit \"\" or a simple local counter.\n"
        "4. WHENEVER you convert a non-metric unit (cups, oz, lb, fl oz, sticks, inches, etc.) "
        "to metric, preserve the original quantity and unit in `originalAmount` and `originalUnit` "
        "(e.g., amount=225, unit=\"g\", originalAmount=1, originalUnit=\"cup\"). "
        "If the source recipe already used that same metric unit (or countable item with no conversion), "
        "set both `originalAmount` and `originalUnit` to null.\n"
        "5. Normalize messy fractions into clean decimals (e.g. 1 1/2 -> 1.5, 3/4 -> 0.75, ½ -> 0.5). "
        "Keep true ranges like \"1-2\" as strings.\n"
        "6. In step text, if an oven or cooking temperature is given in °F, write °C followed by "
        "the original in parentheses, e.g. \"190°C (375°F)\".\n"
        "7. Extract `timerMinutes` on any step that specifies a wait, bake, simmer, rest, chill, "
        "or cook duration (use null when a step has no timer). Do not invent durations.\n"
        "8. Put qualifiers like \"sifted\", \"room temperature\", \"finely chopped\", or "
        "\"divided\" in `notes` rather than cluttering `item`.\n"
        "9. Output ONLY valid JSON — no markdown, no commentary."
    )


# ---------------------------------------------------------------------------
# Filesystem Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InboxItem:
    name: str
    source_path: Path
    image_paths: list[Path]
    thumb_source: Path
    is_dir: bool


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify_title(title: str, existing_ids: set[str], fallback_hash: str) -> str:
    transliterated = title.translate(str.maketrans({"ł": "l", "Ł": "L"}))
    normalized = unicodedata.normalize("NFKD", transliterated)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    if not slug:
        slug = f"recipe-{fallback_hash[:8]}"
    candidate = slug
    counter = 2
    while candidate in existing_ids:
        candidate = f"{slug}-{counter}"
        counter += 1
    return candidate


def move_without_overwrite(src: Path, dest_dir: Path) -> Path:
    """Move a file or folder into dest_dir without clobbering existing entries."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / src.name
    if not target.exists():
        shutil.move(str(src), str(target))
        return target

    if src.is_dir():
        base = src.name
        suffix = ""
    else:
        base = src.stem
        suffix = src.suffix

    counter = 2
    while True:
        candidate = dest_dir / f"{base}-{counter}{suffix}"
        if not candidate.exists():
            shutil.move(str(src), str(candidate))
            return candidate
        counter += 1


def write_error_log(failed_dest: Path, source_name: str, error_msg: str, raw_response: str | None = None) -> Path:
    """Write a paired plain-text error log next to the quarantined item."""
    if failed_dest.is_dir():
        log_path = failed_dest.parent / f"{failed_dest.name}.error.txt"
    else:
        log_path = failed_dest.with_name(f"{failed_dest.name}.error.txt")

    lines = [
        f"timestamp: {utc_now_iso()}",
        f"source: {source_name}",
        f"quarantined_path: {failed_dest.name}",
        "",
        "error:",
        error_msg,
    ]
    if raw_response:
        lines.extend(["", "raw_vlm_response:", raw_response])
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return log_path


def load_catalog(recipes_json_path: Path) -> list[dict[str, Any]]:
    if not recipes_json_path.exists():
        return []
    raw = recipes_json_path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError(f"{recipes_json_path} must contain a JSON array")
    return data


def atomic_write_json(target_path: Path, data: Any) -> None:
    """Atomically write pretty UTF-8 JSON via temp file + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_path.parent),
        prefix=f".{target_path.stem}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Stage 1: Discovery & Grouping
# ---------------------------------------------------------------------------


def _is_supported_image(path: Path) -> bool:
    return path.is_file() and not path.name.startswith(".") and path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS


def discover_inbox(inbox_dir: Path) -> list[InboxItem]:
    if not inbox_dir.exists():
        return []

    entries = sorted(
        (p for p in inbox_dir.iterdir() if not p.name.startswith(".")),
        key=lambda p: p.name.lower(),
    )
    items: list[InboxItem] = []
    for entry in entries:
        if entry.is_dir():
            images = sorted(
                (p for p in entry.iterdir() if _is_supported_image(p)),
                key=lambda p: p.name.lower(),
            )
            if not images:
                print(f"[warn] Skipping empty subfolder (no supported images): {entry.name}")
                continue
            thumb_candidates = [p for p in images if p.stem.lower() == "thumb"]
            thumb_source = thumb_candidates[0] if thumb_candidates else images[0]
            items.append(
                InboxItem(
                    name=entry.name,
                    source_path=entry,
                    image_paths=images,
                    thumb_source=thumb_source,
                    is_dir=True,
                )
            )
        elif _is_supported_image(entry):
            items.append(
                InboxItem(
                    name=entry.stem,
                    source_path=entry,
                    image_paths=[entry],
                    thumb_source=entry,
                    is_dir=False,
                )
            )
    return items


# ---------------------------------------------------------------------------
# Stage 2: Deduplication
# ---------------------------------------------------------------------------


def compute_source_hash(image_paths: list[Path]) -> str:
    """Compute a deterministic SHA-256 hash over raw input image bytes."""
    if len(image_paths) == 1:
        return hashlib.sha256(image_paths[0].read_bytes()).hexdigest()

    hasher = hashlib.sha256()
    for idx, path in enumerate(image_paths):
        raw = path.read_bytes()
        hasher.update(f"{idx}:{len(raw)}:".encode("ascii"))
        hasher.update(raw)
    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# Stage 3: Image Normalization
# ---------------------------------------------------------------------------


def open_normalized_rgb(path: Path) -> Image.Image:
    """Open an image, apply EXIF orientation, flatten alpha, and convert to RGB."""
    with Image.open(path) as img:
        transposed = ImageOps.exif_transpose(img)
        if transposed.mode in ("RGBA", "LA") or (
            transposed.mode == "P" and "transparency" in transposed.info
        ):
            rgba = transposed.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[3])
            return background
        return transposed.convert("RGB")


def encode_vlm_jpeg(path: Path, max_dim: int = 1500, quality: int = 88) -> bytes:
    """Normalize EXIF orientation and resize so max(w, h) <= max_dim for VLM input."""
    img = open_normalized_rgb(path)
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def encode_webp_thumbnail(path: Path, thumb_size: int = 500, max_bytes: int = 60 * 1024) -> bytes:
    """Generate a square WebP thumbnail strictly within max_bytes."""
    base_img = open_normalized_rgb(path)
    sizes_to_try = [thumb_size] + [s for s in FALLBACK_THUMB_SIZES if s < thumb_size]

    smallest_data: bytes = b""
    for size in sizes_to_try:
        fitted = ImageOps.fit(base_img, (size, size), method=Image.Resampling.LANCZOS)
        for quality in DEFAULT_THUMB_QUALITIES:
            buf = io.BytesIO()
            fitted.save(buf, format="WEBP", quality=quality, method=6)
            data = buf.getvalue()
            if not smallest_data or len(data) < len(smallest_data):
                smallest_data = data
            if len(data) <= max_bytes:
                return data

    # Absolute fallback: lower quality further if a pure-noise image is still oversized
    fitted = ImageOps.fit(base_img, (min(sizes_to_try), min(sizes_to_try)), method=Image.Resampling.LANCZOS)
    for quality in (20, 14, 8, 2):
        buf = io.BytesIO()
        fitted.save(buf, format="WEBP", quality=quality, method=6)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            return data
        smallest_data = data

    raise ValueError(
        f"Could not compress thumbnail under {max_bytes} bytes (best was {len(smallest_data)} bytes)"
    )


def prepare_images(
    item: InboxItem,
    site_img_dir: Path,
    source_hash: str,
    max_dim: int,
    thumb_size: int,
    thumb_max_kb: int,
    dry_run: bool,
) -> tuple[list[bytes], Path | None]:
    vlm_jpegs = [encode_vlm_jpeg(p, max_dim=max_dim) for p in item.image_paths]
    webp_bytes = encode_webp_thumbnail(
        item.thumb_source,
        thumb_size=thumb_size,
        max_bytes=thumb_max_kb * 1024,
    )
    if dry_run:
        return vlm_jpegs, None

    site_img_dir.mkdir(parents=True, exist_ok=True)
    temp_thumb_path = site_img_dir / f".tmp-{source_hash[:12]}.webp"
    temp_thumb_path.write_bytes(webp_bytes)
    return vlm_jpegs, temp_thumb_path


# ---------------------------------------------------------------------------
# Stage 4: Local VLM Extraction
# ---------------------------------------------------------------------------


class VLMExtractionError(RuntimeError):
    def __init__(self, message: str, raw_response: str | None = None) -> None:
        super().__init__(message)
        self.raw_response = raw_response


def strip_code_fences(text: str) -> str:
    match = CODE_FENCE_RE.match(text)
    if match:
        return match.group(1).strip()
    return text.strip()


def extract_with_vlm(
    vlm_jpegs: list[bytes],
    *,
    api_base: str,
    model: str,
    api_key: str,
    timeout: float,
) -> tuple[dict[str, Any], str]:
    endpoint = f"{api_base.rstrip('/')}/chat/completions"
    user_content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Extract the complete recipe from these {len(vlm_jpegs)} page image(s). "
                f"Categories must come strictly from: {', '.join(CATEGORIES)}."
            ),
        }
    ]
    for jpeg_bytes in vlm_jpegs:
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        user_content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            }
        )

    base_payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": build_system_prompt()},
            {"role": "user", "content": user_content},
        ],
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    schema_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "recipe",
            "strict": True,
            "schema": build_vlm_json_schema(),
        },
    }
    object_format = {"type": "json_object"}

    with httpx.Client(timeout=timeout) as client:
        payload = {**base_payload, "response_format": schema_format}
        resp = client.post(endpoint, headers=headers, json=payload)
        if resp.status_code in (400, 422):
            # Fallback for servers (e.g. older Ollama/vLLM builds) that reject json_schema
            payload = {**base_payload, "response_format": object_format}
            resp = client.post(endpoint, headers=headers, json=payload)

    if resp.status_code >= 400:
        raise VLMExtractionError(
            f"VLM server returned HTTP {resp.status_code}: {resp.text[:500]}",
            raw_response=resp.text,
        )

    try:
        envelope = resp.json()
        raw_content = envelope["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise VLMExtractionError(
            f"Unexpected VLM API response structure: {exc}",
            raw_response=resp.text,
        ) from exc

    if isinstance(raw_content, list):
        # Some OpenAI-compatible servers return content parts
        raw_text = "".join(
            part.get("text", "") for part in raw_content if isinstance(part, dict)
        )
    else:
        raw_text = str(raw_content)

    cleaned = strip_code_fences(raw_text)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise VLMExtractionError(
            f"VLM returned invalid JSON: {exc}",
            raw_response=raw_text,
        ) from exc

    if not isinstance(parsed, dict):
        raise VLMExtractionError(
            f"VLM JSON root must be an object, got {type(parsed).__name__}",
            raw_response=raw_text,
        )

    return parsed, raw_text


# ---------------------------------------------------------------------------
# Stage 5 & 6: Orchestration & CLI
# ---------------------------------------------------------------------------


def process_inbox(
    *,
    root: Path,
    api_base: str,
    model: str,
    api_key: str,
    timeout: float = 180.0,
    max_dim: int = 1500,
    thumb_size: int = 500,
    thumb_max_kb: int = 60,
    dry_run: bool = False,
    verbose: bool = False,
) -> dict[str, list[str]]:
    inbox_dir = root / "inbox"
    archive_dir = root / "archive"
    failed_dir = root / "failed"
    site_dir = root / "site"
    site_img_dir = site_dir / "img"
    recipes_json_path = site_dir / "recipes.json"

    catalog = load_catalog(recipes_json_path)
    existing_hashes: set[str] = {
        str(entry["sourceHash"]) for entry in catalog if isinstance(entry, dict) and entry.get("sourceHash")
    }
    existing_ids: set[str] = {
        str(entry["id"]) for entry in catalog if isinstance(entry, dict) and entry.get("id")
    }

    items = discover_inbox(inbox_dir)
    summary: dict[str, list[str]] = {"added": [], "skipped": [], "failed": []}

    if not items:
        print(f"No recipes found in {inbox_dir}.")
        return summary

    for item in items:
        print(f"\n==> Processing: {item.name} ({len(item.image_paths)} page(s))")
        temp_thumb_path: Path | None = None
        raw_vlm_text: str | None = None

        try:
            source_hash = compute_source_hash(item.image_paths)
            if source_hash in existing_hashes:
                print(f"    [skip] Duplicate detected (sourceHash={source_hash[:12]}…)")
                if not dry_run:
                    dest = move_without_overwrite(item.source_path, archive_dir)
                    print(f"    Moved duplicate to {dest}")
                summary["skipped"].append(item.name)
                continue

            vlm_jpegs, temp_thumb_path = prepare_images(
                item,
                site_img_dir=site_img_dir,
                source_hash=source_hash,
                max_dim=max_dim,
                thumb_size=thumb_size,
                thumb_max_kb=thumb_max_kb,
                dry_run=dry_run,
            )

            parsed_json, raw_vlm_text = extract_with_vlm(
                vlm_jpegs,
                api_base=api_base,
                model=model,
                api_key=api_key,
                timeout=timeout,
            )

            extracted = ExtractedRecipe.model_validate(parsed_json)
            recipe_id = slugify_title(extracted.title, existing_ids, source_hash)

            recipe = Recipe(
                id=recipe_id,
                thumbnail=f"img/{recipe_id}.webp",
                sourceHash=source_hash,
                addedAt=utc_now_iso(),
                **extracted.model_dump(),
            )

            if dry_run:
                print(f"    [dry-run] Valid recipe: {recipe.title!r} -> {recipe.id}")
                if verbose:
                    print(json.dumps(recipe.model_dump(mode="json"), indent=2, ensure_ascii=False))
            else:
                assert temp_thumb_path is not None
                final_thumb_path = site_img_dir / f"{recipe_id}.webp"
                os.replace(temp_thumb_path, final_thumb_path)
                temp_thumb_path = None

                catalog.insert(0, recipe.model_dump(mode="json"))
                atomic_write_json(recipes_json_path, catalog)

                dest = move_without_overwrite(item.source_path, archive_dir)
                print(
                    f"    [added] {recipe.title!r} ({recipe.id}) "
                    f"[{', '.join(recipe.categories)}] -> archived to {dest.name}"
                )

            existing_hashes.add(source_hash)
            existing_ids.add(recipe_id)
            summary["added"].append(recipe.id)

        except Exception as exc:
            if temp_thumb_path is not None:
                temp_thumb_path.unlink(missing_ok=True)
            if isinstance(exc, VLMExtractionError) and exc.raw_response:
                raw_vlm_text = exc.raw_response

            err_text = str(exc)
            if isinstance(exc, ValidationError):
                err_text = str(exc)
            if verbose:
                err_text = f"{err_text}\n\n{traceback.format_exc()}"

            print(f"    [failed] {item.name}: {exc}", file=sys.stderr)
            if not dry_run:
                dest = move_without_overwrite(item.source_path, failed_dir)
                log_path = write_error_log(dest, item.name, err_text, raw_response=raw_vlm_text)
                print(f"    Quarantined to {dest} (log: {log_path.name})", file=sys.stderr)
            summary["failed"].append(item.name)

    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ingest recipe photos from inbox/ into site/ using a local OpenAI-compatible VLM."
    )
    parser.add_argument(
        "--api-base",
        default=os.environ.get("RECIPEBOOK_VLM_URL", "http://localhost:1234/v1"),
        help="OpenAI-compatible API base URL (env: RECIPEBOOK_VLM_URL, default: http://localhost:1234/v1)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("RECIPEBOOK_VLM_MODEL", "local-model"),
        help="Model identifier on the local VLM server (env: RECIPEBOOK_VLM_MODEL, default: local-model)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("RECIPEBOOK_VLM_API_KEY", "not-needed"),
        help="API key if required by the server (env: RECIPEBOOK_VLM_API_KEY)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="HTTP timeout in seconds per recipe request (default: 180)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Project root containing inbox/, archive/, failed/, and site/",
    )
    parser.add_argument(
        "--max-dim",
        type=int,
        default=1500,
        help="Max width/height in px for VLM input images (default: 1500)",
    )
    parser.add_argument(
        "--thumb-size",
        type=int,
        default=500,
        help="Square WebP thumbnail size in px (default: 500)",
    )
    parser.add_argument(
        "--thumb-max-kb",
        type=int,
        default=60,
        help="Max WebP thumbnail file size in KB (default: 60)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run discovery, normalization, extraction, and validation without modifying disk",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print extracted JSON on dry-run and tracebacks on errors",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    summary = process_inbox(
        root=args.root.resolve(),
        api_base=args.api_base,
        model=args.model,
        api_key=args.api_key,
        timeout=args.timeout,
        max_dim=args.max_dim,
        thumb_size=args.thumb_size,
        thumb_max_kb=args.thumb_max_kb,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )

    print(
        "\n--- Summary ---\n"
        f"Added:   {len(summary['added'])}\n"
        f"Skipped: {len(summary['skipped'])}\n"
        f"Failed:  {len(summary['failed'])}"
    )
    if summary["added"] and not args.dry_run:
        print("\nNext steps: review `git diff site/recipes.json` and publish `site/` to your static host.")

    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
