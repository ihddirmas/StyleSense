# The StyleSense Stylist Brain — README

> **Who this is for:** a junior backend engineer who knows Python, SQL, and HTTP,
> but has never touched an "agent", an "LLM", or "ML". Every term is explained
> from first principles the first time it appears.
>
> **What it covers:** (1) the bet behind StyleSense, (2) what is already built and
> where it lives in the repo, (3) what still needs to be built, and (4) every
> design decision with the reason behind it.

---

## 0. The one-paragraph version

Any fashion app will soon have AI try-on — you upload a photo, it shows the
clothes on you. That part is becoming a commodity. What is hard to copy is a
**stylist's brain**: a system that takes a real person's body, colouring, taste,
budget, weather, and *actual closet*, and reliably picks the **best outfit from
that person's own wardrobe** — and gets better every time they wear or skip
something.

StyleSense already has most of the brain's components. The trick is that most
of it is **ordinary Python (deterministic code)** — not machine learning. A
language model (Claude) is used as a *narrator and router*, not as the source of
truth. The newest piece is a **wear-event loop**: the app records what you
actually wore or skipped, and that signal nudges future ranking, the "what can
I wear today" funnel, and Aria's (the stylist chat assistant's) written advice.

---

## 1. The bet: why the brain matters more than try-on

Two products can use the same try-on API. Only one knows that:

- you are a **Soft Classic** (Kibbe body type) so a boxy cropped jacket fights
  your line;
- your season is **Deep Autumn**, so that specific mustard top flatters you and
  that icy blue one doesn't;
- it's **14°C and raining**, so the suede loafers are out;
- the **cream sweater** is in the laundry;
- you've **skipped the olive cargo pants twice** — maybe the fit is off, don't
  keep pushing them;
- you **wear the blue jeans constantly** — so build around them.

That list is the product. Try-on renders a photo; the brain decides *what* is
worth rendering.

---

## 2. Plain-English glossary

Read this once. Everything later uses these words.

| Term | What it means here |
|---|---|
| **LLM (large language model)** | Claude / Gemini — a model that writes text. It is *probabilistic*: the same input can give slightly different wording. It is good at language, not at guaranteed-correct math. |
| **Prompt** | The text you send to the LLM. In this repo the *system prompt* (`SYSTEM_TEMPLATE` in `backend/graphs/aria_graph.py`) is a long template filled with facts about the user, their wardrobe, rules, and memory. |
| **Token** | A chunk of text (~¾ of a word). Prompts and replies cost money per token, and there is a maximum size (the *context window*). |
| **Hallucination** | The LLM confidently invents something — e.g. recommends a "red blazer" you don't own, with a made-up ID. The codebase actively prevents this (see D5). |
| **Agent** | An LLM that can take *actions* in a loop instead of only replying: it decides to call a function (a **tool**), reads the result, then continues. Aria is implemented as a small **LangGraph** graph — think "state machine": each node is a Python function that reads/updates a shared dictionary (`AriaState`). |
| **Tool / function calling** | The LLM outputs "please run `check_outfit` with these arguments". Our Python code validates the arguments server-side, runs the function, and feeds the result back. The LLM never runs code itself. |
| **Human-in-the-loop** | For actions that spend money or change data (add items, generate a try-on), the agent *proposes* and the UI shows a **confirmation card**. Nothing executes until the user confirms. |
| **Memory** | Facts carried into later conversations. Here it is a JSON blob on the user's row (`users.aria_memory`) pasted into the prompt — no database magic. |
| **RAG / embedding / vector DB** | The usual "give an LLM knowledge" stack: turn text into a numeric vector (embedding), store vectors, search by similarity. **StyleSense deliberately does not use this yet** — see D2. |
| **Deterministic** | Same input → same output, every time. Plain Python functions are deterministic. This is where all ranking and "verdicts" live. |
| **Heuristic** | A hand-written rule of thumb (e.g. "add +1 for an item the user wore recently"). Honest, explainable, debuggable — and the right first step before learning from data. |
| **Eval** | A repeatable test set with expected answers, used to measure whether a change made recommendations better or worse. StyleSense does not have one yet — that is the biggest gap (see §5). |

---

## 3. Architecture at a glance

Four layers, each with a clear job. The guiding rule is **"deterministic code
decides; the LLM explains and routes."**

```
┌───────────────────────────────────────────────────────────────────┐
│  LAYER 4 — FEEDBACK (what actually happened)                      │
│  wear_events table: wore / skipped / loved / disliked             │
│  verdict thumbs up/down, this-or-that preferences                 │
└───────────────▲───────────────────────────────────────────────────┘
                │  signals flow back into ranking + prompt
┌───────────────┴───────────────────────────────────────────────────┐
│  LAYER 3 — ARIA (the talking stylist)                             │
│  graphs/aria_graph.py — LangGraph state machine                   │
│  nodes: ensure_profile → detect_occasion → retrieve_kb → advise   │
│  calls tools (check_outfit, what_can_i_wear_today, ...)           │
└───────────────▲───────────────────────────────────────────────────┘
                │  prompts filled with facts from layers 1 & 2
┌───────────────┴───────────────────────────────────────────────────┐
│  LAYER 2 — DETERMINISTIC OUTFIT ENGINES (the actual taste)        │
│  outfit_combo_service  — generate + rank looks                    │
│  suitability_service   — colour & silhouette verdicts             │
│  look_check_service    — 7 pass/fail checks per outfit            │
│  today_service         — elimination funnel → top 3 survivors     │
│  capsule_service       — packing lists + wardrobe gaps            │
└───────────────▲───────────────────────────────────────────────────┘
                │  facts read by SQL
┌───────────────┴───────────────────────────────────────────────────┐
│  LAYER 1 — FACTS ABOUT THE USER (stored, cached)                  │
│  colour season/undertone, Kibbe body type, skin analysis,         │
│  style preferences, budget, wardrobe items, item availability     │
└───────────────────────────────────────────────────────────────────┘
```

Why this shape works: layers 1–2 are cheap, repeatable, testable with plain
pytest, and never invent anything. Layer 3 adds natural language on top so the
user doesn't have to press buttons. Layer 4 closes the loop so the brain
improves with use.

---

## 4. What is already built

### 4.1 Facts about the user (Layer 1)

| Fact | Where it is produced | Where it is stored | Notes |
|---|---|---|---|
| **Colour profile** (season, undertone, contrast) | `backend/services/color_service.py` → `analyze_color_profile(selfie_url)` — one Claude vision call | `users.color_profile` (JSONB), cached alongside the selfie it came from | `_validate_coherence()` catches impossible combos (e.g. warm undertone + Winter) and corrects them. |
| **Kibbe body type** (13 types) | `backend/services/kibbe_service.py` → `analyze_kibbe_type(full_body_url)` — one Claude vision call | `users.kibbe_analysis` + `users.kibbe_type` | Normalises name variants (`"soft dramatic"` → `soft_dramatic`). `get_type_reference()` returns the type's best/avoid lines. |
| **Skin analysis** (measured skin hex) | YouCam Skin AI, triggered on demand from Settings | `users.skin_analysis_result` when status is `ready` | Optional. If present, near-face colours are graded against measured skin hex instead of the estimated season. |
| **Style preferences** | "This-or-that" swipes → `POST /api/stylist/this-or-that` | `users.style_preferences` | The last 10 are injected into Aria's prompt. |
| **Wardrobe items** | Manual add, URL scrape, photo vision (`wardrobe_vision_service`) | `wardrobe_items` table | Each item carries name, category, colour, tags (`fabric:`, `feature:`, `detail:`), status (available / laundry / stain / lent / repair / needs_iron). |
| **Availability** | Wardrobe UI → `WardrobeStatusRequest` | item's status field | Treated as a **hard fact** by `look_check_service`: laundry/stain/lent/repair can never be recommended. |
| **Long-term memory** | Feedback endpoints → `aria_memory_service.py` | `users.aria_memory` JSONB | Caps: 50 feedback entries, 30 loves, 30 avoids. |

All of these are *facts*, not guesses by the LLM at chat time. The LLM analyses
the selfie/body photo once; the result is stored and re-used.

### 4.2 The deterministic outfit engines (Layer 2)

These are plain Python functions — zero network, zero LLM, zero cost.

**`suitability_service.py` — "does this item suit this person?"**
- `get_color_verdict(item_color, color_profile)` compares the item colour to the
  season's palette words / hex table using a small built-in colour vocabulary.
- `get_silhouette_verdict(item, kibbe_ref)` compares the item's tags and
  silhouette words to the Kibbe type's `favor` / `avoid` lists using **word
  overlap on tokens** (`_tokenize` → sets of words). No ML — just matching.
- `score_items(items, color_profile, kibbe_ref)` = `+1` per flattering piece,
  `-1` per "reconsider" piece, on colour always and silhouette when a Kibbe
  reference is available.

**`outfit_combo_service.py` — builds and ranks candidate looks**
- `generate_candidate_combos()` pairs every top with every bottom, adds each
  dress, optionally appends the single best shoe, and sorts by score. Capped at
  `MAX_CANDIDATES = 8`.
- `_compose_looks()` / `generate_layered_looks()` build full layered looks
  (base + layer + bottom + accessory/shoes) with bonuses for a coherent colour
  story, layering, proportion, occasion, and style.
- `select_diverse_looks()` dedupes so the five presented looks (`MAX_CAPTIONED`)
  don't all share the same hero piece.
- The LLM only writes look names/captions — and if it's unavailable,
  `_fallback_title()` / `_fallback_caption()` produce deterministic text.
- **Wear nudge:** `_wear_adjustment()` adds `+1` per item worn recently (max
  `+2`) and `-1` per item skipped on 2+ distinct days (max `-2`).

**`look_check_service.py` — the 7 checks on any outfit**
For one or more items, `check_outfit()` runs:

| Check | Type | Asks |
|---|---|---|
| `weather` | soft | Is this right for temp/rain? |
| `availability` | **hard** | Is everything clean & ready (not laundry/stain/lent/repair)? |
| `color_on_you` | soft | Does each near-face colour flatter the user's season/skin? |
| `color_together` | soft | Do the pieces' colours work as an outfit? |
| `shape` | soft | Do the silhouettes match the user's Kibbe/body type? |
| `occasion` | **hard** | Is the outfit appropriate for the occasion? |
| `footwear` | **hard** | Can they walk/commute in these shoes, in this rain? |

Each check returns `PASS`, `WARN`, `FAIL`, or `UNKNOWN` (missing context) with
human-readable reasons. Overall verdict: any FAIL → `skip`, any WARN → `tweak`,
otherwise `wear`. Confidence = fraction of checks that had enough data.

**`today_service.py` — the "what can I wear today" elimination funnel**
- Enumerates every base (top × bottom, or dress) × shoes × optional outerwear.
  If that exceeds `MAX_COMBOS = 300`, it samples 300 with a **fixed seed**
  (`random.Random(7)`) so the same closet/context always gives the same answer.
- Runs every combo through `look_check_service`.
- Eliminates stage by stage: **hard stages** (`availability`, `occasion`,
  `footwear`) always cut FAILs; **soft stages** (`weather`, `color_on_you`,
  `color_together`, `shape`) cut while something remains — and if a soft stage
  would cut everything, it keeps everything flagged with a warning instead of
  leaving the user with nothing to wear.
- Records per-stage `before`, `cut`, `kept_with_warning`, top 3 reasons, and a
  `no_data` status so the UI can ask for the missing context (e.g. temperature).
- Ranks survivors by `_score()`: fewest warnings, then items actually worn, then
  fewest repeatedly-skipped items, then most passes, then a stable ID tiebreak.
- Returns up to `MAX_SURVIVORS = 3` diverse survivors (different main piece).

**`capsule_service.py`** — `list_wardrobe_gaps()` and `plan_trip_capsule()`:
multi-day packing plans and gap analysis using only items the user owns.

**`style_kb.py` + `backend/data/` JSON files** — the curated styling knowledge
base (`style_knowledge.json`, `kibbe_knowledge.json`). `detect_occasion(text)`
is a deterministic keyword match; `retrieve()` pulls relevant snippets and
injects them into Aria's prompt.

**`weather_service.py`** — live weather by city for the weather check/funnel.

### 4.3 Aria, the agent (Layer 3)

File: `backend/graphs/aria_graph.py`; called from `POST /api/stylist/chat` in
`backend/routers/stylist.py`.

It is a **LangGraph state machine** over `AriaState` (a TypedDict). The graph is
four nodes:

1. **`ensure_profile`** — loads cached colour/Kibbe/skin profiles; if a colour
   or Kibbe profile is missing but a selfie/full-body photo exists, runs the
   analysis once and caches it. Loads `style_preferences`, `aria_memory`, and
   `wear_stats` (the wear-stats load is wrapped in `try/except` so chat keeps
   working before the `wear_events` migration is applied anywhere).
2. **`detect_occasion`** — deterministic keyword match from the latest user
   message → occasion + a matching try-on scene description.
3. **`retrieve_kb`** — pulls style + Kibbe snippets from `style_kb`.
4. **`advise`** — builds the system prompt (profile facts, Kibbe, skin,
   knowledge snippets, wear history, memory, fashion rules, the user's full
   wardrobe list) and calls Claude (`claude-sonnet-4-6` by default,
   `ARIA_ADVISE_MODEL` override). Supports a **bounded tool loop**: the model can
   ask for tools, we validate and run them, feed results back, and round-trip at
   most a fixed number of times so a confused model can't loop forever.

**The 8 tools** (`backend/services/aria_tools.py`):

| Tool | Cost / risk | What it does |
|---|---|---|
| `lookup_product_from_url` | read-only | Fetch a pasted store URL, extract product info. |
| `list_wardrobe_gaps` | read-only | Deterministic gap analysis. |
| `plan_trip_capsule` | read-only | Multi-day capsule packing plan. |
| `check_outfit` | read-only | Runs the 7-check evaluation on a named outfit. |
| `what_can_i_wear_today` | read-only | Runs the elimination funnel (passes `wear_stats`). |
| `should_i_buy` | read-only | Purchase verdict for a product vs. the user's wardrobe. |
| `add_wardrobe_items` | **confirm-required** | Adds detected garments to the wardrobe. |
| `generate_tryon` | **confirm-required** | Spends credits to generate a try-on. |

**Safety rails around the agent:**
- `READONLY_TOOLS` run immediately. `CONFIRM_REQUIRED_TOOLS` become a
  **pending action** persisted server-side (`create_stylist_tool_call_proposal`);
  `POST /api/stylist/tool-confirm` executes *what the server stored*, never
  what the browser sends back.
- Every tool input is validated by `validate_tool_input()` before use (item IDs
  must belong to the user's wardrobe, categories must be valid, etc.).
- The prompt forbids inventing items or IDs and requires real items to be tagged
  `[ITEM:<id>]` so the UI can render the right card/thumbnail.
- `WEAR HISTORY wins over assumptions`: the prompt tells Aria not to keep
  pushing items the user keeps skipping, and to bring back what they actually
  wear.
- `[ITEM:<id>]` tags in chat are parsed into `item_ids`; photos shared in chat
  are either embedded as vision blocks or described first.

**Other stylist endpoints** (`backend/routers/stylist.py`): `/feedback`,
`/memory`, `/verdict`, `/look-check`, `/color-profile`, `/kibbe-profile`,
`/suggestions`, `/this-or-that`, `/sessions*` (session persistence API exists,
frontend wiring is incomplete), `/opening-note`, `/wear-events`, `/wear-stats`.

### 4.4 Memory and feedback (Layer 4, part 1)

`backend/services/aria_memory_service.py` stores a small JSON object on the
user:

```json
{
  "verdict_feedback": [{"ts": "...", "rating": "up", "verdict": "...", "note": "..."}],
  "loves": ["..."],
  "avoid": ["..."],
  "budget_inr": null,
  "notes": []
}
```

- Thumbs-up/down with an optional note (`POST /api/stylist/feedback` →
  `append_verdict_feedback`) appends feedback and, when a note is present, adds
  it to `loves` or `avoid`.
- `format_for_prompt()` renders budget, last 8 loves, last 8 avoids, and last 5
  feedback entries into the `# LONG-TERM MEMORY` section of Aria's prompt.
- Caps keep the blob small: 50 feedback entries, 30 loves, 30 avoids.

### 4.5 The wear-event learning loop (Layer 4, part 2 — newest piece)

**The idea:** stop asking the user to rate us; observe what they *did*. "Wore"
and "skipped" are much harder signals to fake than a thumb.

**Schema** — `backend/supabase_schema_v2p_wear_events.sql`:

```sql
CREATE TABLE IF NOT EXISTS wear_events (
  id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  item_ids   UUID[] NOT NULL DEFAULT '{}',
  event      TEXT NOT NULL CHECK (event IN ('wore','skipped','loved','disliked')),
  source     TEXT NOT NULL DEFAULT 'stylist_chat',
  outfit_id  UUID REFERENCES outfits(id) ON DELETE SET NULL,
  note       TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX wear_events_user_created_idx ON wear_events (user_id, created_at DESC);
```

- **Append-only.** There are no UPDATE/DELETE policies (RLS). History can't be
  rewritten; a mistake is corrected by appending a new event.
- RLS policies (read-own, insert-own) are wrapped in a `DO $$ ... IF EXISTS
  (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') ...` block because
  Supabase has that role while the local Aurora-fallback Postgres does not —
  the same file applies cleanly to both.
- Applied so far to the **local Aurora-fallback DB** (smoke-tested: `POST
  /wear-events` 200, foreign item 400, `GET /wear-stats` 200 with joined item
  names). **Not yet applied to the Supabase project** — that needs the SQL run
  in the Supabase SQL Editor.

**Data access** — `backend/services/supabase_service.py`:
- `insert_wear_event(user_id, item_ids, event, source, outfit_id, note)`.
- `get_wear_stats(user_id, days=30)` — per item over the last 30 days, returns
  `{item_id: {worn_days, skipped_days, last_worn}}`. Counts
  `COUNT(DISTINCT created_at::date)` — i.e. **distinct days**, so tapping "wore"
  three times on one day still counts as one day.
- `get_recent_wear_events(user_id, limit=20)` — raw recent rows.

**API** — `backend/routers/stylist.py` + `WearEventRequest` in
`backend/models/schemas.py`:
- `POST /api/stylist/wear-events` — body `{item_ids[1..8], event: wore|skipped|
  loved|disliked, source?, outfit_id?, note?(≤240 chars)}`. Rate-limited
  (30/min), **checks every item id belongs to the user's wardrobe** (400
  otherwise), records a PostHog analytics event, and inserts the row.
- `GET /api/stylist/wear-stats` — per-item `worn_days`, `skipped_days`,
  `last_worn`, joined to real wardrobe names, sorted by strongest signal first.

**How the signal is consumed (three places):**
1. **Combo ranking** — `outfit_combo_service._wear_adjustment()`: `+1` per item
   worn in the window (capped `MAX_WORN_BONUS = 2`), `-1` per item skipped on
   2+ distinct days (capped `MAX_SKIP_PENALTY = 2`). No stats passed → `0`, so
   existing behaviour is unchanged for callers that don't pass any.
2. **Today funnel** — `today_service._score(..., wear_stats)` puts items worn
   recently earlier in tie-breaks and items skipped 2+ days later. Soft: it
   only reorders survivors, never hard-cuts.
3. **Aria's prompt** — `aria_memory_service.format_wear_history()` renders the
   top 8 items with real history as `- Cream sweater: worn 4 days, last worn
   2026-12-01`; injected as the `# WEAR HISTORY` section. `aria_tools.py` passes
   `wear_stats` into `what_can_i_wear_today`; `/opening-note` passes it too.

`loved` and `disliked` are accepted and stored today, but not yet read by stats
or ranking — they are there so the frontend can record them without a schema
change later (see §5).

**Tests** — `backend/tests/test_wear_events_unit.py` (12 pure unit tests, no
network/DB): caps, single skip doesn't penalize, repeated skips penalize,
combo ranking unchanged without stats, worn combo ranks above equal unworn
combo, skipped item combo drops, `format_wear_history` empty/lines/fallback.
Also verified: 29 existing unit tests still pass.

### 4.6 Where everything lives (file map)

| File | Role |
|---|---|
| `backend/graphs/aria_graph.py` | Aria state machine, prompt template, tool loop |
| `backend/services/aria_memory_service.py` | Long-term memory JSONB + wear history formatting |
| `backend/services/aria_tools.py` | Tool schemas, input validation, pending-action building |
| `backend/services/outfit_combo_service.py` | Candidate look generation, scoring, diversity, wear nudge |
| `backend/services/suitability_service.py` | Colour + silhouette verdicts, `score_items` |
| `backend/services/look_check_service.py` | 7 outfit checks, `check_outfit`, availability/wearability |
| `backend/services/today_service.py` | Elimination funnel, survivor ranking |
| `backend/services/capsule_service.py` | Trip capsule planner, wardrobe gaps |
| `backend/services/color_service.py` | Colour season analysis + coherence validation |
| `backend/services/kibbe_service.py` | 13-type Kibbe analysis + type references |
| `backend/services/style_kb.py` + `backend/data/*.json` | Curated styling knowledge base |
| `backend/services/supabase_service.py` | DB access incl. wear events |
| `backend/routers/stylist.py` | All Aria HTTP endpoints |
| `backend/models/schemas.py` | Request/response models incl. `WearEventRequest` |
| `backend/supabase_schema_v2p_wear_events.sql` | Wear events migration |
| `backend/tests/test_wear_events_unit.py` | Wear-loop unit tests |
| `frontend/app/stylist/page.tsx`, `frontend/store/ariaChat.ts` | Chat UI (where capture buttons will go) |

---

## 5. What still needs to be built

Ordered by what unblocks the brain fastest. Everything here is deliberately
plain engineering — no ML research required.

### P0 — required before the loop produces any data

1. **Frontend capture UI for wear events.**
   *Status: parked.* The backend exists, but only `curl`/tests can call it. Add
   "Wore it" / "Skipped" buttons on:
   - today-funnel survivor cards,
   - outfit suggestion cards,
   - try-on results,
   - chat replies that name an outfit.
   Each button calls `POST /api/stylist/wear-events` with the item ids and
   `source` (`today_funnel`, `outfit_suggestion`, `tryon`, `stylist_chat`).
   This was parked because the Gemini UX lane isn't authenticated; it can be
   done with any editor.
2. **Apply the migration to Supabase.** Run
   `backend/supabase_schema_v2p_wear_events.sql` in Supabase SQL Editor (or
   connect the Supabase MCP and run it there). Until then the production DB has
   no `wear_events` table and the backend's guarded calls silently no-op.
3. **An eval harness (golden set + scoreboard).**
   *Status: absent.* You cannot tell whether a ranking tweak helps without a
   fixed set of cases. Concretely:
   - ~20–50 labelled cases per body profile: wardrobe JSON + context → list of
     acceptable outfits (or "must not recommend item X").
   - A plain-python runner that calls the deterministic services (no LLM cost
     for the core ranking) and reports precision@3, hit-rate, and
     hard-failure counts.
   - Run it in CI on every PR touching `outfit_combo_service`,
     `today_service`, `look_check_service`, or `suitability_service`.
   Trigger to invest: immediately after the capture UI ships, and before any
   scoring change.

### P1 — makes the brain cover "most body types" and use the data well

4. **Wire the remaining wear signals into ranking.**
   `loved`/`disliked` are stored but unused. Decide what each means: `loved` as
   a strong positive item affinity (maybe +2 like worn), `disliked` as a strong
   negative (skip-like), and add "don't re-show the exact same outfit within N
   days" using `outfit_id` / item set matching.
5. **Fit intelligence, not just silhouette.**
   Today "body type" is a single Kibbe label + keyword matching on item tags.
   To genuinely work across body types, add:
   - **measurements** (height, shoulder, bust, waist, hip, inseam) and
     **garment measurements** (or at least size labels + fit notes) so a "fits"
     rule can be computed instead of guessed from tags;
   - **constraints as first-class filters**: modesty/hijab, sensory comfort
     (tags), mobility (wheelchair/seated), pregnancy, petite/tall proportions,
     "must be office-safe". These are hard/soft filters in `look_check_service`,
     not prompt hints;
   - **tag quality checks**: the silhouette check can only be as good as the
     wardrobe vision tags; add a review/confidence field and let users correct
     a tag.
6. **Turn wear data into simple preference scoring — only when there's data.**
   The hand-written `±2` nudge is correct for sparse data. When a user has
   enough events (e.g. 30+ distinct-day events), replace/augment it with a
   small, explainable model — e.g. logistic regression on features
   (item category, colour family, silhouette, tag overlap, recency, skip
   count) predicting "wore vs skipped". Train offline with `scikit-learn` if
   available, or plain gradient descent; store per-user or global weights; keep
   the heuristic as fallback below the data threshold. **Not** fine-tuning an
   LLM (see D16).
7. **Cold-start priors from aggregated wear data.**
   A brand-new user has zero history. Aggregate anonymised tag-level wear
   rates ("items tagged `fabric:linen` get skipped more in rainy weather",
   "wide-leg bottoms with cropped tops are worn often") across users once there
   are enough events, and use it as the initial nudge. Keep it at the tag level,
   never at the person level.

### P2 — depth, scale, and trust

8. **Wear-aware capsule/gap planner.**
   `plan_trip_capsule` and `list_wardrobe_gaps` currently ignore history. Use
   wear frequencies for rotation ("these 3 bottoms cover 5 days; you haven't
   worn this dress in 40 days") and cost-per-wear.
9. **Memory compaction and session continuity.**
   The `stylist_sessions` table + CRUD API exist; the chat UI doesn't persist
   sessions yet. Wire session saving, then add rolling conversation summaries
   when a thread gets long. A vector DB only becomes worth it when the user
   has hundreds of free-form notes/documents — not for a 200-item wardrobe.
10. **Recommendation → outcome observability.**
    Log which outfit was *shown* (impression), not just what was worn, so you
    can compute "shown-worn rate per source" and close the loop honestly
    (`wear-events` already has `source`; add an impressions table or reuse
    PostHog).
11. **Prompt budget guard.**
    Wardrobe text, memory, wear history, KB snippets all go into the prompt.
    Add a token estimate and truncation rule so a 500-item closet can't blow
    the budget or crowd out instructions.

### P3 — later, only with evidence

12. **Retrieval upgrade (embeddings/vector DB).** Only if wardrobe/product
    notes grow into long unstructured text that doesn't fit in the prompt or
    SQL filters. See D2.
13. **Multi-user collaborative filtering** (item co-occurrence across users).
    Needs a privacy design and real volume; not before item 6 works.
14. **LLM-as-judge only as a supplement.** Never as the primary ranking signal;
    useful for tone/caption review once the deterministic eval exists.

### Explicitly NOT on the roadmap (and why)

- **Fine-tuning your own LLM.** You don't have the data, it's expensive to
  retrain, and it makes ranking opaque and un-debuggable. The brain's brain is
  deterministic code; the LLM is the interface.
- **Letting the LLM pick outfits freely.** Same reason: unverifiable, can
  hallucinate items, costs tokens every time, and can't be unit-tested.
- **Vector DB now.** No unstructured corpus to retrieve from. (D2)
- **Replacing `look_check_service` with an LLM verdict.** The 7 checks are
  explainable, free, fast, and testable; an LLM would be slower, noisier, and
  impossible to pin down in a test.

---

## 6. Decisions and why (design records)

Each entry: **Decision → Why → Trade-off → Revisit when.**

### D1. Deterministic code decides; the LLM narrates and routes
**Decision:** All scoring, verdicts, checks, and the final outfit ordering live
in plain Python (`suitability_service`, `outfit_combo_service`,
`look_check_service`, `today_service`). Claude is used for vision analysis once
(and cached), for writing captions/advice, and for deciding which tool to call.
**Why:** LLM output is probabilistic and can't be trusted to do arithmetic or
respect constraints (laundry status, budget, hard avoids). Python is testable,
free, instant, and explainable ("why did it pick this?" → read the score).
An LLM narrating a Python verdict can't hallucinate a wrong verdict as easily,
and every rule has a unit test.
**Trade-off:** More hand-written rules to maintain; the model can't "intuit"
unusual combinations outside the rules.
**Revisit when:** the eval harness shows the deterministic score is the
bottleneck — then add learned ranking *features* (D-wear/§5.6), not LLM
decision-making.

### D2. Prompt stuffing + SQL, no vector DB or embeddings
**Decision:** User facts, wardrobe, memory, and KB snippets are loaded by SQL
and pasted into the prompt. There is no embedding/vector search anywhere in the
repo.
**Why:** (a) A wardrobe is structured rows we can filter precisely
(`category`, `status`, owner) — vector similarity would return fuzzy matches and
could miss exact IDs. (b) At this scale (tens to low hundreds of items) the
whole wardrobe fits in the prompt/code, so retrieval would add an external
dependency for no accuracy gain. (c) No embedding vendor cost or second index to
keep in sync. (d) Deterministic retrieval is easier to test.
**Trade-off:** Prompt size grows linearly with wardrobe size; free-form notes
or product catalogs won't fit.
**Revisit when:** users have hundreds of long notes/documents, or the product
catalog becomes a search corpus — then add embeddings for *that* corpus only.

### D3. Knowledge base is JSON + keyword retrieval, not a model
**Decision:** `style_knowledge.json` and `kibbe_knowledge.json` are curated
files; `style_kb.detect_occasion()` and `retrieve()` match keywords.
**Why:** Domain knowledge changes rarely, and exact snippet injection keeps the
LLM grounded in a small reviewed set of facts. No training or fine-tuning; a
curator can edit JSON.
**Trade-off:** Keyword matching misses paraphrases; the JSON needs maintenance.
**Revisit when:** users phrase occasions in ways keyword matching misses
(often enough to matter in logs).

### D4. Tools, not free-form actions; server-side validation
**Decision:** Aria can only act through the 8 declared tools in
`aria_tools.py`; arguments are validated server-side (`validate_tool_input`),
and read-only vs confirm-required is explicit.
**Why:** Tools are the narrow waist between "language model says something" and
"system does something". Validation prevents prompt-injected or confused
arguments (a foreign item ID, an invalid category) from touching the DB. This is
also the standard agent security model: the model can ask, the server decides.
**Trade-off:** Every new capability needs a tool definition + validator.
**Revisit when:** never remove this; extend the tool list carefully.

### D5. Real items are `[ITEM:<uuid>]` tags; the LLM is forbidden from inventing
**Decision:** Aria must name real wardrobe items with exact names and attach
`[ITEM:<id>]`; the prompt says never invent items or IDs; the router parses
those tags into `item_ids` so the UI renders real thumbnails.
**Why:** This is the anti-hallucination contract. If the model can only point
at IDs that existed in its prompt, the worst case is bad *taste*, not a
fictional product or a nonexistent image. The UI also needs IDs to render
cards/try-on.
**Trade-off:** Replies are constrained; typos in an ID won't render (by
design).
**Revisit when:** never weaken; add a validator test for every reply format
change.

### D6. Human-in-the-loop for money/data side effects
**Decision:** `add_wardrobe_items` and `generate_tryon` are confirm-required.
The model proposes; the server persists the exact proposal; the UI shows a
confirmation card; `POST /tool-confirm` executes only the stored proposal.
**Why:** These actions change the wardrobe or spend try-on credits. A wrong
proposal should cost the user a click, not money or bad data. Persisting the
proposal server-side means a tampered client can't substitute a different
action at confirm time.
**Trade-off:** Extra turn and table/state to manage.
**Revisit when:** never remove for spend actions; read-only tools can stay
free-running.

### D7. Bounded graph + bounded tool loop
**Decision:** Aria is a fixed 4-node graph, and the `advise` node's tool loop is
capped by a constant.
**Why:** Unbounded agent loops are the classic way to burn API budget and hang
requests. Bounded loops are predictable in latency and cost.
**Trade-off:** A complex multi-step request might hit the cap and stop early
(the prompt tells the user how to continue).
**Revisit when:** observed legitimate requests regularly hit the cap.

### D8. Hard stages vs soft stages in the today funnel
**Decision:** `availability`, `occasion`, and `footwear` can hard-cut; `weather`,
`color_on_you`, `color_together`, `shape` are soft: they cut only while
something remains, and if they would cut *everything* they keep it all with a
warning.
**Why:** A hard fact (item in laundry, wrong for a funeral, can't walk in
stilettos for 40 min) is truly unwearable. A preference/weather judgement should
never leave the user with "nothing to wear" — that is worse than a sub-optimal
outfit. The funnel records what each stage cut and why, so the UI can explain
the elimination honestly instead of just saying "no outfits".
**Trade-off:** Soft stages can return a "compromise" survivor with a warning.
**Revisit when:** new checks are added — classify each as hard or soft
explicitly.

### D9. Cap combinations at 300, with a fixed seed
**Decision:** If a closet has more than 300 combos, sample 300 with
`random.Random(7)`. Never build the full product.
**Why:** A 30-top × 20-bottom × 10-shoe × 5-outer closet is 30,000 combos;
checking them all in a request would be slow and memory-hungry. A fixed seed
keeps the answer stable across requests (required for caching, tests, and user
trust — "why did it change?"). The full count is still reported (`total_combos`)
so the UI is honest that it sampled.
**Trade-off:** A rare great combo could be missed in huge closets; ranking
quality depends on sampling.
**Revisit when:** the eval shows sampling misses good outfits, or the check
becomes cheap enough to vectorize — then raise the cap/choose a deterministic
stratified sample.

### D10. Availability/laundry is a hard fact, not a prompt suggestion
**Decision:** `look_check_service` reads item status (`laundry`, `stain`,
`lent`, `repair`, `needs_iron`) and fails/blocks those items; the system prompt
also repeats the rule.
**Why:** "I can't wear it, it's in the wash" is not a style preference the LLM
should weigh — it's a physical constraint. Coding it makes the rule
unbreakable; repeating it in the prompt stops Aria from suggesting it in prose
too.
**Trade-off:** Status must be kept up to date by the user (no auto-expire yet
— a listed future item).
**Revisit when:** adding automatic expiry (e.g. "laundry" clears after N days
or when the user marks it worn again).

### D11. Wear events: append-only, distinct-day counting, 30-day window
**Decision:** A separate `wear_events` table records `wore / skipped / loved /
disliked` as append-only rows (no update/delete policies). Stats aggregate the
last 30 days by **distinct days** per item. The migration wraps Supabase RLS in
a role-existence check.
**Why:**
- *Append-only* gives an auditable history and makes "user changed their mind"
  a new fact, not a rewrite — and prevents accidental data loss via an API bug.
- *Distinct days* stops a user (or a double-tap, or a UI retry) from inflating
  a signal: wearing the same blazer 3 times in one day is still one day. It also
  matches how a stylist thinks ("you've worn this on 5 days this month").
- The 30-day window favors current taste; a 1-year-old wear shouldn't outrank
  what someone is wearing now.
- The role check is because the local dev DB is an Aurora fallback without
  Supabase's `authenticated` role; a migration that hard-fails locally is a
  migration nobody runs.
**Trade-off:** Window tuning is a guess until the eval shows whether 14, 30, or
60 days predicts better; append-only rows accumulate (fine for now; add a
retention/purge job if it grows).
**Revisit when:** eval data suggests a different window, or a "loved in the
past but not worn lately" decay is needed.

### D12. Wear nudges are small (±2), skip needs 2+ days, never a hard cut
**Decision:** `_wear_adjustment`: `+1` per worn item (cap `+2`), `-1` per item
skipped on **2+ distinct days** (cap `-2`). In the today funnel, wear history
only reorders survivors; it never removes a combo.
**Why:**
- Sparse signal must not dominate a solid colour/silhouette score. A single
  wear or skip can mean weather, laundry, or "I was just trying it on". Two
  distinct skipped days is a weak-but-real pattern; one skip is noise.
- Capping at ±2 means a mildly flattering classic can't outrank a perfect match
  just because it was worn a lot — the nudge is a tie-breaker with influence,
  not a takeover.
- No hard cuts: if the user owns nothing else, the "skipped" item is still
  better than nothing. The prompt separately tells Aria to *ask why* when
  skipping repeats ("is it fit or comfort?"), which is how you learn.
- No stats → 0, so behavior is unchanged for every caller that doesn't pass
  stats (backward compatible, tests pinned).
**Trade-off:** Slow adaptation; a clearly-hated item still appears in the list
(albeit lower).
**Revisit when:** enough per-user data exists to learn weights (§5.6); the
heuristic stays as cold-start fallback.

### D13. Same fact, two consumers: ranking numbers and prompt prose
**Decision:** Wear stats feed both the numeric rankers (`_wear_adjustment`,
`_score`) and `format_wear_history()` in Aria's prompt.
**Why:** The two jobs differ. The ranker needs a deterministic number to sort;
the conversational stylist needs a sentence to reason *with* ("you've skipped
these twice, is the waistband uncomfortable?"). Feeding only the ranker makes
Aria contradict the ordering; feeding only the prompt makes the ordering ignore
reality. The prompt section is capped to the top 8 items so it stays lean.
**Trade-off:** Slight duplication of logic; both must be updated together.
**Revisit when:** adding new signal types (e.g. loved/disliked) — add to both
places.

### D14. Memory is capped JSONB, not a database of everything
**Decision:** `users.aria_memory` holds last 50 feedback, 30 loves, 30 avoids;
prompt renders last 8 loves/avoid + last 5 feedback. Style preferences keep the
last 10.
**Why:** Prompts have a token budget; unbounded memory crowds out the wardrobe
and rules and costs money every message. Recency usually is the right
prioritization. JSONB on the existing user row avoids a new table and join for
a small, read-every-message blob.
**Trade-off:** Old feedback silently drops off; no semantic search over history
(see D2).
**Revisit when:** users accumulate long-term patterns worth summarizing
(§5.9).

### D15. Vision analysis runs once, is cached, and is coherence-checked
**Decision:** Colour season and Kibbe type are each a single Claude vision call,
cached on the user row keyed to the source photo. `_validate_coherence()`
corrects impossible undertone/season combinations; Kibbe names are normalised.
**Why:** Vision calls are slow and cost money; the same face/body doesn't need
re-analysis on every chat message. Coherence checks catch the model's
confident-but-contradictory labels (e.g. warm undertone + Winter) without a
second LLM call. Caching by source photo means a new photo re-triggers analysis.
**Trade-off:** A wrong classification sticks until the photo changes; the
grounding is still a single model call (the "ask traits before label" improve-
ment is tracked in the roadmap doc, Track D).
**Revisit when:** the eval shows classification accuracy is the real ceiling
for body-type coverage — then add the structured intermediate-trait step.

### D16. No fine-tuning, no custom ML model yet
**Decision:** No model training in the repo. Ranking is heuristics; any future
learning starts with a small interpretable model on wear features.
**Why:** Fine-tuning needs thousands of labelled examples and infra, and
produces a black box that's hard to debug and re-train when rules change. A
logistic regression on "wore vs skipped" features is trainable on one user's
data, explainable ("this ranked up because you wear wide-leg pants and it's a
wide-leg"), and easy to fall back from. Heuristics first give you the baseline
and the labels.
**Trade-off:** Heuristics miss complex interactions until enough data exists.
**Revisit when:** §5.6 thresholds are hit; then keep the heuristic as fallback.

### D17. Graceful degradation everywhere
**Decision:** Wear-stats load in `aria_graph` is wrapped in `try/except`;
`outfit_combo_service` has deterministic title/caption fallbacks;
`style_kb` returns empty on missing file; missing colour/Kibbe profile produces
a one-time caveat, not a crash; unknown checks report `UNKNOWN` instead of
guessing.
**Why:** Features ship in parallel lanes and migrations arrive at different
times (the `wear_events` table doesn't exist in Supabase yet). A missing
optional input should degrade advice quality, not take down chat. "Unknown" is
more honest than a false pass and gives the UI a prompt to ask for the missing
context (temperature, city...).
**Trade-off:** Silent failures can hide bugs — logs/warnings exist for that.
**Revisit when:** add metrics/alerts for degraded paths.

### D18. Frontend lane split and migration ordering
**Decision:** Backend was built and verified first; the frontend capture UI is
parked on a separate lane. Migrations are applied before the backend deploy
that needs them; Vercel previews gate merges.
**Why:** Backend can be unit-tested and smoke-tested without UI work, and the
modular endpoints are stable contracts for the UI. Applying a migration before
deploying code that reads the table avoids 500s in the gap; the guarded
`try/except` covers any ordering slip.
**Trade-off:** The loop produces no real data until the buttons exist
(hence P0).
**Revisit when:** no — keep migration-first ordering for every schema change.

---

## 7. How to run and verify locally

```powershell
# From repo root; backend venv is backend\venv\Scripts\python.exe
cd backend

# 1. Unit tests for the wear loop (no network / no DB; dummy env set in test file)
.\venv\Scripts\python.exe -m pytest tests/test_wear_events_unit.py -v
#    -> 12 passed

# 2. Regression check on existing unit suites
.\venv\Scripts\python.exe -m pytest tests/test_image_service_unit.py tests/test_tryon_youcam_unit.py -q
#    -> 29 passed

# 3. Compile check for touched modules
.\venv\Scripts\python.exe -m py_compile services\supabase_service.py services\outfit_combo_service.py services\today_service.py services\aria_memory_service.py services\aria_tools.py graphs\aria_graph.py routers\stylist.py models\schemas.py
```

**DB migration:** run `backend/supabase_schema_v2p_wear_events.sql` in the
Supabase dashboard SQL Editor (or through the Supabase MCP once connected). It
is idempotent and skips RLS on non-Supabase Postgres.

**Smoke test (already run against the local Aurora-fallback DB):**
`POST /api/stylist/wear-events` with stubbed auth + real DB returned 200;
a foreign item ID returned 400; `GET /api/stylist/wear-stats` returned 200
with joined item names; smoke rows deleted afterwards. To reproduce, start the
backend (`cd backend && .\venv\Scripts\uvicorn main:app --port 8000`) and call
the endpoints with a real auth token.

**Running services** (see `AGENTS.md` for full env setup):
- Backend: `cd backend && .\venv\Scripts\uvicorn main:app --port 8000`
- Frontend: `cd frontend && npm run dev`
- Health: `GET http://localhost:8000/health`

---

## 8. Reading order for a new engineer

1. `backend/services/suitability_service.py` — the smallest piece; how "does
   this suit me?" works without ML.
2. `backend/services/look_check_service.py` — `check_outfit()` and the 7
   checks. This is the vocabulary the rest of the app speaks.
3. `backend/services/today_service.py` — the funnel; read `_run_stage` and
   `_score` carefully, they encode D8/D9/D12.
4. `backend/services/outfit_combo_service.py` — generation, diversity,
   `_wear_adjustment`.
5. `backend/graphs/aria_graph.py` — the system prompt + the `advise` node; note
   where each prompt section is filled.
6. `backend/services/aria_tools.py` — tools, validation, pending actions.
7. `backend/services/aria_memory_service.py` — memory caps and
   `format_wear_history`.
8. `backend/supabase_schema_v2p_wear_events.sql` +
   `backend/tests/test_wear_events_unit.py` — the newest loop end to end.
9. `docs/superpowers/specs/2026-07-28-feature-roadmap-design.md` — why some
   tracks were parked (colour/Kibbe grounding, agent chat, cuts).

Then open a PR from a branch off `master` (local `master` may be behind
`origin/master` — pull first).
