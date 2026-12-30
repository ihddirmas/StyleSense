"""
Unit tests for outfit_combo_service.generate_candidate_combos.

Pure unit tests -- no network, no Supabase, no Anthropic credits (does not
exercise build_outfit_suggestions, which makes a live Claude call).
Run with: .\\venv\\Scripts\\python.exe -m pytest tests/test_outfit_combo_service_unit.py -v
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.outfit_combo_service import (
    ROLE_ACCESSORY,
    ROLE_BASE,
    ROLE_BOTTOM,
    ROLE_MID,
    ROLE_OUTER,
    ROLE_SHIRT,
    _compose_looks,
    _fallback_caption,
    generate_candidate_combos,
    generate_layered_looks,
    outfit_role,
)


WINTER_PROFILE = {
    "season": "winter",
    "flattering_colors": ["true black", "royal blue", "emerald"],
    "avoid_colors": ["mustard"],
}

# Mirrors kibbe_service.get_type_reference("soft_natural") shape.
SOFT_NATURAL_KIBBE_REF = {
    "best_silhouettes": "flowing tops, soft pants, relaxed dresses, cozy knits, bohemian layers",
    "avoid": "sharp tailoring, stiff fabrics, overly delicate/girly styles, severe minimalism",
}


def _item(item_id, name, category, color):
    return {"id": item_id, "name": name, "category": category, "color": color}


def test_pairs_every_top_with_every_bottom():
    items = [
        _item("t1", "Royal blue shirt", "tops", "royal blue"),
        _item("t2", "Mustard shirt", "tops", "mustard"),
        _item("b1", "Black trousers", "bottoms", "true black"),
    ]
    combos = generate_candidate_combos(items, WINTER_PROFILE)
    assert len(combos) == 2  # 2 tops x 1 bottom


def test_best_scoring_combo_ranks_first():
    items = [
        _item("t1", "Royal blue shirt", "tops", "royal blue"),   # flatters
        _item("t2", "Mustard shirt", "tops", "mustard"),          # reconsider
        _item("b1", "Black trousers", "bottoms", "true black"),   # flatters
    ]
    combos = generate_candidate_combos(items, WINTER_PROFILE)
    top_combo = combos[0]
    item_names = {it["name"] for it in top_combo["items"]}
    assert "Royal blue shirt" in item_names
    assert top_combo["score"] == 2


def test_dress_alone_is_a_valid_candidate():
    items = [_item("d1", "Emerald dress", "dresses", "emerald")]
    combos = generate_candidate_combos(items, WINTER_PROFILE)
    assert len(combos) == 1
    assert combos[0]["items"][0]["name"] == "Emerald dress"


def test_best_shoe_attached_to_every_combo():
    items = [
        _item("t1", "Royal blue shirt", "tops", "royal blue"),
        _item("b1", "Black trousers", "bottoms", "true black"),
        _item("s1", "Mustard heels", "shoes", "mustard"),
        _item("s2", "Emerald flats", "shoes", "emerald"),
    ]
    combos = generate_candidate_combos(items, WINTER_PROFILE)
    assert len(combos) == 1
    shoe_names = {it["name"] for it in combos[0]["items"]}
    assert "Emerald flats" in shoe_names  # best-scoring shoe, not the first one
    assert "Mustard heels" not in shoe_names


def test_no_tops_bottoms_or_dresses_returns_empty():
    items = [_item("s1", "Black boots", "shoes", "true black")]
    assert generate_candidate_combos(items, WINTER_PROFILE) == []


def test_empty_wardrobe_returns_empty():
    assert generate_candidate_combos([], WINTER_PROFILE) == []


def test_caps_at_max_candidates():
    tops = [_item(f"t{i}", f"Top {i}", "tops", "royal blue") for i in range(5)]
    bottoms = [_item(f"b{i}", f"Bottom {i}", "bottoms", "true black") for i in range(5)]
    combos = generate_candidate_combos(tops + bottoms, WINTER_PROFILE)
    assert len(combos) == 8  # MAX_CANDIDATES, even though 5x5=25 pairs exist


def test_kibbe_ref_boosts_combo_whose_silhouette_matches_the_users_type():
    items = [
        _item("t1", "Flowing blouse", "tops", "true black"),          # color +1, silhouette +1 = 2
        _item("t2", "Sharp tailoring blazer", "tops", "true black"),  # color +1, silhouette -1 = 0
        _item("b1", "Black trousers", "bottoms", "true black"),       # color +1, no silhouette match
    ]
    combos = generate_candidate_combos(items, WINTER_PROFILE, SOFT_NATURAL_KIBBE_REF)
    top_combo = combos[0]
    item_names = {it["name"] for it in top_combo["items"]}
    assert "Flowing blouse" in item_names
    assert top_combo["score"] == 3  # 2 (flowing blouse) + 1 (black trousers, color only)


def test_kibbe_ref_is_optional_and_leaves_color_only_score_unchanged():
    items = [
        _item("t1", "Royal blue shirt", "tops", "royal blue"),
        _item("b1", "Black trousers", "bottoms", "true black"),
    ]
    combos_without = generate_candidate_combos(items, WINTER_PROFILE)
    combos_with_none = generate_candidate_combos(items, WINTER_PROFILE, None)
    assert combos_without[0]["score"] == combos_with_none[0]["score"] == 2


# ─────────────────────── layered look engine ─────────────────────── #

def _layered_wardrobe():
    return [
        _item("t1", "Ribbed Halter Bra Top", "tops", "black"),
        _item("t2", "Souffle Yarn Crew Sweater", "tops", "wine"),
        _item("t3", "Linen Blend Open Collar Shirt", "tops", "beige"),
        _item("t4", "HEATTECH Long Sleeve Crew", "tops", "navy"),
        _item("b1", "Baggy Barrel Leg Jeans", "bottoms", "dark gray"),
        _item("b2", "Smart Flare Pants", "bottoms", "dark brown"),
        _item("b3", "Linen Blend Skort", "bottoms", "dark brown"),
        _item("o1", "Reversible Parka", "outerwear", "purple"),
        _item("o2", "Zip Up Short Jacket", "outerwear", "beige"),
        _item("o3", "Fleece Full-Zip Jacket", "outerwear", "wine"),
        _item("m1", "Souffle Yarn Short Cardigan", "outerwear", "olive"),
        _item("a1", "Round Mini Shoulder Bag", "accessories", "beige"),
    ]


def test_outfit_role_classifies_layers_and_base():
    by_id = {it["id"]: it for it in _layered_wardrobe()}
    assert outfit_role(by_id["t1"]) == ROLE_BASE
    assert outfit_role(by_id["t2"]) == "knit"
    assert outfit_role(by_id["t3"]) == ROLE_SHIRT
    assert outfit_role(by_id["o1"]) == ROLE_OUTER
    assert outfit_role(by_id["m1"]) == ROLE_MID
    assert outfit_role(by_id["b1"]) == ROLE_BOTTOM
    assert outfit_role(by_id["a1"]) == ROLE_ACCESSORY


def test_layered_looks_include_outerwear_and_mid_layers_over_a_base():
    items = [
        _item("t1", "Ribbed Bra Top", "tops", "black"),
        _item("t2", "HEATTECH Long Sleeve Crew", "tops", "navy"),
        _item("b1", "Baggy Barrel Leg Jeans", "bottoms", "dark gray"),
        _item("o1", "Reversible Parka", "outerwear", "purple"),
        _item("m1", "Souffle Yarn Short Cardigan", "outerwear", "olive"),
    ]
    looks = generate_layered_looks(items, None, None, None, limit=5)
    assert looks
    role_sets = [{outfit_role(i) for i in look["items"]} for look in looks]
    assert any(ROLE_OUTER in rs for rs in role_sets)
    assert any(ROLE_MID in rs for rs in role_sets)
    # Every layered look still has a bottom and no top+outer-only look.
    for look, rs in zip(looks, role_sets):
        assert ROLE_BOTTOM in rs
        if ROLE_OUTER in rs or ROLE_MID in rs:
            assert ROLE_BASE in rs or "knit" in rs or ROLE_SHIRT in rs


def test_layered_looks_attach_accessory_and_best_shoe():
    items = _layered_wardrobe() + [
        _item("s1", "Mustard heels", "shoes", "mustard"),
        _item("s2", "Emerald flats", "shoes", "emerald"),
    ]
    looks = generate_layered_looks(items, WINTER_PROFILE, None, None, limit=3)
    assert looks
    for look in looks:
        roles = [outfit_role(i) for i in look["items"]]
        assert ROLE_ACCESSORY in roles
        names = {i["name"] for i in look["items"]}
        assert "Emerald flats" in names
        assert "Mustard heels" not in names


def test_layered_looks_are_diverse_across_hero_pieces():
    looks = generate_layered_looks(_layered_wardrobe(), None, None, None, limit=5)
    assert len(looks) == 5
    hero_ids = []
    for look in looks:
        hero = next(
            (str(i["id"]) for i in look["items"] if outfit_role(i) in (ROLE_BASE, ROLE_SHIRT, "knit")),
            None,
        )
        hero_ids.append(hero)
    # First pass uses each hero once (4 heroes); only the 5th look may repeat one.
    assert len(set(hero_ids[:4])) == 4
    assert max(hero_ids.count(h) for h in hero_ids) <= 2


def test_compose_looks_deduplicates_item_sets():
    items = [
        _item("t1", "Ribbed Bra Top", "tops", "black"),
        _item("b1", "Baggy Barrel Leg Jeans", "bottoms", "dark gray"),
        _item("o1", "Reversible Parka", "outerwear", "purple"),
    ]
    candidates = _compose_looks(items, None, None, None)
    keys = [tuple(sorted(i["id"] for i in c["items"])) for c in candidates]
    assert len(keys) == len(set(keys))


def test_layered_caption_mentions_layer_and_has_grammar():
    items = [
        _item("t1", "Ribbed Bra Top", "tops", "black"),
        _item("b1", "Baggy Barrel Leg Jeans", "bottoms", "dark gray"),
        _item("o1", "Reversible Parka", "outerwear", "purple"),
    ]
    caption = _fallback_caption(items)
    assert "Reversible Parka over the Ribbed Bra Top" in caption
    assert "keep the" in caption
    assert "keeps the" not in caption or "clean pairing" in caption


def test_layered_looks_empty_when_no_complete_look():
    items = [_item("o1", "Reversible Parka", "outerwear", "purple")]
    assert generate_layered_looks(items, None, None, None) == []
