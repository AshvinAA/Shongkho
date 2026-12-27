"""
Shared fact-checking for LLM prose (Part A insights and Part B chat).

A number checker alone is not enough to stop hallucinations: "Mim made
41,050" passes when 41,050 is real but belongs to Rahim. This module
answers four separate questions about a sentence:

  1. numbers_in / mentions   - which numbers does it claim?
  2. (insights._check_text)  - does each number exist in the data?
  3. attribution_ok          - does it belong to the person or product
                               the sentence pins it on?
  4. ranking_ok              - if it says X leads or trails, does X?

Pure functions: no DB, no LLM.
"""
import re
from datetime import date

_BN = "\u0980-\u09FF"

# ---------------------------------------------------------
# 1. Numbers
# ---------------------------------------------------------
# '-' is a minus sign only at the start of a token: "10-15", "top-3" and
# "2026-09-19" contain hyphens, not negative numbers.
_NUM_RE = re.compile(
    r"(?P<num>(?:(?<![\w.%)-])-(?=\d))?\d[\d,]*(?:\.\d+)?)"
    r"(?P<pct>\s*(?:%|percent\b|per\s?cent\b|শতাংশ|পার্সেন্ট))?"
    rf"(?P<scale>\s*(?:k\b|lakhs?\b|lacs?\b|crores?\b|million\b|"
    rf"হাজার|লাখ|লক্ষ|কোটি))?",
    re.I)
_SCALES = {"k": 1e3, "হাজার": 1e3, "lakh": 1e5, "lakhs": 1e5, "lac": 1e5,
           "lacs": 1e5, "লাখ": 1e5, "লক্ষ": 1e5, "million": 1e6,
           "crore": 1e7, "crores": 1e7, "কোটি": 1e7}


class Mention:
    """One number as written: value, position, and how it was written."""

    __slots__ = ("value", "start", "end", "is_pct", "slack")

    def __init__(self, value, start, end, is_pct, slack):
        self.value, self.start, self.end = value, start, end
        self.is_pct, self.slack = is_pct, slack


def mentions(text: str) -> list:
    """Every number in `text` with its unit ("5 lakh" is 500000)."""
    out = []
    for m in _NUM_RE.finditer(text or ""):
        raw = m.group("num").replace(",", "")
        try:
            value = float(raw)
        except ValueError:  # pragma: no cover - the regex guarantees parseable
            continue
        slack = 0.0
        scale = (m.group("scale") or "").strip().lower()
        if scale:
            factor = _SCALES.get(scale, 1.0)
            # "41.1k" is a rounded way to write 41,050: allow half a unit
            # of the last digit the writer chose to show.
            decimals = len(raw.split(".")[1]) if "." in raw else 0
            slack = 0.5 * factor / (10 ** decimals)
            value *= factor
        out.append(Mention(value, m.start(), m.end(),
                           bool(m.group("pct")), slack))
    return out


def numbers_in(text: str) -> list:
    return [m.value for m in mentions(text)]


# Row identifiers and photo links are not facts about the business; with
# them in the pool "Rahim closed 13 deals" matched product_id 13.
def _is_id_key(key) -> bool:
    return isinstance(key, str) and (key == "id" or key.endswith("_id"))


def iter_values(node, *, skip=(), _pct=False):
    """(value, is_percentage) for each numeric leaf, ids excluded."""
    if isinstance(node, dict):
        for k, v in node.items():
            if _is_id_key(k) or k in skip:
                continue
            yield from iter_values(
                v, skip=skip, _pct=_pct or (isinstance(k, str) and "pct" in k))
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from iter_values(v, skip=skip, _pct=_pct)
    elif isinstance(node, (int, float)) and not isinstance(node, bool):
        yield float(node), _pct


# ---------------------------------------------------------
# Text that LOOKS numeric but claims nothing
# ---------------------------------------------------------
_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun",
           "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_WORD = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
               r"june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|"
               r"nov(?:ember)?|dec(?:ember)?)")
_MONTH_DAY_RE = re.compile(
    rf"\b(?P<m1>{_MONTH_WORD})\.?\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\b"
    rf"(?:,?\s*(?P<y1>\d{{4}})\b)?"
    rf"|\b(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<m2>{_MONTH_WORD})\b"
    rf"(?:,?\s*(?P<y2>\d{{4}})\b)?", re.I)
_SPAN_RE = re.compile(
    r"\b(\d{1,3})[\s-]*(day|week|month)s?\b|(\d{1,3})\s*(দিন|সপ্তাহ|মাস)", re.I)


def _ranges(node):
    """Every {start, end} date range inside the payloads."""
    if isinstance(node, dict):
        if isinstance(node.get("start"), str) and isinstance(node.get("end"), str):
            try:
                yield (date.fromisoformat(node["start"][:10]),
                       date.fromisoformat(node["end"][:10]))
            except ValueError:
                pass
        for v in node.values():
            yield from _ranges(v)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _ranges(v)


def _blank(text: str, start: int, end: int) -> str:
    # Same length, so positions found earlier stay valid.
    return text[:start] + " " * (end - start) + text[end:]


def strip_non_claims(text: str, sources) -> str:
    """
    Blank out digits that are part of a NAME ("Milk Powder 500g"), a date
    inside the fetched range, or the fetched range's own length ("last 7
    days"). Rejecting those threw away correct answers and burned an
    extra LLM round each time.
    """
    out = text or ""
    for name in sorted(entity_names(sources), key=len, reverse=True):
        if any(c.isdigit() for c in name):
            for m in list(_name_re(name).finditer(out)):
                out = _blank(out, m.start(), m.end())

    # "your top 3 products" counts nothing in the data.
    for m in list(re.finditer(r"\b(?:top|bottom)[\s-]+\d{1,2}\b(?![.,]\d)", out, re.I)):
        out = _blank(out, m.start(), m.end())

    ranges = list(_ranges(sources))
    if not ranges:
        return out

    for m in list(_ISO_RE.finditer(out)):
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        if any(s <= d <= e for s, e in ranges):
            out = _blank(out, m.start(), m.end())

    for m in list(_MONTH_DAY_RE.finditer(out)):
        month = _MONTHS.index((m.group("m1") or m.group("m2"))[:3].lower()) + 1
        day = int(m.group("d1") or m.group("d2"))
        year = m.group("y1") or m.group("y2")
        for s, e in ranges:
            years = [int(year)] if year else sorted({s.year, e.year})
            if any(_in_range(y, month, day, s, e) for y in years):
                out = _blank(out, m.start(), m.end())
                break

    spans = {(e - s).days + 1 for s, e in ranges}
    for m in list(_SPAN_RE.finditer(out)):
        n = int(m.group(1) or m.group(3))
        unit = (m.group(2) or m.group(4)).lower()
        if unit in ("day", "দিন"):
            ok = n in spans
        elif unit in ("week", "সপ্তাহ"):
            ok = n * 7 in spans
        else:
            ok = any(28 * n <= span <= 31 * n for span in spans)
        if ok:
            out = _blank(out, m.start(), m.end())
    return out


def _in_range(year, month, day, start, end) -> bool:
    try:
        return start <= date(year, month, day) <= end
    except ValueError:
        return False


# ---------------------------------------------------------
# Entities (people and products named in the data)
# ---------------------------------------------------------
_ENTITY_LISTS = ("employees", "products", "top_by_revenue", "top_by_profit",
                 "bottom_by_revenue")


def _entity_rows(node):
    """Every {name: ..., numbers...} row inside the known entity lists."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in _ENTITY_LISTS and isinstance(v, list):
                for row in v:
                    if isinstance(row, dict) and row.get("name"):
                        yield row
            else:
                yield from _entity_rows(v)
            if k == "no_sales" and isinstance(v, list):
                for name in v:
                    yield {"name": name, "orders": 0, "revenue": 0.0,
                           "profit": 0.0, "units": 0}
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _entity_rows(v)


def entity_names(sources) -> set:
    return {row["name"] for row in _entity_rows(sources)}


def _name_re(form: str):
    """
    A name as a whole word. \\b is wrong here: it breaks after Bangla
    vowel signs. A Latin name may be followed directly by a Bangla suffix
    ("Rahimের"), and a Bangla name by its own case ending.
    """
    tail = "" if re.search(rf"[{_BN}]", form) else r"(?![A-Za-z0-9_])"
    return re.compile(rf"(?<![\w{_BN}]){re.escape(form)}{tail}", re.I)


# Package sizes ("500g", "x12", "(family)") that people leave out in speech.
_SIZE_RE = re.compile(r"\s*(?:\(.*?\)|\bx?\d[\d.]*\s*[a-z]{0,3}\b)\s*", re.I)
# Words too generic to identify anyone on their own.
_WEAK_TOKENS = {"the", "and", "bar", "oil", "family", "owner", "guy", "may",
                "will", "best", "top", "pack", "box", "set", "new", "mix",
                "test", "item", "staff", "product", "store", "shop"}


def name_forms(names) -> dict:
    """
    {name: [spellings that identify it]} - full name, name without the
    package size, and any single word no other name shares ("Rahim" for
    "Rahim Uddin" as long as there is only one Rahim).
    """
    names = [n for n in dict.fromkeys(names) if n]
    short, counts = {}, {}
    for name in names:
        bare = _SIZE_RE.sub(" ", name).strip()
        options = {bare} if len(bare) >= 3 else set()
        options |= {t for t in re.split(r"[\s/,&-]+", bare)
                    if len(t) >= 3 and not t.isdigit()
                    and t.lower() not in _WEAK_TOKENS}
        options.discard(name)
        short[name] = options
        for key in {o.lower() for o in options} | {name.lower()}:
            counts[key] = counts.get(key, 0) + 1
    return {name: [name] + sorted(
                (o for o in short[name] if counts[o.lower()] == 1),
                key=len, reverse=True)
            for name in names}


def find_entities(text: str, names) -> list:
    """[(start, end, name)] in reading order, longest spelling first."""
    found, taken = [], text or ""
    forms = sorted(((form, name) for name, opts in name_forms(names).items()
                    for form in opts), key=lambda p: len(p[0]), reverse=True)
    for form, name in forms:
        for m in list(_name_re(form).finditer(taken)):
            found.append((m.start(), m.end(), name))
            taken = _blank(taken, m.start(), m.end())
    return sorted(found)


# ---------------------------------------------------------
# Sentence structure
# ---------------------------------------------------------
_SENTENCE_RE = re.compile(r"(?<=[!?।])\s*|(?<=\.)\s+|\n+")
_CLAUSE_RE = re.compile(
    r",(?!\d)|[;:()\u2013\u2014]|\s-\s|\b(?:while|whereas|but|although|though)\b"
    r"|কিন্তু|আর\s|তবে")
_PRONOUN_RE = re.compile(
    r"^\W*(?:he|she|they|his|her|their|it|its|that'?s|this)\b|^\W*(?:তিনি|তার|সে\s)",
    re.I)


def clauses(text: str) -> list:
    return [c for s in _SENTENCE_RE.split(text or "") if s
            for c in _CLAUSE_RE.split(s) if c and c.strip()]


# ---------------------------------------------------------
# 3. Attribution
# ---------------------------------------------------------
def _matches(m: Mention, values) -> bool:
    for value, is_pct in values:
        if m.is_pct and not is_pct:
            continue
        gap = abs(abs(m.value) - abs(value))
        if gap <= max(0.05, m.slack):
            return True
        if float(m.value).is_integer() and gap <= 0.5:
            return True
    return False


def _split_sources(sources):
    """(numbers per entity, numbers that belong to no single entity)."""
    per = {}
    for row in _entity_rows(sources):
        per.setdefault(row["name"], []).extend(iter_values(row))

    neutral = []

    def walk(node):
        if isinstance(node, dict):
            neutral.extend(iter_values(
                {k: v for k, v in node.items()
                 if not isinstance(v, (dict, list, tuple))}))
            for k, v in node.items():
                if k in _ENTITY_LISTS:
                    if isinstance(v, list):
                        neutral.append((float(len(v)), False))
                elif k != "race_series" and isinstance(v, (dict, list, tuple)):
                    if isinstance(k, str) and "pct" in k:
                        neutral.extend(iter_values({k: v}))
                    else:
                        walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v)

    walk(sources)
    return per, neutral


def attribution_ok(text: str, sources) -> bool:
    """
    False when a real number is pinned on the wrong person or product.

    A clause naming exactly one entity must take its numbers from that
    entity (or from store-wide figures). In a sentence naming several,
    only a number belonging to someone NOT mentioned is rejected -
    "Rahim and Karim made 500 and 300 respectively" is legitimate.
    """
    per, neutral = _split_sources(sources)
    if not per:
        return True
    text = strip_names_digits(text, per)
    last_single = None
    for sentence in _SENTENCE_RE.split(text or ""):
        if not sentence or not sentence.strip():
            continue
        named = [n for _, _, n in find_entities(sentence, per)]
        if not named and last_single and _PRONOUN_RE.search(sentence):
            named = [last_single]
        distinct = set(named)
        if len(distinct) == 1:
            last_single = named[0]
        elif distinct:
            last_single = None
        if not distinct:
            continue
        for clause in _CLAUSE_RE.split(sentence):
            here = {n for _, _, n in find_entities(clause or "", per)}
            scope = here if len(here) == 1 else distinct
            for m in mentions(clause or ""):
                if _matches(m, neutral):
                    continue
                owners = {n for n, vals in per.items() if _matches(m, vals)}
                if owners and not owners & scope:
                    return False
    return True


def strip_names_digits(text: str, names) -> str:
    """Drop the digits inside product names but keep the names findable."""
    out = text or ""
    for name in sorted(names, key=len, reverse=True):
        if not any(c.isdigit() for c in name):
            continue
        for m in list(_name_re(name).finditer(out)):
            kept = re.sub(r"\S*\d\S*", lambda t: " " * len(t.group()), m.group())
            if kept.strip():
                out = out[:m.start()] + kept + out[m.end():]
    return out


# ---------------------------------------------------------
# 4. Ranking claims
# ---------------------------------------------------------
_ROLE = r"[\s-](?:seller|performer|product|employee|item|salesperson)"
_IS = r"(?:is|was|are|remains|stays)\s+(?:still\s+|clearly\s+)?(?:your|the)\s+"
# "the best move for Karim" is advice, not a ranking.
_NOT_RANK = r"(?!\s+(?:move|way|bet|time|day|option|idea|choice|person|one to|place))"
_LEAD_RE = re.compile(
    rf"\b(?:leads|led|(?:is|are)\s+leading|"
    rf"(?:your|the)\s+(?:top|best|strongest|star|number[\s-]one){_ROLE}|"
    rf"{_IS}(?:top|best|strongest|star|number[\s-]one)\b{_NOT_RANK})\b(?!\s+to\b)"
    r"|এগিয়ে|শীর্ষে|সবার সেরা", re.I)
_TRAIL_RE = re.compile(
    rf"\b(?:trails|(?:is|are)\s+trailing|"
    rf"(?:your|the)\s+(?:weakest|worst|lowest|slowest){_ROLE}|"
    rf"{_IS}(?:weakest|worst|lowest|slowest)\b{_NOT_RANK}|"
    r"in last place|at the bottom)\b|পিছিয়ে|সবচেয়ে (?:কম|দুর্বল)", re.I)
# Comparisons and negations flip or blur who the claim is about.
_BLUR_RE = re.compile(
    r"\b(?:not|never|than|behind|versus|vs|compared|among|one of|if|"
    r"could|should|would|might|may|second|next|used to)\b|n't\b|নয়|না\b", re.I)
_METRICS = ("revenue", "profit", "orders", "units")


def _full_ranking(source):
    """(rows, complete) for one tool payload or insights section."""
    if not isinstance(source, dict):
        return None
    if isinstance(source.get("employees"), list):
        if source.get("employee_filter"):
            return None  # one person was fetched: nothing to rank against
        rows = [r for r in source["employees"]
                if isinstance(r, dict) and not r.get("is_owner")]
        rows += [{"name": n, "revenue": 0.0, "profit": 0.0, "orders": 0}
                 for n in source.get("no_sales") or []]
        return rows, True
    if source.get("section") == "top_products":
        if source.get("product_filter"):
            return None
        rows = source.get("products") or []
        return rows, len(rows) >= (source.get("products_ranked") or 0)
    return None


def ranking_ok(text: str, sources) -> bool:
    """
    False when the text says X leads (or trails) and X does not, by any
    metric. Only clear one-subject claims are judged; anything hedged,
    negated or comparative is left alone.
    """
    for source in sources:
        ranking = _full_ranking(source)
        if not ranking:
            continue
        rows, complete = ranking
        if len(rows) < 2:
            continue
        names = [r["name"] for r in rows]
        bottom_up = source.get("order") == "bottom"
        for clause in clauses(strip_names_digits(text, names)):
            if _BLUR_RE.search(clause):
                continue
            for pattern, best in ((_LEAD_RE, True), (_TRAIL_RE, False)):
                claim = pattern.search(clause)
                if not claim:
                    continue
                # A cut-off list only proves the end it was cut from.
                if not complete and best == bottom_up:
                    if best or any(n in names for _, _, n in
                                   find_entities(clause, names)):
                        return False
                    continue
                found = find_entities(clause, names)
                if not found:
                    continue
                before = [f for f in found if f[0] < claim.start()]
                subject = (before[-1] if before else found[0])[2]
                pick = max if best else min
                tops = set()
                for metric in _METRICS:
                    cells = [(r[metric], r["name"]) for r in rows
                             if isinstance(r.get(metric), (int, float))]
                    if cells:
                        edge = pick(c[0] for c in cells)
                        tops |= {n for v, n in cells if v == edge}
                if tops and subject not in tops:
                    return False
    return True
