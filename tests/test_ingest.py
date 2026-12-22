from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import threading
from typing import Any

from PIL import Image
import pytest
from pydantic import ValidationError

import ingest


def _make_image(path: Path, size: tuple[int, int] = (800, 600), color: tuple[int, int, int] = (200, 120, 80)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=color)
    img.save(path, format="JPEG", quality=85)
    return path


def _make_valid_vlm_recipe(title: str = "Lemon Pasta", categories: list[str] | None = None) -> dict[str, Any]:
    return {
        "title": title,
        "categories": categories if categories is not None else ["Obiad i kolacja", "Szybkie"],
        "servings": 2,
        "prepMinutes": 5,
        "cookMinutes": 15,
        "ingredients": [
            {
                "amount": 225,
                "unit": "g",
                "item": "spaghetti",
                "notes": None,
                "originalAmount": 8,
                "originalUnit": "oz",
            },
            {
                "amount": 1,
                "unit": "",
                "item": "lemon",
                "notes": "zested and juiced",
                "originalAmount": None,
                "originalUnit": None,
            },
        ],
        "steps": [
            {"text": "Boil salted water and cook the pasta until al dente."},
            {"text": "Toss with lemon zest, juice, and a splash of pasta water."},
        ],
    }


def _start_mock_vlm_server(responses: list[tuple[int, dict[str, Any] | str]]) -> tuple[ThreadingHTTPServer, str, list[dict[str, Any]]]:
    recorded_requests: list[dict[str, Any]] = []
    queue = list(responses)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            recorded_requests.append(body)

            status, payload = queue.pop(0) if queue else (500, {"error": "no queued response"})
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if isinstance(payload, str):
                self.wfile.write(payload.encode("utf-8"))
            else:
                self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/v1", recorded_requests


def _chat_completion(content: str | dict[str, Any]) -> dict[str, Any]:
    text = content if isinstance(content, str) else json.dumps(content)
    return {"choices": [{"message": {"content": text}}]}


# ---------------------------------------------------------------------------
# Unit Tests: Normalization & Contract
# ---------------------------------------------------------------------------


def test_normalize_quantity_variants() -> None:
    assert ingest.normalize_quantity("1 1/2") == 1.5
    assert ingest.normalize_quantity("½") == 0.5
    assert ingest.normalize_quantity("1½") == 1.5
    assert ingest.normalize_quantity("3/4") == 0.75
    assert ingest.normalize_quantity("2,5") == 2.5
    assert ingest.normalize_quantity("1-2") == "1-2"
    assert ingest.normalize_quantity("2 – 3") == "2-3"
    assert ingest.normalize_quantity(2.0) == 2
    assert ingest.normalize_quantity("") is None
    assert ingest.normalize_quantity(None) is None


def test_ingredient_dedupes_redundant_original_unit() -> None:
    ing = ingest.Ingredient(amount=200, unit="g", item="flour", originalAmount=200, originalUnit="G")
    assert ing.originalAmount is None
    assert ing.originalUnit is None

    converted = ingest.Ingredient(amount=225, unit="g", item="butter", originalAmount="1", originalUnit="cup")
    assert converted.amount == 225
    assert converted.originalAmount == 1
    assert converted.originalUnit == "cup"


def test_step_ignores_removed_timer_minutes_field() -> None:
    step = ingest.Step.model_validate({"text": "Mix well", "timerMinutes": 5})
    assert step.model_dump() == {"text": "Mix well"}


def test_extracted_recipe_rejects_invalid_category() -> None:
    bad = _make_valid_vlm_recipe(categories=["Italian"])
    with pytest.raises(ValidationError):
        ingest.ExtractedRecipe.model_validate(bad)


def test_extracted_recipe_rejects_empty_categories_or_too_many() -> None:
    with pytest.raises(ValidationError):
        ingest.ExtractedRecipe.model_validate(_make_valid_vlm_recipe(categories=[]))

    with pytest.raises(ValidationError):
        ingest.ExtractedRecipe.model_validate(
            _make_valid_vlm_recipe(categories=["Zupy", "Szybkie", "Dodatki", "Wegetariańskie"])
        )


def test_slugify_title_handles_diacritics_and_collisions() -> None:
    existing = {"paprikas-csirke"}
    assert ingest.slugify_title("Paprikás Csirke", existing, "abcdef123456") == "paprikas-csirke-2"
    assert ingest.slugify_title("Żurek staropolski", set(), "abcdef123456") == "zurek-staropolski"
    assert ingest.slugify_title("Sałatka z łososiem", set(), "abcdef123456") == "salatka-z-lososiem"
    assert ingest.slugify_title("Łazanki z kapustą", set(), "abcdef123456") == "lazanki-z-kapusta"
    assert ingest.slugify_title("!!!", set(), "deadbeef0123") == "recipe-deadbeef"


# ---------------------------------------------------------------------------
# Unit Tests: Discovery, Hashing, Image Normalization
# ---------------------------------------------------------------------------


def test_discover_inbox_grouping_and_thumb_priority(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / ".DS_Store").write_bytes(b"ignore")
    (inbox / "notes.txt").write_text("ignore", encoding="utf-8")

    # Loose image
    loose = _make_image(inbox / "cookies.jpg")

    # Subfolder with explicit thumb.png
    folder_thumb = inbox / "lasagna"
    _make_image(folder_thumb / "page1.jpg")
    thumb_img = _make_image(folder_thumb / "Thumb.PNG")
    _make_image(folder_thumb / ".hidden.jpg")

    # Subfolder without thumb falls back to first sorted image
    folder_plain = inbox / "bread"
    p_a = _make_image(folder_plain / "01_front.jpg")
    _make_image(folder_plain / "02_back.jpg")

    # Empty subfolder should be skipped
    (inbox / "empty_dir").mkdir()

    items = ingest.discover_inbox(inbox)
    by_name = {item.name: item for item in items}

    assert set(by_name.keys()) == {"cookies", "lasagna", "bread"}
    assert by_name["cookies"].image_paths == [loose]
    assert by_name["cookies"].thumb_source == loose
    assert by_name["lasagna"].thumb_source == thumb_img
    assert len(by_name["lasagna"].image_paths) == 2
    assert by_name["bread"].thumb_source == p_a


def test_exif_orientation_auto_transposed(tmp_path: Path) -> None:
    src = tmp_path / "rotated.jpg"
    img = Image.new("RGB", (600, 300), color=(40, 120, 200))
    exif = Image.Exif()
    exif[0x0112] = 6  # Rotate 90 CW
    img.save(src, format="JPEG", exif=exif.tobytes())

    normalized = ingest.open_normalized_rgb(src)
    assert normalized.size == (300, 600)


def test_webp_thumbnail_strictly_under_60kb_even_for_noise(tmp_path: Path) -> None:
    noise_path = tmp_path / "noise.png"
    raw = os.urandom(500 * 500 * 3)
    img = Image.frombytes("RGB", (500, 500), raw)
    img.save(noise_path, format="PNG")

    webp_bytes = ingest.encode_webp_thumbnail(noise_path, thumb_size=500, max_bytes=60 * 1024)
    assert len(webp_bytes) <= 60 * 1024

    with Image.open(io.BytesIO(webp_bytes)) as out:
        assert out.format == "WEBP"
        assert out.size[0] == out.size[1]


# ---------------------------------------------------------------------------
# Integration Tests: Mock VLM Pipeline
# ---------------------------------------------------------------------------


def _setup_workspace(tmp_path: Path) -> None:
    for sub in ("inbox", "archive", "failed", "site/img"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    (tmp_path / "site" / "recipes.json").write_text("[]\n", encoding="utf-8")


def test_pipeline_happy_path_and_duplicate_skip(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    img_path = _make_image(tmp_path / "inbox" / "lemon_pasta.jpg")
    expected_hash = hashlib.sha256(img_path.read_bytes()).hexdigest()

    server, api_base, recorded = _start_mock_vlm_server(
        [(200, _chat_completion(_make_valid_vlm_recipe("Lemon Pasta")))]
    )
    try:
        summary = ingest.process_inbox(
            root=tmp_path, api_base=api_base, model="test-model", api_key="k"
        )
        assert summary == {"added": ["lemon-pasta"], "skipped": [], "failed": []}
        assert len(recorded) == 1
        assert recorded[0]["response_format"]["type"] == "json_schema"
        assert recorded[0]["response_format"]["json_schema"]["strict"] is True

        catalog = json.loads((tmp_path / "site" / "recipes.json").read_text(encoding="utf-8"))
        assert len(catalog) == 1
        assert catalog[0]["id"] == "lemon-pasta"
        assert catalog[0]["sourceHash"] == expected_hash
        assert (tmp_path / "site" / "img" / "lemon-pasta.webp").exists()
        assert (tmp_path / "archive" / "lemon_pasta.jpg").exists()

        # Re-drop exact same file -> duplicate skipped with ZERO new VLM requests
        _make_image(tmp_path / "inbox" / "lemon_pasta_copy.jpg")
        summary2 = ingest.process_inbox(
            root=tmp_path, api_base=api_base, model="test-model", api_key="k"
        )
        assert summary2 == {"added": [], "skipped": ["lemon_pasta_copy"], "failed": []}
        assert len(recorded) == 1  # No extra VLM request
        assert (tmp_path / "archive" / "lemon_pasta_copy.jpg").exists()
    finally:
        server.shutdown()


def test_pipeline_json_schema_fallback_to_json_object(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    _make_image(tmp_path / "inbox" / "soup.jpg")

    server, api_base, recorded = _start_mock_vlm_server(
        [
            (400, {"error": "json_schema not supported"}),
            (200, _chat_completion(f"```json\n{json.dumps(_make_valid_vlm_recipe('Garlic Soup', ['Zupy']))}\n```")),
        ]
    )
    try:
        summary = ingest.process_inbox(
            root=tmp_path, api_base=api_base, model="test-model", api_key="k"
        )
        assert summary == {"added": ["garlic-soup"], "skipped": [], "failed": []}
        assert len(recorded) == 2
        assert recorded[0]["response_format"]["type"] == "json_schema"
        assert recorded[1]["response_format"]["type"] == "json_object"
    finally:
        server.shutdown()


def test_pipeline_quarantines_invalid_and_continues_batch(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    _make_image(tmp_path / "inbox" / "01_bad_category.jpg", color=(255, 0, 0))
    _make_image(tmp_path / "inbox" / "02_bad_json.jpg", color=(0, 255, 0))
    _make_image(tmp_path / "inbox" / "03_good.jpg", color=(0, 0, 255))

    server, api_base, _ = _start_mock_vlm_server(
        [
            (200, _chat_completion(_make_valid_vlm_recipe("Mystery Dish", ["Totally Made Up"]))),
            (200, _chat_completion("not valid json at all")),
            (200, _chat_completion(_make_valid_vlm_recipe("Good Salad", ["Sałatki", "Wegetariańskie"]))),
        ]
    )
    try:
        summary = ingest.process_inbox(
            root=tmp_path, api_base=api_base, model="test-model", api_key="k"
        )
        assert summary["added"] == ["good-salad"]
        assert summary["skipped"] == []
        assert summary["failed"] == ["01_bad_category", "02_bad_json"]

        # Quarantined files + paired .error.txt logs exist
        assert (tmp_path / "failed" / "01_bad_category.jpg").exists()
        assert (tmp_path / "failed" / "01_bad_category.jpg.error.txt").exists()
        assert (tmp_path / "failed" / "02_bad_json.jpg").exists()
        assert (tmp_path / "failed" / "02_bad_json.jpg.error.txt").exists()

        # No lingering temp thumbnails
        tmp_thumbs = list((tmp_path / "site" / "img").glob(".tmp-*.webp"))
        assert tmp_thumbs == []
        assert (tmp_path / "site" / "img" / "good-salad.webp").exists()
        assert (tmp_path / "archive" / "03_good.jpg").exists()
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# Committed Starter Catalog Contract Check
# ---------------------------------------------------------------------------


def test_committed_site_recipes_json_valid_and_thumbnails_exist() -> None:
    root = Path(__file__).resolve().parent.parent
    site_dir = root / "site"
    recipes_path = site_dir / "recipes.json"
    assert recipes_path.exists()

    raw = json.loads(recipes_path.read_text(encoding="utf-8"))
    assert isinstance(raw, list) and len(raw) >= 1

    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    for entry in raw:
        recipe = ingest.Recipe.model_validate(entry)
        assert recipe.id not in seen_ids
        assert recipe.sourceHash not in seen_hashes
        seen_ids.add(recipe.id)
        seen_hashes.add(recipe.sourceHash)

        thumb_path = site_dir / recipe.thumbnail
        assert thumb_path.exists(), f"Missing thumbnail: {thumb_path}"
        assert thumb_path.stat().st_size <= 60 * 1024, f"Thumbnail exceeds 60 KB: {thumb_path}"
        with Image.open(thumb_path) as im:
            assert im.format == "WEBP"
            assert im.size == (500, 500)
