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
    assert step.model_dump() == {"text": "Mix well", "group": None}


def test_group_fields_preserved_and_generic_single_groups_stripped() -> None:
    grouped = _make_valid_vlm_recipe("Tort", ["Wypieki", "Desery"])
    grouped["ingredients"] = [
        {"amount": 200, "unit": "g", "item": "mąka", "group": "  Na ciasto  "},
        {"amount": 100, "unit": "g", "item": "cukier puder", "group": "Do dekoracji"},
        {"amount": 1, "unit": "", "item": "szczypta soli", "group": "   "},
    ]
    grouped["steps"] = [
        {"text": "Wymieszaj składniki.", "group": "Ciasto"},
        {"text": "Piecz w 180°C.", "group": "Pieczenie"},
    ]
    parsed = ingest.ExtractedRecipe.model_validate(grouped)
    assert [i.group for i in parsed.ingredients] == ["Na ciasto", "Do dekoracji", None]
    assert [s.group for s in parsed.steps] == ["Ciasto", "Pieczenie"]

    # Redundant single generic label across all items gets stripped to None
    generic = _make_valid_vlm_recipe("Zupa", ["Zupy"])
    for ing in generic["ingredients"]:
        ing["group"] = "Składniki"
    for step in generic["steps"]:
        step["group"] = "Przygotowanie"
    parsed_generic = ingest.ExtractedRecipe.model_validate(generic)
    assert all(i.group is None for i in parsed_generic.ingredients)
    assert all(s.group is None for s in parsed_generic.steps)

    # Meaningful single part label alongside ungrouped items is preserved
    partial = _make_valid_vlm_recipe("Ciasto", ["Wypieki"])
    partial["ingredients"][0]["group"] = "Na polewę"
    partial["ingredients"][1]["group"] = None
    parsed_partial = ingest.ExtractedRecipe.model_validate(partial)
    assert [i.group for i in parsed_partial.ingredients] == ["Na polewę", None]


def test_vlm_schema_includes_group_property() -> None:
    schema = ingest.build_vlm_json_schema()
    ing_schema = schema["properties"]["ingredients"]["items"]
    step_schema = schema["properties"]["steps"]["items"]
    assert "group" in ing_schema["required"]
    assert "group" in ing_schema["properties"]
    assert "group" in step_schema["required"]
    assert "group" in step_schema["properties"]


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
    for sub in ("inbox", "archive", "failed", "data", "site/img"):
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
        assert summary == {"added": ["lemon-pasta"], "updated": [], "skipped": [], "failed": []}
        assert len(recorded) == 1
        assert recorded[0]["response_format"]["type"] == "json_schema"
        assert recorded[0]["response_format"]["json_schema"]["strict"] is True

        per_recipe_path = tmp_path / "data" / "lemon-pasta.json"
        assert per_recipe_path.exists()
        per_recipe = json.loads(per_recipe_path.read_text(encoding="utf-8"))
        assert per_recipe["id"] == "lemon-pasta"
        assert per_recipe["sourceHash"] == expected_hash

        catalog = json.loads((tmp_path / "site" / "recipes.json").read_text(encoding="utf-8"))
        assert catalog == [per_recipe]
        assert (tmp_path / "site" / "img" / "lemon-pasta.webp").exists()
        assert (tmp_path / "archive" / "lemon_pasta.jpg").exists()

        # Re-drop exact same file -> duplicate skipped with ZERO new VLM requests
        _make_image(tmp_path / "inbox" / "lemon_pasta_copy.jpg")
        summary2 = ingest.process_inbox(
            root=tmp_path, api_base=api_base, model="test-model", api_key="k"
        )
        assert summary2 == {"added": [], "updated": [], "skipped": ["lemon_pasta_copy"], "failed": []}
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
        assert summary == {"added": ["garlic-soup"], "updated": [], "skipped": [], "failed": []}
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
        assert summary["updated"] == []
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


def test_build_compiles_hand_edited_data_files_newest_first(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    older = ingest.Recipe(
        id="older-soup",
        thumbnail="img/older-soup.webp",
        sourceHash="a" * 64,
        addedAt="2026-12-01T10:00:00Z",
        **_make_valid_vlm_recipe("Older Soup", ["Zupy"]),
    )
    newer = ingest.Recipe(
        id="newer-salad",
        thumbnail="img/newer-salad.webp",
        sourceHash="b" * 64,
        addedAt="2026-12-10T10:00:00Z",
        **_make_valid_vlm_recipe("Newer Salad", ["Sałatki"]),
    )
    ingest.atomic_write_json(tmp_path / "data" / "older-soup.json", older.model_dump(mode="json"))
    ingest.atomic_write_json(tmp_path / "data" / "newer-salad.json", newer.model_dump(mode="json"))

    # Simulate hand edit to older recipe
    edited = older.model_dump(mode="json")
    edited["title"] = "Updated Older Soup"
    ingest.atomic_write_json(tmp_path / "data" / "older-soup.json", edited)

    rc = ingest.main(["--root", str(tmp_path), "--build"])
    assert rc == 0

    catalog = json.loads((tmp_path / "site" / "recipes.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in catalog] == ["newer-salad", "older-soup"]
    assert catalog[1]["title"] == "Updated Older Soup"


def test_force_overwrites_duplicate_in_place(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    _make_image(tmp_path / "inbox" / "pasta.jpg")

    v1 = _make_valid_vlm_recipe("Lemon Pasta")
    v2 = _make_valid_vlm_recipe("Lemon Pasta v2", ["Obiad i kolacja"])
    v2["ingredients"][0]["amount"] = 300

    server, api_base, _ = _start_mock_vlm_server(
        [(200, _chat_completion(v1)), (200, _chat_completion(v2))]
    )
    try:
        s1 = ingest.process_inbox(root=tmp_path, api_base=api_base, model="m", api_key="k")
        assert s1["added"] == ["lemon-pasta"]
        original_added_at = json.loads(
            (tmp_path / "data" / "lemon-pasta.json").read_text(encoding="utf-8")
        )["addedAt"]

        # Re-drop exact same photo with --force
        _make_image(tmp_path / "inbox" / "pasta_retry.jpg")
        s2 = ingest.process_inbox(
            root=tmp_path, api_base=api_base, model="m", api_key="k", force=True
        )
        assert s2 == {"added": [], "updated": ["lemon-pasta"], "skipped": [], "failed": []}

        updated = json.loads((tmp_path / "data" / "lemon-pasta.json").read_text(encoding="utf-8"))
        assert updated["id"] == "lemon-pasta"
        assert updated["addedAt"] == original_added_at
        assert updated["title"] == "Lemon Pasta v2"
        assert updated["ingredients"][0]["amount"] == 300

        catalog = json.loads((tmp_path / "site" / "recipes.json").read_text(encoding="utf-8"))
        assert len(catalog) == 1
        assert catalog[0]["title"] == "Lemon Pasta v2"
        assert (tmp_path / "archive" / "pasta_retry.jpg").exists()
    finally:
        server.shutdown()


def test_retry_with_hint_and_safe_failure_preserves_existing(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    _make_image(tmp_path / "inbox" / "cookies.jpg")

    initial = _make_valid_vlm_recipe("Cookies", ["Wypieki"])
    corrected = _make_valid_vlm_recipe("Brown Butter Cookies", ["Wypieki", "Desery"])
    corrected["ingredients"][0]["amount"] = 200

    server, api_base, recorded = _start_mock_vlm_server(
        [
            (200, _chat_completion(initial)),
            (200, _chat_completion(corrected)),
            (200, _chat_completion("broken json on retry")),
        ]
    )
    try:
        ingest.process_inbox(root=tmp_path, api_base=api_base, model="m", api_key="k")
        orig = json.loads((tmp_path / "data" / "cookies.json").read_text(encoding="utf-8"))

        # Retry succeeds using archived photo and passes hint into prompt
        retried = ingest.retry_recipe(
            root=tmp_path,
            recipe_id="cookies",
            api_base=api_base,
            model="m",
            api_key="k",
            hint="masło to 200 g, nie 225 g",
        )
        assert retried.id == "cookies"
        assert retried.addedAt == orig["addedAt"]
        assert retried.title == "Brown Butter Cookies"
        assert retried.ingredients[0].amount == 200

        prompt_text = recorded[1]["messages"][1]["content"][0]["text"]
        assert "masło to 200 g, nie 225 g" in prompt_text

        saved_after_ok = (tmp_path / "data" / "cookies.json").read_text(encoding="utf-8")
        catalog_after_ok = (tmp_path / "site" / "recipes.json").read_text(encoding="utf-8")

        # Failing retry must leave existing data/<id>.json and site/recipes.json untouched
        with pytest.raises(ingest.VLMExtractionError):
            ingest.retry_recipe(
                root=tmp_path, recipe_id="cookies", api_base=api_base, model="m", api_key="k"
            )
        assert (tmp_path / "data" / "cookies.json").read_text(encoding="utf-8") == saved_after_ok
        assert (tmp_path / "site" / "recipes.json").read_text(encoding="utf-8") == catalog_after_ok
        assert list((tmp_path / "site" / "img").glob(".tmp-*.webp")) == []
    finally:
        server.shutdown()


def test_delete_recipes_removes_json_thumb_and_recompiles(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    r1 = ingest.Recipe(
        id="first",
        thumbnail="img/first.webp",
        sourceHash="1" * 64,
        addedAt="2026-12-01T00:00:00Z",
        **_make_valid_vlm_recipe("First"),
    )
    r2 = ingest.Recipe(
        id="second",
        thumbnail="img/second.webp",
        sourceHash="2" * 64,
        addedAt="2026-12-02T00:00:00Z",
        **_make_valid_vlm_recipe("Second"),
    )
    ingest.atomic_write_json(tmp_path / "data" / "first.json", r1.model_dump(mode="json"))
    ingest.atomic_write_json(tmp_path / "data" / "second.json", r2.model_dump(mode="json"))
    (tmp_path / "site" / "img" / "first.webp").write_bytes(b"fake1")
    (tmp_path / "site" / "img" / "second.webp").write_bytes(b"fake2")
    ingest.compile_catalog(tmp_path / "data", tmp_path / "site" / "recipes.json")

    # Unknown ID fails atomically before deleting anything
    with pytest.raises(FileNotFoundError):
        ingest.delete_recipes(root=tmp_path, recipe_ids=["first", "missing"])
    assert (tmp_path / "data" / "first.json").exists()

    deleted = ingest.delete_recipes(root=tmp_path, recipe_ids=["first"])
    assert deleted == ["first"]
    assert not (tmp_path / "data" / "first.json").exists()
    assert not (tmp_path / "site" / "img" / "first.webp").exists()
    assert (tmp_path / "data" / "second.json").exists()
    catalog = json.loads((tmp_path / "site" / "recipes.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in catalog] == ["second"]


def test_retry_failed_moves_success_and_keeps_failure_in_place(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    _make_image(tmp_path / "failed" / "fixed.jpg", color=(10, 20, 30))
    (tmp_path / "failed" / "fixed.jpg.error.txt").write_text("old error\n", encoding="utf-8")
    _make_image(tmp_path / "failed" / "still_bad.jpg", color=(40, 50, 60))
    (tmp_path / "failed" / "still_bad.jpg.error.txt").write_text("old error 2\n", encoding="utf-8")

    server, api_base, _ = _start_mock_vlm_server(
        [
            (200, _chat_completion(_make_valid_vlm_recipe("Recovered Soup", ["Zupy"]))),
            (200, _chat_completion("still broken json")),
        ]
    )
    try:
        summary = ingest.process_inbox(
            root=tmp_path,
            api_base=api_base,
            model="m",
            api_key="k",
            source_dir=tmp_path / "failed",
            from_failed=True,
        )
        assert summary == {"added": ["recovered-soup"], "updated": [], "skipped": [], "failed": ["still_bad"]}

        # Recovered item moved to archive/ and old .error.txt deleted
        assert (tmp_path / "archive" / "fixed.jpg").exists()
        assert not (tmp_path / "failed" / "fixed.jpg").exists()
        assert not (tmp_path / "failed" / "fixed.jpg.error.txt").exists()
        assert (tmp_path / "data" / "recovered-soup.json").exists()

        # Still-failing item kept in place with NO -2 duplicate and updated error log
        assert (tmp_path / "failed" / "still_bad.jpg").exists()
        assert not (tmp_path / "failed" / "still_bad-2.jpg").exists()
        updated_log = (tmp_path / "failed" / "still_bad.jpg.error.txt").read_text(encoding="utf-8")
        assert "still broken json" in updated_log
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# Committed Starter Catalog Contract Check
# ---------------------------------------------------------------------------


def test_committed_data_matches_site_recipes_json_and_thumbnails_exist() -> None:
    root = Path(__file__).resolve().parent.parent
    data_dir = root / "data"
    site_dir = root / "site"
    recipes_path = site_dir / "recipes.json"
    assert data_dir.exists()
    assert recipes_path.exists()

    data_recipes = ingest.load_data_recipes(data_dir)
    assert len(data_recipes) >= 1

    raw = json.loads(recipes_path.read_text(encoding="utf-8"))
    assert raw == [r.model_dump(mode="json") for r in data_recipes]

    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    for recipe in data_recipes:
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
