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

GENERIC_GROUP_NAMES: frozenset[str] = frozenset(
    {
        "ingredients",
        "składniki",
        "instructions",
        "steps",
        "method",
        "directions",
        "przygotowanie",
        "wykonanie",
        "main",
        "general",
        "główne",
        "ogólne",
    }
)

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
    group: str | None = None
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

    @field_validator("notes", "group", "originalUnit", mode="before")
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
    group: str | None = None

    @field_validator("text", mode="before")
    @classmethod
    def _norm_text(cls, v: Any) -> str:
        if v is None:
            raise ValueError("Step text is required")
        text = str(v).strip()
        if not text:
            raise ValueError("Step text cannot be empty")
        return text

    @field_validator("group", mode="before")
    @classmethod
    def _norm_group(cls, v: Any) -> str | None:
        return _optional_str(v)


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

    @model_validator(mode="after")
    def _strip_generic_single_groups(self) -> ExtractedRecipe:
        for collection in (self.ingredients, self.steps):
            if collection and all(item.group for item in collection):
                unique_names = {item.group.casefold() for item in collection if item.group}
                if len(unique_names) == 1 and next(iter(unique_names)) in GENERIC_GROUP_NAMES:
                    for item in collection:
                        item.group = None
        return self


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
                        "group",
                        "originalAmount",
                        "originalUnit",
                    ],
                    "properties": {
                        "amount": nullable_quantity,
                        "unit": {"type": "string"},
                        "item": {"type": "string"},
                        "notes": nullable_string,
                        "group": nullable_string,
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
                    "required": ["text", "group"],
                    "properties": {
                        "text": {"type": "string"},
                        "group": nullable_string,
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
        "7. If the recipe explicitly groups ingredients or steps into named parts/components "
        "(e.g. \"Na ciasto\", \"Krem\", \"Do dekoracji\", \"Pieczenie\", \"For the batter\", "
        "\"For the frosting\"), set `group` on each item in that part using the recipe's original "
        "language. If a recipe is NOT divided into named parts, set `group` to null — never invent "
        "generic labels like \"Składniki\" or \"Ingredients\".\n"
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
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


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


def paired_error_log_path(item_path: Path) -> Path:
    return item_path.parent / f"{item_path.name}.error.txt"


def write_error_log(failed_dest: Path, source_name: str, error_msg: str, raw_response: str | None = None) -> Path:
    """Write a paired plain-text error log next to the quarantined item."""
    log_path = paired_error_log_path(failed_dest)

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


def load_data_recipes(data_dir: Path) -> list[Recipe]:
    """Load and validate every per-recipe JSON file in data/, sorted newest-first."""
    if not data_dir.exists():
        return []

    recipes: list[Recipe] = []
    seen_ids: dict[str, Path] = {}
    for path in sorted(data_dir.glob("*.json"), key=lambda p: p.name.lower()):
        if path.name.startswith(".") or not path.is_file():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        recipe = Recipe.model_validate(raw)
        if recipe.id in seen_ids:
            raise ValueError(
                f"Duplicate recipe id {recipe.id!r} found in {seen_ids[recipe.id].name} and {path.name}"
            )
        seen_ids[recipe.id] = path
        recipes.append(recipe)

    # Deterministic newest-first sort (stable tie-breaker on id ascending)
    recipes.sort(key=lambda r: r.id)
    recipes.sort(
        key=lambda r: datetime.fromisoformat(r.addedAt.replace("Z", "+00:00")),
        reverse=True,
    )
    return recipes


def compile_catalog(data_dir: Path, recipes_json_path: Path) -> list[dict[str, Any]]:
    """Compile all per-recipe data/*.json files into a single atomic site/recipes.json."""
    recipes = load_data_recipes(data_dir)
    compiled = [r.model_dump(mode="json") for r in recipes]
    atomic_write_json(recipes_json_path, compiled)
    return compiled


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
    hint: str | None = None,
) -> tuple[dict[str, Any], str]:
    endpoint = f"{api_base.rstrip('/')}/chat/completions"
    prompt_text = (
        f"Extract the complete recipe from these {len(vlm_jpegs)} page image(s). "
        f"Categories must come strictly from: {', '.join(CATEGORIES)}."
    )
    if hint and hint.strip():
        prompt_text += f"\n\nUser correction hint (follow carefully): {hint.strip()}"

    user_content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": prompt_text,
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


def find_source_by_hash(search_dirs: list[Path], target_hash: str) -> InboxItem | None:
    """Locate the raw image or multi-page folder matching a recipe's sourceHash."""
    for directory in search_dirs:
        if not directory.exists():
            continue
        for item in discover_inbox(directory):
            try:
                if compute_source_hash(item.image_paths) == target_hash:
                    return item
            except OSError:
                continue
    return None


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
    force: bool = False,
    hint: str | None = None,
    source_dir: Path | None = None,
    from_failed: bool = False,
    dry_run: bool = False,
    verbose: bool = False,
) -> dict[str, list[str]]:
    inbox_dir = root / "inbox"
    archive_dir = root / "archive"
    failed_dir = root / "failed"
    data_dir = root / "data"
    site_dir = root / "site"
    site_img_dir = site_dir / "img"
    recipes_json_path = site_dir / "recipes.json"

    scan_dir = source_dir if source_dir is not None else inbox_dir

    existing_recipes = load_data_recipes(data_dir)
    hash_to_recipe: dict[str, Recipe] = {r.sourceHash: r for r in existing_recipes}
    existing_ids: set[str] = {r.id for r in existing_recipes}

    items = discover_inbox(scan_dir)
    summary: dict[str, list[str]] = {"added": [], "updated": [], "skipped": [], "failed": []}

    if not items:
        print(f"No recipes found in {scan_dir}.")
        return summary

    for item in items:
        print(f"\n==> Processing: {item.name} ({len(item.image_paths)} page(s))")
        temp_thumb_path: Path | None = None
        raw_vlm_text: str | None = None

        try:
            source_hash = compute_source_hash(item.image_paths)
            existing_match = hash_to_recipe.get(source_hash)
            if existing_match is not None and not force:
                print(f"    [skip] Duplicate detected (id={existing_match.id}, sourceHash={source_hash[:12]}…)")
                if not dry_run:
                    if from_failed:
                        paired_error_log_path(item.source_path).unlink(missing_ok=True)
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
                hint=hint,
            )

            extracted = ExtractedRecipe.model_validate(parsed_json)
            if existing_match is not None and force:
                recipe_id = existing_match.id
                added_at = existing_match.addedAt
                is_update = True
            else:
                recipe_id = slugify_title(extracted.title, existing_ids, source_hash)
                added_at = utc_now_iso()
                is_update = False

            recipe = Recipe(
                id=recipe_id,
                thumbnail=f"img/{recipe_id}.webp",
                sourceHash=source_hash,
                addedAt=added_at,
                **extracted.model_dump(),
            )

            if dry_run:
                action_label = "update" if is_update else "add"
                print(f"    [dry-run] Valid recipe ({action_label}): {recipe.title!r} -> {recipe.id}")
                if verbose:
                    print(json.dumps(recipe.model_dump(mode="json"), indent=2, ensure_ascii=False))
            else:
                assert temp_thumb_path is not None
                final_thumb_path = site_img_dir / f"{recipe_id}.webp"
                os.replace(temp_thumb_path, final_thumb_path)
                temp_thumb_path = None

                data_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_json(data_dir / f"{recipe_id}.json", recipe.model_dump(mode="json"))
                compile_catalog(data_dir, recipes_json_path)

                if from_failed:
                    paired_error_log_path(item.source_path).unlink(missing_ok=True)
                dest = move_without_overwrite(item.source_path, archive_dir)
                tag = "updated" if is_update else "added"
                print(
                    f"    [{tag}] {recipe.title!r} ({recipe.id}) "
                    f"[{', '.join(recipe.categories)}] -> archived to {dest.name}"
                )

            hash_to_recipe[source_hash] = recipe
            existing_ids.add(recipe_id)
            summary["updated" if is_update else "added"].append(recipe.id)

        except Exception as exc:
            if temp_thumb_path is not None:
                temp_thumb_path.unlink(missing_ok=True)
            if isinstance(exc, VLMExtractionError) and exc.raw_response:
                raw_vlm_text = exc.raw_response

            err_text = str(exc)
            if verbose:
                err_text = f"{err_text}\n\n{traceback.format_exc()}"

            print(f"    [failed] {item.name}: {exc}", file=sys.stderr)
            if not dry_run:
                if from_failed:
                    log_path = write_error_log(
                        item.source_path, item.name, err_text, raw_response=raw_vlm_text
                    )
                    print(f"    Kept in failed/ (updated log: {log_path.name})", file=sys.stderr)
                else:
                    dest = move_without_overwrite(item.source_path, failed_dir)
                    log_path = write_error_log(dest, item.name, err_text, raw_response=raw_vlm_text)
                    print(f"    Quarantined to {dest} (log: {log_path.name})", file=sys.stderr)
            summary["failed"].append(item.name)

    return summary


def retry_recipe(
    *,
    root: Path,
    recipe_id: str,
    api_base: str,
    model: str,
    api_key: str,
    timeout: float = 180.0,
    max_dim: int = 1500,
    thumb_size: int = 500,
    thumb_max_kb: int = 60,
    hint: str | None = None,
    dry_run: bool = False,
    verbose: bool = False,
) -> Recipe:
    """Re-extract an existing recipe from its archived photo(s) and replace it in place."""
    data_dir = root / "data"
    archive_dir = root / "archive"
    inbox_dir = root / "inbox"
    site_dir = root / "site"
    site_img_dir = site_dir / "img"
    recipes_json_path = site_dir / "recipes.json"

    recipe_path = data_dir / f"{recipe_id}.json"
    if not recipe_path.exists():
        raise FileNotFoundError(f"Recipe not found: {recipe_path}")

    existing = Recipe.model_validate(json.loads(recipe_path.read_text(encoding="utf-8")))
    source_item = find_source_by_hash([archive_dir, inbox_dir], existing.sourceHash)
    if source_item is None:
        raise FileNotFoundError(
            f"Original photo(s) for {recipe_id!r} (sourceHash={existing.sourceHash[:12]}…) "
            f"not found in archive/ or inbox/"
        )

    print(f"==> Retrying: {recipe_id} from {source_item.source_path}")
    temp_thumb_path: Path | None = None
    try:
        vlm_jpegs, temp_thumb_path = prepare_images(
            source_item,
            site_img_dir=site_img_dir,
            source_hash=existing.sourceHash,
            max_dim=max_dim,
            thumb_size=thumb_size,
            thumb_max_kb=thumb_max_kb,
            dry_run=dry_run,
        )

        parsed_json, _raw_text = extract_with_vlm(
            vlm_jpegs,
            api_base=api_base,
            model=model,
            api_key=api_key,
            timeout=timeout,
            hint=hint,
        )

        extracted = ExtractedRecipe.model_validate(parsed_json)
        updated = Recipe(
            id=existing.id,
            thumbnail=f"img/{existing.id}.webp",
            sourceHash=existing.sourceHash,
            addedAt=existing.addedAt,
            **extracted.model_dump(),
        )

        if dry_run:
            print(f"    [dry-run] Valid replacement for {updated.id}: {updated.title!r}")
            if verbose:
                print(json.dumps(updated.model_dump(mode="json"), indent=2, ensure_ascii=False))
        else:
            assert temp_thumb_path is not None
            final_thumb_path = site_img_dir / f"{updated.id}.webp"
            os.replace(temp_thumb_path, final_thumb_path)
            temp_thumb_path = None

            atomic_write_json(recipe_path, updated.model_dump(mode="json"))
            compile_catalog(data_dir, recipes_json_path)
            print(f"    [updated] {updated.title!r} ({updated.id}) [{', '.join(updated.categories)}]")

        return updated
    except BaseException:
        if temp_thumb_path is not None:
            temp_thumb_path.unlink(missing_ok=True)
        raise


def delete_recipes(*, root: Path, recipe_ids: list[str], dry_run: bool = False) -> list[str]:
    """Delete recipe JSON(s) from data/, remove thumbnail(s), and recompile site/recipes.json."""
    data_dir = root / "data"
    site_dir = root / "site"
    site_img_dir = site_dir / "img"
    recipes_json_path = site_dir / "recipes.json"

    unique_ids = list(dict.fromkeys(recipe_ids))
    missing = [rid for rid in unique_ids if not (data_dir / f"{rid}.json").exists()]
    if missing:
        raise FileNotFoundError(f"Recipe(s) not found in data/: {', '.join(missing)}")

    if dry_run:
        for rid in unique_ids:
            print(f"[dry-run] Would delete data/{rid}.json and site/img/{rid}.webp")
        return unique_ids

    for rid in unique_ids:
        (data_dir / f"{rid}.json").unlink()
        (site_img_dir / f"{rid}.webp").unlink(missing_ok=True)
        print(f"[deleted] {rid}")

    compile_catalog(data_dir, recipes_json_path)
    return unique_ids


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Ingest recipe photos into per-recipe data/<id>.json files and compile "
            "site/recipes.json using a local OpenAI-compatible VLM."
        )
    )
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "--build",
        action="store_true",
        help="Validate data/*.json and recompile site/recipes.json without calling the VLM",
    )
    action_group.add_argument(
        "--retry",
        metavar="RECIPE_ID",
        help="Re-extract an existing recipe from its archived photo(s) and replace it in place",
    )
    action_group.add_argument(
        "--delete",
        dest="delete_ids",
        action="append",
        metavar="RECIPE_ID",
        help="Delete a recipe from data/, remove its thumbnail, and recompile site/recipes.json (repeatable)",
    )
    action_group.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry all quarantined items currently in failed/",
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-extract and overwrite recipes matching an existing sourceHash instead of skipping",
    )
    parser.add_argument(
        "--hint",
        default=None,
        help="Optional correction hint appended to the VLM prompt (e.g. 'masło to 200 g, nie 2000 g')",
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
        help="Project root containing inbox/, archive/, failed/, data/, and site/",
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
    root = args.root.resolve()

    if args.build:
        data_dir = root / "data"
        recipes_json_path = root / "site" / "recipes.json"
        if args.dry_run:
            recipes = load_data_recipes(data_dir)
            print(f"[dry-run] Validated {len(recipes)} recipe(s) in {data_dir}")
        else:
            compiled = compile_catalog(data_dir, recipes_json_path)
            print(f"Compiled {len(compiled)} recipe(s) from data/ -> site/recipes.json")
        return 0

    if args.delete_ids:
        try:
            delete_recipes(root=root, recipe_ids=args.delete_ids, dry_run=args.dry_run)
        except Exception as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 1
        if not args.dry_run:
            print("\nNext steps: review `git diff data/ site/recipes.json` and publish `site/` to your static host.")
        return 0

    if args.retry:
        try:
            retry_recipe(
                root=root,
                recipe_id=args.retry,
                api_base=args.api_base,
                model=args.model,
                api_key=args.api_key,
                timeout=args.timeout,
                max_dim=args.max_dim,
                thumb_size=args.thumb_size,
                thumb_max_kb=args.thumb_max_kb,
                hint=args.hint,
                dry_run=args.dry_run,
                verbose=args.verbose,
            )
        except Exception as exc:
            print(f"[failed] Retry {args.retry}: {exc}", file=sys.stderr)
            if args.verbose:
                print(traceback.format_exc(), file=sys.stderr)
            return 1
        if not args.dry_run:
            print("\nNext steps: review `git diff data/ site/recipes.json` and publish `site/` to your static host.")
        return 0

    if args.retry_failed:
        summary = process_inbox(
            root=root,
            api_base=args.api_base,
            model=args.model,
            api_key=args.api_key,
            timeout=args.timeout,
            max_dim=args.max_dim,
            thumb_size=args.thumb_size,
            thumb_max_kb=args.thumb_max_kb,
            force=args.force,
            hint=args.hint,
            source_dir=root / "failed",
            from_failed=True,
            dry_run=args.dry_run,
            verbose=args.verbose,
        )
    else:
        summary = process_inbox(
            root=root,
            api_base=args.api_base,
            model=args.model,
            api_key=args.api_key,
            timeout=args.timeout,
            max_dim=args.max_dim,
            thumb_size=args.thumb_size,
            thumb_max_kb=args.thumb_max_kb,
            force=args.force,
            hint=args.hint,
            dry_run=args.dry_run,
            verbose=args.verbose,
        )

    print(
        "\n--- Summary ---\n"
        f"Added:   {len(summary['added'])}\n"
        f"Updated: {len(summary['updated'])}\n"
        f"Skipped: {len(summary['skipped'])}\n"
        f"Failed:  {len(summary['failed'])}"
    )
    if (summary["added"] or summary["updated"]) and not args.dry_run:
        print("\nNext steps: review `git diff data/ site/recipes.json` and publish `site/` to your static host.")

    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
