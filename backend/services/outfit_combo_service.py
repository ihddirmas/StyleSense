"""
Outfit-combo suggestions from a user's own wardrobe.

Candidate generation is deterministic (pair every top with every bottom,
plus each dress alone, each optionally finished with the best-scoring
available shoe) and scored via suitability_service against the user's color
profile AND Kibbe body-type reference (when on file) -- so a user's body-type
line actually changes which combos rank highest, not just their color. One
Claude call captions the top few candidates -- it only ever sees pre-vetted
real items, so it cannot hallucinate a combo that doesn't exist in the
wardrobe.
"""
import re
from collections import Counter, defaultdict
from typing import Optional

from services.suitability_service import score_items, get_silhouette_verdict
from services import look_check_service
from services.look_check_service import is_wearable

# Legacy single-pair generator cap (kept for existing callers/tests).
MAX_CANDIDATES = 8
# Layered-look pool size: how many pre-validated looks are handed to Claude
# (or to the deterministic fallback) before picking the final few.
LOOK_POOL_SIZE = 14
MAX_CAPTIONED = 5

# Wear-history nudge caps: sparse history must never dominate suitability.
MAX_WORN_BONUS = 2
MAX_SKIP_PENALTY = 2


# ───────────────────────────── layer roles ───────────────────────────── #
# Outfit recommendations are only as good as the combinations handed to the
# ranker. Pairing top x bottom alone ignores every layering piece in a real
# closet (overshirts, cardigans, jackets, parkas, bags), so we classify each
# item into a styling role first and then compose looks the way a person
# actually dresses: base -> optional open layer -> optional outer layer ->
# bottom -> accessory/shoes.

ROLE_BASE = "base"
ROLE_SHIRT = "shirt"
ROLE_KNIT = "knit"
ROLE_MID = "mid_layer"
ROLE_OUTER = "outer"
ROLE_BOTTOM = "bottom"
ROLE_ACCESSORY = "accessory"
ROLE_SHOES = "shoes"
ROLE_DRESS = "dress"

_ROLE_LABELS = {
    ROLE_BASE: "base layer",
    ROLE_SHIRT: "shirt",
    ROLE_KNIT: "knit",
    ROLE_MID: "mid layer",
    ROLE_OUTER: "outerwear",
    ROLE_BOTTOM: "bottom",
    ROLE_ACCESSORY: "accessory",
    ROLE_SHOES: "shoes",
    ROLE_DRESS: "dress",
}


def _item_text(item: dict) -> str:
    tags = " ".join(str(t) for t in (item.get("tags") or []))
    return f"{item.get('name') or ''} {tags}".lower()


def outfit_role(item: dict) -> str:
    """Classify a wardrobe item into a styling role from category + name/tags."""
    cat = (item.get("category") or "").strip().lower()
    name = (item.get("name") or "").strip().lower()

    if cat in ("shoes", "shoe"):
        return ROLE_SHOES
    if cat in ("accessories", "accessory"):
        return ROLE_ACCESSORY
    if cat in ("dresses", "dress"):
        return ROLE_DRESS
    if cat in ("bottoms", "bottom"):
        return ROLE_BOTTOM
    if cat in ("outerwear", "outer"):
        if any(k in name for k in ("cardigan", "shrug", "bolero")):
            return ROLE_MID
        return ROLE_OUTER
    if cat in ("tops", "top"):
        # Check t-shirt/tee before "shirt" -- otherwise "T-Shirt" reads as a button-down.
        if any(k in name for k in ("t-shirt", "tee", "tshirt")):
            return ROLE_KNIT if "sweater" in name else ROLE_BASE
        if any(k in name for k in ("shirt", "blouse", "overshirt", "open collar")):
            return ROLE_SHIRT
        if any(k in name for k in ("sweater", "jumper", "knit", "turtleneck", "mock neck", "hoodie", "sweatshirt")):
            return ROLE_KNIT
        return ROLE_BASE

    # Category missing/unknown: fall back to names.
    if any(k in name for k in ("cardigan",)):
        return ROLE_MID
    if any(k in name for k in ("jacket", "parka", "coat", "fleece", "blazer", "puffer", "trench")):
        return ROLE_OUTER
    if any(k in name for k in ("shirt", "blouse", "overshirt")):
        return ROLE_SHIRT
    if any(k in name for k in ("sweater", "jumper", "knit", "turtleneck")):
        return ROLE_KNIT
    if any(k in name for k in ("pants", "jeans", "trousers", "skirt", "skort", "shorts", "leggings")):
        return ROLE_BOTTOM
    if any(k in name for k in ("bag", "tote", "clutch", "belt", "scarf", "hat", "necklace")):
        return ROLE_ACCESSORY
    if any(k in name for k in ("sneaker", "trainer", "boot", "shoe", "heel", "sandal", "loafer", "flat")):
        return ROLE_SHOES
    if "dress" in name:
        return ROLE_DRESS
    return ROLE_BASE


def _fit_hint(item: dict) -> str:
    """Coarse silhouette hint from tags/name: fitted | relaxed | regular."""
    text = _item_text(item)
    name = (item.get("name") or "").lower()
    if any(k in text for k in ("very fitted", "fitted", "slim fit", "bodycon", "skinny", "tight", "slim")):
        return "fitted"
    if any(k in text for k in ("oversized", "relaxed fit", "loose", "baggy", "wide leg", "wide-leg")):
        return "relaxed"
    if any(k in name for k in ("barrel", "baggy", "wide-leg", "wide leg", "oversized", "palazzo")):
        return "relaxed"
    if any(k in name for k in ("bra", "tube", "halter", "ribbed", "leggings", "skinny", "slim", "ankle")):
        return "fitted"
    return "regular"


def _is_cropped(item: dict) -> bool:
    name = (item.get("name") or "").lower()
    return any(k in name for k in ("short cardigan", "cropped", "crop", "short jacket", "bolero"))


def _is_short_sleeve(item: dict) -> bool:
    name = (item.get("name") or "").lower()
    return "short sleeve" in name or "short-sleeve" in name or "tee" in name or "t-shirt" in name


# ───────────────────────────── visual styling descriptors ───────────────────────────── #
# The rules below encode how a look reads in a photo, not just whether each
# piece suits the user: a mini skirt needs a boot/heel to finish the leg line,
# a wide leg needs a defined waist or a platform heel, a long coat works as a
# clean column over wide pants but fights a mini hem, and texture that repeats
# (knit + knit, denim + denim) reads intentional.

def _has(item: dict, *phrases: str) -> bool:
    text = _item_text(item)
    return any(p in text for p in phrases)


def _is_mini_bottom(item: dict) -> bool:
    if outfit_role(item) == ROLE_DRESS:
        return _has(item, "mini dress", "minidress")
    return _has(item, "mini skirt", "miniskirt", "skort", "shorts") or (
        _has(item, "skirt") and _has(item, "mini")
    )


def _is_wide_or_long_bottom(item: dict) -> bool:
    if outfit_role(item) == ROLE_DRESS:
        return _has(item, "maxi", "long dress")
    return _has(
        item,
        "wide leg", "wide-leg", "palazzo", "flare", "barrel", "baggy",
        "maxi skirt", "long skirt", "long pants", "long trousers",
    )


def _is_long_layer(item: dict) -> bool:
    return _has(
        item,
        "long coat", "longline", "long-line", "maxi coat",
        "long trench", "long jacket", "long cardigan",
    )


def _mini_shoe_bonus(shoe_text: str) -> int:
    """How well a shoe finishes a mini hem: boots/heels lengthen the leg,
    a platform (e.g. platform sneakers) is a softer finish, flats vanish."""
    if any(w in shoe_text for w in ("boot", "heel")):
        return 2
    if "platform" in shoe_text:
        return 1
    return 0


def _is_bulky(item: dict) -> bool:
    return _has(item, "puffer", "fleece", "fuzzy", "teddy", "sherpa", "shearling", "quilted", "chunky")


_TEXTURE_FAMILIES = {
    "knit": ("knit", "ribbed", "yarn", "cashmere", "merino"),
    "denim": ("denim", "jean"),
    "fleece": ("fleece", "fuzzy", "teddy", "sherpa", "shearling"),
    "quilted": ("puffer", "quilted", "padded"),
    "leather": ("leather", "suede"),
    "linen": ("linen",),
    "satin": ("satin", "silk"),
    "wool": ("wool", "tweed", "boucle", "bouclé"),
    "lace": ("lace",),
    "pleated": ("pleat",),
}


def _texture_families(item: dict) -> set[str]:
    text = _item_text(item)
    return {
        family
        for family, words in _TEXTURE_FAMILIES.items()
        if any(w in text for w in words)
    }


def _hex_cached(item: dict, hex_by_id: Optional[dict] = None) -> Optional[str]:
    if hex_by_id is not None:
        return hex_by_id.get(str(item.get("id")))
    return _item_hex(item)


def _same_accent(a: dict, b: dict, hex_by_id: Optional[dict] = None) -> bool:
    """True when both pieces carry the same non-neutral accent colour -- the
    shoes-and-bag echo that makes a monochrome outfit look deliberate."""
    ha, hb = _hex_cached(a, hex_by_id), _hex_cached(b, hex_by_id)
    if ha and hb:
        la = look_check_service.hex_to_lab(ha)
        lb = look_check_service.hex_to_lab(hb)
        if look_check_service._is_neutral(a.get("color"), la) or look_check_service._is_neutral(b.get("color"), lb):
            return False
        return look_check_service.delta_e_2000(la, lb) <= 25
    ca = (a.get("color") or "").strip().lower()
    cb = (b.get("color") or "").strip().lower()
    return bool(ca) and ca == cb and ca not in look_check_service._FASHION_NEUTRALS


def _best_shoe(shoes: list[dict], color_profile: Optional[dict], kibbe_ref: Optional[dict] = None) -> Optional[dict]:
    if not shoes:
        return None
    return max(shoes, key=lambda s: score_items([s], color_profile, kibbe_ref))


def _group_by_category(items: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        groups[(item.get("category") or "other").lower()].append(item)
    return groups


# ───────────────────────────── color styling ───────────────────────────── #

def _item_hex(item: dict) -> Optional[str]:
    hex_color = look_check_service._garment_hex(item)
    return hex_color if hex_color and re.fullmatch(r"#[0-9a-fA-F]{6}", hex_color) else None


def _is_neutral_item(item: dict) -> bool:
    hex_color = _item_hex(item)
    if not hex_color:
        return True
    return look_check_service._is_neutral(item.get("color"), look_check_service.hex_to_lab(hex_color))


def _color_story_score(main_items: list[dict]) -> int:
    """Deterministic color-harmony score for the garments in a look.

    Rewards neutral-anchored palettes and a single accent; penalises
    near-miss neutrals (two darks that almost match, dE 3-10) and a pile of
    competing saturated hues. Works with color names alone, so it is useful
    even without a measured color profile.
    """
    items = [it for it in main_items if _item_hex(it)]
    if len(items) < 2:
        return 0
    score = 0
    accents = 0
    for item in items:
        if not _is_neutral_item(item):
            accents += 1
    if accents <= 1:
        score += 1
    elif accents >= 3:
        score -= 2

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            ha, hb = _item_hex(a), _item_hex(b)
            la, lb = look_check_service.hex_to_lab(ha), look_check_service.hex_to_lab(hb)
            d = look_check_service.delta_e_2000(la, lb)
            if 3 < d < 10:
                score -= 1
                continue
            if look_check_service._is_neutral(a.get("color"), la) or look_check_service._is_neutral(b.get("color"), lb):
                continue
            gap = abs(look_check_service._wheel_hue(ha) - look_check_service._wheel_hue(hb))
            gap = min(gap, 360 - gap)
            if 60 < gap < 100:
                score -= 1
    return score


# ───────────────────────────── layered look builder ───────────────────────────── #

def _layer_bonus(look_items: list[dict]) -> int:
    roles = [outfit_role(it) for it in look_items]
    has_open_shirt = roles.count(ROLE_SHIRT) >= 1 and any(r in (ROLE_BASE, ROLE_SHIRT) for r in roles)
    has_mid = ROLE_MID in roles
    has_outer = ROLE_OUTER in roles
    # An open shirt counts as a layer only when worn over a base top (not solo).
    layered = has_mid or has_outer or (roles.count(ROLE_SHIRT) >= 1 and ROLE_BASE in roles)
    if not layered:
        return 0
    score = 2
    # A bra/tube/halter base becomes daytime-ready under a layer.
    for it, role in zip(look_items, roles):
        if role == ROLE_BASE:
            name = (it.get("name") or "").lower()
            if any(k in name for k in ("bra", "tube", "halter", "bralette")):
                score += 1
                break
    return score


def _proportion_bonus(look_items: list[dict]) -> int:
    tops = [it for it in look_items if outfit_role(it) in (ROLE_BASE, ROLE_SHIRT, ROLE_KNIT)]
    bottoms = [it for it in look_items if outfit_role(it) == ROLE_BOTTOM]
    layers = [it for it in look_items if outfit_role(it) in (ROLE_MID, ROLE_OUTER)]
    if not tops or not bottoms:
        return 0
    top_fit = _fit_hint(tops[0])
    bottom_fit = _fit_hint(bottoms[0])
    score = 0
    if top_fit in ("fitted",) and bottom_fit in ("relaxed", "regular"):
        score += 1
    elif top_fit == "relaxed" and bottom_fit == "fitted":
        score += 1
    elif top_fit == "relaxed" and bottom_fit == "relaxed":
        score -= 1
    # Cropped jacket/cardigan over a wide or flared bottom is a deliberate line.
    if layers and any(_is_cropped(l) for l in layers) and bottom_fit in ("relaxed", "regular"):
        score += 1
    return score


def _occasion_fit(look_items: list[dict]) -> int:
    main = [it for it in look_items if outfit_role(it) not in (ROLE_ACCESSORY, ROLE_SHOES)]
    occasions = {(it.get("occasion") or "any").lower() for it in main}
    if "formal" in occasions and "casual" in occasions:
        # A layer pulls a casual piece into smart-casual territory.
        roles = [outfit_role(it) for it in main]
        if ROLE_OUTER in roles or ROLE_MID in roles:
            return 0
        return -1
    roles = [outfit_role(it) for it in main]
    # Revealing base with tailored/formal bottom and nothing over it is unfinished.
    for it in main:
        if outfit_role(it) == ROLE_BASE:
            name = (it.get("name") or "").lower()
            if any(k in name for k in ("bra", "tube", "halter")) and "formal" in occasions:
                if ROLE_MID not in roles and ROLE_OUTER not in roles and ROLE_SHIRT not in roles:
                    return -1
    return 0


def _visual_styling_score(look_items: list[dict]) -> int:
    """Constructive styling score: rewards looks that read as deliberately
    composed in a photo -- tonal dressing, one accent echoed across pieces,
    texture that repeats, a defined waist over a wide leg, a long clean
    column, and shoes/tights that finish a mini hem. The older style score
    only penalised clashes; this rewards the moves that make an outfit.
    """
    if not look_items:
        return 0
    roles = [outfit_role(it) for it in look_items]
    main = [it for it, r in zip(look_items, roles) if r not in (ROLE_ACCESSORY, ROLE_SHOES)]
    main_ids = {str(it.get("id")) for it in main}
    score = 0

    hex_lab: list[tuple[dict, tuple]] = []
    for it in look_items:
        h = _item_hex(it)
        if h:
            hex_lab.append((it, look_check_service.hex_to_lab(h)))
    main_lab = [(it, lab) for it, lab in hex_lab if str(it.get("id")) in main_ids]

    # Tonal dressing: main garments in one colour family read as one outfit.
    if len(main_lab) >= 2:
        best_cluster = 1
        for _, lab in main_lab:
            cluster = sum(
                1 for _, other in main_lab
                if look_check_service.delta_e_2000(lab, other) <= 20
            )
            best_cluster = max(best_cluster, cluster)
        if best_cluster >= 3:
            score += 2
        elif best_cluster == 2:
            score += 1

    # One accent, echoed: the same non-neutral hue on 2+ pieces (e.g. burgundy
    # heels + burgundy bag) is a signature; a lone accent on neutrals earns less.
    accent_lab = [
        (it, lab) for it, lab in hex_lab
        if not look_check_service._is_neutral(it.get("color"), lab)
    ]
    if len(accent_lab) >= 2:
        groups: list[list[tuple[dict, tuple]]] = []
        for entry in accent_lab:
            for group in groups:
                if look_check_service.delta_e_2000(entry[1], group[0][1]) <= 25:
                    group.append(entry)
                    break
            else:
                groups.append([entry])
        if any(len(g) >= 2 for g in groups):
            score += 2
    elif len(accent_lab) == 1 and len(hex_lab) >= 3:
        score += 1

    # Texture that repeats (denim-on-denim, knit sweater + knit leg warmers)
    # reads intentional; a pile-up of bulky textures swamps the silhouette.
    fam_counts: Counter = Counter()
    for it in look_items:
        for fam in _texture_families(it):
            fam_counts[fam] += 1
    score += min(sum(1 for c in fam_counts.values() if c >= 2), 2)
    bulky_main = sum(1 for it in main if _is_bulky(it))
    if bulky_main >= 3:
        score -= 2
    elif bulky_main == 2 and not any(_is_cropped(it) for it in main):
        score -= 1

    bottom = next((it for it, r in zip(look_items, roles) if r == ROLE_BOTTOM), None)
    dress = next((it for it, r in zip(look_items, roles) if r == ROLE_DRESS), None)
    layers = [it for it, r in zip(look_items, roles) if r in (ROLE_MID, ROLE_OUTER)]
    tops_main = [
        it for it, r in zip(look_items, roles)
        if r in (ROLE_BASE, ROLE_KNIT, ROLE_SHIRT)
    ]
    shoes = [it for it, r in zip(look_items, roles) if r == ROLE_SHOES]
    shoe_text = " ".join(_item_text(it) for it in shoes)

    # Defined waist: cropped layer, tucked/belted cue, or a belt accessory.
    waist_defined = (
        any(_is_cropped(it) for it in layers)
        or any(_has(it, "tucked", "french tuck", "half tuck", "belted") for it in tops_main)
        or any(r == ROLE_ACCESSORY and _has(it, "belt") for it, r in zip(look_items, roles))
    )
    if bottom is not None and _is_wide_or_long_bottom(bottom):
        if waist_defined:
            score += 2
        elif any(_fit_hint(it) == "fitted" for it in tops_main):
            score += 1
    elif bottom is not None and waist_defined and any(_is_cropped(it) for it in layers):
        score += 1

    # Long-over-wide is a clean column; a long layer over a mini hem fights it.
    long_layers = [it for it in layers if _is_long_layer(it)]
    if long_layers:
        if bottom is not None and _is_wide_or_long_bottom(bottom):
            score += 1
        elif bottom is not None and _is_mini_bottom(bottom):
            score -= 1
        elif dress is not None:
            score += 1

    # Shoes finish the hem: boots/heels/platforms lengthen a mini; platforms
    # and heels keep a wide hem off the floor, flats disappear under it.
    leg_target = bottom if bottom is not None else dress
    if leg_target is not None and _is_mini_bottom(leg_target):
        score += _mini_shoe_bonus(shoe_text)
        if any(
            r == ROLE_ACCESSORY and _has(it, "tights", "stocking", "leg warmer", "legwarmer")
            for it, r in zip(look_items, roles)
        ):
            score += 1
    if shoes and bottom is not None and _is_wide_or_long_bottom(bottom):
        if any(w in shoe_text for w in ("platform", "heel")):
            score += 1
        elif "flat" in shoe_text:
            score -= 1

    # A scarf worn over a coat/layer is a finishing piece, not an afterthought.
    if layers and any(
        r == ROLE_ACCESSORY and _has(it, "scarf") for it, r in zip(look_items, roles)
    ):
        score += 1

    return score


def _style_score(look_items: list[dict]) -> int:
    main = [it for it in look_items if outfit_role(it) not in (ROLE_ACCESSORY, ROLE_SHOES)]
    return (
        _color_story_score(main)
        + _layer_bonus(look_items)
        + _proportion_bonus(look_items)
        + _occasion_fit(look_items)
        + _visual_styling_score(look_items)
        + (1 if any(outfit_role(it) == ROLE_ACCESSORY for it in look_items) else 0)
    )


def _accessory_kind(item: dict) -> str:
    """Slot an accessory occupies, so a look can carry a bag *plus* a worn
    piece (scarf, belt, tights) instead of only ever one accessory."""
    text = _item_text(item)
    if any(w in text for w in ("bag", "tote", "clutch", "backpack", "purse", "crossbody")):
        return "carry"
    if "scarf" in text or "wrap" in text:
        return "wrap"
    if "belt" in text:
        return "belt"
    if any(w in text for w in ("tights", "stocking", "leg warmer", "legwarmer", "socks")):
        return "leg"
    if any(w in text for w in ("hat", "beanie")):
        return "head"
    if any(w in text for w in ("necklace", "earring", "bracelet", "jewellery", "jewelry", "sunglasses", "glasses", "watch")):
        return "jewel"
    return "wear"


def _finish_score(
    look: list[dict], accs: list[dict], shoe: Optional[dict],
    suit_by_id: dict, hex_by_id: dict,
) -> int:
    """Score a shoe + accessory finishing set for one specific look: the
    pieces must suit the user, echo each other, and finish this bottom --
    the old code picked one global shoe for every bottom in the closet.
    Suitability is weighted double so styling bonuses refine the choice
    among user-flattering pieces instead of overriding an avoid colour."""
    def suit(it: dict) -> int:
        return suit_by_id.get(str(it.get("id")), 0)

    score = 2 * (sum(suit(a) for a in accs) + (suit(shoe) if shoe else 0))
    if shoe is not None and accs and any(_same_accent(shoe, a, hex_by_id) for a in accs):
        score += 2
    # A bag is the default finishing piece; a scarf/belt only wins on
    # suitability or as the second piece next to a bag.
    if any(_accessory_kind(a) == "carry" for a in accs):
        score += 1
    bottom = next((it for it in look if outfit_role(it) == ROLE_BOTTOM), None)
    leg_target = bottom or next((it for it in look if outfit_role(it) == ROLE_DRESS), None)
    if shoe is not None and leg_target is not None:
        stext = _item_text(shoe)
        if _is_mini_bottom(leg_target):
            bonus = _mini_shoe_bonus(stext)
            if bonus:
                score += bonus
            elif any(w in stext for w in ("flat", "loafer", "sneaker")):
                score -= 1
        elif _is_wide_or_long_bottom(leg_target):
            if any(w in stext for w in ("platform", "heel")):
                score += 1
            elif "flat" in stext:
                score -= 1
    # A scarf pairs with a bag only over a long layer, where it reads as a
    # deliberate wrap; over shorter layers the bag alone finishes the look.
    if accs and any(
        outfit_role(it) in (ROLE_MID, ROLE_OUTER) and _is_long_layer(it) for it in look
    ):
        if any(_accessory_kind(a) == "wrap" and any(_accessory_kind(x) == "carry" for x in accs) for a in accs):
            score += 1
    leg_texts = [_item_text(a) for a in accs if _accessory_kind(a) == "leg"]
    if len(leg_texts) >= 2 and (
        any("tight" in t or "stocking" in t for t in leg_texts)
        and any("leg warmer" in t or "legwarmer" in t or "sock" in t for t in leg_texts)
    ):
        score += 1
    return score


def _finishers_for(
    look: list[dict], accessories: list[dict], shoes: list[dict],
    suit_by_id: dict, hex_by_id: dict,
) -> list[dict]:
    """Best finishing set for this look: the shoe that finishes its bottom,
    plus up to two compatible accessories (never two bags; tights + leg
    warmers may layer). Preserves the old contract -- when the closet has
    shoes/accessories, a look always carries a shoe and an accessory --
    but which ones now depend on the look itself."""
    if not accessories and not shoes:
        return []

    def suit(it: dict) -> int:
        return suit_by_id.get(str(it.get("id")), 0)

    top_shoes = sorted(shoes, key=lambda s: -suit(s))[:3] if shoes else [None]
    top_accs = sorted(accessories, key=lambda a: -suit(a))[:5] if accessories else []

    acc_sets: list[list[dict]] = [[]] if not top_accs else [[a] for a in top_accs]
    for i in range(len(top_accs)):
        for j in range(i + 1, len(top_accs)):
            a, b = top_accs[i], top_accs[j]
            ka, kb = _accessory_kind(a), _accessory_kind(b)
            if ka == "carry" and kb == "carry":
                continue
            if ka == kb and ka != "leg":
                continue
            if ka == "leg" and kb == "leg":
                texts = [_item_text(a), _item_text(b)]
                if not (
                    any("tight" in t or "stocking" in t for t in texts)
                    and any("leg warmer" in t or "legwarmer" in t or "sock" in t for t in texts)
                ):
                    continue
            acc_sets.append([a, b])

    best: Optional[tuple[list[dict], Optional[dict]]] = None
    best_key: Optional[tuple] = None
    for accs in acc_sets:
        for shoe in top_shoes:
            if shoe is None and shoes:
                continue
            suit_total = sum(suit(a) for a in accs) + (suit(shoe) if shoe else 0)
            # No ID tie-breaks: on an exact tie the first candidate in
            # wardrobe order wins (strict > below), which is predictable.
            key = (
                _finish_score(look, accs, shoe, suit_by_id, hex_by_id),
                suit_total,
                -len(accs),
            )
            if best_key is None or key > best_key:
                best_key, best = key, (accs, shoe)
    if best is None:
        return []
    accs, shoe = best
    return [*accs, shoe] if shoe else list(accs)


def _compose_looks(
    items: list[dict], color_profile: Optional[dict], kibbe_ref: Optional[dict], wear_stats: Optional[dict],
) -> list[dict]:
    """Build every sensible solo + layered composition from the wardrobe."""
    wearable = [it for it in items if is_wearable(it)]
    by_role: dict[str, list[dict]] = defaultdict(list)
    for it in wearable:
        by_role[outfit_role(it)].append(it)

    tops = by_role[ROLE_BASE] + by_role[ROLE_KNIT] + by_role[ROLE_SHIRT]
    bases_and_knits = by_role[ROLE_BASE] + by_role[ROLE_KNIT]
    shirts = by_role[ROLE_SHIRT]
    mids = by_role[ROLE_MID]
    outers = by_role[ROLE_OUTER]
    bottoms = by_role[ROLE_BOTTOM]
    dresses = by_role[ROLE_DRESS]
    shoe_pool = by_role[ROLE_SHOES]
    accessory_pool = by_role[ROLE_ACCESSORY]
    # Per-item suitability + measured hex, computed once: the finisher picker
    # then scores shoe/accessory sets per look without re-running verdicts.
    suit_by_id = {
        str(it.get("id")): score_items([it], color_profile, kibbe_ref)
        for it in accessory_pool + shoe_pool
    }
    hex_by_id = {str(it.get("id")): _item_hex(it) for it in wearable}

    raw_looks: list[list[dict]] = []

    # Solo tops + bottoms.
    for top in tops:
        for bottom in bottoms:
            raw_looks.append([top, bottom])

    # Layers over a base or knit: open shirt (worn open over a fitted base),
    # cardigan (mid layer), and outerwear (parka / jacket / fleece).
    for top in bases_and_knits:
        for bottom in bottoms:
            # Open shirt works over base tops (and short-sleeve/base-like knits).
            if outfit_role(top) == ROLE_BASE:
                for shirt in shirts:
                    raw_looks.append([top, shirt, bottom])
            for mid in mids:
                raw_looks.append([top, mid, bottom])
            for outer in outers:
                raw_looks.append([top, outer, bottom])

    # Solo shirt layered under outerwear or a cardigan.
    for shirt in shirts:
        for bottom in bottoms:
            for outer in outers:
                raw_looks.append([shirt, outer, bottom])
            if _is_short_sleeve(shirt):
                for mid in mids:
                    raw_looks.append([shirt, mid, bottom])

    # Dresses (solo or with outerwear/cardigan).
    for dress in dresses:
        raw_looks.append([dress])
        for outer in outers:
            raw_looks.append([dress, outer])
        for mid in mids:
            raw_looks.append([dress, mid])

    # De-duplicate exact item sets.
    seen = set()
    unique_looks: list[list[dict]] = []
    for look in raw_looks:
        key = tuple(sorted(str(it.get("id")) for it in look))
        if key in seen:
            continue
        seen.add(key)
        unique_looks.append(look)

    candidates = []
    for look in unique_looks:
        items_with_extras = list(look)
        items_with_extras += _finishers_for(look, accessory_pool, shoe_pool, suit_by_id, hex_by_id)
        score = (
            score_items(items_with_extras, color_profile, kibbe_ref)
            + _style_score(items_with_extras)
            + _wear_adjustment(items_with_extras, wear_stats)
        )
        candidates.append({"items": items_with_extras, "score": score})
    return candidates


def _hero_key(look: dict) -> str:
    for it in look["items"]:
        if outfit_role(it) in (ROLE_BASE, ROLE_SHIRT, ROLE_KNIT, ROLE_DRESS):
            return str(it.get("id"))
    return str(look["items"][0].get("id")) if look["items"] else ""


def _bottom_key(look: dict) -> str:
    for it in look["items"]:
        if outfit_role(it) == ROLE_BOTTOM:
            return str(it.get("id"))
    return ""


def _is_layered_look(look: dict) -> bool:
    roles = [outfit_role(it) for it in look["items"]]
    return ROLE_MID in roles or ROLE_OUTER in roles or (ROLE_BASE in roles and ROLE_SHIRT in roles)


def _layer_key(look: dict) -> str:
    roles = [outfit_role(it) for it in look["items"]]
    for it, r in zip(look["items"], roles):
        if r in (ROLE_MID, ROLE_OUTER):
            return str(it.get("id"))
    if ROLE_BASE in roles and ROLE_SHIRT in roles:
        sh = next(it for it, r in zip(look["items"], roles) if r == ROLE_SHIRT)
        return str(sh.get("id"))
    return ""


def _silhouette_key(look: dict) -> str:
    """Bottom-silhouette × layer family -- e.g. 'mini|cropped' vs
    'wide|long'. Five wide-leg looks in different colours still read as the
    same outfit in a row of photos, so selection caps each family too."""
    bottom = next((it for it in look["items"] if outfit_role(it) == ROLE_BOTTOM), None)
    dress = next((it for it in look["items"] if outfit_role(it) == ROLE_DRESS), None)
    if dress is not None:
        bottom_kind = "mini" if _is_mini_bottom(dress) else "dress"
    elif bottom is not None:
        if _is_mini_bottom(bottom):
            bottom_kind = "mini"
        elif _is_wide_or_long_bottom(bottom):
            bottom_kind = "wide"
        else:
            bottom_kind = "regular"
    else:
        bottom_kind = "none"
    layers = [it for it in look["items"] if outfit_role(it) in (ROLE_MID, ROLE_OUTER)]
    roles = [outfit_role(it) for it in look["items"]]
    if any(_is_cropped(it) for it in layers):
        layer_kind = "cropped"
    elif any(_is_long_layer(it) for it in layers):
        layer_kind = "long"
    elif layers or (ROLE_BASE in roles and ROLE_SHIRT in roles):
        layer_kind = "layered"
    else:
        layer_kind = "plain"
    return f"{bottom_kind}|{layer_kind}"


def select_diverse_looks(candidates: list[dict], limit: int = MAX_CAPTIONED) -> list[dict]:
    """Ranked look selection with diversity pressure: no single hero top,
    layer, bottom, or silhouette family may dominate the page -- the old
    generator returned five bottoms under the same t-shirt."""
    ranked = sorted(
        candidates,
        key=lambda c: (-c["score"], tuple(str(it.get("id")) for it in c["items"])),
    )
    chosen: list[dict] = []
    hero_counts: Counter = Counter()
    bottom_counts: Counter = Counter()
    layer_counts: Counter = Counter()
    silhouette_counts: Counter = Counter()
    bottom_limit = 2

    def _pick(hero_cap: int, bottom_cap: int, layer_cap: int, silhouette_cap: int) -> None:
        for c in ranked:
            if len(chosen) >= limit:
                return
            if any(c is x for x in chosen):
                continue
            hero = _hero_key(c)
            bottom = _bottom_key(c)
            layer = _layer_key(c)
            silhouette = _silhouette_key(c)
            if hero_counts[hero] >= hero_cap:
                continue
            if bottom and bottom_counts[bottom] >= bottom_cap:
                continue
            if layer and layer_counts[layer] >= layer_cap:
                continue
            if silhouette_counts[silhouette] >= silhouette_cap:
                continue
            chosen.append(c)
            hero_counts[hero] += 1
            if bottom:
                bottom_counts[bottom] += 1
            if layer:
                layer_counts[layer] += 1
            silhouette_counts[silhouette] += 1

    # First pass: one hero piece, one layer, one silhouette family each.
    _pick(hero_cap=1, bottom_cap=bottom_limit, layer_cap=1, silhouette_cap=1)
    # Second pass: relax silhouette/layer/bottom, heroes still distinct.
    if len(chosen) < limit:
        _pick(hero_cap=1, bottom_cap=bottom_limit + 1, layer_cap=2, silhouette_cap=2)
    if len(chosen) < limit:
        _pick(hero_cap=2, bottom_cap=bottom_limit + 1, layer_cap=2, silhouette_cap=2)
    if len(chosen) < limit:
        _pick(hero_cap=limit, bottom_cap=limit, layer_cap=limit, silhouette_cap=limit)
    return chosen[:limit]


def generate_layered_looks(
    items: list[dict], color_profile: Optional[dict], kibbe_ref: Optional[dict] = None,
    wear_stats: Optional[dict] = None, limit: int = MAX_CAPTIONED,
) -> list[dict]:
    """Public deterministic composer: full layered looks (base + layer +
    bottom + accessory/shoes), color/styling-ranked and de-duplicated by hero
    piece. Returns up to `limit` dicts with {"items", "score"}."""
    candidates = _compose_looks(items, color_profile, kibbe_ref, wear_stats)
    if not candidates:
        return []
    return select_diverse_looks(candidates, limit=limit)


def _wear_adjustment(combo_items: list[dict], wear_stats: Optional[dict]) -> int:
    """Small deterministic nudge from what the user actually wore: +1 per item
    worn recently (cap +2), -1 per item skipped on 2+ distinct days (cap -2).
    No stats -> 0, so behavior is unchanged for callers that don't pass any."""
    if not wear_stats:
        return 0
    bonus = penalty = 0
    for item in combo_items:
        s = wear_stats.get(str(item.get("id"))) or {}
        if s.get("worn_days"):
            bonus += 1
        if (s.get("skipped_days") or 0) >= 2:
            penalty += 1
    return min(bonus, MAX_WORN_BONUS) - min(penalty, MAX_SKIP_PENALTY)


def generate_candidate_combos(
    items: list[dict], color_profile: Optional[dict], kibbe_ref: Optional[dict] = None,
    wear_stats: Optional[dict] = None,
) -> list[dict]:
    """
    Returns up to MAX_CANDIDATES {"items": [...], "score": int} dicts, sorted
    by score descending. Pairs every top with every bottom, plus each dress
    alone, each optionally finished with the single best-scoring shoe.
    kibbe_ref (kibbe_service.get_type_reference(...) shape) is optional --
    omitting it keeps the original color-only score. wear_stats
    (supabase_service.get_wear_stats shape) is optional -- when given, items
    the user actually wears rank up and repeatedly-skipped items rank down.
    """
    groups = _group_by_category([it for it in items if is_wearable(it)])
    tops = groups.get("tops", [])
    bottoms = groups.get("bottoms", [])
    dresses = groups.get("dresses", [])
    shoe = _best_shoe(groups.get("shoes", []), color_profile, kibbe_ref)
    shoe_tail = [shoe] if shoe else []

    def _score(combo_items: list[dict]) -> int:
        return score_items(combo_items, color_profile, kibbe_ref) + _wear_adjustment(combo_items, wear_stats)

    combos: list[dict] = []
    for top in tops:
        for bottom in bottoms:
            combo_items = [top, bottom] + shoe_tail
            combos.append({"items": combo_items, "score": _score(combo_items)})
    for dress in dresses:
        combo_items = [dress] + shoe_tail
        combos.append({"items": combo_items, "score": _score(combo_items)})

    combos.sort(key=lambda c: c["score"], reverse=True)
    return combos[:MAX_CANDIDATES]


def _kibbe_highlight(combo_items: list[dict], kibbe_ref: Optional[dict]) -> Optional[str]:
    """First item in the combo whose silhouette flatters the user's Kibbe
    type, as a user-facing reason string -- None if no kibbe_ref or no match."""
    if not kibbe_ref:
        return None
    for item in combo_items:
        verdict = get_silhouette_verdict(item, kibbe_ref)
        if verdict["verdict"] == "flatters":
            return verdict["reason"]
    return None


def _summarize(combo_items: list[dict]) -> str:
    return " + ".join(f"{it.get('name', 'item')} ({it.get('color') or '?'})" for it in combo_items)


def _look_brief(look: dict) -> str:
    """Compact prompt line for one look, keeping fabric/feature context so the
    curator can style with drape, weight, and occasion in mind."""
    parts = []
    for it in look["items"]:
        role = _ROLE_LABELS.get(outfit_role(it), "piece")
        facts = []
        for tag in it.get("tags") or []:
            tag = str(tag)
            if tag.startswith("fabric:"):
                facts.append(tag[len("fabric:"):][:80])
            elif tag.startswith("feature:"):
                facts.append(tag[len("feature:"):][:70])
            elif tag.startswith("detail:"):
                facts.append(tag[len("detail:"):][:70])
        detail = f" -- {'; '.join(facts)}" if facts else ""
        # Silhouette descriptors the curator needs to judge proportion.
        descriptors = []
        if outfit_role(it) == ROLE_BOTTOM:
            if _is_mini_bottom(it):
                descriptors.append("mini")
            elif _is_wide_or_long_bottom(it):
                descriptors.append("wide/long")
        fit = _fit_hint(it)
        if fit != "regular":
            descriptors.append(fit)
        if _is_cropped(it):
            descriptors.append("cropped")
        if _is_long_layer(it):
            descriptors.append("long")
        if descriptors:
            detail += f" [{', '.join(descriptors)}]"
        parts.append(f"{role}: {it.get('name')} ({it.get('color') or '?'}){detail}")
    return " | ".join(parts)


def _public_item(item: dict) -> dict:
    return {
        "id": item["id"],
        "name": item.get("name"),
        "color": item.get("color"),
        "category": item.get("category"),
        "image_url": item.get("image_url"),
        "cutout_url": item.get("cutout_url"),
        "role": outfit_role(item),
    }


def _layer_kind_word(item: dict) -> str:
    text = _item_text(item)
    for word in ("fleece", "puffer", "cardigan", "blazer", "parka", "trench", "coat", "jacket", "overshirt", "shirt"):
        if word in text:
            return word
    return "layer"


def _fallback_title(look_items: list[dict]) -> str:
    def color_of(it: Optional[dict]) -> str:
        return str(it.get("color") or "").strip().title() if it else ""

    def bottom_word(it: dict) -> str:
        if _is_mini_bottom(it):
            return "Mini"
        if _is_wide_or_long_bottom(it):
            return "Wide-Leg"
        if _has(it, "skirt"):
            return "Skirt"
        if _has(it, "jean"):
            return "Jeans"
        return ""

    layer = next((it for it in look_items if outfit_role(it) in (ROLE_MID, ROLE_OUTER)), None)
    bottom = next((it for it in look_items if outfit_role(it) == ROLE_BOTTOM), None)
    dress = next((it for it in look_items if outfit_role(it) == ROLE_DRESS), None)
    top = next((it for it in look_items if outfit_role(it) in (ROLE_BASE, ROLE_KNIT, ROLE_SHIRT)), None)
    shoe = next((it for it in look_items if outfit_role(it) == ROLE_SHOES), None)
    echo = next(
        (it for it in look_items if outfit_role(it) == ROLE_ACCESSORY and shoe and _same_accent(it, shoe)),
        None,
    )

    def tidy(title: str) -> str:
        return " ".join(title.split())

    # Monochrome base with an echoed accent reads better than naming the
    # same colour twice ("Burgundy Accents on Black Denim").
    if echo and layer and bottom and color_of(layer) and color_of(layer) == color_of(bottom):
        title = tidy(f"{color_of(echo)} Accents on {color_of(bottom)}")
        if len(title.split()) <= 6:
            return title
    if layer and bottom:
        title = tidy(f"{color_of(layer)} {_layer_kind_word(layer).title()} + {color_of(bottom)} {bottom_word(bottom)}")
        if len(title.split()) <= 6:
            return title
    if dress:
        shape = "Mini" if _is_mini_bottom(dress) else "Maxi" if _is_wide_or_long_bottom(dress) else ""
        title = tidy(f"{color_of(dress)} {shape} Dress")
        if len(title.split()) <= 6:
            return title
    if bottom and top and bottom_word(bottom):
        title = tidy(f"{color_of(bottom)} {bottom_word(bottom)} + {color_of(top)}")
        if len(title.split()) <= 6:
            return title
    if echo:
        title = tidy(f"{color_of(echo)} Accents")
        if title:
            return title

    accents = [
        str(it.get("color") or "").strip().title()
        for it in look_items
        if outfit_role(it) not in (ROLE_ACCESSORY, ROLE_SHOES) and not _is_neutral_item(it)
    ]
    neutrals = [
        str(it.get("color") or "").strip().title()
        for it in look_items
        if outfit_role(it) not in (ROLE_ACCESSORY, ROLE_SHOES) and _is_neutral_item(it)
    ]
    if accents and neutrals:
        return f"{accents[0]} on {neutrals[0]}"
    if accents:
        return f"{accents[0]} Statement"
    if neutrals:
        layered = any(outfit_role(it) in (ROLE_MID, ROLE_OUTER) for it in look_items)
        return f"{neutrals[0]} {'Layers' if layered else 'Tone'}"
    return "Aria's Pick"


def _fallback_caption(look_items: list[dict]) -> str:
    """Deterministic two-sentence description used when the LLM is unavailable."""
    roles = [outfit_role(it) for it in look_items]
    base_top = next((it for it, r in zip(look_items, roles) if r in (ROLE_BASE, ROLE_KNIT)), None)
    shirt = next((it for it, r in zip(look_items, roles) if r == ROLE_SHIRT), None)
    mid = next((it for it, r in zip(look_items, roles) if r == ROLE_MID), None)
    outer = next((it for it, r in zip(look_items, roles) if r == ROLE_OUTER), None)
    bottom = next((it for it, r in zip(look_items, roles) if r == ROLE_BOTTOM), None)
    accessories = [it for it, r in zip(look_items, roles) if r == ROLE_ACCESSORY]

    pieces = []
    if outer and base_top:
        pieces.append(f"the {outer.get('name')} over the {base_top.get('name')}")
    elif mid and base_top:
        pieces.append(f"the {mid.get('name')} layered over the {base_top.get('name')}")
    elif shirt and base_top:
        pieces.append(f"the {shirt.get('name')} worn open over the {base_top.get('name')}")
    elif base_top:
        pieces.append(f"the {base_top.get('name')}")
    elif shirt:
        pieces.append(f"the {shirt.get('name')}")
    if bottom:
        pieces.append(f"the {bottom.get('name')}")
    if accessories:
        pieces.append(f"the {accessories[0].get('name')}")

    if not pieces:
        return "A considered look built from your own wardrobe."
    first = "Start with " + ", ".join(pieces[:-1]) + " and finish with " + pieces[-1] + "." if len(pieces) > 1 else f"Start with {pieces[0]}."
    colors = [str(it.get("color") or "?") for it in look_items if outfit_role(it) not in (ROLE_ACCESSORY, ROLE_SHOES)]
    color_text = ", ".join(colors[:4])
    layering = "The layered proportions keep" if (mid or outer or (shirt and base_top)) else "The clean pairing keeps"
    shoe = next((it for it, r in zip(look_items, roles) if r == ROLE_SHOES), None)
    finishers = accessories + ([shoe] if shoe else [])
    layer_piece = outer or mid
    # Name the concrete styling move instead of generic praise -- this is
    # what makes the fallback caption read like a stylist, not a template.
    cue = ""
    echo_acc = next((a for a in accessories if shoe and _same_accent(a, shoe)), None)
    if echo_acc and shoe:
        cue = f"the {echo_acc.get('name')} echoes the {shoe.get('name')}"
    elif layer_piece and _is_cropped(layer_piece) and bottom:
        cue = f"the cropped {layer_piece.get('name')} defines the waist over the {bottom.get('name')}"
    elif layer_piece and _is_long_layer(layer_piece) and bottom and _is_wide_or_long_bottom(bottom):
        cue = f"the {layer_piece.get('name')} over the {bottom.get('name')} keeps one clean vertical line"
    elif bottom and _is_wide_or_long_bottom(bottom) and (base_top and _fit_hint(base_top) == "fitted"):
        cue = f"the defined waist balances the {bottom.get('name')}"
    elif bottom and _is_mini_bottom(bottom) and shoe and _has(shoe, "boot", "heel", "platform"):
        cue = f"the {shoe.get('name')} lengthen the leg under the {bottom.get('name')}"
    second = f"{layering} the {color_text} palette grounded and easy to wear"
    if finishers:
        second += "; finished with " + ", ".join(f"the {it.get('name')}" for it in finishers)
    second += "."
    if cue:
        second += f" {cue[0].upper()}{cue[1:]}."
    return f"{first} {second}"


def _sanitize_llm_looks(raw: Optional[list], pool: list[dict]) -> list[dict]:
    """Validate curated indices from Claude against the pre-built pool."""
    if not raw:
        return []
    out = []
    seen_idx = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("index"))
        except (TypeError, ValueError):
            continue
        if idx in seen_idx or idx < 1 or idx > len(pool):
            continue
        seen_idx.add(idx)
        out.append({
            "combo": pool[idx - 1],
            "title": str(entry.get("title") or "").strip() or _fallback_title(pool[idx - 1]["items"]),
            "caption": str(entry.get("caption") or "").strip() or _fallback_caption(pool[idx - 1]["items"]),
        })
    return out


def build_outfit_suggestions(
    items: list[dict], color_profile: Optional[dict], kibbe_ref: Optional[dict] = None,
    wear_stats: Optional[dict] = None,
) -> list[dict]:
    """
    Full pipeline: compose solo + layered looks, rank with color/profile/style
    scoring, keep a diverse pool (one hero piece per look), then ask Claude to
    curate the final set and write editorial captions. Falls back to the
    deterministic pool if the LLM call fails or returns nothing usable -- this
    must never hard-fail the endpoint.
    """
    from services import anthropic_service  # lazy: keeps this module importable without ANTHROPIC_API_KEY set

    candidates = _compose_looks(items, color_profile, kibbe_ref, wear_stats)
    if not candidates:
        return []
    pool = select_diverse_looks(candidates, limit=LOOK_POOL_SIZE)

    curated = []
    try:
        curate = getattr(anthropic_service, "curate_outfit_looks", None)
        if callable(curate):
            raw = curate([_look_brief(c) for c in pool], style_context={
                "color_profile": color_profile,
                "kibbe_ref": kibbe_ref,
            })
            curated = _sanitize_llm_looks(raw, pool)
    except Exception as e:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).warning("curate_outfit_looks failed: %s", e)
        curated = []

    if len(curated) < MAX_CAPTIONED:
        used = {id(c["combo"]) for c in curated}
        # Make sure the curated picks stay diverse (Claude can pick the same hero twice).
        hero_counts = Counter(_hero_key(c["combo"]) for c in curated)
        for combo in pool:
            if len(curated) >= MAX_CAPTIONED:
                break
            if id(combo) in used:
                continue
            hero = _hero_key(combo)
            if hero_counts[hero] >= 2:
                continue
            curated.append({
                "combo": combo,
                "title": _fallback_title(combo["items"]),
                "caption": _fallback_caption(combo["items"]),
            })
            used.add(id(combo))
            hero_counts[hero] += 1

    # Final order: curated list order if LLM gave one, else deterministic pool order.
    final = curated[:MAX_CAPTIONED]
    results: list[dict] = []
    for entry in final:
        combo = entry["combo"]
        caption = entry.get("caption") or _fallback_caption(combo["items"])
        title = entry.get("title") or _fallback_title(combo["items"])
        results.append({
            "items": [_public_item(it) for it in combo["items"]],
            "title": title,
            "caption": caption,
            "kibbe_note": _kibbe_highlight(combo["items"], kibbe_ref),
            "score": combo["score"],
        })
    return results
