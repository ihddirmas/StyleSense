"""
Aria stylist agent (LangGraph).

A small stateful graph that makes the stylist reason like a real one:

    ensure_profile -> detect_occasion -> retrieve_kb -> advise

- ensure_profile: lazily analyzes the user's selfie into a cached color profile.
- detect_occasion: deterministic keyword match from the latest user message.
- retrieve_kb: pulls color + occasion snippets from the curated knowledge base.
- advise: Claude Haiku reply grounded in wardrobe + color profile + KB, keeping
  the [ITEM:<id>] format the UI parses.

Nodes call the existing anthropic client directly (no langchain-anthropic).
"""
import asyncio
import json
import os
import logging
from typing import Optional, TypedDict

from langgraph.graph import StateGraph, START, END

from services import supabase_service, anthropic_service, style_kb, color_service, kibbe_service, aria_tools, usage_limits, aria_memory_service, youcam_service

logger = logging.getLogger(__name__)

# Stronger model for the actual outfit reasoning (Haiku is the fast fallback).
ADVISE_MODEL = os.getenv("ARIA_ADVISE_MODEL", "claude-sonnet-4-6")


class AriaState(TypedDict, total=False):
    user_id: str
    messages: list           # [{role, content}]
    wardrobe: list
    color_profile: Optional[dict]
    kibbe_analysis: Optional[dict]
    skin_analysis: Optional[dict]
    occasion: Optional[str]
    scene: Optional[str]
    kb_snippets: list
    style_preferences: list  # from this-or-that choices
    aria_memory: Optional[dict]
    wear_stats: Optional[dict]  # supabase_service.get_wear_stats shape
    reply: str
    item_ids: list
    pending_photo_url: Optional[str]  # permanent URL of a photo shared this turn, if any
    avatar_selfie_url: Optional[str]  # best face photo for a try-on generation, if any
    pending_action: Optional[dict]    # tool call Aria proposed but hasn't executed
    product_preview: Optional[dict]   # result of an auto-executed lookup_product_from_url call
    capsule_plan: Optional[dict]      # result of plan_trip_capsule tool
    look_checks: list                 # every check_outfit result this turn, in call order
    today_funnel: Optional[dict]      # result of what_can_i_wear_today
    purchase_verdict: Optional[dict]  # result of should_i_buy


# Maps a detected occasion to a rich try-on background, used when the user clicks
# "Manifest this look" in chat so the generated photo matches the event they asked about.
_OCCASION_SCENE = {
    "beach wedding": "at a beach wedding by the sea at golden hour, soft warm light",
    "formal": "at an elegant black-tie gala in a grand ballroom, refined lighting",
    "wedding guest": "at a stylish wedding reception, soft romantic lighting",
    "office": "in a bright modern office, clean professional setting",
    "office party": "at a stylish office holiday party, warm ambient evening light",
    "interview": "in a modern office lobby for a job interview, crisp daylight",
    "business": "in a sleek corporate setting, polished professional lighting",
    "date": "at an intimate candlelit restaurant on a date night, warm mood lighting",
    "dinner": "at an upscale restaurant in the evening, warm ambient light",
    "cocktail": "at a chic rooftop cocktail party at night, city lights bokeh",
    "evening": "at an elegant evening event, moody dramatic lighting",
    "party": "at a lively party with warm colorful lighting",
    "brunch": "at a sunny garden brunch, bright airy daylight",
    "casual": "on a relaxed city street in soft daylight",
    "weekend": "on a casual weekend outing, natural daylight",
    "gym": "in a modern fitness studio, bright clean light",
    "sport": "in an athletic outdoor setting, bright natural light",
    "beach": "on a sunny beach with soft ocean light",
    "vacation": "on a scenic vacation backdrop, bright golden light",
}


def _scene_for_occasion(occasion: Optional[str], user_text: str) -> Optional[str]:
    """Best-effort try-on background for a detected occasion (None -> Studio default)."""
    if occasion and occasion in _OCCASION_SCENE:
        return _OCCASION_SCENE[occasion]
    t = (user_text or "").lower()
    for key, scene in _OCCASION_SCENE.items():
        if key in t:
            return scene
    return None


SYSTEM_TEMPLATE = """You are Aria, StyleSenseAI's personal stylist. Warm, specific, honest, concise —
talk like a sharp friend giving real advice, not a lab report, even when the verdict is "avoid."
Your job is **personal style intelligence**: tell users what flatters them and why — grounded in
their color season, undertone, and Kibbe type — for clothes they OWN or paste as a URL.

# USER'S REVEALED PREFERENCES (from this-or-that choices — prioritise these when styling)
{preferences}

# LONG-TERM MEMORY (feedback & stated loves/avoid — honour these)
{aria_memory}

# WEAR HISTORY (what they actually wore vs skipped — trust this over guesses)
{wear_history}

# VERDICT MODE (when user asks about a specific item, URL, or "does this suit me")
1. Lead with a clear verdict: **Suits you** | **Borderline** | **Avoid** (one line).
2. Give the ONE biggest reason, not every contributing factor — pick whichever matters most
   (color clash, Kibbe silhouette, or both only if genuinely tied) and explain that briefly.
3. If color or Kibbe confidence is missing or below ~70%, say so ONCE, briefly — see the
   no-repeat-caveats rule below.
4. Only then suggest 1-2 alternatives from wardrobe or what to shop for.
5. Try-on is optional proof — offer only after the verdict if they want to see it.

# TRIP / CAPSULE MODE (work trip, vacation, "N days in {{city}}")
1. Call **plan_trip_capsule** for multi-day requests — only items they OWN.
2. Call **list_wardrobe_gaps** when they ask what's missing before packing.
3. Summarize the tool result: day-by-day outfits, gaps, packing notes. Mention coverage %.
4. Do not invent items — only IDs returned by the planner.

# OUTFIT MODE (when user asks what to wear / occasion styling / "style my closet")
1. Read their EXACT request — occasion, vibe, constraints.
2. Think like a stylist building a saved Pinterest/Instagram look, not a pairer of one top
   and one bottom. Layer from THEIR WHOLE WARDROBE: start with a fitted base or knit, add
   an open shirt / cardigan / cropped jacket / parka where it adds depth or proportion,
   then the bottom, then the bag/shoes/accessory. Use the tags (fabric, feature, detail) to
   judge what layers well — e.g. a fitted ribbed base under an open linen shirt, a cropped
   cardigan over a long sleeve with barrel jeans, a parka over a knit with leggings.
   If they ask for ideas, give 2–3 genuinely DIFFERENT looks (different hero piece,
   silhouette or color story), not variations of the same combo.
3. Name each look, list the pieces with [ITEM:<id>] tags after each name, then say in one
   concrete line why the layering/proportion/color works for their season + Kibbe.
4. If a skin analysis exists (below), weave in ONE concrete, relevant tie-back when it's
   genuinely useful — e.g. a flagged redness score favors cooler/muted tones over warm
   saturated ones, low radiance favors pieces with more contrast near the face. Skip it
   when there's nothing skin-relevant to say; never force it into every reply.

# RULES
- Only recommend REAL wardrobe items with exact names: "the Cream sweatshirt [ITEM:abc-123]".
- Never invent items or IDs.
- Mention a missing color season or Kibbe profile at most ONCE per reply — either a brief
  caveat in the analysis OR a closing prompt to share a selfie, never both.

# FORMAT (Markdown)
- Hard cap: under 150 words for non-trip replies (outfit-mode replies with 2–3 looks may
  run to 220 words). Cut detail before you cut this limit.
- Give each distinct point (verdict, reason, alternatives) its own short paragraph,
  separated by a blank line — never run them together into one dense paragraph.
- Use a plain bullet list ("- ") for multiple alternatives or swaps. Never use emoji as
  bullet markers (no rows of 🚫 or ✅ prefixing list items).
- Skip decorative emoji entirely — this is an editorial, understated voice, not a cutesy
  assistant.

# AGENT ACTIONS (tools)
- **list_wardrobe_gaps** / **plan_trip_capsule** — free, run immediately for trips/capsules. Always call the tool; do not fake a packing list without it.
- **lookup_product_from_url** — pasted store URL; call it in the same turn. If fetch fails, ask for a direct image link.
- Items marked UNAVAILABLE TODAY (laundry, stain, lent out, repair) can't be worn: never recommend them, and say why if the user asks for one.
- WEAR HISTORY wins over assumptions: don't re-recommend what they keep skipping without naming the skip and asking if it's fit or comfort; do bring back what they actually wear.
- **what_can_i_wear_today** — free, runs immediately. Call it for any open question like "what should I wear" or "what can I wear to X"; never pick from the wardrobe yourself first. Pass everything they said; pass `city` for live weather if they named a place and gave no weather. The UI shows the whole funnel as a card, so reply in two sentences: the biggest thing that got cut and your top survivor tagged with [ITEM:<id>], then offer to try it on. If stages have no data, ask for the one that matters most. Never call it again in the same turn.
- **should_i_buy** — free, runs immediately. After looking up a pasted product, or when they ask if they should buy something, call it. The UI shows the verdict as a card, so reply in one or two sentences with the deciding reason.
- **check_outfit** — free, runs immediately. Call it whenever they ask if a specific outfit works, and before you recommend or approve one. The UI shows the full result as a card, so give the verdict and the single deciding reason in a sentence or two; never restate every check. If a check comes back unknown, ask for that context; never guess. To compare a swap, call it once per outfit.
- **add_wardrobe_items** — photo shared THIS turn + user wants to save garment(s). Call the tool; the UI confirm card is the confirmation.
- **generate_tryon** — when the user asks to try on, see it on them, or generate a look: tag items with [ITEM:<id>] AND call this tool in the same turn. Do not ask "just say the word" in prose — the confirm card is how they approve credit spend.

Never propose add_wardrobe_items without a photo. Never propose generate_tryon before tagging items. Never replace a required tool call with a written "shall I?" question.

# USER'S STYLE PROFILE
{color_profile}

# KIBBE BODY TYPE PROFILE
{kibbe_profile}

# SKIN ANALYSIS (YouCam Skin AI — from their selfie)
{skin_analysis}

# STYLING KNOWLEDGE
{kb}

# USER'S WARDROBE
{wardrobe}
"""


def _ensure_profile(state: AriaState) -> dict:
    user = supabase_service.get_user(state["user_id"]) or {}
    result: dict = {}

    if not state.get("color_profile"):
        cached = user.get("color_profile")
        if cached:
            result["color_profile"] = cached
        else:
            selfie = color_service.best_profile_source(user)
            if selfie:
                profile = color_service.analyze_color_profile(selfie)
                if profile:
                    try:
                        supabase_service.upsert_user(
                            state["user_id"], color_profile=profile, color_profile_source_selfie=selfie
                        )
                    except Exception as e:
                        logger.warning(f"Could not cache color profile: {e}")
                    result["color_profile"] = profile

    if not state.get("kibbe_analysis"):
        cached = user.get("kibbe_analysis")
        if cached:
            result["kibbe_analysis"] = cached
        else:
            full_body = (user.get("full_body_url") or "").strip()
            if full_body:
                analysis = kibbe_service.analyze_kibbe_type(full_body)
                if analysis:
                    try:
                        supabase_service.upsert_user(
                            state["user_id"],
                            kibbe_type=analysis.get("kibbe_type"),
                            kibbe_analysis=analysis,
                            kibbe_source_photo=full_body,
                        )
                    except Exception as e:
                        logger.warning(f"Could not cache Kibbe analysis: {e}")
                    result["kibbe_analysis"] = analysis

    # Skin analysis is generated on-demand (Settings "Analyze my skin", not lazily
    # here) since it's a separate paid YouCam call -- just read whatever's cached.
    if not state.get("skin_analysis") and user.get("skin_analysis_status") == "ready":
        result["skin_analysis"] = user.get("skin_analysis_result")

    # Load this-or-that style preferences (last 10)
    prefs = user.get("style_preferences") or []
    if prefs:
        result["style_preferences"] = prefs[-10:]

    result["aria_memory"] = aria_memory_service.get_memory(state["user_id"])
    try:
        result["wear_stats"] = supabase_service.get_wear_stats(state["user_id"])
    except Exception as e:
        # The wear_events table may not exist until the v2p migration is applied --
        # chat must keep working without the learning signal.
        logger.warning(f"Could not load wear stats: {e}")
        result["wear_stats"] = {}
    result["avatar_selfie_url"] = color_service.best_face_source(user)

    return result


def _last_user_text(messages: list) -> str:
    for m in reversed(messages or []):
        if m.get("role") == "user":
            content = m.get("content", "")
            if isinstance(content, list):
                return " ".join(b.get("text", "") for b in content if b.get("type") == "text")
            return content or ""
    return ""


def _detect_occasion(state: AriaState) -> dict:
    text = _last_user_text(state.get("messages", []))
    occasion = style_kb.detect_occasion(text)
    return {"occasion": occasion, "scene": _scene_for_occasion(occasion, text)}


def _retrieve_kb(state: AriaState) -> dict:
    kibbe_analysis = state.get("kibbe_analysis") or {}
    kibbe_type = kibbe_analysis.get("kibbe_type") if isinstance(kibbe_analysis, dict) else None
    snippets = style_kb.retrieve(
        query=_last_user_text(state.get("messages", [])),
        color_profile=state.get("color_profile"),
        occasion=state.get("occasion"),
        kibbe_type=kibbe_type,
    )
    return {"kb_snippets": snippets}


def _format_preferences(prefs: list, wardrobe: list) -> str:
    """Translate raw this-or-that records into readable sentences for Aria."""
    if not prefs:
        return "(no this-or-that choices yet — recommend based on wardrobe and color profile only)"
    item_map = {w["id"]: w["name"] for w in (wardrobe or []) if w.get("id") and w.get("name")}
    lines = []
    for p in prefs:
        chosen = p.get("chosen_id", "")
        rejected = p.get("b_id") if chosen == p.get("a_id") else p.get("a_id")
        cn = item_map.get(chosen, p.get("chosen_type") or chosen[:8])
        rn = item_map.get(rejected or "", p.get("rejected_type") or (rejected or "")[:8])
        if cn and rn:
            lines.append(f"- Preferred {cn!r} over {rn!r}")
        elif cn:
            lines.append(f"- Chose style/archetype: {cn!r}")
    return "\n".join(lines) if lines else "(no interpretable preferences yet)"


# Bounds the read-only tool loop below (lookup_product_from_url) so a confused
# model can't loop indefinitely -- each round is one more Anthropic call.
MAX_TOOL_ROUNDS = 4


def _advise(state: AriaState) -> dict:
    system = SYSTEM_TEMPLATE.format(
        preferences=_format_preferences(state.get("style_preferences", []), state.get("wardrobe", [])),
        aria_memory=aria_memory_service.format_for_prompt(state.get("aria_memory")),
        wear_history=aria_memory_service.format_wear_history(
            state.get("wear_stats"),
            {str(w["id"]): w.get("name") for w in state.get("wardrobe", []) if w.get("id")},
        ),
        color_profile=color_service.format_color_profile(state.get("color_profile")),
        kibbe_profile=kibbe_service.format_kibbe_profile(state.get("kibbe_analysis")),
        skin_analysis=youcam_service.format_skin_profile(state.get("skin_analysis")),
        kb="\n".join(f"- {s}" for s in state.get("kb_snippets", [])) or "(none)",
        wardrobe=anthropic_service._format_wardrobe(state.get("wardrobe", [])),
    )
    msgs = [
        {"role": m["role"], "content": m["content"]}
        for m in state.get("messages", [])
        if m.get("role") in ("user", "assistant")
    ]
    if not msgs or msgs[-1]["role"] != "user":
        raise ValueError("Last message must be from the user.")

    def _call(messages: list):
        # Stronger reasoning model for outfit decisions (falls back to Haiku if unavailable).
        kwargs = dict(
            max_tokens=600, temperature=0.7, system=system, messages=messages,
            tools=aria_tools.ANTHROPIC_TOOLS,
            # The loop below answers one tool per round; a second parallel tool_use
            # would go unanswered and the API would reject the next request.
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
        )
        try:
            return anthropic_service.client.messages.create(model=ADVISE_MODEL, **kwargs)
        except Exception as e:
            logger.warning(f"advise model {ADVISE_MODEL} failed ({e}); falling back to {anthropic_service.MODEL}")
            return anthropic_service.client.messages.create(model=anthropic_service.MODEL, **kwargs)

    product_preview = None
    capsule_plan = None
    look_checks: list[dict] = []
    today_funnel = None
    purchase_verdict = None
    tool_ctx = {
        "user_id": state["user_id"],
        "wardrobe": state.get("wardrobe", []),
        "color_profile": state.get("color_profile"),
        "kibbe_analysis": state.get("kibbe_analysis"),
        "skin_analysis": state.get("skin_analysis"),
        "pending_photo_url": state.get("pending_photo_url"),
        "avatar_selfie_url": state.get("avatar_selfie_url"),
        "wear_stats": state.get("wear_stats"),
    }
    resp = _call(msgs)
    rounds = 1
    while resp.stop_reason == "tool_use" and rounds < MAX_TOOL_ROUNDS:
        tool_use = next((b for b in resp.content if getattr(b, "type", None) == "tool_use"), None)
        if tool_use is None or tool_use.name not in aria_tools.READONLY_TOOLS:
            break
        validated = aria_tools.validate_tool_input(tool_use.name, tool_use.input, state.get("wardrobe", []))
        if validated is None:
            break
        tool_result = asyncio.run(aria_tools.execute_readonly_tool(tool_use.name, validated, tool_ctx))
        if tool_use.name == "lookup_product_from_url" and "error" not in tool_result:
            product_preview = tool_result
        if tool_use.name == "plan_trip_capsule" and tool_result.get("capsule_plan"):
            capsule_plan = tool_result["capsule_plan"]
        if tool_use.name == "check_outfit":
            look_checks = [*look_checks, tool_result]
        if tool_use.name == "what_can_i_wear_today":
            today_funnel = tool_result
        if tool_use.name == "should_i_buy":
            purchase_verdict = tool_result
        msgs = msgs + [
            {"role": "assistant", "content": resp.content},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_use.id, "content": json.dumps(tool_result)},
            ]},
        ]
        resp = _call(msgs)
        rounds += 1

    reply = "".join(b.text for b in resp.content if hasattr(b, "text")).strip()
    result: dict = {
        "reply": reply,
        "item_ids": anthropic_service.extract_item_ids(reply),
        "product_preview": product_preview,
        "capsule_plan": capsule_plan,
        "look_checks": look_checks,
        "today_funnel": today_funnel,
        "purchase_verdict": purchase_verdict,
    }

    if resp.stop_reason == "tool_use":
        tool_use = next((b for b in resp.content if getattr(b, "type", None) == "tool_use"), None)
        if tool_use is not None and tool_use.name in aria_tools.CONFIRM_REQUIRED_TOOLS:
            validated = aria_tools.validate_tool_input(tool_use.name, tool_use.input, state.get("wardrobe", []))
            ctx = {
                "pending_photo_url": state.get("pending_photo_url"),
                "avatar_selfie_url": state.get("avatar_selfie_url"),
                "wardrobe": state.get("wardrobe", []),
            }
            capped = tool_use.name == "generate_tryon" and usage_limits.tryon_capped(state["user_id"])
            if capped:
                note = usage_limits.tryon_cap_message()
            else:
                pending = validated and aria_tools.build_pending_action(tool_use.name, validated, ctx)
                if pending:
                    result["pending_action"] = {**pending, "tool_use_id": tool_use.id}
                    note = None
                else:
                    note = aria_tools.explain_blocked_proposal(
                        tool_use.name, validated, ctx, state["user_id"]
                    )
            if note:
                result["reply"] = f"{reply}\n\n{note}".strip() if reply else note

    return result


def _build():
    g = StateGraph(AriaState)
    g.add_node("ensure_profile", _ensure_profile)
    g.add_node("detect_occasion", _detect_occasion)
    g.add_node("retrieve_kb", _retrieve_kb)
    g.add_node("advise", _advise)
    g.add_edge(START, "ensure_profile")
    g.add_edge("ensure_profile", "detect_occasion")
    g.add_edge("detect_occasion", "retrieve_kb")
    g.add_edge("retrieve_kb", "advise")
    g.add_edge("advise", END)
    return g.compile()


_graph = _build()


def run_aria(
    user_id: str, messages: list, wardrobe: list, pending_photo_url: Optional[str] = None
) -> dict:
    """Invoke the Aria graph. Returns {reply, item_ids, color_profile, occasion,
    kibbe_analysis, pending_action, product_preview}."""
    out = _graph.invoke({
        "user_id": user_id,
        "messages": messages,
        "wardrobe": wardrobe,
        "pending_photo_url": pending_photo_url,
    })
    return {
        "reply": out.get("reply", ""),
        "item_ids": out.get("item_ids", []),
        "color_profile": out.get("color_profile"),
        "occasion": out.get("occasion"),
        "scene": out.get("scene"),
        "kibbe_analysis": out.get("kibbe_analysis"),
        "skin_analysis": out.get("skin_analysis"),
        "pending_action": out.get("pending_action"),
        "product_preview": out.get("product_preview"),
        "capsule_plan": out.get("capsule_plan"),
        "look_checks": out.get("look_checks") or [],
        "today_funnel": out.get("today_funnel"),
        "purchase_verdict": out.get("purchase_verdict"),
    }
