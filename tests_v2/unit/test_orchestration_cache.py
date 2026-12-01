from datetime import date

import pytest

from app.orchestration.cache import cache_key, canonical_json


def test_key_ignores_dict_order() -> None:
    a = cache_key(doc={"id": "d1", "v": 2}, prompt="p1")
    b = cache_key(prompt="p1", doc={"v": 2, "id": "d1"})
    assert a == b
    assert len(a) == 64


def test_key_changes_with_model_or_prompt_version() -> None:  # spec T16
    base = dict(doc_version="h1", analysis="reaction", model_digest="qwen3:8b@abc", prompt_version="v1")
    assert cache_key(**base) != cache_key(**{**base, "model_digest": "qwen3:8b@def"})
    assert cache_key(**base) != cache_key(**{**base, "prompt_version": "v2"})


def test_canonical_json_keeps_korean_and_dates() -> None:
    text = canonical_json({"이슈": "재선충", "start": date(2026, 10, 1), "tags": {"b", "a"}})
    assert '"이슈":"재선충"' in text
    assert '"2026-10-01"' in text
    assert '"tags":["a","b"]' in text


def test_cache_key_rejects_unknown_objects_and_empty_input() -> None:
    with pytest.raises(TypeError):
        cache_key(x=object())
    with pytest.raises(ValueError):
        cache_key()
