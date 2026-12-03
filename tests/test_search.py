from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time

from sqlalchemy import select

from app import ingredient_lists, main
from app.main import _decorated_active_recipe_rows, _display_title, _format_count
from app.gold import search_gold_recipes
from app.models import RawPost
from app.services import import_caption_to_gold, import_instagram_jsonl_to_gold


def test_gold_search_returns_imported_caption(db_session):
    recipe = import_caption_to_gold(
        db_session,
        "notjustabartender",
        "https://www.instagram.com/p/test/",
        "Gin Sour\n2 oz gin\n1 oz lemon\nShake hard.",
    )
    db_session.commit()

    results = search_gold_recipes(db_session, "gin")
    assert results
    assert results[0]["id"] == recipe.id
    assert results[0]["creator_handle"] == "notjustabartender"
    assert results[0]["base_spirits_json"] == '["gin"]'


def test_gold_search_excludes_non_recipe_posts_without_ingredients(db_session):
    import_caption_to_gold(
        db_session,
        "notjustabartender",
        "https://www.instagram.com/p/no-recipe/",
        "This competition was next level. #ad | @flordecanarum",
    )
    db_session.commit()

    assert search_gold_recipes(db_session, "competition") == []


def test_result_display_helpers_hide_bad_title_and_zero_count():
    assert _display_title({"drink_title": "Ingredients:", "creator_handle": "join_jules"}, ["2 oz gin"]) == "2 oz gin cocktail"
    assert _format_count(0) == ""


def test_runtime_caches_keep_only_the_current_recipe_revision(db_session, monkeypatch):
    monkeypatch.setattr(main, "_ACTIVE_RECIPE_CACHE", None)
    monkeypatch.setattr(ingredient_lists, "_CATALOG_CACHE", None)
    import_caption_to_gold(
        db_session,
        "notjustabartender",
        "https://www.instagram.com/p/cache-one/",
        "Gin Sour\n2 oz gin\n1 oz lemon juice\nShake hard.",
    )
    db_session.commit()

    first_rows = _decorated_active_recipe_rows(db_session)
    first_catalog = ingredient_lists.ingredient_catalog(db_session)
    first_recipe_key = main._ACTIVE_RECIPE_CACHE[0]
    first_catalog_key = ingredient_lists._CATALOG_CACHE[0]

    import_caption_to_gold(
        db_session,
        "notjustabartender",
        "https://www.instagram.com/p/cache-two/",
        "Rum Sour\n2 oz rum\n1 oz lime juice\nShake hard.",
    )
    db_session.commit()

    second_rows = _decorated_active_recipe_rows(db_session)
    second_catalog = ingredient_lists.ingredient_catalog(db_session)

    assert len(second_rows) == len(first_rows) + 1
    assert len(second_catalog["alcohol"]) >= len(first_catalog["alcohol"])
    assert main._ACTIVE_RECIPE_CACHE is not None
    assert ingredient_lists._CATALOG_CACHE is not None
    assert main._ACTIVE_RECIPE_CACHE[0] != first_recipe_key
    assert ingredient_lists._CATALOG_CACHE[0] != first_catalog_key


def test_recipe_cache_coalesces_concurrent_first_fill(monkeypatch):
    monkeypatch.setattr(main, "_ACTIVE_RECIPE_CACHE", None)
    build_count = 0

    def slow_rows(_db):
        nonlocal build_count
        build_count += 1
        time.sleep(0.03)
        return [{"id": 1}]

    monkeypatch.setattr(main, "_active_recipe_revision_key", lambda _db: (1, "test", 1, 1, "now"))
    monkeypatch.setattr(main, "_active_recipe_rows", slow_rows)
    monkeypatch.setattr(main, "_decorate_result", lambda row: row)

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _index: _decorated_active_recipe_rows(object()), range(8)))

    assert build_count == 1
    assert all(result is results[0] for result in results)


def test_catalog_cache_coalesces_concurrent_first_fill(monkeypatch):
    monkeypatch.setattr(ingredient_lists, "_CATALOG_CACHE", None)
    query_count = 0

    class EmptyRows:
        def mappings(self):
            return self

        def all(self):
            return []

    class SlowSession:
        def execute(self, _statement):
            nonlocal query_count
            query_count += 1
            time.sleep(0.03)
            return EmptyRows()

    monkeypatch.setattr(
        ingredient_lists,
        "_catalog_revision_key",
        lambda _db: (1, "test", 1, 1, "now"),
    )

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _index: ingredient_lists.ingredient_catalog(SlowSession()), range(8)))

    assert query_count == 1
    assert all(result is results[0] for result in results)


def test_bulk_jsonl_import_writes_searchable_gold(db_session, tmp_path):
    path = tmp_path / "captured.jsonl"
    path.write_text(
        """
{"creator_handle":"thirstywhale_","canonical_url":"https://www.instagram.com/reel/DY5bg_fRGLt/","post_id":"DY5bg_fRGLt","ok":true,"caption_text":"ESPRESSO TINI\\n1.5 oz vodka\\n1.5 oz espresso\\n0.5 oz coffee liqueur\\nShake hard.","image_url":"https://cdn.example/thumb.jpg","like_count":1234,"comment_count":56,"posted_at_label":"August 3, 2026"}
{"creator_handle":"thirstywhale_","canonical_url":"https://www.instagram.com/p/no-recipe/","post_id":"no-recipe","ok":true,"caption_text":"Quick cold and rainy camp weekend."}
""".strip()
        + "\n"
    )

    result = import_instagram_jsonl_to_gold(db_session, "thirstywhale_", path)
    db_session.commit()

    assert result.imported == 2
    assert result.active == 1
    assert result.not_recipe == 1
    results = search_gold_recipes(db_session, "espresso", creator_handle="thirstywhale_")
    assert [row["drink_title"] for row in results] == ["Espresso Tini"]
    assert results[0]["like_count"] == 1234
    raw_post = db_session.scalar(select(RawPost).where(RawPost.external_post_id == "DY5bg_fRGLt"))
    assert raw_post is not None
    assert raw_post.raw_comment_count == 56
    assert raw_post.posted_at is not None


def test_bulk_jsonl_import_can_replace_creator_data(db_session, tmp_path):
    first = tmp_path / "first.jsonl"
    first.write_text(
        '{"creator_handle":"thirstywhale_","canonical_url":"https://www.instagram.com/reel/old/","ok":true,"caption_text":"Old Gin\\n2 oz gin\\nShake hard."}\n'
    )
    second = tmp_path / "second.jsonl"
    second.write_text(
        '{"creator_handle":"thirstywhale_","canonical_url":"https://www.instagram.com/reel/new/","ok":true,"caption_text":"New Rum\\n2 oz rum\\nShake hard."}\n'
    )

    import_instagram_jsonl_to_gold(db_session, "thirstywhale_", first)
    import_instagram_jsonl_to_gold(db_session, "thirstywhale_", second, replace_creator_data=True)
    db_session.commit()

    assert search_gold_recipes(db_session, "old", creator_handle="thirstywhale_") == []
    assert [row["drink_title"] for row in search_gold_recipes(db_session, "new", creator_handle="thirstywhale_")] == ["New Rum"]
