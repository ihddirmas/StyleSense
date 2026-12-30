"""
Unit tests for the wear-event loop (ranking nudge, memory formatting, funnel scoring).

Pure unit tests -- no network, no Supabase, no LLM calls.
Run with: .\\venv\\Scripts\\python.exe -m pytest tests/test_wear_events_unit.py -v
"""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

# db and supabase_service read settings at import time; dummy values never connect.
import os
os.environ.setdefault("DATABASE_URL", "postgresql://user:pass@localhost:5432/unused")
os.environ.setdefault("SUPABASE_URL", "https://unused.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "unused")
os.environ.setdefault("ANTHROPIC_API_KEY", "unused")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import look_check_service
from services.aria_memory_service import format_wear_history
from services.outfit_combo_service import (
    MAX_SKIP_PENALTY,
    MAX_WORN_BONUS,
    _wear_adjustment,
    generate_candidate_combos,
)
from services.today_service import _score

PROFILE = {"flattering_colors": ["cream"], "avoid_colors": ["neon green"]}


def _item(item_id, category, color="cream", name=None):
    return {"id": item_id, "name": name or f"{category} {item_id}", "category": category, "color": color}


# ── _wear_adjustment ───────────────────────────────────────────────────────── #

def test_no_stats_is_zero():
    assert _wear_adjustment([_item("a", "tops")], None) == 0
    assert _wear_adjustment([_item("a", "tops")], {}) == 0


def test_worn_bonus_is_capped():
    items = [_item(str(i), "tops") for i in range(5)]
    stats = {str(i): {"worn_days": 1, "skipped_days": 0} for i in range(5)}
    assert _wear_adjustment(items, stats) == MAX_WORN_BONUS


def test_single_skip_does_not_penalize():
    stats = {"a": {"worn_days": 0, "skipped_days": 1}}
    assert _wear_adjustment([_item("a", "tops")], stats) == 0


def test_repeated_skips_penalized_and_capped():
    items = [_item(str(i), "tops") for i in range(5)]
    stats = {str(i): {"worn_days": 0, "skipped_days": 2} for i in range(5)}
    assert _wear_adjustment(items, stats) == -MAX_SKIP_PENALTY


# ── combo ranking ─────────────────────────────────────────────────────────── #

def test_combo_ranking_unchanged_without_stats():
    items = [_item("a1", "tops"), _item("b1", "bottoms"), _item("c1", "tops")]
    baseline = [tuple(it["id"] for it in c["items"]) for c in generate_candidate_combos(items, PROFILE)]
    with_none = [
        tuple(it["id"] for it in c["items"])
        for c in generate_candidate_combos(items, PROFILE, wear_stats=None)
    ]
    assert with_none == baseline


def test_skipped_item_combo_drops_below_equal_unworn_combo():
    items = [_item("a1", "tops"), _item("c1", "tops"), _item("b1", "bottoms")]
    assert generate_candidate_combos(items, PROFILE)[0]["items"][0]["id"] == "a1"  # stable tie-break

    stats = {"a1": {"worn_days": 0, "skipped_days": 2}}
    reranked = generate_candidate_combos(items, PROFILE, wear_stats=stats)
    assert reranked[0]["items"][0]["id"] == "c1"


def test_worn_item_combo_ranks_above_equal_unworn_combo():
    # c1 is first in input order, so only the wear bonus can put a1 on top.
    items = [_item("c1", "tops"), _item("a1", "tops"), _item("b1", "bottoms")]
    stats = {"a1": {"worn_days": 2, "skipped_days": 0}}
    assert generate_candidate_combos(items, PROFILE, wear_stats=stats)[0]["items"][0]["id"] == "a1"


# ── format_wear_history ───────────────────────────────────────────────────── #

def test_format_wear_history_empty():
    assert format_wear_history(None) == "(nothing recorded yet)"
    assert format_wear_history({}) == "(nothing recorded yet)"
    assert format_wear_history({"x": {"worn_days": 0, "skipped_days": 0}}) == "(nothing recorded yet)"


def test_format_wear_history_lines():
    stats = {
        "a1": {"worn_days": 3, "skipped_days": 0, "last_worn": "2026-12-19T08:00:00+00:00"},
        "b1": {"worn_days": 0, "skipped_days": 2, "last_worn": None},
    }
    lines = format_wear_history(stats, {"a1": "Cream ribbed sweater", "b1": "Silk top"}).splitlines()
    assert lines[0] == "- Cream ribbed sweater: worn 3 days, last worn 2026-12-19"
    assert lines[1] == "- Silk top: skipped 2 days"


def test_format_wear_history_falls_back_to_short_id_and_caps_at_8():
    stats = {f"item-{i}": {"worn_days": 1, "skipped_days": 0} for i in range(12)}
    lines = format_wear_history(stats).splitlines()
    assert len(lines) == 8
    assert lines[0] == "- item item-0: worn 1 day"


# ── today funnel survivor scoring ────────────────────────────────────────── #

def _result(item_ids):
    return {
        "checks": [{"status": look_check_service.PASS}],
        "_combo": [_item(i, "tops") for i in item_ids],
    }


def test_today_score_prefers_worn_and_demotes_skipped():
    stats = {"a1": {"worn_days": 2}, "b1": {"skipped_days": 2}}
    assert (
        _score(_result(["a1"]), stats)
        < _score(_result(["c1"]), stats)
        < _score(_result(["b1"]), stats)
    )


def _post_wear_event(monkeypatch, outfit_id):
    """Call the endpoint with storage stubbed; returns the rows it tried to insert."""
    from routers import stylist

    async def _no_limit(*args, **kwargs):
        return None

    inserted = []

    def _insert(user_id, **row):
        inserted.append(row)
        return row

    monkeypatch.setattr(stylist, "check_rate_limit_async", _no_limit)
    monkeypatch.setattr(stylist.supabase_service, "get_wardrobe_items", lambda uid: [{"id": "a1"}])
    monkeypatch.setattr(stylist.supabase_service, "get_outfits", lambda uid: [{"id": "mine"}])
    monkeypatch.setattr(stylist.supabase_service, "insert_wear_event", _insert)
    monkeypatch.setattr(stylist.analytics_service, "capture", lambda *a, **k: None)

    req = stylist.WearEventRequest(item_ids=["a1"], event="wore", outfit_id=outfit_id)
    asyncio.run(stylist.record_wear_event(req, user={"id": "u1"}))
    return inserted


def test_wear_event_rejects_outfit_the_user_does_not_own(monkeypatch):
    with pytest.raises(HTTPException) as err:
        _post_wear_event(monkeypatch, "someone-elses")
    assert err.value.status_code == 400


def test_wear_event_keeps_own_outfit_and_blanks_empty_id(monkeypatch):
    assert _post_wear_event(monkeypatch, "mine")[0]["outfit_id"] == "mine"
    assert _post_wear_event(monkeypatch, "")[0]["outfit_id"] is None


def test_today_score_without_stats_keeps_old_ordering():
    # No stats -> wear keys are neutral zeros, so warns then passes still decide.
    assert _score(_result(["a1"])) == (0, 0, 0, -1, "a1")
    worse = {"checks": [{"status": look_check_service.WARN}], "_combo": [_item("a1", "tops")]}
    assert _score(worse) > _score(_result(["a1"]))
