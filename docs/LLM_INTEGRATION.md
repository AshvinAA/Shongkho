# Shongkho LLM Integration — Final Architecture (v3)

Supersedes v2. The philosophy is unchanged; v3 nails down the four things v2 left
implicit that would have broken in production, and upgrades the hallucination
guard from "exact match, tighten later" to "basis-anchored and tolerant, at launch."

## 0. Resolved decisions (what changed from v2, and why)

| # | Topic | v2 said | v3 says | Why |
|---|---|---|---|---|
| 1 | History semantics | "last 2–4 periods, full JSON" | Last **K=4 calendar windows** of the same `period_type`, sourced from completed `sales` snapshots, **deduped by `window.current_start`** (latest run wins). A missing window is `null` and **breaks streaks** — it is never skipped. `sales` snapshots are exempt from future pruning. | Snapshots exist only when someone clicks "Run analysis." "Last N runs" is ambiguous under irregular click history; two runs of the same week must collapse to one; a naive pruning job would delete exactly the history the rollup consumes. |
| 2 | LLM call vs DB transaction | "write all 4 rows in one tx" (LLM position ambiguous) | Compute payloads → **call the LLM with an 8s total budget** → *then* open the tx and write 4 rows. Never hold a DB transaction across a network call. | Connection-pool exhaustion and lock contention under concurrent load; unbounded retries (schema loop) could hang the "Run analysis" button for 10s+. |
| 3 | Chat persistence | "no persistence" | Persist **every turn** in an `assistant_messages` table; the sliding window is only the **prompt projection**. | "No LLM memory" ≠ "store nothing." The table carries the daily cap (a Redis counter resets on restart), reload parity with the existing store chat, and an audit trail of fallbacks/refusals. |
| 4 | Window contents | append the whole `{message, ui_blocks}` envelope | Append `message` + tool **names/args** only. Payloads never re-enter the window. | Re-sending 60-bucket payloads every turn contradicts "re-fetch, don't remember" principle and is pure token waste. |
| 5 | Hallucination guard | strict extract-and-match; `basis` "only if observed" | **`basis` ships at launch.** Checker = basis-path resolution + tolerant number match + derivation whitelist. The same checker guards Part B narration. | An exact-match checker false-positives on rounded ("about 13%" for 12.5) and derived-but-correct numbers ("three employees declined"), silently replacing correct insights with fallbacks — that erodes trust faster than the occasional real hallucination. Basis anchoring fixes both directions: the checker knows *which* number a claim must match, and a fabricated number has no valid path to cite. |
| 6 | Transport | SSE | **POST for v1**; SSE deferred as a sequencing decision, not a correction. | A 5-call-capped loop is ~5–15s — a plain POST survives that. The loop is transport-agnostic; the codebase has zero streaming infra; the test suite is POST-shaped. Wrap in SSE later only if real usage shows the wait hurts. |
| 7 | Redis tool cache | 5-min TTL, args-hash keys | **Deferred** to a later Part B iteration. | Indexed lookups at POS scale don't need it; one less moving part in v1. (When it lands: canonicalize args — sorted keys — or near-identical calls silently miss.) |

Also fixed: an **empty `GEMINI_API_KEY`** degrades deterministically (stage-1
placeholder for Part A, `503` for Part B) — stage 1 explicitly guarantees this
configuration must work, so the LLM may never make it fail.

---

## 1. Shared principle (unchanged from v1/v2)

**The LLM is never the source of a number.** Every number it ever outputs — in
commentary or in chat — traces to the current DTO, a deterministically computed
rollup, or a live tool result. Never to something an LLM said earlier, and never
retyped by the LLM when it could be passed through verbatim. `basis` (2.3) is the
mechanism that makes this checkable rather than aspirational.

---

## 2. Part A — Generative Analysis

### 2.1 Trigger and placement

Runs once per "Run analysis" click, inside `pipeline._execute_run`, **after** the
three aggregators produce their JSON payloads and **before** the snapshot
transaction. Same call site for the sync and celery executors — the LLM step is
just part of the pipeline function, which is why both executors get it for free.

### 2.2 Context bundle (history semantics)

```python
build_context(db, owner_id, period) -> {
    "current_dto": {...},          # the three fresh section payloads
    "recent_window": [...] | None, # K=4 previous calendar windows, sales DTOs
    "rollup": {...} | None,        # computed over recent_window, in Python
}
```

- **Source rows:** completed `analytics_snapshots` where `section='sales'` and
  `period_type` matches, newest first.
- **Dedupe** by `data["window"]["current_start"]` — two runs of the same week
  collapse to the row with the highest id (latest run wins).
- **Calendar mapping:** the K windows immediately preceding the current one.
  An absent window is `null` at its position. Nulls **break** streaks — they are
  never skipped, because skipping fabricates a trend out of gaps.
- **Cold start** (no history at all): `recent_window` and `rollup` are `None`;
  the prompt renders from the current DTO alone. First-run is a first-class
  path, not an edge case.
- **Rollup v1** (computed in Python from the deterministic snapshot payloads —
  never from prior LLM prose):
  - `avg_revenue` across available windows
  - `consecutive_declining_periods` — consecutive non-null windows with
    declining revenue, ending at the window before current
  - `best_period` / `worst_period` by revenue
  - (trend_slope is cut: a regression over ≤4 points is noise. Revisit if K grows.)

### 2.3 Output contract (with basis)

```python
class Observation(BaseModel):
    text: str      # prose; every number in it must trace to `basis`
    basis: str     # dotted path into the bundle, e.g. "sales.change_pct.revenue"

class AnalysisOutput(BaseModel):
    summary: str                        # 2–3 sentences, numbers checked
    observations: list[Observation]     # 3–5
    areas_to_watch: list[str]           # qualitative ONLY — digits are rejected
```

Forced structured output via Gemini `response_schema` — never free text parsed
after the fact. Temperature 0.1.

Why `basis` at launch (not "if observed"): it makes the tolerant checker
tractable. Tolerance alone can't tell "about 13%" (fine, 12.5 rounded) from
"about 40%" (fabricated). With basis, the checker compares against one known
value instead of scanning the whole bundle.

### 2.4 Validation pipeline

```
LLM call  (8s total budget across ALL attempts — budget dominates count)
  │
  ├─ Pydantic/schema validation
  │     fail → retry with the validator's error text (max 3 LLM calls overall)
  │
  ├─ basis paths resolve in the bundle?  ── no ──▶ fail
  │
  ├─ number check, per text field — every number must be one of:
  │     (a) the value at a cited basis path, after normalization
  │         (%-signs, thousand separators stripped; ±0.05 for 1dp percentages)
  │     (b) a whitelisted derivation: item count of a list/array in the
  │         bundle; count of negative `change_pct` values among employees
  │     (c) an integer rounding of a bundle value within 0.5
  │
  ├─ pass → insights payload = {summary, observations, areas_to_watch}
  │
  └─ any failure → deterministic fallback string, insights row still written,
                   run still COMPLETED, row flagged:
                   data["degraded"]=true, data["degraded_reason"]="…"
```

Failure taxonomy — **all degrade, none fail the run**: empty key · timeout ·
schema-fail ×3 · unresolved basis · number mismatch. The other three sections
are always valid; an LLM outage must never cost the owner their charts.

### 2.5 Transaction boundary (the rule)

```
payloads = aggregate_sales/employees/products()   # pure functions, no tx open
insights = build_insights(bundle, llm)            # network call — NO tx open
tx: write 4 snapshot rows in one commit; run → COMPLETED
```

### 2.6 System prompt sketch

> You are a business analyst interpreting a pre-calculated dataset for a small
> shop owner. Every claim must trace to a number in the provided JSON — cite the
> field you used in `basis`. No causal explanations the data doesn't support.
> Write numbers verbatim as they appear, with units. `areas_to_watch` is
> qualitative: no numbers. Output must match the schema exactly.

---

## 3. Part B — Conversational Analytics (v1 scope)

### 3.1 Transport: POST

`POST /api/v1/analytics/chat` — synchronous, returns the full envelope. The
agent loop (below) is transport-agnostic; SSE later wraps the same loop with
`status`/`tool_result` events. Owner-only (`require_owner`), same gate as the
dashboard and reports.

### 3.2 Memory vs storage — the split

| Layer | Contents | Purpose |
|---|---|---|
| `assistant_messages` (DB, persisted) | role, message text, `ui_blocks`, `tool_calls` (names+args), created_at | reload history, daily cap, audit of fallbacks/refusals |
| sliding window (prompt projection) | last N=8 turns as `{role, message, tool_names}` | context only |

The DB row stores everything needed to **render** a turn; the window carries
only what's useful to **think** with. If a follow-up needs the data again, that's
a new tool call — the design already treats that as cheap and correct.

### 3.3 Tools (closed registry — v1 ships 3)

| Tool | Backing | Scope-injected param |
|---|---|---|
| `get_sales_metrics(start, end)` | `aggregators` + new `timeutils.range_buckets` | `store_id` |
| `get_employee_performance(start, end, employee_id?)` | `aggregate_employees` over arbitrary range | `store_id` |
| `get_top_products(start, end, metric, limit)` | `aggregate_products` over arbitrary range | `store_id` |

**Payload shaping (unchanged from v2):** tools return pre-aggregated buckets,
never raw rows. New pure function `timeutils.range_buckets(start, end)`:

- span ≤ 31 days → daily buckets · ≤ 180 days → weekly · else monthly
- hard ceiling of 60 buckets — a two-year request degrades to monthly
  resolution instead of silently answering only the first month

**Self-correction:** a tool raises `ValueError` on bad args (e.g.
`metric="discount"`); the error text is returned to the LLM as the tool's
observation; it gets one corrective retry — counted against the cap, not on top
of it. Still failing → surfaced "I couldn't complete that" message, never a 500.

`store_id` is always injected server-side from the session — never an
LLM-supplidable argument, in any tool.

### 3.4 Agent loop

```
loop_count = 0
while loop_count < MAX_TOOL_CALLS (5):
    decision = llm.next_action(context)
    if decision.type == "final_response": break
    if decision.type == "tool_call":
        result = execute_tool(decision)     # ValueError path = 1 counted retry
        loop_count += 1
        context.append(result)
if never got final_response:
    return fallback: "I wasn't able to work this out — try rephrasing?"
```

**Narration check (new):** the final `message` runs through the same number
checker as Part A, against the loop's accumulated tool results. On failure the
`ui_blocks` are kept — the components carry the real numbers — and `message` is
replaced with a template ("Here's what I found."). The narration is decoration;
the data never depends on it.

**Out-of-scope questions** get an explicit persisted refusal ("I can't answer
that from store data"), never improvisation.

### 3.5 Response envelope — narration and data are separate channels

```json
{
  "message": "Here are your top products by revenue this month — Mustard Oil is well ahead.",
  "ui_blocks": [
    { "type": "product_table", "source_tool": "get_top_products", "data": [ /* raw tool result, untouched */ ] }
  ]
}
```

The LLM writes `message` only. The backend attaches `ui_blocks` from the raw
tool results via the fixed mapping — the LLM never touches this step, never
retypes numbers, never invents UI structure:

| `source_tool` | component type | frontend rendering |
|---|---|---|
| `get_sales_metrics` | `sales_chart` | reuse SalesTrend's chart |
| `get_employee_performance` | `employee_leaderboard` | reuse EmployeeRace's bars |
| `get_top_products` | `product_table` | reuse TopProducts' table |

Adding a visual later = one mapping line, not an LLM contract change.

### 3.6 Cost control

**20 assistant messages / day / store**, enforced *before* the LLM call by
counting today's rows in `assistant_messages` (survives restarts — a Redis
counter would not). `429` with a friendly message when hit. Cap applies to
assistant turns (the expensive ones), not user messages.

### 3.7 Empty API key

`503 { "detail": "Assistant is not configured" }` — deterministic and testable,
same philosophy as Part A's degrade.

---

## 4. Data model & configuration

New table only — no changes to existing tables:

```
assistant_messages
  id          PK
  owner_id    int, indexed        # store scope
  role        'user' | 'assistant'
  message     Text
  ui_blocks   JSON, nullable      # assistant turns with visuals
  tool_calls  JSON, nullable      # names + args (never results)
  created_at  DateTime
```

Env (all optional, sane defaults):

| Var | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | *(empty = degrade)* | both parts |
| `LLM_MODEL` | `gemini-3.5-flash-lite` | free-tier friendly; limits are per-model (flash-lite 15/min, flash tiers 5/min) |
| `LLM_BUDGET_SECONDS` | `8` | Part A total LLM budget |
| `ASSISTANT_WINDOW` | `8` | sliding-window turns |
| `ASSISTANT_DAILY_CAP` | `20` | Part B cap |
| `ASSISTANT_TOOL_CALL_CAP` | `5` | Part B loop bound |

`requirements.txt`: add `google-genai` (the current SDK; `google-generativeai`
is deprecated).

---

## 5. Code layout

```
backend/
  analytics/
    insights.py      # Part A: build_context (history+rollup), build_insights, checker
    llm.py           # thin Gemini wrapper: client, response_schema, budget, retries
    tools.py         # Part B registry: 4 tools, ValueError contract
    questions.py     # which period / subject a question is about (EN, BN, Banglish)
    grounding.py     # fact checks: numbers, attribution, ranking
    store.py         # shared sales loading (constant number of queries)
    assistant.py     # Part B: agent loop, window projection, envelope assembly
  models.py          # + AssistantMessage
  routes/analytics.py  # + POST /chat, GET /chat/history
frontend/src/
  components/analytics/InsightsCard.jsx   # summary + observations + areas_to_watch
  components/assistant/…                  # panel + ui_blocks renderers (reuse above)
  api/assistant.js
```

## 6. Testing

Both parts take the LLM as an injectable dependency — the same seam pattern as
`get_enqueue`. Tests use a `FakeLLM`; no network, no key needed:

- Part A: happy path · empty key · timeout · schema-retry-then-pass ·
  schema-fail ×3 → fallback · unresolved basis · number mismatch ·
  history dedupe / missing-window streak break / cold start
- `timeutils.range_buckets`: resolution boundaries, 60-bucket ceiling
- Part B: tool ValueError + corrective retry · loop-cap exhaustion ·
  narration-check fallback keeps ui_blocks · daily cap 429 · empty key 503 ·
  window projection excludes payloads

## 7. Build order

1. **Part A** — smallest unit of value, rides the existing pipeline seam,
   prerequisite for B's `get_latest_insight` later.
2. **Part B** — 3 tools + POST envelope; the one genuinely new piece of math is
   `range_buckets`.
3. **Stage 4 infra** — beat watchdog, pruning, SSE — only when prod usage demands.

## 8. Pruning contract (binds stage 4)

Whatever job prunes snapshots must retain `section='sales'` rows covering the
last 8 calendar windows per period_type (rollup needs K=4; 2× buffer).
`insights` prunable beyond the latest few runs; `employees`/`products` freely
prunable. This contract is why the pruning job must not be written before this
document exists.

## 9. Shared guardrail checklist (final)

- [ ] LLM never has write access to any database, directly or via tool
- [ ] `store_id` always server-injected, never LLM-supplied
- [ ] Structured output enforced via schema, not parsed from free text
- [ ] Every number traces to real data — enforced by basis + tolerant checker in **both** parts
- [ ] No LLM-authored text fed back into a future LLM call as fact (window carries names, never results)
- [ ] Explicit coded fallback for "no tool fits" / validation failure — never improvise past capability
- [ ] Tool payloads pre-aggregated/bucketed at the source, 60-bucket ceiling
- [ ] Agent loop hard cap at 5; self-correction counts against it
- [ ] Schema failures: bounded retries inside an 8s budget, then fallback
- [ ] `ui_blocks` vs `message` separate channels — backend assembles, LLM narrates
- [ ] LLM call never inside a DB transaction
- [ ] Empty API key degrades deterministically in both parts
- [ ] Chat persisted for cap/UX/audit; window is only a prompt projection

## 10. Explicitly deferred

- SSE wrapper for Part B (sequencing decision — the loop is ready for it)
- Redis tool cache (+ args canonicalization when it lands)
- `get_latest_insight()` tool — ships once Part A is stable in production
- `trend_slope` in the rollup (needs more history than K=4 to mean anything)
- Rendering `basis` in the UI — it is a validation artifact, not user-facing

---

## 11. Implementation addendum (v3.1) — local-provider calibration

Part A was developed and hardened against a local Ollama model
(`LLM_PROVIDER=ollama`, llama3.2 3B) because Gemini free-tier quotas kept
interrupting development. The guardrails were NOT relaxed for it; the
following tolerance refinements were added after live failures showed
where a small model's CORRECT claims get rejected by a naive checker.
All of them preserve the invariant "a fabricated number matches nothing
at any depth":

1. **`rollup.*` is a citable basis root.** The doc says "dotted path into
   the bundle" — the rollup is deterministic precomputed Python output,
   so `rollup.avg_revenue` etc. resolve like any other subtree. Mixed
   sales+rollup sentences are still rejected (smallest-subtree rule).
2. **Common-ancestor citation join.** Multi-path citations
   ("…current.revenue, …current.orders") resolve to their deepest shared
   resolving prefix instead of failing.
3. **Too-narrow-citation repair.** A resolvable citation whose subtree
   misses numbers used in the text is walked UP to the smallest ancestor
   that grounds every number. Unresolvable (garbage-tail) citations still
   fail — only genuinely-cited-but-too-deep paths widen.
4. **Sign-tolerant magnitude match, direction-gated.** DTOs store SIGNED
   change percentages; small models write "revenue fell 4.1%" for -4.1.
   |num|≈|t| passes ONLY when the sentence carries exactly one direction
   kind (decline/growth vocabulary) and it agrees with the value's sign.
   "grew 4.1%" against a decline still fails; a bare "4.1%" still requires
   the signed match.
5. **Local retry economics.** Extra attempts are free on localhost:
   Ollama gets 5 transport attempts (vs 3 remote) and 3 validation rounds
   (vs 2), all inside the same LLM_BUDGET_SECONDS deadline. Set
   LLM_BUDGET_SECONDS=120 locally — CPU inference of a 3B model takes
   10–70s per call.
6. **Prompt pruning (dashboard scale).** A real dashboard bundle measures
   ~20k chars (~5k tokens): chart series, race-over-time arrays, 10-deep
   product rankings, K full history windows. Prefilling that on CPU-only
   local inference exhausted the entire LLM budget before one output
   token (live-verified: 170s+ timeout; the frontend showed the degrade
   card with a misleading reason). Fix: `insights._prompt_bundle` sends
   the model a projection — totals, change_pct, best-lists, employee
   lanes, top-3 product rows, the rollup — while the checker still
   validates against the FULL bundle, so grounding never weakens.
   History reaches the model as rollup statistics, not raw windows.
   Validation-failure reasons now quote the offending basis/text.
7. **Advisory persona + watch salvage.** The insight voice is a
   co-pilot, not an analyst: celebrate/flag employees and products BY
   NAME with one concrete suggestion per point, address the owner as
   "you", "keep it up" when nothing stands out. Grounding is unchanged.
   `areas_to_watch` stays qualitative per the doc — numeric entries are
   now DROPPED (salvage) instead of failing the payload; the doc's
   checker contract for summary/observations is untouched. Additional
   small-model tolerances: JSONPath-style citation indices
   ("…[0].revenue") convert to dotted form (existence still required),
   and the corrective retry now TEACHES the sign rule (negative
   change_pct = decline) after live runs showed direction flips
   repeating verbatim across attempts.
8. **Part B shipped (v3.1 scope).** All of §3 is implemented per the
   doc: `tools.py` (closed 3-tool registry, strict date/metric/limit
   validation, participant-scoped queries, ValueError = model-facing
   observation), `assistant.py` (agent loop capped at 5 rounds,
   window projection of roles+message+tool_names only, daily cap
   counted from assistant_messages, backend-assembled ui_blocks via
   the fixed tool->component mapping, narration check reusing Part
   A's checker), `llm.chat_decide` (final/tool/refuse decision
   protocol, schema-forced, provider-agnostic), `range_buckets`
   (daily/weekly/monthly resolution, 60-bucket ceiling), routes
   (POST /analytics/chat with the 429/503 contract, GET
   /analytics/chat/history), AssistantMessage persistence, and the
   frontend panel reusing SalesTrend/EmployeeRace/TopProducts as
   ui_blocks. Two live-driven deviations from the literal doc text:
   the narration check is not only a post-hoc gate — the FIRST bad
   narration earns ONE in-loop self-correction round (an error
   observation like a tool ValueError, counted against the cap);
   only a SECOND bad narration swaps in the template. And the
   decision prompt explicitly forbids answering sales questions from
   conversation memory — a 3B model will otherwise "remember"
   numbers instead of calling tools (hosted models comply better).
   Live batteries: `backend/live_chat_battery.py` (real Ollama
   end-to-end, multi-turn) alongside `live_ollama_battery.py`.
   Tool payloads for arbitrary ranges intentionally omit change_pct:
   there is no like-for-like baseline outside the fixed windows.
9. **Part B is TEXT-ONLY (product decision, post-v3.1).** The chat is
   an advisor, not a chart host: the envelope is `{message,
   tool_calls, meta}` — no `ui_blocks` (the DB column remains, NULL,
   for migration safety). The LLM's deliverable is advisory prose:
   recommendation, the numbers behind it, concrete actions, an
   alternative with its trade-off, and pushback when the owner's plan
   is risky. CHAT_SYSTEM_PROMPT encodes that shape (ANSWER / WHY /
   HOW / ALTERNATIVE); general business knowledge is allowed for
   strategy, but every NUMBER still traces to this turn's tool
   results via the Part A checker — the guardrail is unchanged.
   Telemetry gains `shipped_grounded` (the loop's own verdict that the
   shipped message is checker-clean; eval_assistant.py treats False as
   the fatal fabricated_number_leakage metric). Fallback texts now
   point at the dashboard charts instead of "above". Frontend: the
   panel renders messages only (UiBlockList removed); suggestion
   chips ask advice questions.
10. **Part B routing v2 (live-driven, llama3.2 tuning).** The chat
   prompt is an ordered QUESTION-ASKER (Q1 conversation → Q2 store
   data → Q3 refuse), because option-framing swings 3B behavior   wildly: a refuse-first ordering made it refuse too often (in-scope
    questions refused), a tool-first "default" made it fetch on
    "how are you". Each observed failure shape got a WRONG/RIGHT
   example pair — examples outperform rules on llama by a wide
   margin, but the final-answer example must contain NO copyable
   numbers/names (it was quoted verbatim into real answers; the
   checker correctly killed those) and the WRONG example must
   directly counter the observed failure. Chat temperature 0.2
   (0.4 made routing flaky, 0.1 verbatim-copied examples),
   num_predict 700 (advice answers truncated at 512). The loop's
   corrective narration retry now branches on failure shape (has
   data → "quote verbatim, never compute"; no data + number-free →
   "plain words, no digits"; no data + numbers → "call the tool
   first"), and a no-data double-fail ships a friendly fixed line
   (co-pilot pitch for conversation asks, honest "couldn't pull the
   numbers" for data asks — `conversation_double_fail` in meta).
   Refuse-after-fetching gets one corrective retry, then the fixed
   REFUSAL_AFTER_DATA_FALLBACK (its own text was observed echoing
   the corrective error verbatim). Residual 3B limits: multi-part
   employee questions oscillate between perfect answers and honest
   fallbacks run-to-run; digits still leak into chit-chat (caught by
   the gate). Guardrails NEVER shipped an ungrounded number across
   all live eval runs.
11. **Part B auto-fetch rescue (the 3B ceiling, engineered around).**
   *Superseded: the data is now fetched before the first model call, for
   the period named in the question. See chatbot.md §6.3.*
   Live runs showed llama sometimes does not issue the tool call for
   a data question no matter how the corrective retry is worded —
   the loop then double-failed into the honest fallback. Since the
   loop knows the question, the fetch is now deterministic: after a
   no-data narration double-fail on a question matching
   (question-word + time-word), the loop calls the obvious tool
   itself (`_auto_tool_for`: employee keyword or a literal employee
   name → get_employee_performance scoped to that name; otherwise
   get_sales_metrics; args always complete) and gives the model one
   more round to narrate REAL data. One auto-fetch per turn,
   cap-bounded, telemetry `meta.auto_fetch`. This turned the worst    failure mode ("How much has Rahim sold today?" → honest fallback)
    into a correct grounded answer. Conversation asks still degrade    to the fixed   co-pilot line when llama slips digits into chit-chat —
   acceptable; the line IS the designed answer for capabilities
   questions. Auto-fetch hints are conservative; both guidance
   examples (fire-an-employee pushback) and rescue routing degrade
   to honest fallbacks when unmatched.
12. **Part B relevance gate (grounding ≠ relevance).** Live-found:
   "Who is the worst performing employee?" was answered with a
   PRODUCT's real revenue — the number checker passed it because the
   numbers were real; nothing required them to be RELEVANT. The loop
   now classifies the question's data domain once per turn
   (`_question_domain`: employee/product keywords + this store's
   literal employee names; product hints override employee hints;
   ambiguous → None = reality-gate only) and the narration gate
   additionally requires the message's NUMBERS to come from the
   right domain's tool (`_narration_relevant`; number-free advice
   text may draw on any fetched context). A wrong-domain shipment is
   one auto-fetch rescue away: the loop fetches the domain the
   question asked about and retries narration. Same invariant as
   ever: a right-domain fetch + honest fallback beats a wrong-domain
   answer.
13. **Deterministic final synthesis (rescue ladder's last rung).**
   Live runs showed the 3B model sometimes cannot narrate even real,
   right-domain data (grounding_first_pass ~50% on employee
   phrasings, oscillating run-to-run). Since the loop owns verified
   tool payloads, `_synth_answer` builds the final answer DIRECTLY
   from them — employee ranking ("X leads with R across N orders…Y
   trails at…"), top-product push, or sales totals — every number
   copied verbatim, checker-clean by construction. Order of last
   resort: model narration → synthesis → honest fallback. Telemetry
   `fallback_reason: "synthesized"`. This took employee-question
   fallbacks from ~50% to 0% in live eval; the trade-off is a plainer
   voice on rescued turns. The longer-term fix is a hosted model:
   the whole rescue ladder (auto-fetch, refuse-retry, synthesis)
   exists to compensate for 3B tool-discipline, and Gemini makes
   most of it redundant while keeping it as a safety net.
14. **Part B specificity gate (the vague-answer loophole).** A design
   review flagged a real hole, verified against the code: the
   reality gate only checks numbers-if-present, and the relevance gate
   explicitly passes number-free prose — so a lay-off question answered
   with entity-free hedging ("the trailing seller", "the gap is
   significant") shipped clean: nothing FALSE in it, and nothing in it
   either. Fix is a THIRD, narrower narration gate, not a widening of
   the existing two:
   - `_narration_specific(message, domain, accumulated)`: on a
     classified employee/product question whose right-domain tool
     returned rows, the final message must NAME at least one entity
     from the payload (whole-word match — substring tests let "Ali"
     ride inside "quality"). Empty payload waives it; unclassified
     questions are exempt.
   - In-loop: a clean-but-vague final earns ONE corrective retry
     ("commit to specifics — name the actual people or products")
     with telemetry `specificity_retried`; the double-fail then falls
     through the same post-loop gate, so `_synth_answer`'s named
     ranking template now fires exactly where the vague answer used to
     ship. `_gates_pass` = reality ∧ relevance ∧ specificity is the
     single post-loop + shipped_grounded definition.
   - `_question_domain` widened with advice-INTENT phrasings (lay off,
     let go, struggling, weak/weakst, "should I/we keep") so pointed
     advice questions classify as employee even without an explicit
     employee noun; product override still wins.
   - Ollama `num_predict` 700 → 1100 (live: long advice answers cut
     mid-sentence — "…the best-selling product, the"), and the prompt
     gains a rule: employee/product answers must NAME entities from
     tool_results, never "the trailing seller".
   Two suggestions were considered and declined: pre-emptive fetching
   before the model decides (the refuse-rescue + auto-fetch already
   cover misfires without changing loop economics) and a free-text
   topical-relevance check on number-free advice (unverifiable without
   an LLM judge; named-entity requirement is the deterministic
   approximation). Vague-answer risk remains on unclassified (domain
   None) questions by design — gating every conversational reply for    named entities would turn the advisor back into a refusals-first
    assistant.
15. **Live-turn forensics: four failure shapes from one session, and
   the fixes.** The persisted assistant_messages table makes every
   live failure auditable (`tool_calls` args + message + telemetry).
   One real session (sqlite turn ids 31–38) showed four shapes the
   previous ladder missed:
   a) **Example-copied placeholders in tool args** — the model issued
      `get_employee_performance(start="<today>", end="<today>",
      employee_name="Rahim")` for "which is my worst performing
      employee": the prompt's own placeholder text and example name
      copied verbatim into a real call. The date ValueError then ate
      the remaining rounds. Fix: `_sanitize_tool_args` repairs the
      known date literals ("<today>", "<week ago>", …) to real ISO
      dates and DROPS an employee_name that appears nowhere in the
      user's message or recent conversation (an example-name copy
      narrows the payload to one person; dropping it widens the fetch
      to the whole staff, which is what an unnamed question needs). A
      name the user actually typed is kept — scoped fetches stay
      legal.
   b) **Refuse on a classified question** shipped the refusal (the
      old rescue waited for a SECOND refusal). Fix: the refuse-branch
      rescue is now FETCH-FIRST — any refusal on an employee/product-
      classified question auto-fetches immediately (misfire
      forensics: wrong-tool ValueErrors and placeholder-copied args
      both end in refusals; waiting wastes a full 30–90s round).
      Unclassified questions keep the clean-refusal path — a chatbot       that can never say "I don't know" is a refusals-first assistant.
   c) **Final with NO fetch on a classified question** (the user's
      reported turn: "which product should we be marketing more" →
      an answer that named no product and called no tool). The gates
      passed VACUOUSLY: no data fetched means no numbers were claimed,
      and number-free prose passes by design. Fix: a fetch-first
      floor in the post-loop gate — a classified question that ships
      without any fetch gets its tool called and the deterministic
      synthesizer answers from the payload (synthesis has no
      single-lane hazard here: auto-fetch args never carry a name).
      This adopts (for classified questions only) the "force the tool
      call" suggestion earlier rejected in item 14 — the live session
      proved vague-answer risk extends past the specificity gate.
   d) **Single-lane synthesis wording** — with a one-person employee
      payload (scoped by an example-copied name), the ranking template
      produced "Karim Ahmed leads your staff with 25335.0 … Karim
      Ahmed trails at 25335.0". Fix: when the lanes collapse to one
      person, the template says so honestly ("X is the only member of
      your staff with sales in this period… no gap to compare
      against yet") instead of leading-and-trailing the same name.
   Session-level observations: the model's answers can be
   BYTE-IDENTICAL across unrelated questions (turns 32 and 38) when
   it echoes example text — no per-question gate can fix echo; only
   data-in-hand can. The mid-sentence cut in the reported message is
   also consistent with the server still running the pre-1100
   num_predict build (uvicorn without --reload-dir). After the fixes,
   the same question shape that produced turn 38 deterministically
   produces a named, grounded product push.
16. **Self-review battery + the voice-level hardening round.** A new
   `backend/basic_questions_battery.py` runs 16 basic owner questions
   against the real provider and applies deterministic per-answer
   verdicts (routing, echo, entity-naming, refusal discipline) so the
   agent can iterate WITHOUT user feedback. It drove the following
   fixes, all live-verified over ~20 turns ending 16/16 PASS:
   - **`sales` domain.** "How are we doing on sales today?" was
     unclassifiable (echo shipped through the vacuous gates). Employee-
     name matches now outrank sales hints ("How much has Rahim SOLD
     today?" stays employee); `get_sales_metrics` joined the gates,
     auto-tool map, refuse-rescue and fetch-first floor.
   - **Echo detector** (`_ECHO_PHRASE_RE`): the prompt's own example
     prose must never ship as an answer; detected post-loop and
     replaced with fetched data or the honest fallback
     (`meta.echo_detected`).
   - **Conversation/prediction/world-knowledge deterministic shields.**
     `_CONVERSATION_ASK_RE` (incl. "what do you (really) know") ships
     the warm number-free line whatever the model narrated;
     `_PREDICTION_RE` ships the designed redirect; world-knowledge
     phrasings ship the fixed refusal (live: "weather" -> the model
     FETCHED sales totals as its answer).
   - **Synthesizer discipline.** Domain-gated (a product question is
     never answered with store totals), conversation-guarded ("how are
     you" is never synthesized — turn 48's "0 revenue across 0
     orders"), zero-sales/empty-lane branches answer the empty state
     instead of apologizing, and multi-part asks (sales + employees)
     get an enrichment fetch so one answer covers both halves. Range
     labels carry no calendar dates ("today"/"over that period" — a
     date in prose is a fabricated-number verdict waiting to happen).
   - **Post-loop wrong-domain rescue:** gates-fail + wrong tool ->
     fetch the question's own tool, then synthesize (live q9).
   Known residual (prose quality, not grounding): the 3B sometimes
   misattributes real numbers in narration (store totals phrased as a
   product's numbers, odd advice angles) — deterministic judges catch
   shape, not attribution; a hosted model fixes the voice.

Known limitation (prose quality, not grounding): a 3B model occasionally
flips a direction word ("fell" for a rise) while the number is verbatim-
correct. The checker passes it — numbers trace to real data; the verb is
decoration. Hosted models (Gemini) follow direction instructions far more
reliably; revisit if it matters after the switch.

Live-verification artifact: `backend/live_ollama_battery.py` (5 scenarios:
cold start, history rollup, gap-streak-break, full DB pipeline,
budget-degrade) — run with
`LLM_PROVIDER=ollama LLM_BUDGET_SECONDS=120 python live_ollama_battery.py`
from backend/. Switching to Gemini stays an env change only:
`LLM_PROVIDER=gemini`, `GEMINI_API_KEY=…`, `LLM_MODEL=gemini-3.5-flash-lite`.

### 17. Gemini switch (2026-09-27) — env change + two provider-neutral hardenings

Switched dev to Gemini per the plan above. Live findings, all fixed:

 1. **New keys cannot call `gemini-2.5-flash`** (HTTP 404: "no longer
    available to new users") even though the model list shows it.
    `gemini-3.8-flash` works but its free tier is **5 RPM** — a chat
    turn (2-3 calls) out-paces it. `gemini-3.5-flash-lite` (the coded
    default all along) works and sustains **15 RPM**: verified 8/8
    rapid calls, then a full 16/16 battery pass.
 2. **Schema enums added (provider-neutral fix).** Under Ollama's
    constrained decoding, free-form schema strings were held in line by
    the prompt; Gemini's `responseSchema` free-texted hallucinated tool
    names (`get_top_products_fixed_call_...`). `chat_decide` now takes
    `allowed_tools=` and `_decision_schema_for()` enum-tightens
    `action` (final|tool|refuse), `tool` (registry names), and `metric`
    (revenue|profit|units) — both back ends honor string enums. The
    agent loop passes `sorted(tools.REGISTRY)`.
 3. **Empty-args calls (`args: {}`).** The schema marks args optional;
    Gemini minimizes and omits dates, the tool ValueErrors, the
    corrective retry is ignored, five identical empty-args calls burn
    the cap, auto-fetch rescue ships the synth. Fixes: the date
    inference in `_sanitize_tool_args` (keyword windows + literal ISO
    dates in the question — explicit dates always outrank "today";
    live q15 answered "today" for a stated 7-day range before this),
    and `_parse_date` error text rewritten as a corrective prompt
    ("repeat the call with start/end as YYYY-MM-DD") for genuinely
    malformed values. Empty-string args are now filled — never
    erroring.
 4. **Rescue-ladder economics unchanged** — on Gemini it fires rarely
    (2 of 16 battery questions), which is the designed behavior. The
    429 mid-battery FAILs were pacing artifacts; `--gap` pacing fixed
    the harness, not the product.

Verified: backend suite 243 passing (incl. 4 new enum regressions),
battery 16/16 on `gemini-3.5-flash-lite`. Free-tier rate-limit message
now says limits vary per model instead of hardcoding 20/min.

### 18. Full eval baseline on Gemini + 429 smoothing (2026-09-27)

Eval baseline (13 scenarios, `--gap 8`, gemini-3.5-flash-lite):
grounding 100%, fabricated_number_leakage 0, tool_selection 100%,
tool_arg_error_rate 0, cap_exhaustion 0, refusal_precision 100%,
over_refusal 0 — the core contract holds on Gemini untouched. Three
findings, all addressed:

 1. **429 smoothing.** `ChatDecisionError` now carries
    `rate_limit_wait_s` (Google's retry hint from `retry_after_s`).
    The agent loop sleeps out a SHORT window (≤
    `RATE_LIMIT_MAX_WAIT_S`) and retries the same round once
    (`meta.rate_limit_waited`); longer windows degrade immediately —
    same economics as `generate_json`'s intra-request handling, now at
    decision granularity. Live-verified behavior paths; no 429
    occurred in paced runs (pacing keeps the harness honest — the
    smoothing covers a user's burst, not a mis-paced harness).
 2. **Prediction redirect outranks refuse-after-data** (eval: the
    model FETCHED data for "how much will we sell next month", then
    refused — the generic apology shipped instead of the designed
    redirect). Post-loop order is now prediction-shield first; the
    redirect ships whatever the loop did. Regression-tested.
 3. **Example-copy guard in the chat prompt**: "the phrasing in these
    examples is off-limits for answers" added to Q1 (Gemini verbatim-
    copied the capabilities example; the echo shield caught it, but     the retry is only useful if the model knows example text is
     off-limits for answers).

Post-fix eval deltas: conversation_answered 50% → 100% (capabilities
answers in its own words), prediction ships the redirect, no
regressions elsewhere (a new `sales_today` fallback in run 2 was a
timeout burst eating the 30s budget — budget-ceiling behavior working
as designed, not a 429; suite 247 green incl. 4 new regressions:
short-429 wait+retry, long-429 immediate degrade, single-wait-per-turn,
prediction-redirect priority).

### 19. The Protik language switch — Bangla / Banglish (2026-09-28)

Full implementation of `docs/PROTIK_BANGLA_PLAN.md` (§6 steps 1–5).
Design decision unchanged from the plan: **translate at the model**
(native bilingual generation), never an MT layer — double translation
compounds grounding drift, and all gates (digits, name matching) are
language-agnostic by construction.

**Mode model.** `owners.assistant_language` ∈ `auto | bn | en`
(lightweight column migration in `database._ensure_columns`), persisted
via `PUT /auth/me/preferences`, surfaced on `GET /auth/me`. The chat
request carries an optional `language` field (per-turn override; the
UI's switch state); `handle_message` resolves request > persisted >
`auto`. Telemetry: `meta.language_mode`, `meta.detected_language`.

**Prompt side.** `CHAT_SYSTEM_PROMPT` gains the LANGUAGE rule and the
context carries `force_language` + `message_language`. `auto` mirrors
the owner's language (Bangla script, Banglish, or English); `bn`
forces Bangla prose even on English questions. Names stay
original-script; digits stay Western.

**Part A in Bangla.** `insights.build_insights(..., language='bn')`
appends the language directive to `_prompt`; the JSON contract is
unchanged (only summary/observation VALUES come back Bangla). Snapshots
carry their `language`. Because `analytics_snapshots` is
UNIQUE(run_id, section, period_type), the Bangla commentary is its own
SECTION (`insights_bn`), written alongside `insights` when the owner's
persisted mode is `bn` (best-effort — never fails the run).
`GET /analytics/dashboard?language=bn` serves `insights_bn` when
present, else the English snapshot with an honest `missing_language:
"bn"` marker — no live LLM call, no half-finished rerun. The internal
`insights_bn` key never leaks on plain requests.

**Deterministic layer speaks Bangla too (bn force).** Fixed fallbacks
(`FALLBACK_MESSAGE_BN`, `NARRATION_FALLBACK_BN`, refusals,
`CONVERSATION_FALLBACK_BN`, `PREDICTION_REDIRECT_BN`, …) swap in via an
exact-match table post-loop — only DETERMINISTIC text is localized,
never model prose. `_synth_answer` grows parallel Bangla templates
(numbers verbatim → checker-safe). A Bangla echo-shield variant
(`_ECHO_PHRASE_BN_RE`) guards the Bangla fixed lines.

**Shields go bilingual.** `_CONVERSATION_ASK_RE`, `_PREDICTION_RE`,
`_WORLD_KNOWLEDGE_RE`, and `_DOMAIN_HINTS` gain Bangla-script and
Banglish (romanized) triggers — "kemon acho", "আবহাওয়া",
"আগামী মাসে বিক্রি কত হবে", "bikri", "kormochari", "ponno". Two traps
fixed live:

 - *Python `\b` is wrong around Bengali words ending in combining
   vowel signs* (ি ে ো are Mn/Mc, not `\w`, so the trailing boundary
   never matches). All Bangla-script alternatives use Bengali-block
   lookarounds `(?<![\u0980-\u09FF])…(?![\u0980-\u09FF])` instead.
 - *Prediction-shaped Bangla asks classify as `sales`* (the বিক্রি
   hint fires), which previously triggered fetch-first on a refusal.
   The fetch-first rescue now skips prediction-shaped questions —
   the redirect is the designed answer regardless of language.

**Bengali numerals (plan §8 risk, live-verified).** Despite the prompt
rule, gemini-3.5-flash-lite writes ১৩৫০ in Bangla prose. Python `\d`
matches Bengali digits (Unicode decimal), so the checker and the
conversation digits-gate DO see them — no vacuous pass, but good
replies were being replaced. `_normalize_bn_numerals` now
transliterates ০-৯ → 0-9 on every shipped reply before the
shipped-grounded invariant.

**Evaluation.** Battery extended to 22 cases: q17 Bangla script in,
q18 Banglish greeting, q19 English-in with `bn` force, q20 Bangla
prediction → redirect, q21 identity in Bangla, q22 Banglish date
range; `--lang` pins a default mode; per-language eval gates
(PASS/FAIL/warn × auto/bn/en) print with the summary; expected-language
judge (Bengali unicode presence) fails `bn`-forced runs that answer
without Bangla script or leak an English fallback line. The battery
now raises `DAILY_CAP` for its own scratch store — 22 questions trip
the product's 20/day cap and the tail cases die as false FAILs.
Full run: **22/22 PASS** on gemini-3.5-flash-lite.

**Frontend.** `AUTO | বাংলা | EN` segmented switch on /protik
(persisted per owner, session-live), language on every `sendChat` and
`getDashboard`, Bangla suggestion chips + full panel i18n (thinking,
429 cap, 503, placeholder) under `bn`, period/run controls relabel,
`lang="bn"` on the hero, Noto Sans Bengali webfont in the app stack.
Receipts/POS stay English (plan §8 open question, decided). Tests:
`tests/test_language.py` (backend), `ProtikLanguage.test.jsx`
(frontend) — suite 300 backend / 41 frontend.
