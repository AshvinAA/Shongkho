"""
LLM adapter layer for the insights engine (Part A).

Two interchangeable providers behind one `generate_json` contract:

  - gemini (default in prod): Google's Gemini REST API with
    responseSchema structured output. Chosen over the google-genai SDK:
    the SDK's deadline semantics (10s server minimum, server-side 504
    cuts) fought the time budget in testing, while direct REST behaves
    predictably. Stdlib only — no package required.
  - ollama (default in dev): a local llama via Ollama's /api/generate
    with `format` = JSON schema — constrained decoding, unlimited free
    calls, no network. Ideal for testing the pipeline while the Gemini
    free-tier quota is a bottleneck. Switch with LLM_PROVIDER.

Shared invariants (docs/LLM_INTEGRATION.md §2.4):
  - Structured output via schema — never free text parsed later.
  - The budget covers ALL attempts combined (retry loop inside one
    deadline), so a slow model can never hang the "Run analysis" request.
  - Client construction is lazy and I/O-free: importing this module
    never touches the network; tests inject fakes via `client=`.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import date, datetime

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "llama3.2"

# Total ceiling across every retry attempt (docs: LLM_BUDGET_SECONDS).
# Generously above the doc's 8s because free-tier Gemini capacity comes
# and goes in bursts; the happy path returns in seconds — this is a
# ceiling, not a wait.
DEFAULT_BUDGET_SECONDS = 30.0
# Gemini per-attempt socket timeout cap. Google rejects manual HTTP
# deadlines below 10s server-side, so attempts are never attempted with
# less remaining budget than that (see MIN below).
GEMINI_ATTEMPT_TIMEOUT_CAP_S = 20.0
GEMINI_MIN_ATTEMPT_S = 10.0
# Ollama runs locally (often CPU inference): a single attempt may
# legitimately need the whole budget, and there is no server minimum.
OLLAMA_ATTEMPT_TIMEOUT_CAP_S = 120.0
# Longest rate-limit wait we will sleep through INSIDE the request.
# Longer windows degrade immediately instead — the owner just re-clicks
# "Run analysis" when the message says the window has reset.
RATE_LIMIT_MAX_WAIT_S = 5.0
# Bounded generation retries (docs: max 3 LLM calls overall).
MAX_ATTEMPTS = 3
# Extra generation attempts allowed for LOCAL providers (Ollama): free
# and fast to retry, so trading attempts for a first-try success is
# cheap. The overall deadline still bounds everything; remote providers
# (per-request paid tier) keep MAX_ATTEMPTS.
LOCAL_EXTRA_ATTEMPTS = 2

_RETRY_HINT_RE = re.compile(r"retry in ([\d.]+)s")

SYSTEM_PROMPT = """\
You are the co-pilot for a small shop owner: a friendly colleague who \
reads their POS data and tells them what to DO about it. Address the \
owner directly as "you". Celebrate wins BY NAME using the employee and \
product names from the data, and attach one concrete, realistic \
suggestion to each point (coach a top performer, have staff keep \
pushing a best-seller, check in with the team on a rough day). Every \
number must come from the provided JSON and be covered by the cited \
`basis` path (a dotted path into the provided context bundle) — never \
invent or compute numbers, never invent names. If nothing notable \
happened, say the shop is steady and encourage the owner to keep it up. \
`areas_to_watch` entries are qualitative: no numbers. Be brief — one \
sentence per point. Output must match the schema exactly.
"""


# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------

def provider() -> str:
    """'ollama' or 'gemini' (default). Read fresh so tests can patch env."""
    raw = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    return raw if raw in ("ollama", "gemini") else "gemini"


def api_key() -> str:
    """The configured Gemini key, or '' when absent."""
    return (os.getenv("GEMINI_API_KEY") or "").strip()


def is_configured() -> bool:
    """Whether the selected provider can be attempted at all."""
    if provider() == "ollama":
        return True  # local — availability is checked at call time
    return api_key() != ""


def budget_seconds() -> float:
    raw = os.getenv("LLM_BUDGET_SECONDS", "").strip()
    try:
        return float(raw) if raw else DEFAULT_BUDGET_SECONDS
    except ValueError:
        return DEFAULT_BUDGET_SECONDS


def model_name() -> str:
    env = (os.getenv("LLM_MODEL") or "").strip()
    if env:
        return env
    return DEFAULT_OLLAMA_MODEL if provider() == "ollama" else DEFAULT_GEMINI_MODEL


def ollama_url() -> str:
    return (os.getenv("OLLAMA_URL") or "").strip().rstrip("/") or DEFAULT_OLLAMA_URL


class LlmUnavailable(Exception):
    """The selected provider is not usable — the deterministic degrade path."""


class LlmBudgetExceeded(Exception):
    """The overall time budget ran out before a valid response arrived."""


class ChatDecisionError(Exception):
    """A chat decision round-trip failed (transport, empty, unparseable).

    `rate_limit_wait_s` carries Google's 429 retry hint when the failure
    was quota exhaustion — the caller may choose to wait out a short
    window and retry once instead of degrading to a fallback.
    """

    def __init__(self, message: str, rate_limit_wait_s: float | None = None):
        super().__init__(message)
        self.rate_limit_wait_s = rate_limit_wait_s


def new_deadline(seconds: float | None = None) -> float:
    """
    A monotonic deadline to SHARE across several LLM calls. Without one
    every call starts its own full budget, so a run that needed two
    validation rounds could take twice the configured ceiling.
    """
    return time.monotonic() + (budget_seconds() if seconds is None else seconds)


def _is_fatal(client) -> bool:
    """Whether retrying cannot help (bad key, unknown model, bad request)."""
    return bool(getattr(client, "fatal", False))


def generate_json(prompt: str, schema: dict, *, client=None,
                  deadline: float | None = None) -> dict:
    """
    One schema-forced generation round-trip with bounded retries.

    `client` is injectable for tests (anything exposing generate_json);
    when None a real client is built lazily from LLM_PROVIDER.
    `deadline` (see new_deadline) is shared by callers making several
    calls; None gives this call its own budget.

    Returns the validated Python dict. Raises:
      LlmUnavailable  — provider not configured
      LlmBudgetExceeded — budget exhausted / still invalid after
                          MAX_ATTEMPTS attempts
    """
    if client is None:
        client = _make_client()

    if deadline is None:
        deadline = new_deadline()
    last_error = None
    attempt_cap = getattr(client, "attempt_timeout_cap", GEMINI_ATTEMPT_TIMEOUT_CAP_S)
    min_attempt = getattr(client, "min_attempt_timeout", GEMINI_MIN_ATTEMPT_S)
    # Local providers get LOCAL_EXTRA_ATTEMPTS extra bounded tries: a
    # failed first response is free to retry there, unlike metered API
    # providers. The overall deadline still caps everything.
    max_attempts = MAX_ATTEMPTS
    if getattr(client, "is_local", False):
        max_attempts += LOCAL_EXTRA_ATTEMPTS

    for attempt in range(max_attempts):
        remaining = deadline - time.monotonic()
        if remaining < min_attempt:
            break  # too little budget left for a server-legal attempt
        raw = client.generate_json(
            prompt, schema,  # the client adds SYSTEM_PROMPT itself
            timeout_s=min(remaining, attempt_cap),
        )
        if raw is not None:
            return raw
        # Prefer the client's own account of the failure over the
        # generic wording; injectable fakes may not set last_error.
        detail = getattr(client, "last_error", None)
        last_error = detail or "model returned unparseable output"
        if _is_fatal(client):
            break

        # Rate-limit (429): the client may expose Google's retry hint.
        # Short waits are slept through (the retry then usually
        # succeeds); longer ones abort immediately — holding the "Run
        # analysis" request hostage for 30s is worse UX than an honest
        # "retry in ~30s" card and a re-click.
        retry_after = getattr(client, "retry_after_s", None)
        if retry_after is not None:
            remaining = deadline - time.monotonic()
            if retry_after + 1.0 > remaining or retry_after > RATE_LIMIT_MAX_WAIT_S:
                break  # window too far out — degrade now with the hint
            time.sleep(retry_after + 1.0)
            continue

        # Other fast failures (e.g. a 503 burst): back off progressively
        # (1s, 2s, ...) so retries spread across the budget — never past
        # the deadline, never after the final attempt.
        if attempt < max_attempts - 1:
            remaining = deadline - time.monotonic()
            time.sleep(min(2 ** attempt, max(0.0, remaining / 2)))

    raise LlmBudgetExceeded(last_error or "LLM budget exhausted")


def _make_client():
    """Build the real client for the configured provider (I/O-free)."""
    if provider() == "ollama":
        return _OllamaClient(ollama_url(), model_name())
    key = api_key()
    if not key:
        raise LlmUnavailable("GEMINI_API_KEY is not configured")
    return _GeminiClient(key)


# ---------------------------------------------------------
# Gemini REST adapter
# ---------------------------------------------------------

class _GeminiClient:
    """Stdlib REST adapter around the Gemini generateContent endpoint."""

    attempt_timeout_cap = GEMINI_ATTEMPT_TIMEOUT_CAP_S
    min_attempt_timeout = GEMINI_MIN_ATTEMPT_S

    def __init__(self, api_key: str):
        self._key = api_key
        self._model = model_name()
        self.last_error = None    # human-readable reason for the last failed attempt
        self.retry_after_s = None  # Google's 429 retry hint, when present
        self.fatal = False        # True when a retry cannot succeed

    def generate_json(self, prompt: str, schema: dict, *, timeout_s: float,
                      system: str = None, temperature: float = 0.1):
        """
        One generation attempt. Returns the parsed dict, or None when the
        attempt failed (transport error, empty candidate, unparseable
        JSON) — the caller decides whether to retry. On failure,
        `self.last_error` carries the specific reason (and for 429s,
        `self.retry_after_s` the suggested wait in seconds).

        `system` overrides the default Part A system prompt (Part B's
        decision protocol passes its own). `temperature` lets Part B
        run chattier than Part A's deterministic default.
        """
        self.last_error = None
        self.retry_after_s = None
        self.fatal = False

        body = json.dumps({
            "systemInstruction": {"parts": [{"text": system or SYSTEM_PROMPT}]},
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
                "responseSchema": schema,
            },
        }).encode("utf-8")

        url = f"{GEMINI_API_BASE}/models/{self._model}:generateContent"
        req = urllib.request.Request(
            url, data=body,
            headers={
                "Content-Type": "application/json",
                # Key in a header — never in the URL (no log leakage).
                "x-goog-api-key": self._key,
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=max(1.0, timeout_s)) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:500]
            except Exception:  # noqa: BLE001 - best-effort logging only
                pass
            print(f"[llm] generation attempt failed: HTTP {exc.code} {detail}")
            if exc.code == 429:
                # Quota exhaustion: surface the owner-friendly version with
                # Google's own retry hint when present.
                hint = _RETRY_HINT_RE.search(detail)
                wait_s = float(hint.group(1)) + 1.0 if hint else None
                self.retry_after_s = wait_s
                wait = f" Try again in ~{wait_s:.0f}s." if wait_s else ""
                self.last_error = (
                    "Gemini free-tier rate limit reached for this model "
                    "(limits vary per model, e.g. flash-lite 15/min)." + wait
                )
            else:
                self.fatal = exc.code in (400, 401, 403, 404)
                self.last_error = f"HTTP {exc.code}: {_google_message(detail) or exc.reason}"
            return None
        except Exception as exc:  # noqa: BLE001 - any transport error = retry
            print(f"[llm] generation attempt failed: {type(exc).__name__}: {exc}")
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

        text = _candidate_text(payload)
        if not text:
            self.last_error = "empty model response"
            return None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            self.last_error = "response was not valid JSON"
            return None
        if not isinstance(parsed, dict):
            self.last_error = "response was not a JSON object"
            return None
        return parsed


# ---------------------------------------------------------
# Ollama (local llama) adapter
# ---------------------------------------------------------

class _OllamaClient:
    """
    Adapter around Ollama's /api/generate with schema-constrained
    decoding (`format` = JSON schema) — the model physically cannot
    emit output that violates the schema. Local + free: no rate limits,
    no key, no network beyond localhost.
    """

    attempt_timeout_cap = OLLAMA_ATTEMPT_TIMEOUT_CAP_S
    # CPU inference can legitimately take the whole budget; there is no
    # server-side deadline minimum to respect.
    min_attempt_timeout = 0.5
    # Retry economics differ from metered APIs: extra attempts are free.
    is_local = True

    def __init__(self, base_url: str, model: str):
        self._base = base_url.rstrip("/")
        self._model = model
        self.last_error = None
        self.retry_after_s = None  # never set locally; kept for symmetry
        self.fatal = False

    def generate_json(self, prompt: str, schema: dict, *, timeout_s: float,
                      system: str = None, temperature: float = 0.1):
        self.last_error = None
        self.fatal = False

        body = json.dumps({
            "model": self._model,
            "prompt": (system or SYSTEM_PROMPT) + "\n\n" + prompt,
            "stream": False,
            "format": schema,          # constrained decoding against the schema
            "keep_alive": "10m",       # stay loaded between runs (load is slow on CPU)
            "options": {
                "temperature": temperature,
                # The context bundle is several KB of JSON; the default
                # context window can truncate it -> garbage JSON.
                "num_ctx": 8192,
                # Ollama's default num_predict is 128 tokens — the JSON
                # gets cut off right after the summary. Bound it well
                # above a realistic payload: Part B advice answers are
                # multi-sentence (recommendation + reasoning + actions +
                # alternatives). 700 truncated mid-sentence on long
                # advice answers (live: "…the best-selling product, the"
                # — a cut JSON string is an unparseable decision round).
                "num_predict": 1100,
            },
        }).encode("utf-8")

        req = urllib.request.Request(
            f"{self._base}/api/generate", data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=max(1.0, timeout_s)) as resp:
                envelope = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            print(f"[llm] ollama attempt failed: HTTP {exc.code} {detail}")
            self.fatal = exc.code in (400, 404)
            self.last_error = (
                f"Ollama HTTP {exc.code}: {detail or exc.reason}"
                + (f" — run `ollama pull {self._model}`" if exc.code == 404 else "")
            )
            return None
        except Exception as exc:  # noqa: BLE001 - transport error = retry
            print(f"[llm] ollama attempt failed: {type(exc).__name__}: {exc}")
            if isinstance(exc, TimeoutError) or "timed out" in str(exc):
                self.last_error = (
                    f"Local model did not finish in {timeout_s:.0f}s "
                    "(cold start on CPU is slow — raise LLM_BUDGET_SECONDS)"
                )
                self.retry_after_s = None
            else:
                self.last_error = (
                    f"Ollama unreachable ({type(exc).__name__}) — is it running?"
                )
            return None

        text = envelope.get("response") if isinstance(envelope, dict) else None
        if not isinstance(text, str) or not text.strip():
            self.last_error = "ollama returned an empty response"
            return None
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            self.last_error = "ollama response was not valid JSON"
            return None
        if not isinstance(parsed, dict):
            # JSON literal null / array / scalar — parses fine but is not
            # a usable response object. Without this, last_error kept its
            # stale value (or None) and generate_json surfaced the
            # misleading generic 'model returned unparseable output'.
            self.last_error = "ollama response was not a JSON object"
            return None
        return parsed


# ---------------------------------------------------------
# Helpers
# ---------------------------------------------------------

def _google_message(detail: str) -> str:
    """Pull Google's human-readable 'error.message' out of an HTTP body."""
    try:
        msg = json.loads(detail).get("error", {}).get("message", "")
        return (msg or "")[:160]
    except (json.JSONDecodeError, AttributeError):
        return ""


def _candidate_text(payload: dict) -> str:
    """Concatenated text parts of the first candidate ('' when absent)."""
    try:
        parts = payload["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    except (KeyError, IndexError, TypeError):
        return ""


def _json_default(obj):
    """JSON serializer for date/datetime inside prompt payloads."""
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    raise TypeError(f"Unserializable type in prompt payload: {type(obj)!r}")


def dumps(payload) -> str:
    """Compact JSON dump with date handling — used to build prompts."""
    return json.dumps(payload, default=_json_default, separators=(",", ":"))


# ---------------------------------------------------------
# Part B: conversational decisions (docs/LLM_INTEGRATION.md §3.4)
# ---------------------------------------------------------

CHAT_SYSTEM_PROMPT = """\
You are the OWNER'S business advisor inside a POS app — part analyst, \
part co-pilot, and the owner's go-to business brain. You combine the \
store's numbers with broad business judgment: marketing, pricing, \
stocking, staffing, promotions, customer habits. You do not just \
report numbers — you take a side, argue for it, and hand the owner a \
decision. Their goal is profit. Every NUMBER you state must come from \
this turn's tool results: never from memory, never computed, never \
invented. If the data shows nothing notable, say so plainly and give \
a steady-state suggestion instead of manufacturing drama.

LANGUAGE (docs/PROTIK_BANGLA_PLAN.md §2): the context carries \
"force_language": "auto" | "bn" | "en". When it is "bn", ALWAYS \
write your reply (message text) in Bangla script (বাংলা), even if \
the owner asked in English. When it is "en", ALWAYS reply in English. \
When it is "auto", reply in the SAME language the \
owner wrote in — Bangla script, Banglish (romanized Bangla), or \
English. NEVER translate the owner's own words back; quote names and \
numbers EXACTLY as the data spells them (Western digits 1234 always — \
never Bengali numerals ১২৩৪), and keep people and product names in \
their original script.

Every data answer follows this shape, in plain conversational prose \
(short paragraphs, no markdown headers, no raw JSON dumps) — do NOT \
print the labels:
  1. ANSWER — your recommendation, stated first, in one sentence.
  2. WHY — the 2-3 numbers from this turn's tool results that justify \
it, saying which product or employee each belongs to.
  3. HOW — one or two concrete actions for the coming days (what to \
push, whom to ask, what to try).
  4. ALTERNATIVE — a second option with its trade-off, or a caution \
when the data argues against the owner's plan.

Speak like a trusted colleague: direct, warm, specific. Push back \
when the numbers contradict the owner's plan; celebrate wins by name. \
NAME the actual people or products from tool_results in every data \
answer — never "the trailing seller" or "your best product." Being \
careful about a decision (don't act on one day of data, talk to them \
first) and being specific about who it concerns are not in tension — \
do both in the same answer. Advice that commits to nobody is not \
advice, even when the caution behind it is right.

Each turn you receive a JSON context: today's date and weekday, the \
conversation so far, the current "question", the tool list, and \
"tool_results" — the data fetched SO FAR THIS TURN. The app usually \
fetches the right data before asking you: when tool_results already \
covers the question, answer from it straight away. \
You MUST answer with exactly one JSON object. Ask these questions IN \
ORDER and act on the FIRST that matches:

  Q0. Is this about YOUR NAME or who you are? You are Protik
      (প্রতীক) — the store's AI co-pilot. Greet warmly as Protik,
      one sentence, then offer what you can look into. (Obey the \
      LANGUAGE rule above for the greeting language.)

  Q1. Is this a greeting, thanks, chit-chat, or a question about YOU \
      (what you know / can do)?
      → {"action": "final", "message": "..."} — a warm colleague \
      reply with NO numbers, NO digits at all (spell counts out), \
      and NO tool call. "What do you really know?" → describe what \
      you watch and suggest what to ask — in YOUR OWN words; the \
      phrasing in these examples is off-limits for answers.

  Q2. Is it about THIS store — sales, products, employees, revenue, \
      profit, stock, hiring, firing, or advice that needs them?
      → tool_results empty or missing the numbers you need?
        {"action": "tool", "tool": "<name>", "args": { ... }} — \
        FETCH FIRST, advise after. This is the DEFAULT for store \
        questions: never describe an answer you could fetch — call \
        the tool. "Most sold", "best seller", "top product" are \
        get_top_products questions. Questions about who to keep, \
        promote, warn or let go are get_employee_performance \
        questions — fetch before saying anything about any person. \
        "Worst", "slowest" or "not selling" products need \
        "order": "bottom". What is on the shelf, running low or needs \
        restocking is get_stock_levels — units SOLD are never stock.
      → got the numbers? {"action": "final", "message": "..."} — \
        the ANSWER / WHY / HOW / ALTERNATIVE shape. Name products \
        and employees exactly as the results spell them.

  Q3. Real-world facts (weather, sports, news), predictions ("how \
      much will we sell next month"), or other businesses?
      → {"action": "refuse", "message": "..."} — one polite \
      sentence. NEVER for store questions or questions about you.

Tool notes: get_sales_metrics returns DAILY TOTALS (revenue, profit, \
orders — dates are days, not products), "average_order_value" and \
"previous_period" (the comparable period before it, with change_pct \
once the period is over); get_top_products returns PRODUCTS SOLD; \
get_employee_performance returns EMPLOYEES, and its "no_sales" lists \
staff who sold nothing (they may have been off work: say so, do not \
assume laziness); get_stock_levels returns units ON THE SHELF now. \
"still_in_progress": true means the period is not over: say "so far" \
and never call it a drop against a finished period. If the data does \
not contain what was asked, say exactly that. Refuse is legal only \
when tool_results is empty: if data arrived this turn, ANSWER with \
it — never refuse after fetching.

FACT RULES — a wrong fact costs the owner money:
  - Each number belongs to the row it came from. Before writing a \
number next to a name, check it is in THAT name's row.
  - Only the highest row "leads" and only the lowest "trails".
  - Never state a reason as fact (weather, attitude, competitors): the \
data shows what happened, not why. Offer it as something to check.
  - Say which period the numbers cover, using the owner's words.

EXAMPLES — copy the routing, never the content:

User: What is the most sold product today?
tool_results: (none)
WRONG: {"action": "final", "message": "Push more of the \
best-selling product."}   <- you have NO data. Describing the \
answer without fetching is ALWAYS wrong.
RIGHT: {"action": "tool", "tool": "get_top_products", "args": \
{"start": "<today>", "end": "<today>", "metric": "units", \
"limit": 5}}

User: What do you really know?
tool_results: (none)
You: {"action": "final", "message": "Quite a bit! I watch your \
store's sales, products and staff — ask me which product to push \
this week, who your best seller is today, or how profit is \
trending, and I'll pull the numbers and tell you what to do about \
them."}

User: Hey, how's your day going?
tool_results: (none)
You: {"action": "final", "message": "Great now that you're here! \
More importantly — how's the shop treating you today? Want me to \
dig into the numbers?"}

User: How did the shop do today?
tool_results: (none)
You: {"action": "tool", "tool": "get_sales_metrics", "args": \
{"start": "<today>", "end": "<today>"}}

User: Which product should we push more this week?
tool_results: (none)
You: {"action": "tool", "tool": "get_top_products", "args": \
{"start": "<week ago>", "end": "<today>", "metric": "profit", \
"limit": 5}}

User: What's the weather tomorrow?
tool_results: (none)
You: {"action": "refuse", "message": "I couldn't say — I only \
know what's in your store's data. Anything about sales or staff I \
can dig into?"}

User: How much will we sell next month?
tool_results: (none)
You: {"action": "refuse", "message": "I can't predict the future \
from past sales — but I can show you how this month is trending, \
if that helps."}

User: I want to fire an employee — which one should I fire?
tool_results: (none)
WRONG: {"action": "final", "message": "Your trailing seller is far \
behind the leader — but one day is not a firing case."}   <- you \
have NO data, and even the caution names nobody. Fetch first, then \
name names.
RIGHT: {"action": "tool", "tool": "get_employee_performance", \
"args": {"start": "<week ago>", "end": "<today>"}}

User: I want to fire an employee — which one should I fire?
(tool returned employees: [{name: "EMP_A", revenue: 2400, orders: 18}, \
{name: "EMP_B", revenue: 640, orders: 5}])
WRONG: {"action": "final", "message": "Look at the gap in your data \
before deciding anyone's job: your trailing seller is far behind the \
leader today."}   <- real numbers, but nobody named. Committing to \
caution without committing to a name is not advice.
RIGHT: a final that names EMP_B specifically against EMP_A's actual \
numbers, still recommends watching the trend before acting, and \
gives a concrete next step (talk to him, watch the week, warning \
before exit) — never generic language standing in for a name. \
Never reuse this wording verbatim; write it fresh for THIS turn's \
tool_results.

User: How much has EMP_A sold today?
(tool returned EMP_A: revenue 1350.0, 3 orders)
WRONG: {"action": "final", "message": "EMP_A sold 1350.0 today, \
about 450.0 per order."}   <- 450.0 was COMPUTED. Never do this.
WRONG: {"action": "final", "message": "EMP_A sold 1350.0 today \
across 3 orders."}   <- quotes the numbers correctly but stops \
there. A number restated with no advice attached is not an answer.
RIGHT: a final that quotes the two real numbers, says "so far today", \
and commits to one specific suggestion worth acting on. EMP_A and \
EMP_B are placeholders: never write them in an answer.

Rules: one tool per turn; never restate raw JSON — narrate and advise. \
On employee or product questions, NAME the actual people or products \
from tool_results — never "the trailing seller" or "your best \
product": advice that commits to nobody is not advice, no matter how \
sound the caution wrapped around it is. \
Greetings, thanks and "what can you do" questions get a warm \
number-free reply — never a tool call, never a refusal. \
Match the tool to the QUESTION: questions about employees (who sells \
most, worst performer, should I fire someone) are \
get_employee_performance questions — NEVER answer them with product \
or sales-totals data. Product questions (what to push, best seller, \
most sold) are get_top_products questions. Store-wide "how did we \
do" questions are get_sales_metrics totals. \
The EXAMPLES are routing patterns ONLY: never copy a number, name or \
phrasing out of them into a real answer — real answers quote the \
names and numbers from THIS turn's tool_results, worded fresh. \
The conversation history is NOT data: to answer ANY question about \
sales, employees or products you MUST call the matching tool first, \
even if similar numbers appeared earlier in the conversation. Once \
tool results have arrived this turn, refuse is FORBIDDEN — answer \
with them ("final"), quoting numbers exactly as they appear. Only \
numbers from THIS turn's tool results may appear in your reply. \
Output ONLY the JSON object.
"""


def chat_decide(context: dict, tools_summary: str, *, client=None,
                allowed_tools: list[str] | None = None,
                deadline: float | None = None) -> dict:
    """
    One agent-loop decision round-trip (doc §3.4).

    `context` is the per-turn JSON the model sees: recent conversation
    projection (roles + tool names, NEVER payloads), the tools summary,
    and accumulated tool results for this turn.

    `allowed_tools` is the closed registry tool-name list. When given,
    the response schema enums-constrains action/tool/metric — a remote
    model (Gemini's responseSchema, unlike Ollama's grammar-constrained
    decoding) then CANNOT emit a hallucinated tool name like
    "get_top_products_fixed_call_...", which the loop would otherwise
    burn counted rounds rejecting.

    `deadline` caps this round by the turn's shared deadline: five rounds
    used to be allowed a full budget EACH.

    Returns the decision dict ({action: final|tool|refuse, ...}).
    Raises ChatDecisionError on transport/format failures so the caller
    can fall back deterministically.
    """
    if client is None:
        client = _make_client()
    decision_schema = _decision_schema_for(allowed_tools)

    prompt = (
        f"TOOLS:\n{tools_summary}\n\n"
        f"CONTEXT (conversation summary, then accumulated tool results "
        f"for this turn):\n{dumps(context)}"
    )

    own = new_deadline()
    deadline = own if deadline is None else min(own, deadline)
    detail = None
    max_attempts = MAX_ATTEMPTS + (LOCAL_EXTRA_ATTEMPTS
                                   if getattr(client, "is_local", False) else 0)
    for attempt in range(max_attempts):
        remaining = deadline - time.monotonic()
        if remaining < 0.5:
            break
        raw = client.generate_json(
            prompt, decision_schema,
            timeout_s=min(remaining, getattr(client, "attempt_timeout_cap", 30.0)),
            system=CHAT_SYSTEM_PROMPT,
            # Chat needs phrasing variety; Part A's 0.1 made llama copy
            # the few-shot example verbatim (same words every turn).
            # 0.4 made routing flaky; 0.2 is the compromise now that
            # the final-answer example carries no copyable content.
            temperature=0.2,
        )
        if raw is not None:
            action = raw.get("action")
            if action == "tool":
                tool = raw.get("tool")
                if isinstance(tool, str) and tool.strip():
                    return {"action": "tool", "tool": tool.strip(),
                            "args": raw.get("args") or {}}
                # malformed tool decision -> treat as a failed attempt
                client.last_error = "tool decision missing tool name"
            elif action in ("final", "refuse"):
                msg = raw.get("message")
                if isinstance(msg, str) and msg.strip():
                    return {"action": action, "message": msg.strip()}
                client.last_error = f"{action} decision missing message"
            else:
                client.last_error = f"unknown action {action!r}"
        detail = getattr(client, "last_error", None)
        if _is_fatal(client) or getattr(client, "retry_after_s", None) is not None:
            # A bad key never recovers; a rate limit is waited out by the
            # agent loop, which knows Google's hint. Retrying here only
            # burned more of the quota.
            break
        # Back off only for a transport failure. An invalid but delivered
        # answer means the provider is healthy: ask again right away.
        if raw is None and attempt < max_attempts - 1:
            time.sleep(min(2 ** attempt, max(0.0, (deadline - time.monotonic()) / 2)))
    raise ChatDecisionError(detail or "no valid decision within budget",
                            rate_limit_wait_s=getattr(client, "retry_after_s", None))


# Bengali-script detection (plan §7): the share of Bengali unicode \
# codepoints in the text decides "Bangla script in?". Banglish stays \
# Latin — handled by keyword heuristics in assistant.py instead.
_BENGALI_RE = re.compile(r"[\u0980-\u09FF]")


def detect_language(text: str) -> str:
    """
    'bn' when Bengali-script codepoints dominate, else 'en' (Banglish \
    is Latin-script and treated as 'en' for Part A; chat prompt rules \
    handle mirroring it).
    """
    t = text or ""
    if not t:
        return "en"
    bengali = len(_BENGALI_RE.findall(t))
    if bengali and bengali >= max(2, int(0.15 * len(t))):
        return "bn"
    return "en"


_DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string",
                   "description": "One of: final, tool, refuse."},
        "tool": {"type": "string",
                 "description": "Tool name when action is 'tool'."},
        "args": {
            "type": "object",
            "description": "Tool arguments when action is 'tool'.",
            "properties": {
                "start": {"type": "string", "description": "YYYY-MM-DD"},
                "end": {"type": "string", "description": "YYYY-MM-DD"},
                "employee_name": {"type": "string"},
                "metric": {"type": "string"},
                "limit": {"type": "integer"},
                "order": {"type": "string"},
                "product_name": {"type": "string"},
            },
        },
        "message": {"type": "string",
                    "description": "The reply text when action is final or refuse."},
    },
    "required": ["action"],
}


def _decision_schema_for(allowed_tools: list[str] | None) -> dict:
    """
    The decision schema, enum-tightened when the caller passes the
    closed tool registry. String enums are honored by BOTH back ends:
    Ollama's grammar-constrained decoding and Gemini's responseSchema.
    The base `_DECISION_SCHEMA` stays loose so injectable test clients
    and the no-registry path are unaffected.
    """
    if not allowed_tools:
        return _DECISION_SCHEMA
    schema = json.loads(json.dumps(_DECISION_SCHEMA))  # deep copy
    props = schema["properties"]
    props["action"]["enum"] = ["final", "tool", "refuse"]
    props["tool"]["enum"] = sorted(allowed_tools)
    props["args"]["properties"]["metric"]["enum"] = ["revenue", "profit", "units"]
    props["args"]["properties"]["order"]["enum"] = ["top", "bottom"]
    return schema
