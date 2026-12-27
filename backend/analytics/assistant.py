"""
Part B — conversational analytics orchestration (docs/LLM_INTEGRATION.md §3).

The agent loop, the memory split, and the response envelope:

  - MEMORY VS STORAGE: every turn is PERSISTED in assistant_messages
    (cap counting, reload, audit); the prompt window is only a
    PROJECTION of the last N turns carrying {role, message, tool_names}
    — never tool payloads (doc §3.2: results must be re-fetched, not
    remembered).
  - LOOP: bounded at ASSISTANT_TOOL_CALL_CAP tool calls. Tool errors
    (ValueError) go back to the model as the observation for ONE counted
    corrective retry. A turn that never reaches `final` degrades to a
    fixed fallback message — never a 500.
  - ENVELOPE: text-only product — the LLM writes `message`, and that
    is the deliverable. The narration runs the Part A number checker
    against the accumulated tool results; on failure the message is
    replaced with an honest fallback pointing at the dashboard charts.
    The checker keeps every shipped number real.
  - store_id/owner_id is injected server-side everywhere; the LLM never
    supplies scope and never gets write access to anything.

No DB transaction spans an LLM call: rows are committed per-turn and the
session is released before every LLM round.

LANGUAGE (docs/PROTIK_BANGLA_PLAN.md §1–§3): the language mode flows
from the request (per-turn) or the owner's persisted preference —
'auto' mirrors the message language, 'bn' forces Bangla everywhere
(model prose AND deterministic fallbacks), 'en' is plain English.
Gates are language-agnostic (Western digits + original-script names).
"""
import re
import time
from datetime import date, datetime, timedelta

import clock
import models
from analytics import grounding, insights, llm, questions, tools

# Env-tunable limits (doc §4 defaults).
WINDOW_TURNS = 8       # sliding-window projection size (turns)
DAILY_CAP = 20         # assistant messages / day / store
TOOL_CALL_CAP = 5      # hard agent-loop bound
# One turn may use this many LLM budgets IN TOTAL. Every round used to
# get a full budget of its own, so a bad turn could spin for minutes.
TURN_BUDGETS = 2.0
# Fetch the data a classified question needs BEFORE the first LLM round.
# That removes one of the two round trips of a normal answer (the main
# cost of a turn) and leaves the model nothing to answer from memory.
PREFETCH = True

# Text-only product: the charts live on the dashboard; the assistant's
# deliverable is advice in prose. Tool payloads ground the numbers and
# feed the checker — they just never render as UI blocks.

FALLBACK_MESSAGE = "I wasn't able to work that out — try rephrasing?"
NARRATION_FALLBACK = (
    "I pulled your store data but couldn't phrase the answer reliably — "
    "the dashboard charts have the numbers. Try rephrasing?"
)
NOT_CONFIGURED_MESSAGE = "Assistant is not configured"
REFUSAL_FALLBACK = "I can't answer that from store data."
# Refusal AFTER this turn fetched data — the model was told to answer
# with the results and refused again; its refusal text is untrustworthy
# there (observed: it echoes the corrective error verbatim). Ship a
# fixed honest line instead.
REFUSAL_AFTER_DATA_FALLBACK = (
    "I pulled the numbers but couldn't land on solid advice for that — "
    "try rephrasing?"
)
# A NO-DATA turn (greeting, capabilities question, misfired refusal)
# whose reply tripped the number gate twice: llama keeps sprinkling
# digits into chit-chat ("top 3 products"). Shipping the scary
# "couldn't work that out" dead-end here is worse than a warm canned
# line — nothing numerical was claimed either way.
CONVERSATION_FALLBACK = (
    "I'm here to be your business co-pilot — ask me which product to \
push this week, who's selling the most today, or how profit looks, \
and I'll pull the numbers and give you real advice."
)
DATA_NO_REPLY_FALLBACK = (
    "I need to pull your store numbers to answer that properly, but \
the step didn't come out reliably this time — try rephrasing?"
)

# ---- Bangla fallbacks (docs/PROTIK_BANGLA_PLAN.md §3) ----------------
# Deterministic answers must speak the conversation's language: an
# English fallback inside a Bangla exchange breaks trust. Paired
# 1:1 with the constants above; applied post-loop when force mode is
# 'bn' (mirrored turns keep the model's own language on fallbacks).
FALLBACK_MESSAGE_BN = "এটা নিয়ে নির্ভরযোগ্যভাবে হিসাব করতে পারলাম না — একটু অন্যভাবে জিজ্ঞেস করুন?"
NARRATION_FALLBACK_BN = (
    "দোকানের ডেটা টেনে এনেছি, কিন্তু নির্ভরযোগ্যভাবে উত্তরটা সাজাতে "
    "পারলাম না — ড্যাশবোর্ডের চার্টে সংখ্যাগুলো আছে। একটু অন্যভাবে "
    "জিজ্ঞেস করুন?"
)
REFUSAL_FALLBACK_BN = "দোকানের ডেটা থেকে আমি এটার উত্তর দিতে পারছি না।"
REFUSAL_AFTER_DATA_FALLBACK_BN = (
    "সংখ্যাগুলো এনেছি, কিন্তু এটা নিয়ে ভরসাযোগ্য পরামর্শে পৌঁছাতে "
    "পারলাম না — একটু অন্যভাবে জিজ্ঞেস করুন?"
)
CONVERSATION_FALLBACK_BN = (
    "আমি আপনার ব্যবসার সহ-পাইলট — এই সপ্তাহে কোন পণ্য বেশি চাপ দেবেন, "
    "আজ কে সবচেয়ে বেশি বিক্রি করেছে, বা লাভ কেমন চলছে — জিজ্ঞেস করুন, "
    "আমি সংখ্যা তুলে এনে সত্যিকারের পরামর্শ দেব।"
)
DATA_NO_REPLY_FALLBACK_BN = (
    "উত্তর দিতে দোকানের সংখ্যাগুলো দরকার, কিন্তু এই ধাপটি এবার "
    "নির্ভরযোগ্যভাবে হয়নি — একটু অন্যভাবে জিজ্ঞেস করুন?"
)
PREDICTION_REDIRECT_BN = (
    "পুরোনো বিক্রির ডেটা দেখে ভবিষ্যৎ বলা সম্ভব নয় — তবে চাইলে এই "
    "মাসের ধারাটা দেখিয়ে দিতে পারি।"
)
# No tool reads customer data. The model used to answer "who is my best
# customer?" with an EMPLOYEE's name and figures.
CUSTOMER_REDIRECT = (
    "I can't see customer spending from here — the Customers page lists "
    "everyone with their total spend. I can help with sales, staff, "
    "products and stock."
)
CUSTOMER_REDIRECT_BN = (
    "এখান থেকে আমি কাস্টমারদের খরচের তথ্য দেখতে পাই না — Customers পেজে "
    "সবার মোট কেনাকাটা আছে। বিক্রি, স্টাফ, পণ্য আর স্টক নিয়ে আমি সাহায্য "
    "করতে পারি।"
)

# Live-found 3B failure: the model copies the prompt EXAMPLES' argument
# PLACEHOLDERS ("start": "<today>") into real tool calls. Repair the
# known literals deterministically instead of burning a ValueError
# round on them.
_DATE_LITERALS = {"<today>": 0, "<yesterday>": 1,
                  "<week ago>": 7, "<month ago>": 30}

# Live turn 46/48: the model echoed the prompt's own example sentences
# ("Consider a structured warning for the trailing seller…", "Push more
# of the best-selling product, the") as its "answer" — twice, on
# unrelated questions, even byte-identically. Echoing is never an
# answer: detected post-loop and replaced with data or the honest
# fallback. The blocklist is the prompt's example PROSE; a genuine
# answer never reproduces it verbatim.
_ECHO_PHRASE_RE = re.compile(
    r"(structured warning for the trailing seller|"
    r"push more of the best-selling product|"
    r"one day is not a firing case|"
    r"watch the gap across the whole week|"
    r"structured warning beats an abrupt exit|"
    r"quite a bit! i watch your store|"
    r"\bEMP_[AB]\b)", re.I)

# Live turn 48: "how are you" fetched sales data and the synthesizer
# answered a GREETING with "Your store took 0…". A conversational ask
# must never be synthesized from data — the warm line is the answer.
# Bangla/Banglish variants per plan §3 ("kemon acho" alone is also
# "how do you do"; "tomar nam ki" asks MY name).
_CONVERSATION_ASK_RE = re.compile(
    r"\b(how are you|how.?s it going|who are you|what can you do|"
    r"what do you do|what do you (?:really\s+)?know|"
    r"tell me about yourself|your name|how do you work|"
    r"thanks|thank you|hello|hi there|hey there|"
    r"good morning|good evening|"
    r"kemon acho|kemon achen|ki khobor|kemonto achen|"
    r"tumi kemon acho|apni kemon achen|valo achi|"
    r"tomar nam ki|apnar nam ki|tumi ke|apni ke|"
    r"dhonnobad|thank.*?bangla)\b"
    # Bangla-script asks. NOTE: \b is WRONG around Bengali words whose
    # final char is a combining vowel sign (ি ে ো — Mn/Mc, not \w in
    # Python re): the boundary after them never matches. Guard with
    # Bengali-block lookarounds instead (plan §3).
    r"|(?<![\u0980-\u09FF])(?:আপনি|তুমি)\s*(?:কেমন|কে)(?![\u0980-\u09FF])"
    r"|(?<![\u0980-\u09FF])(?:আপনার|তোমার)\s*নাম"
    r"|(?<![\u0980-\u09FF])ধন্যবাদ", re.I)

# Live q8: "How much will we sell next month?" got product-push advice —
# the model will not reliably refuse predictions. The prompt's DESIGNED
# answer for predictions is an honest redirect; the loop enforces it
# when the question is unambiguously prediction-shaped (will/forecast
# phrasing — never past-tense asks).
_PREDICTION_RE = re.compile(
    r"\bhow much will (?:we|i|the shop|the store|you) (?:sell|make|earn)\b"
    r"|\bwhat will (?:we|i|the shop|the store) (?:sell|make|earn)\b"
    r"|\b(?:sales|revenue)\s+(?:forecast|projection|prediction)\b"
    r"|(?<![\u0980-\u09FF])(?:আগামী|পরের)\s*(?:মাস|সপ্তাহ|বছর)"
    r".*(?<![\u0980-\u09FF])(?:কত|কতটুকু|কিছু)"
    r"|(?<![\u0980-\u09FF])(?:বিক্রি|বিক্রয়)\s*(?:কত|কেমন)\s*(?:হবে|বাড়বে)"
    r"|\bagami\s*(?:mas|month|week)\b"
    r"|\b(?:predict|forecast)\b.{0,40}\b(?:sales|revenue|profit)\b"
    r"|\bwill\s+(?:we|i|sales|revenue|profit)\b.{0,40}\b(?:next|tomorrow)\b",
    re.I)
PREDICTION_REDIRECT = ("I can't predict the future from past sales — but I "
                       "can show you how this month is trending, if that "
                       "helps.")

# Exact-match swap table: fixed English fallback line -> Bangla pair.
# Only DETERMINISTIC text is localized (plan §3); the model's own prose
# is never rewritten here. Lives below every constant it references.
_BN_FALLBACKS = {
    FALLBACK_MESSAGE: FALLBACK_MESSAGE_BN,
    NARRATION_FALLBACK: NARRATION_FALLBACK_BN,
    REFUSAL_FALLBACK: REFUSAL_FALLBACK_BN,
    REFUSAL_AFTER_DATA_FALLBACK: REFUSAL_AFTER_DATA_FALLBACK_BN,
    CONVERSATION_FALLBACK: CONVERSATION_FALLBACK_BN,
    DATA_NO_REPLY_FALLBACK: DATA_NO_REPLY_FALLBACK_BN,
    PREDICTION_REDIRECT: PREDICTION_REDIRECT_BN,
    CUSTOMER_REDIRECT: CUSTOMER_REDIRECT_BN,
}
# Fixed lines carry no information about the store. Left in the prompt
# window the model imitates them ("try rephrasing?") on later questions.
_CANNED = frozenset(_BN_FALLBACKS) | frozenset(_BN_FALLBACKS.values())


def _bn_fallback_swap(reply: str) -> str:
    """'bn' force mode: swap a fixed English fallback for its Bangla
    pair. Exact-match on the constants — anything the model or the
    synthesizer wrote passes through unchanged."""
    return _BN_FALLBACKS.get(reply or "", reply or "")


# Bengali numerals -> Western digits (plan §8 risk, live-verified with
# gemini-3.5-flash-lite: the model writes ১৩৫০ despite the prompt
# rule). Deterministic transliteration keeps the number checker
# meaningful — Bengali digits have no Latin counterparts, so the
# grounding gate would otherwise pass them vacuously.
_BN_DIGIT_TABLE = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def _normalize_bn_numerals(text: str) -> str:
    """Translate Bengali numerals in a reply to Western digits."""
    return (text or "").translate(_BN_DIGIT_TABLE)

# Live q7: "What's the weather tomorrow?" -> the model FETCHED sales
# data and shipped store totals — a grounded non-sequitur. World-
# knowledge asks (weather/sports/news) get the deterministic refusal:
# the model will not reliably refuse them even unprompted.
_WORLD_KNOWLEDGE_RE = re.compile(
    r"\b(weather|rain|temperature|forecast|sports|world cup|olympics|"
    r"election|president|prime minister|news|stock market|bitcoin|"
    r"crypto|celebrity|movie|song|"
    r"abohawa|bristi|borsha|football|cricket|sangbad)\b"
    # Bengali-block lookarounds, not \b — see the note above.
    r"|(?<![\u0980-\u09FF])(?:আবহাওয়া|বৃষ্টি|বিশ্বকাপ|খেলা|সংবাদ)", re.I)

# Sales-domain hints (turn 45: "How are we doing on sales today?" was
# unclassifiable, so the echo passed every gate vacuously). Deliberately
# does NOT include bare "doing" — "how are you doing?" is a greeting.
# ---- question-domain classification (relevance gating) ----
# Live-found failure: "Who is the worst performing employee?" -> llama
# fetched PRODUCTS and answered with a product's revenue. Every number
# was REAL, so the number-checker passed it — but the answer did not
# address the question. Numbers must be not only real but RELEVANT:
# an employee question must be grounded in employee data, etc.
_DOMAIN_HINTS = {
    "sales": re.compile(
        r"\b(sale|sales|sold|sell|revenue|profit|order|orders|earning|"
        r"earnings|income|trending|"
        r"how are we|how.?s the (?:shop|store|business)|"
        r"how is the (?:shop|store|business)|how.?s business|"
        r"how is business|"
        # Bangla/Banglish sales words (plan §3): বিক্রি = sale(s),
        # লাভ = profit, আয় = income, বেচা/বেচেছে = sold. Bengali-block
        # lookarounds, not \b (combining vowel signs are not \w).
        r"bikri|bikroy|becha|beche|bechhe|labh|aya|"
        r"bikri kore|koto bikri)\b"
        r"|(?<![\u0980-\u09FF])(?:বিক্রি|বিক্রয়|লাভ|আয়|বেচেছে|বেচা|দোকান)", re.I),
    "employee": re.compile(
        r"\b(employee|employees|staff|worker|workers|team|seller|sellers|"
        r"performing|performer|performers|firing|fire|who is|who was|who's|"
        r"which employee|"
        # Advice-intent phrasings (live gap: "Should I lay off my weakest
        # seller?" / "Should I let someone go?" carry no explicit
        # employee noun — the intent word IS the signal).
        r"lay.?off|let\s+(?:\w+\s+){0,2}go|letting\s+go|struggling|weak|"
        r"weakest|should\s+(?:i|we)\s+keep|"
        # Bangla/Banglish: কর্মচারী/কর্মী = employee/staff, দুর্বল = weak,
        # চাকরি ছাড়া/বাদ = let go. (Bengali-block lookarounds — see the
        # sales note.)
        r"kormochari|kormi|karmachari|durbol|chakri|chakri chere)\b"
        r"|(?<![\u0980-\u09FF])(?:কর্মচারী|কর্মী|স্টাফ|কর্মীরা|দুর্বল)", re.I),
    "product": re.compile(
        r"\b(product|products|item|items|stock(?!\s+market)|inventory|sku|best.?seller|"
        r"bestselling|most sold|push|"
        # Bangla/Banglish: পণ্য = product, মাল/জিনিস = goods/stuff,
        # স্টক = stock. (Bengali-block lookarounds — see the sales note.)
        r"ponno|mal|jinis|jinish|stok)\b"
        r"|(?<![\u0980-\u09FF])(?:পণ্য|স্টক|মাল)", re.I),
}
# Which tool answers which subject, and where its rows live.
_TOOL_FOR = {"sales": "get_sales_metrics",
             "employee": "get_employee_performance",
             "product": "get_top_products",
             "stock": "get_stock_levels"}
# "How are sales today AND who are my best employees" needs both halves;
# "who SOLD the most" is only about people.
_ALSO_SALES_RE = re.compile(
    r"\b(?:sales|revenue|profit|bikri|labh)\b|বিক্রি|লাভ", re.I)
_AND_RE = re.compile(r"\b(?:and|also|plus|ar|ebong)\b|&|এবং|\sআর\s", re.I)
_FOLLOW_UP_RE = re.compile(
    r"^\W*(?:and|what about|how about|also|or|then|ar|আর|এবং|তাহলে)\b|^\W*(?:আর|এবং|তাহলে)\s",
    re.I)


def _wants_both(message: str) -> bool:
    text = message or ""
    return bool(_ALSO_SALES_RE.search(text) and _AND_RE.search(text)
                and _DOMAIN_HINTS["employee"].search(text))


class _Turn:
    """
    What one question is about, worked out once per turn: the names this
    store knows, the subject, and the periods. A short follow-up ("and
    last week?") inherits whatever it leaves out from the previous
    question.
    """

    def __init__(self, db, owner_id: int, message: str, previous: str = ""):
        self.message = message or ""
        self.today = clock.today()
        self.employees = [row[0] for row in db.query(models.Employee.name).filter(
            models.Employee.employer_id == owner_id) if row[0]]
        self.products = [row[0] for row in db.query(models.Product.product_name)
                         if row[0]]
        self.follows = previous if (
            previous and _FOLLOW_UP_RE.search(self.message)
            and len(self.message.split()) <= 8) else ""
        self.domain = self._subject(self.message)
        if self.domain is None or (
                self.follows and self.domain == "sales"
                and not _ALSO_SALES_RE.search(self.message)):
            self.domain = self._subject(self.follows) or self.domain
        self.periods = questions.periods_in(self.message, self.today)
        if not self.periods and self.follows:
            self.periods = questions.periods_in(self.follows, self.today)

    def _subject(self, text: str) -> str | None:
        if not text:
            return None
        if _WORLD_KNOWLEDGE_RE.search(text) and not any(
                _DOMAIN_HINTS[d].search(text) for d in ("sales", "product")):
            return None
        return questions.subject(
            text, employee_names=self.employees,
            product_names=self.products, hints=_DOMAIN_HINTS)

    def named(self, names: list) -> list:
        return (questions.names_mentioned(self.message, names)
                or questions.names_mentioned(self.follows, names))


def _plan_fetches(turn: _Turn, domain: str | None) -> list:
    """
    [(tool, args)] a correct model would call for this question, the
    primary call first; empty when it does not ask for store data. Args
    are always complete.

    The period is the one the question NAMES. When it names none: the past
    month for one particular product, otherwise today.
    This used to be today regardless, so "best product last week" could
    be answered with today's figures.
    """
    if domain is None:
        # "How's today?" has no subject word but clearly asks about the
        # store; a greeting names no period and needs no data.
        if not turn.periods:
            return []
        domain = "sales"
    if domain == "stock":
        args, named = {}, turn.named(turn.products)
        if len(named) == 1:
            args["product_name"] = named[0]
        return [("get_stock_levels", args)]

    periods = turn.periods or [(turn.today, turn.today)]
    if domain == "product" and not turn.periods and turn.named(turn.products):
        # "Is Ghee selling at all?" is about lately, not this morning.
        periods = [(turn.today - timedelta(days=29), turn.today)]

    plan = []
    for start, end in periods[:2]:
        window = {"start": start.isoformat(), "end": end.isoformat()}
        if domain == "employee":
            args, named = dict(window), turn.named(turn.employees)
            if len(named) == 1:
                args["employee_name"] = named[0]
            plan.append(("get_employee_performance", args))
            if _wants_both(turn.message):
                plan.append(("get_sales_metrics", dict(window)))
        elif domain == "product":
            text = turn.message.lower()
            metric = ("profit" if re.search(r"\bprofit|\bmargin|\blabh\b|লাভ", text)
                      else "units" if re.search(
                          r"\bmost sold|\bunits?\b|\bquantity|how many", text)
                      else "revenue")
            args = {**window, "metric": metric, "limit": 5}
            named = turn.named(turn.products)
            if len(named) == 1:
                args["product_name"] = named[0]
            elif questions.wants_bottom(turn.message):
                args["order"] = "bottom"
            plan.append(("get_top_products", args))
        else:
            plan.append(("get_sales_metrics", dict(window)))
    return plan


def _model_view(payload: dict) -> dict:
    """
    What the MODEL sees of a tool result: no photo links, ids or
    duplicated lists. Fewer tokens every round, and nothing that could be
    mistaken for a business figure. The checker keeps the full payload.
    """
    drop = {"photo", "employee_id", "product_id", "key", "section",
            "products_ranked"}

    def clean(node):
        if isinstance(node, dict):
            return {k: clean(v) for k, v in node.items()
                    if k not in drop and v is not None}
        if isinstance(node, list):
            return [clean(v) for v in node]
        return node

    view = clean(payload)
    if len(payload.get("series") or []) <= 1:
        view.pop("series", None)  # one bucket just repeats the totals
        view.pop("best", None)
    return view


def _fetch(db, owner_id: int, tool: str, args: dict, *, executed: list,
           observations: list, accumulated: list, telemetry: dict,
           context: dict) -> bool:
    """Run one tool and record it everywhere. True when data landed."""
    executed.append({"tool": tool, "args": args})
    try:
        payload = tools.execute(db, owner_id, tool, args)
    except ValueError as exc:
        # Self-correction: the error text IS the observation.
        observations.append({"tool": tool, "error": str(exc)})
        telemetry["tool_errors"].append({"tool": tool, "error": str(exc)})
        context["tool_results"] = observations
        return False
    accumulated.append({"tool": tool, "args": args, "data": payload})
    observations.append({"tool": tool, "result": _model_view(payload)})
    telemetry["tool_calls_ok"] += 1
    context["tool_results"] = observations
    return True


class AssistantUnavailable(Exception):
    """The LLM provider is not configured — deterministic 503 path."""


class DailyCapReached(Exception):
    """The owner used their assistant messages for today — 429 path."""

    def __init__(self, cap: int):
        super().__init__(f"daily cap {cap} reached")
        self.cap = cap


# ---------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------
def _today_bounds():
    now = datetime.utcnow()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def messages_today(db, owner_id: int) -> int:
    """Assistant turns persisted today — the doc §3.6 cap counter."""
    start, end = _today_bounds()
    return db.query(models.AssistantMessage).filter(
        models.AssistantMessage.owner_id == owner_id,
        models.AssistantMessage.role == "assistant",
        models.AssistantMessage.created_at >= start,
        models.AssistantMessage.created_at < end,
    ).count()


def persist_turn(db, owner_id: int, role: str, message: str,
                 tool_calls=None):
    """One assistant_messages row; committed by the caller's next commit."""
    row = models.AssistantMessage(
        owner_id=owner_id,
        role=role,
        message=message,
        tool_calls=tool_calls,
    )
    db.add(row)
    db.commit()
    return row


def chat_history(db, owner_id: int, limit: int = 50):
    """Reload projection for the frontend: newest last, text-only."""
    rows = (
        db.query(models.AssistantMessage)
        .filter(models.AssistantMessage.owner_id == owner_id)
        .order_by(models.AssistantMessage.id.desc())
        .limit(limit)
        .all()
    )
    return [{
        "role": r.role,
        "message": r.message,
        "created_at": clock.utc_iso(r.created_at),
    } for r in reversed(rows)]


def _window_projection(db, owner_id: int):
    """
    The prompt projection (doc §3.2): last WINDOW_TURNS turns as
    {role, message, tool_names}. Payloads never re-enter the window.
    """
    rows = (
        db.query(models.AssistantMessage)
        .filter(models.AssistantMessage.owner_id == owner_id)
        .order_by(models.AssistantMessage.id.desc())
        .limit(WINDOW_TURNS)
        .all()
    )
    return [{
        "role": r.role,
        "message": r.message,
        "tool_names": [tc.get("tool") for tc in (r.tool_calls or [])
                       if isinstance(tc, dict)],
    } for r in reversed(rows) if r.message not in _CANNED]


def _sanitize_tool_args(turn: _Turn, tool: str, args: dict,
                        history: list, calls_made: int = 0) -> dict:
    """
    Deterministic repair of the model's tool arguments.

    - DATES: a period the owner actually named always wins. Models get
      calendar arithmetic wrong or leave dates out; the resolver does not.
      Without a stated period the model's own dates stand when they are
      sane, else today.
    - NAMES: an employee or product name that appears nowhere in the
      conversation was copied from somewhere else. Dropping it widens the
      fetch, which is what an unnamed question needs.
    - Prompt placeholders ("<today>") become real dates.

    store_id/owner_id stay server-injected; nothing else is trusted.
    """
    args = dict(args or {})
    today = turn.today

    if tool == "get_stock_levels":
        for key in ("start", "end"):
            args.pop(key, None)
    elif tool in tools.REGISTRY:
        for key in ("start", "end"):
            raw = str(args.get(key) or "").strip().lower()
            if raw in _DATE_LITERALS:
                args[key] = (today - timedelta(
                    days=_DATE_LITERALS[raw])).isoformat()
        asked = [(s.isoformat(), e.isoformat()) for s, e in turn.periods]
        given = (str(args.get("start") or ""), str(args.get("end") or ""))
        if asked:
            # With two periods ("this week vs last week") the model may
            # fetch either, so only a range nobody asked for is replaced.
            if given not in asked:
                given = asked[min(calls_made, len(asked) - 1)]
            args["start"], args["end"] = given
        else:
            args["start"], args["end"] = _sane_range(*given, today)

    def known(key: str, names: list) -> None:
        name = args.get(key)
        if not name:
            return
        said = " ".join([turn.message] + [
            h.get("message") or "" for h in history if h.get("role") == "user"])
        full = questions.names_mentioned(str(name), names)
        if questions.names_mentioned(said, full or [str(name)]):
            return
        print(f"[assistant] dropped {key} {name!r} — not in the conversation")
        args.pop(key, None)

    known("employee_name", turn.employees)
    known("product_name", turn.products)
    if tool == "get_top_products" and not args.get("order") \
            and questions.wants_bottom(turn.message):
        args["order"] = "bottom"
    return args


def _sane_range(start: str, end: str, today: date):
    """
    The model's dates when usable, today otherwise. Unparseable text is
    passed through so the tool can explain the format; a range in the
    future or years back is a model mixing up its calendar.
    """
    if not start and not end:
        return today.isoformat(), today.isoformat()
    start, end = start or end, end or start
    try:
        s, e = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        return start, end
    if s > today or e < today - timedelta(days=3 * 365):
        return today.isoformat(), today.isoformat()
    return s.isoformat(), min(e, today).isoformat() if e >= s else end


def _question_domain(db, owner_id: int, message: str) -> str | None:
    """
    'sales' | 'employee' | 'product' | 'stock' | None — which data the
    question is ABOUT (see questions.subject for the rules).
    """
    return _Turn(db, owner_id, message).domain


def _tools_summary() -> str:
    """One line per registry tool: name(args) — description."""
    lines = []
    for name, entry in tools.REGISTRY.items():
        lines.append(f"{name}({', '.join(entry['args'])}): {entry['description']}")
    return "\n".join(lines)


# ---------------------------------------------------------
# Narration check (doc §3.4) — same checker as Part A
# ---------------------------------------------------------
def _payloads(tool_results: list) -> list:
    return [r["data"] for r in tool_results
            if isinstance(r, dict) and isinstance(r.get("data"), dict)]


def _narration_grounded(message: str, tool_results: list) -> bool:
    """Every number in the message exists in this turn's tool results."""
    if not tool_results:
        # No data was fetched: only number-free prose is acceptable.
        return not insights._numbers_in(message)  # noqa: SLF001
    return insights._check_text(  # noqa: SLF001
        message, {"results": _payloads(tool_results)}, "bundle")


def _narration_attributed(message: str, tool_results: list) -> bool:
    """
    The numbers sit with their real owner and "X leads" is true. The
    number check alone passed "Mim made 41,050" when that was Rahim's
    figure: every digit real, the sentence false.
    """
    data = _payloads(tool_results)
    return (grounding.attribution_ok(message or "", data)
            and grounding.ranking_ok(message or "", data))


def _narration_relevant(message: str, tool_results: list,
                        domain: str | None) -> bool:
    """
    RELEVANCE gate on top of the reality gate: the answer's numbers must
    come from the domain the question asked about (live-found failure:
    an employee question answered with REAL product numbers shipped).
    Only the message's NUMBERS must live in the right domain — number-
    free advice text may draw on any fetched context. Ambiguous or
    unclassifiable questions (domain None) are gated for reality only.
    """
    if domain is None or not tool_results:
        return True
    have = {r.get("tool") for r in tool_results if isinstance(r, dict)}
    if _TOOL_FOR.get(domain) in have:
        return True
    # Wrong-domain numbers present: allow only if the message contains
    # NO numbers at all (pure qualitative advice — which the
    # specificity gate below still checks for named entities).
    return not insights._numbers_in(message)  # noqa: SLF001


def _narration_specific(message: str, domain: str | None,
                        accumulated: list) -> bool:
    """
    SPECIFICITY gate. A lay-off question answered with "the trailing
    seller" and "the gap is significant" is not false, there is just
    nothing in it. On a classified question an employee/product answer
    must NAME somebody from the right payload, and a sales answer must
    carry at least one number. An empty payload waives this: there is
    nothing real to name yet.
    """
    if domain not in _TOOL_FOR:
        return True
    data = _latest(accumulated, _TOOL_FOR[domain])
    if domain == "sales":
        return not (data or {}).get("totals") \
            or bool(insights._numbers_in(message or ""))  # noqa: SLF001
    if domain != "stock" and not (data or {}).get(
            "employees" if domain == "employee" else "products"):
        return True  # nobody sold anything: there is nobody to single out
    names = grounding.entity_names([data or {}])
    if domain == "stock" and not (data or {}).get("low_stock_count"):
        return True  # "everything is well stocked" names nobody, rightly
    return bool(grounding.find_entities(message or "", names))


def _latest(accumulated: list, tool: str) -> dict | None:
    return next((r["data"] for r in reversed(accumulated)
                 if isinstance(r, dict) and r.get("tool") == tool), None)


def _gates_pass(message: str, accumulated: list,
                domain: str | None) -> bool:
    """All narration gates together — used by the post-loop gate and the
    shipped_grounded invariant."""
    return (_narration_grounded(message, accumulated)
            and _narration_attributed(message, accumulated)
            and _narration_relevant(message, accumulated, domain)
            and _narration_specific(message, domain, accumulated))


# ---------------------------------------------------------
# Deterministic final synthesis (auto-fetch path)
# ---------------------------------------------------------
def _names_list(names: list, bangla: bool) -> str:
    shown = names[:5]
    if len(names) > 5:
        shown = shown + (["আরও কয়েকজন"] if bangla else ["others"])
    if len(shown) == 1:
        return shown[0]
    joiner = " ও " if bangla else " and "
    return ", ".join(shown[:-1]) + joiner + shown[-1]


def _label_for(data: dict, args: dict | None):
    """(English, Bangla) name of the period a payload covers."""
    rng = args if (args or {}).get("start") else (data.get("range") or {})
    try:
        return questions.period_label(date.fromisoformat(rng["start"]),
                                      date.fromisoformat(rng["end"]),
                                      clock.today())
    except (KeyError, TypeError, ValueError):
        return "over that period", "এই সময়ে"


def _synth_employee(data: dict, label: str, label_bn: str, bn: bool) -> str:
    person = data.get("employee_filter")
    lanes = [e for e in data.get("employees") or []
             if person or not e.get("is_owner")]
    idle = data.get("no_sales") or []
    if person:
        # One person was looked up. Say what THEY did and claim nothing
        # about the rest of the team, which this payload does not show.
        if not lanes:
            return (f"{label_bn} {person}-এর কোনো বিক্রি রেকর্ড হয়নি। সিদ্ধান্তের আগে "
                    "দেখে নিন তিনি তখন কাজে ছিলেন কি না।" if bn else
                    f"{person} has no sales recorded {label}. Check whether "
                    "they were working before you read anything into it.")
        e = lanes[0]
        return (f"{label_bn} {person} করেছেন {e['revenue']} আয়, {e['orders']} অর্ডার "
                f"(লাভ {e['profit']})। বড় সিদ্ধান্তের আগে টিমের বাকিদের সাথে "
                "মিলিয়ে দেখুন।" if bn else
                f"{person} brought in {e['revenue']} in revenue across "
                f"{e['orders']} orders (profit {e['profit']}) {label}. Compare "
                "that with the rest of the team before any big decision.")
    if not lanes:
        return (f"{label_bn} এখনো কোনো কর্মীর বিক্রি আসেনি — অর্ডার এলে আমি আপনার "
                "টিমকে র‍্যাঙ্ক করে দেখাব।" if bn else
                f"No staff sales have been recorded {label} — once orders "
                "land, I can rank your team and flag the gap worth coaching.")
    top, trail = lanes[0], lanes[-1]
    if bn:
        out = (f"{label_bn} {top['name']} স্টাফদের মধ্যে এগিয়ে — {top['revenue']} আয়, "
               f"{top['orders']} অর্ডার (লাভ {top['profit']})।")
    else:
        out = (f"{top['name']} leads your staff with {top['revenue']} in "
               f"revenue across {top['orders']} orders (profit "
               f"{top['profit']}) {label}.")
    if idle:
        who = _names_list(idle, bn)
        return out + (
            f" {who}-এর কোনো বিক্রি নেই — আগে দেখুন তাঁরা কাজে ছিলেন কি না।" if bn else
            f" No sales at all from {who} — check whether they were working "
            "before you judge that.")
    if len(lanes) == 1:
        return out
    return out + (
        f" {trail['name']} পিছিয়ে — {trail['revenue']} ({trail['orders']} অর্ডার)। "
        "এই ব্যবধান নিয়ে কথা বলা দরকার — শেখান, বাদ দেবেন না।" if bn else
        f" {trail['name']} trails at {trail['revenue']} "
        f"({trail['orders']} orders). That gap is worth a conversation "
        "before it becomes a trend — coach, don't cut.")


def _synth_product(data: dict, label: str, label_bn: str, bn: bool) -> str:
    rows = data.get("products") or []
    if not rows:
        return (f"{label_bn} এখনো কোনো পণ্যের বিক্রি আসেনি — অর্ডার এলে আমি আপনার "
                "পণ্যগুলো র‍্যাঙ্ক করে বলব কোনটায় চাপ দেবেন।" if bn else
                f"No product sales have been recorded {label} — once orders "
                "land, I can rank your products and pick what to push.")
    lead = rows[0]
    if data.get("product_filter"):
        if not lead["units"]:
            return (f"{label_bn} {lead['name']} একটিও বিক্রি হয়নি। বান্ডল অফার বা "
                    "সামনের তাকে রেখে দেখুন।" if bn else
                    f"{lead['name']} has not sold at all {label}. Try a "
                    "bundle or a front-shelf spot before you reorder it.")
        return (f"{label_bn} {lead['name']}: {lead['units']} ইউনিট, {lead['revenue']} "
                f"আয়, {lead['profit']} লাভ।" if bn else
                f"{lead['name']} sold {lead['units']} units {label}: "
                f"{lead['revenue']} in revenue, {lead['profit']} profit.")
    if data.get("order") == "bottom":
        unsold = [r["name"] for r in rows if not r["units"]]
        if unsold:
            who = _names_list(unsold, bn)
            return (f"{label_bn} একটিও বিক্রি হয়নি: {who}। নতুন অর্ডারের আগে অফার বা "
                    "ভালো জায়গায় রেখে দেখুন।" if bn else
                    f"Nothing sold {label} from: {who}. Try an offer or a "
                    "better shelf spot before you reorder.")
        return (f"{label_bn} সবচেয়ে কম বিক্রি {lead['name']} — {lead['units']} ইউনিট, "
                f"{lead['revenue']} আয়।" if bn else
                f"{lead['name']} is your slowest product {label} — "
                f"{lead['units']} units, {lead['revenue']} revenue. Try an "
                "offer before you reorder it.")
    metric = data.get("metric", "revenue")
    if bn:
        metric_bn = {"revenue": "আয়", "profit": "লাভ",
                     "units": "ইউনিট"}.get(metric, "আয়")
        return (f"{label_bn} সেরা পণ্য {lead['name']} ({metric_bn}) — "
                f"{lead['revenue']} আয়, {lead['units']} ইউনিট, {lead['profit']} লাভ। "
                "ধারা থাকা পর্যন্ত এটাতেই চাপ দিন।")
    return (f"{lead['name']} is your top product by {metric} {label} — "
            f"{lead['revenue']} revenue, {lead['units']} units, "
            f"{lead['profit']} profit. Worth pushing while the trend holds.")


def _synth_stock(data: dict, bn: bool) -> str:
    rows = data.get("products") or []
    if not rows:
        return ("এখনো কোনো পণ্য যোগ করা হয়নি।" if bn
                else "There are no products in your inventory yet.")
    if data.get("product_filter"):
        r = rows[0]
        return (f"{r['name']} এখন স্টকে আছে {r['stock_quantity']}টি।" if bn else
                f"You have {r['stock_quantity']} of {r['name']} in stock "
                "right now.")
    limit = data.get("low_stock_threshold", 0)
    low = [r for r in rows if r["stock_quantity"] <= limit]
    if not low:
        r = rows[0]
        return (f"কোনো পণ্য প্রায় শেষ নয়। সবচেয়ে কম আছে {r['name']} — "
                f"{r['stock_quantity']}টি।" if bn else
                f"Nothing is running low. The lowest is {r['name']} with "
                f"{r['stock_quantity']} left.")
    listed = ", ".join(f"{r['name']} ({r['stock_quantity']})" for r in low[:5])
    return (f"এগুলো আগে আনতে হবে: {listed}।" if bn else
            f"Restock these first: {listed}.")


def _synth_sales(data: dict, label: str, label_bn: str, bn: bool) -> str:
    tot = data.get("totals") or {}
    if (tot.get("orders") or 0) > 0:
        return (f"{label_bn} দোকানের আয় {tot.get('revenue')} — {tot.get('orders')} "
                f"অর্ডার (লাভ {tot.get('profit')})।" if bn else
                f"Your store took {tot.get('revenue')} in revenue across "
                f"{tot.get('orders')} orders (profit {tot.get('profit')}) "
                f"{label}.")
    if label == "today":
        return ("আজ এখনো কোনো বিক্রি হয়নি — দিন এখনো বাকি। অর্ডার এলে আয়, লাভ আর "
                "সেরা সময়গুলো ভেঙে দেখাতে পারব।" if bn else
                "No sales were recorded today yet — the day is still open. "
                "Once orders come in, I can break down revenue, profit and "
                "your best hours.")
    return (f"{label_bn} কোনো বিক্রি রেকর্ড হয়নি।" if bn else
            f"No sales were recorded {label}.")


def _synth_answer(user_message: str, domain: str | None,
                  accumulated: list, force_bn: bool = False) -> str | None:
    """
    Template answer built DIRECTLY from a right-domain tool payload —
    the no-LLM end of the rescue ladder. When the loop has the data and
    the model still cannot narrate it, a plain correct answer beats an
    honest apology. Returns None when no template fits (then the honest
    fallback ships). Every number is copied verbatim from the payload.

    `force_bn`: Bangla templates (plan §3). Numbers stay Western digits
    and names stay original-script, so the checker is unaffected.

    A purely conversational ask ("how are you") is never synthesized, no
    matter what data sits in `accumulated`.
    """
    if domain is None and _CONVERSATION_ASK_RE.search(user_message or ""):
        return None

    def latest(tool):
        # The FIRST successful fetch covers the period asked about first.
        return next((r for r in accumulated if isinstance(r, dict)
                     and r.get("tool") == tool and r.get("data")), None)

    if domain == "stock":
        res = latest("get_stock_levels")
        return _synth_stock(res["data"], force_bn) if res else None

    if domain == "product":
        res = latest("get_top_products")
        if not res:
            return None
        return _synth_product(
            res["data"], *_label_for(res["data"], res.get("args")), force_bn)

    parts = []
    both = domain == "employee" and _wants_both(user_message)
    # Store totals answer a sales question and an unclassified store-wide
    # ask ("How's today?"), never a question about people or products.
    if domain in ("sales", None) or both:
        seen = []
        for res in accumulated:
            if res.get("tool") != "get_sales_metrics" or not res.get("data"):
                continue
            labels = _label_for(res["data"], res.get("args"))
            if labels not in seen and len(seen) < 2:
                seen.append(labels)
                parts.append(_synth_sales(res["data"], *labels, force_bn))
    if domain == "employee":
        res = latest("get_employee_performance")
        if res:
            parts.append(_synth_employee(
                res["data"], *_label_for(res["data"], res.get("args")),
                force_bn))
    return " ".join(parts) or None


# ---------------------------------------------------------
# The agent loop (doc §3.4)
# ---------------------------------------------------------
def answer_from_data(db, owner_id: int, question: str) -> tuple:
    """
    Answer a store question without the LLM: (message, tool_calls). The
    demo seeder uses it so that example conversations quote real figures.
    """
    turn = _Turn(db, owner_id, question)
    executed, accumulated = [], []
    for tool, args in _plan_fetches(turn, turn.domain):
        _fetch(db, owner_id, tool, args, executed=executed, observations=[],
               accumulated=accumulated, context={},
               telemetry={"tool_errors": [], "tool_calls_ok": 0})
    return (_synth_answer(question, turn.domain, accumulated)
            or FALLBACK_MESSAGE), executed


def handle_message(db, owner_id: int, user_message: str,
                   language: str | None = None) -> dict:
    """
    One full assistant turn. Returns the response envelope:
      {"message": str, "tool_calls": [...], "meta": {...}}

    `language` ('auto' | 'bn' | 'en', plan §1): the per-turn mode sent
    by the UI; None falls back to the owner's persisted preference,
    then 'auto'. 'bn' forces Bangla everywhere (prompt directive +
    deterministic fallbacks + synth templates); 'auto' mirrors the
    language the owner wrote in; 'en' always answers in English.

    Raises AssistantUnavailable (-> 503) when the LLM is not configured,
    DailyCapReached (-> 429) when today's budget is spent. Never raises
    for LLM/tool failures — those degrade to honest fallback messages.
    """
    if not llm.is_configured():
        raise AssistantUnavailable(NOT_CONFIGURED_MESSAGE)

    used = messages_today(db, owner_id)
    if used >= DAILY_CAP:
        raise DailyCapReached(DAILY_CAP)

    # Resolve the language mode: request value (validated by the schema)
    # > the owner's persisted preference (plan §1) > 'auto'. Persisting
    # happens on PUT /auth/me/preferences — reading never writes.
    mode = language if language in ("auto", "bn", "en") else None
    if mode is None:
        mode = db.query(models.Owner.assistant_language).filter(
            models.Owner.user_id == owner_id).scalar() or "auto"
    detected = llm.detect_language(user_message or "")
    # Fixed lines and templates answer in the language of the exchange.
    reply_bn = mode == "bn" or (mode == "auto" and detected == "bn")

    # Telemetry: observational only — the eval harness and latency/cost
    # metrics read this; the frontend ignores unknown envelope keys.
    telemetry = {
        "rounds_used": 0,
        "narration_retried": False,
        "specificity_retried": False,  # vague-answer corrective fired
        "attribution_retried": False,  # right number, wrong owner
        "echo_detected": False,        # example-echo shipped as the answer
        "grounded_first_pass": None,   # first final: checker verdict
        "refused": False,
        "tool_calls_ok": 0,
        "tool_errors": [],             # [{tool, error}]
        "context_bytes": [],           # per-round prompt size (cost proxy)
        "fallback_reason": None,       # decision_error | cap_exhausted |
                                       # time_budget | narration_double_fail
        "prefetched": False,           # data fetched before the first round
        "auto_fetch": False,           # loop fetched the data as a rescue
        "rate_limit_waited": False,    # slept out a short 429 and retried
        "language_mode": mode,         # auto | bn | en (plan §1)
        "detected_language": detected,  # bn | en — what the owner wrote
    }

    history = _window_projection(db, owner_id)
    previous = next((h["message"] for h in reversed(history)
                     if h["role"] == "user"), "")
    # Persist the user turn before any LLM work (audit + cap).
    persist_turn(db, owner_id, "user", user_message)

    # Work out what the question is about ONCE per turn; routing, the
    # rescue path and the gates all use the same reading.
    turn = _Turn(db, owner_id, user_message or "", previous)
    domain = turn.domain

    accumulated = []   # successful tool payloads (grounding + audit)
    executed = []      # [{tool, args}] for persistence + audit
    observations = []  # per-round results/errors fed back to the model

    def finish(reply: str, refused: bool = False) -> dict:
        # Western digits everywhere (plan §3/§8): transliterate Bengali
        # numerals BEFORE the invariant below, so shipped numbers are
        # checker-verified for real.
        reply = _normalize_bn_numerals(reply)
        if reply_bn:
            reply = _bn_fallback_swap(reply)
        # Whatever leaves this function must be checker-clean or a fixed
        # number-free line. A False here means a code path regressed into
        # shipping raw model text (eval_assistant.py treats it as fatal).
        if refused or reply in _CANNED:
            telemetry["shipped_grounded"] = not insights._numbers_in(reply)  # noqa: SLF001
        else:
            telemetry["shipped_grounded"] = _gates_pass(
                reply, accumulated, domain)
        telemetry["refused"] = refused
        persist_turn(db, owner_id, "assistant", reply,
                     tool_calls=executed or None)
        return {"message": reply, "tool_calls": executed, "meta": telemetry}

    # Questions whose answer is fixed need no model at all: an instant
    # honest reply instead of several rounds that end in the same line.
    if _PREDICTION_RE.search(user_message or ""):
        telemetry["fallback_reason"] = "prediction_redirect"
        return finish(PREDICTION_REDIRECT, refused=True)
    if questions.is_about_customers(user_message):
        telemetry["fallback_reason"] = "customer_redirect"
        return finish(CUSTOMER_REDIRECT, refused=True)

    context = {
        "today": turn.today.isoformat(),
        "weekday": turn.today.strftime("%A"),
        "conversation": history + [{
            "role": "user", "message": user_message, "tool_names": []}],
        "question": user_message,
        # An explicit empty list, not a missing key: small models treat an
        # absent key as "nothing to do" and answer from memory.
        "tool_results": [],
        # The system prompt's LANGUAGE rule reads these two (plan §2).
        "force_language": mode,
        "message_language": detected,
    }
    tools_summary = _tools_summary()

    def fetch(tool: str, args: dict) -> bool:
        return _fetch(db, owner_id, tool, args, executed=executed,
                      observations=observations, accumulated=accumulated,
                      telemetry=telemetry, context=context)

    def fetch_plan() -> bool:
        """Fetch what the question needs; True when its main data landed."""
        landed = [fetch(tool, args) for tool, args in
                  _plan_fetches(turn, domain) if not already(tool, args)]
        return bool(landed and landed[0])

    def already(tool: str, args: dict) -> bool:
        return any(r["tool"] == tool and r["args"] == args for r in accumulated)

    def correct(error: str) -> None:
        observations.append({"error": error})
        context["tool_results"] = observations

    if PREFETCH and domain is not None:
        telemetry["prefetched"] = fetch_plan()

    reply = None
    refused = False
    narration_retried = False
    deadline = llm.new_deadline(TURN_BUDGETS * llm.budget_seconds())

    for _round in range(TOOL_CALL_CAP):
        if _round and time.monotonic() >= deadline:
            reply = FALLBACK_MESSAGE
            telemetry["fallback_reason"] = "time_budget"
            break
        last_round = _round >= TOOL_CALL_CAP - 1
        telemetry["rounds_used"] = _round + 1
        telemetry["context_bytes"].append(
            len(llm.dumps(context)) + len(tools_summary))
        # Give the database connection back while the model thinks.
        db.commit()
        try:
            decision = llm.chat_decide(
                context, tools_summary,
                allowed_tools=sorted(tools.REGISTRY), deadline=deadline)
        except llm.ChatDecisionError as exc:
            # 429 smoothing: quota exhaustion carries Google's own retry
            # hint. A short window is slept out and the round retried
            # ONCE — the owner's click survives instead of degrading to
            # "try rephrasing". Longer windows degrade immediately.
            wait_s = getattr(exc, "rate_limit_wait_s", None)
            if (wait_s is not None and not telemetry["rate_limit_waited"]
                    and not last_round
                    and 0 < wait_s <= llm.RATE_LIMIT_MAX_WAIT_S):
                telemetry["rate_limit_waited"] = True
                print(f"[assistant] rate-limited — waiting {wait_s:.0f}s "
                      "and retrying once")
                time.sleep(wait_s + 1.0)
                continue
            # Provider down / budget gone / unparseable: degrade honestly
            # (doc: never a 500 for LLM failures).
            print(f"[assistant] decision failed: {exc}")
            reply = FALLBACK_MESSAGE
            telemetry["fallback_reason"] = "decision_error"
            break
        action = decision.get("action")

        if action == "refuse":
            # Refusing although the data is here is a small-model misfire:
            # one corrective retry, then a fixed line (a second refusal
            # tends to echo the corrective text verbatim).
            if accumulated:
                if not narration_retried and not last_round:
                    narration_retried = True
                    telemetry["narration_retried"] = True
                    correct("The data for this question is already in "
                            "tool_results. Refusing is wrong: answer with "
                            "ONLY the numbers in tool_results.")
                    continue
                reply = REFUSAL_AFTER_DATA_FALLBACK
                telemetry["grounded_first_pass"] = False
                telemetry["fallback_reason"] = "refuse_after_data"
                refused = True
                break
            # Refusing a CLASSIFIED store question is always a misfire:
            # the loop knows what data it needs, so fetch and continue.
            # Unclassified questions keep the clean refusal (a chatbot
            # that cannot say "I don't know" makes things up).
            if domain is not None and not telemetry["auto_fetch"] \
                    and not last_round:
                narration_retried = True
                telemetry["narration_retried"] = True
                telemetry["auto_fetch"] = True
                if fetch_plan():
                    continue
            reply = decision.get("message") or ""
            refused = True
            # A number inside a refusal is ungrounded prose.
            polluted = bool(insights._numbers_in(reply))  # noqa: SLF001
            telemetry["grounded_first_pass"] = not polluted
            if polluted:
                print("[assistant] refusal contained numbers — "
                      "replacing with the fixed refusal text")
                reply = REFUSAL_FALLBACK
            break

        if action == "final":
            reply = _normalize_bn_numerals(decision.get("message") or "")
            grounded = _narration_grounded(reply, accumulated)
            attributed = _narration_attributed(reply, accumulated)
            relevant = _narration_relevant(reply, accumulated, domain)
            specific = _narration_specific(reply, domain, accumulated)
            passed = grounded and attributed and relevant and specific
            if telemetry["grounded_first_pass"] is None:
                telemetry["grounded_first_pass"] = passed
            if passed:
                break
            if narration_retried or last_round:
                # Second failure. If nothing was fetched yet, the loop
                # fetches the obvious tool itself and lets the model
                # narrate real data (at most once per turn).
                if narration_retried and not accumulated and not last_round \
                        and not telemetry["auto_fetch"]:
                    telemetry["auto_fetch"] = True
                    if fetch_plan():
                        continue
                break
            narration_retried = True
            telemetry["narration_retried"] = True
            reply = None
            # The corrective message must match the failure, or the model
            # "fixes" the wrong thing.
            if not grounded and accumulated:
                correct("Your reply contained numbers that do not appear in "
                        "tool_results (computed or invented). Rewrite it: "
                        "quote ONLY numbers that appear verbatim in "
                        "tool_results — never a difference, total or "
                        "percentage you calculated yourself.")
            elif not grounded and not _plan_fetches(turn, domain):
                # Small talk that tripped over a digit ("top 3 products").
                # "Call a tool" would send it chasing data nobody wanted.
                correct("This question needs no data. Reply in plain "
                        "conversational words with NO digits at all — spell "
                        "any count out (\"three\", not \"3\").")
            elif not grounded:
                correct("Your reply contained numbers but you called no tool "
                        "this turn. Call the right tool first, then answer "
                        "using ONLY numbers from its result.")
            elif not attributed:
                telemetry["attribution_retried"] = True
                correct("Your reply attached a number or a ranking to the "
                        "WRONG person or product. Check every name against "
                        "its own row in tool_results and rewrite: each number "
                        "must come from the row of the name it is next to, "
                        "and only the highest row leads.")
            elif not relevant:
                correct("Your reply used numbers from a tool that does not "
                        "answer this question. Rewrite it using ONLY data "
                        "from the tool matching the question's subject, "
                        "quoting those numbers verbatim.")
            else:
                telemetry["specificity_retried"] = True
                correct("Your reply is too vague to act on: it names no "
                        "employee, product or figure from tool_results. Name "
                        "the actual people or products, quote their numbers "
                        "exactly as they appear, and advise on them.")
            continue

        # action == "tool"
        name = decision["tool"]
        args = _sanitize_tool_args(
            turn, name, decision.get("args") or {}, history,
            calls_made=sum(1 for c in executed if c["tool"] == name))
        if already(name, args):
            # Asking again for data it already has. Say so instead of
            # paying for the query and for a longer prompt.
            correct(f"You already have the {name} result for these arguments "
                    "in tool_results. Answer now with action \"final\".")
            continue
        fetch(name, args)
    else:
        # Loop cap exhausted without a final answer (doc §3.4).
        reply = FALLBACK_MESSAGE
        telemetry["fallback_reason"] = "cap_exhausted"

    # ---- narration gate: only checked text leaves this function ----
    reply = reply or ""
    echoed = bool(_ECHO_PHRASE_RE.search(reply))

    def synthesize() -> str | None:
        return _synth_answer(user_message or "", domain, accumulated,
                             force_bn=reply_bn)

    if refused:
        # Already sanitized in the loop — but with the question's data in
        # hand, a correct template beats "couldn't land on advice".
        if telemetry["fallback_reason"] == "refuse_after_data" \
                and domain is not None:
            synth = synthesize()
            if synth is not None:
                telemetry["fallback_reason"] = "synthesized"
                return finish(synth)
        return finish(reply, refused=True)

    if domain is None and _WORLD_KNOWLEDGE_RE.search(user_message or ""):
        # Weather, sports, news: never store totals dressed up as an
        # answer (live q7).
        telemetry["fallback_reason"] = "world_knowledge_redirect"
        return finish(REFUSAL_FALLBACK, refused=True)

    if domain is None and _CONVERSATION_ASK_RE.search(user_message or ""):
        # Small talk ships a warm number-free reply. Only when the message
        # asks for nothing else: "Hello, how much did we sell today?" used
        # to have its correct answer thrown away here.
        failed = telemetry["fallback_reason"] in ("decision_error", "time_budget")
        if not failed and (not reply or echoed or insights._numbers_in(reply)):  # noqa: SLF001
            reply = CONVERSATION_FALLBACK
            telemetry["fallback_reason"] = "conversation_double_fail"
        return finish(reply or FALLBACK_MESSAGE)

    if domain is not None and not any(
            r["tool"] == _TOOL_FOR[domain] for r in accumulated) \
            and not telemetry["auto_fetch"]:
        # FETCH-FIRST FLOOR: a data question must never be answered
        # without its data, however clean the prose looks.
        telemetry["auto_fetch"] = True
        fetch_plan()
        needs_synth = True
    else:
        needs_synth = echoed or not reply \
            or not _gates_pass(reply, accumulated, domain)

    telemetry["echo_detected"] = echoed
    if not needs_synth:
        return finish(reply)

    synth = synthesize() if (domain is not None or accumulated) else None
    if synth is not None:
        print("[assistant] shipping the deterministic answer from tool data")
        telemetry["fallback_reason"] = "synthesized"
        return finish(synth)
    if accumulated:
        telemetry["fallback_reason"] = "narration_double_fail"
        return finish(NARRATION_FALLBACK)
    if domain is not None:
        telemetry["fallback_reason"] = "conversation_double_fail"
        return finish(DATA_NO_REPLY_FALLBACK)
    telemetry["fallback_reason"] = (telemetry["fallback_reason"]
                                    or "conversation_double_fail")
    return finish(FALLBACK_MESSAGE if telemetry["fallback_reason"] in (
        "decision_error", "time_budget", "cap_exhausted")
        else CONVERSATION_FALLBACK)
