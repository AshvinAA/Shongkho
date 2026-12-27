"""
Deterministic understanding of the owner's question: WHICH PERIOD it is
about and WHICH DATA answers it.

One resolver, used everywhere. The rescue path used to fetch TODAY no
matter what was asked, while the model's own dates were trusted blindly,
so "how were sales last week?" could be answered with today's totals, or
with a week the model made up.

Bangla script, Banglish and English are all understood. No DB, no LLM.
"""
import re
from datetime import date, timedelta

from analytics import grounding

_BN = "\u0980-\u09FF"
_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def _bn(words: str) -> str:
    # \b fails after Bangla vowel signs, so only the left edge is guarded;
    # case endings ("সপ্তাহে", "মাসের") may follow.
    return rf"(?<![{_BN}])(?:{words})"


def _rx(latin: str, bangla: str = "") -> re.Pattern:
    parts = [rf"\b(?:{latin})\b"]
    if bangla:
        parts.append(_bn(bangla))
    return re.compile("|".join(parts), re.I)


# ---------------------------------------------------------
# Period
# ---------------------------------------------------------
_LAST = r"(?:last|past|previous|prev|goto|gato)"
_BN_LAST = r"(?:গত|বিগত|শেষ|আগের)"
_THIS = r"(?:this|current|ei|e)"
_WEEK = r"(?:week|sh?opta(?:h[oe]?)?|hopta(?:y)?)"
_MONTH = r"(?:month|mash?e?|mas)"
_NEXT_RE = re.compile(
    r"\b(?:next|coming|upcoming|agami)\s+\w+|" + _bn(r"(?:আগামী|পরের)\s*[^\s]+"), re.I)

_ISO_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_N_UNITS_RE = re.compile(
    rf"\b{_LAST}\s+(\d{{1,3}})\s+(day|week|month|din|soptaho|mash|mas)s?\b"
    rf"|{_bn(_BN_LAST)}\s*(\d{{1,3}})\s*(দিন|সপ্তাহ|মাস)", re.I)
_BEFORE_YESTERDAY_RE = _rx(r"day before yesterday|goto porshu", r"গত পরশু")
_YESTERDAY_RE = _rx(r"yesterday(?:'?s)?|gotokal(?:ke)?|gatokal|kalke", r"গতকাল|কালকে")
_TODAY_RE = _rx(r"today(?:'?s)?|tonight|this (?:morning|afternoon|evening)|"
                r"aj|ajke|ajker|aaj|right now|so far", r"আজ")
_LAST_WEEK_RE = _rx(rf"{_LAST}\s+{_WEEK}(?:'?s)?",
                    rf"{_BN_LAST}\s*সপ্তাহ")
_THIS_WEEK_RE = _rx(rf"{_THIS}\s+{_WEEK}(?:'?s)?"
                    r"|weekly|(?:the|a) week|week", r"(?:এই|এ|চলতি)?\s*সপ্তাহ")
_LAST_MONTH_RE = _rx(rf"{_LAST}\s+{_MONTH}(?:'?s)?",
                     rf"{_BN_LAST}\s*মাস")
_THIS_MONTH_RE = _rx(rf"{_THIS}\s+{_MONTH}(?:'?s)?"
                     r"|monthly|(?:the|a) month|month", r"(?:এই|এ|চলতি)?\s*মাস")
_LAST_YEAR_RE = _rx(rf"{_LAST}\s+(?:year|bochor)", rf"{_BN_LAST}\s*বছর")
_THIS_YEAR_RE = _rx(rf"{_THIS}\s+(?:year|bochor)|yearly", r"(?:এই|এ|চলতি)\s*বছর")
_ALL_TIME_RE = _rx(r"all[\s-]time|ever|since (?:we|i) (?:opened|started)|overall")

_WEEKDAYS = [
    ("monday|mon", "সোমবার|shombar|sombar"),
    ("tuesday|tue|tues", "মঙ্গলবার|mongolbar"),
    ("wednesday|wed", "বুধবার|budhbar"),
    ("thursday|thu|thurs", "বৃহস্পতিবার|brihospotibar"),
    ("friday|fri", "শুক্রবার|shukrobar|sukrobar"),
    ("saturday|sat", "শনিবার|shonibar|sonibar"),
    ("sunday|sun", "রবিবার|robibar"),
]
_WEEKDAY_RES = [
    re.compile(rf"\b(?:on|last|this|for)\s+(?:{en})\b|\b(?:{en.split('|')[0]})(?:'s)?\b"
               rf"|{_bn(bn.split('|')[0])}|\b(?:{'|'.join(bn.split('|')[1:])})\b", re.I)
    for en, bn in _WEEKDAYS]
_MONTH_NAMES = ["january|jan", "february|feb", "march|mar", "april|apr", "may",
                "june|jun", "july|jul", "august|aug", "september|sept|sep",
                "october|oct", "november|nov", "december|dec"]
# "may" and "march" are ordinary words, so a preposition or year is needed.
_MONTH_RES = [
    re.compile(rf"\b(?:in|of|during|for|last|since|ending)\s+(?:{m})\b(?:\s+(\d{{4}}))?"
               rf"|\b(?:{m})\s+(\d{{4}})\b(?!-)", re.I)
    for m in _MONTH_NAMES]


def _month_start(d: date, back: int = 0) -> date:
    y, m = d.year, d.month - back
    while m < 1:
        m, y = m + 12, y - 1
    return date(y, m, 1)


def _month_end(first: date) -> date:
    return _month_start(first + timedelta(days=32)) - timedelta(days=1)


def periods_in(message: str, today: date) -> list:
    """
    Every period the text names, as (start, end), most relevant first.
    Empty when it names none. Weeks run Monday to Sunday and months are
    calendar months, exactly like the dashboard, so both give the same
    figure for "this week".
    """
    text = (message or "").translate(_BN_DIGITS)
    # "What should we push next week?" has no data period in it.
    text = _NEXT_RE.sub(lambda m: " " * len(m.group()), text)
    monday = today - timedelta(days=today.weekday())
    first = _month_start(today)
    day = timedelta(days=1)

    explicit = []
    for raw in _ISO_RE.findall(text):
        try:
            explicit.append(date.fromisoformat(raw))
        except ValueError:
            pass  # shape-valid but not a real date (2026-02-30)
    if len(explicit) >= 2:
        return [(min(explicit[:2]), max(explicit[:2]))]
    if explicit:
        return [(explicit[0], explicit[0])]

    found = []

    def take(pattern, start, end):
        """Record the period and consume the words it matched."""
        nonlocal text
        m = pattern.search(text)
        if not m:
            return
        if start <= today:
            found.append((m.start(), (start, min(end, today))))
        text = text[:m.start()] + " " * (m.end() - m.start()) + text[m.end():]

    m = _N_UNITS_RE.search(text)
    if m:
        n = int(m.group(1) or m.group(3))
        unit = (m.group(2) or m.group(4)).lower()
        if n:
            if unit in ("day", "din", "দিন"):
                start = today - timedelta(days=n - 1)
            elif unit in ("week", "soptaho", "সপ্তাহ"):
                start = today - timedelta(days=7 * n - 1)
            else:
                start = _month_start(today, n)
                start = min(date(start.year, start.month,
                                 min(today.day, _month_end(start).day)) + day, today)
            found.append((m.start(), (start, today)))
        text = text[:m.start()] + " " * (m.end() - m.start()) + text[m.end():]

    take(_BEFORE_YESTERDAY_RE, today - 2 * day, today - 2 * day)
    take(_YESTERDAY_RE, today - day, today - day)
    take(_LAST_WEEK_RE, monday - 7 * day, monday - day)
    take(_LAST_MONTH_RE, _month_start(today, 1), first - day)
    take(_LAST_YEAR_RE, date(today.year - 1, 1, 1), date(today.year - 1, 12, 31))
    take(_THIS_YEAR_RE, date(today.year, 1, 1), today)
    take(_TODAY_RE, today, today)
    for i, pattern in enumerate(_WEEKDAY_RES):
        back = (today.weekday() - i) % 7
        take(pattern, today - timedelta(days=back), today - timedelta(days=back))
    for i, pattern in enumerate(_MONTH_RES, start=1):
        hit = pattern.search(text)
        if hit:
            year = next((int(g) for g in hit.groups() if g), None)
            if year is None:
                year = today.year if i <= today.month else today.year - 1
            if 2000 <= year <= today.year:
                start = date(year, i, 1)
                take(pattern, start, _month_end(start))
    take(_THIS_WEEK_RE, monday, today)
    take(_THIS_MONTH_RE, first, today)
    if not found:
        take(_ALL_TIME_RE, today - timedelta(days=364), today)

    ordered = [p for _, p in sorted(found, key=lambda f: f[0])]
    return list(dict.fromkeys(ordered))


def period_label(start: date, end: date, today: date):
    """(English, Bangla) name for a period; digit-free by design."""
    monday = today - timedelta(days=today.weekday())
    first = _month_start(today)
    day = timedelta(days=1)
    known = {
        (today, today): ("today", "আজ"),
        (today - day, today - day): ("yesterday", "গতকাল"),
        (monday - 7 * day, monday - day): ("last week", "গত সপ্তাহে"),
        (_month_start(today, 1), first - day): ("last month", "গত মাসে"),
    }
    if (start, end) in known:
        return known[(start, end)]
    if end == today and start == monday:
        return "this week", "এই সপ্তাহে"
    if end == today and start == first:
        return "this month", "এই মাসে"
    if end == today and (end - start).days == 6:
        return "over the past week", "গত এক সপ্তাহে"
    if end == today and (end - start).days == 29:
        return "over the past month", "গত এক মাসে"
    return "over that period", "এই সময়ে"


# ---------------------------------------------------------
# Subject
# ---------------------------------------------------------
_STOCK_RE = re.compile(
    r"\b(?:in stock|out of stock|low (?:on|in) stock|low stock|stock levels?|"
    r"stock (?:left|remaining|status|count)|(?:how much|how many|what'?s the|"
    r"check|current) stock|restock|re-?order|inventory|running (?:low|out)|"
    r"run out|sold out|(?:units|pieces|pcs|items|packs|bottles) (?:left|remaining)|"
    r"left in (?:the )?(?:store|shop|stock)|(?:how many|how much)\b.{0,40}\bleft|"
    r"stok|mojud|mojut)\b"
    r"|" + _bn("স্টক|মজুদ|মজুত"), re.I)

_WHO_RE = re.compile(
    r"\b(?:who|whose|whom|(?:which|what)\s+(?:of my\s+)?(?:employee|staff|seller|worker|"
    r"salesperson|team member|person|one of my (?:staff|employees))s?|"
    r"(?:top|best|worst|weakest)\s+(?:employee|staff|worker|salesperson|performer)s?|"
    r"kon kormochari|kon kormi)\b"
    r"|" + _bn(r"কোন (?:কর্মচারী|কর্মী|স্টাফ)|কে(?=\s)|কার\s"), re.I)
_KE_LATIN_RE = re.compile(r"\bke\s+(?:shob|sob|beshi|bhalo|valo|koto|kom)", re.I)
_WHAT_PRODUCT_RE = re.compile(
    r"\b(?:(?:which|what)\s+(?:of my\s+)?(?:product|item|good|sku)s?|"
    r"(?:top|best|worst)[\s-]+(?:selling\s+)?(?:product|item)s?|"
    r"best[\s-]?sellers?|best[\s-]?selling|most sold|"
    r"kon (?:ponno|jinish|jinis|mal|product))\b"
    r"|" + _bn(r"কোন (?:পণ্য|মাল|জিনিস|প্রোডাক্ট)"), re.I)

# Data this assistant has no tool for. Without this the model answered
# "who is my best customer?" with an EMPLOYEE's name.
_CUSTOMER_RE = re.compile(
    r"\b(?:who|which|top|best|biggest|loyal|regular|frequent)\b[^.?!]{0,30}"
    r"\bcustomers?\b|\bhow many\b[^.?!]{0,20}\bcustomers?\b", re.I)

_BOTTOM_RE = re.compile(
    r"\b(?:worst|least|lowest|slowest|slow[\s-]?moving|not selling|"
    r"isn'?t selling|aren'?t selling|dead stock|bottom|poorest|weakest|"
    r"shobcheye kom|sobcheye kom)\b"
    r"|" + _bn("সবচেয়ে কম|কম বিক্রি"), re.I)
_THANKS_RE = re.compile(
    r"\b(?:thanks|thank you|thx|great job|good job|dhonnobad)\b|"
    + _bn("ধন্যবাদ"), re.I)
_ASKS_RE = re.compile(
    r"\?|\b(?:how|what|which|who|when|where|why|show|tell|give|compare|list|"
    r"should|can|could|is|are|did|do|does|koto|kemon|kon|ke|ki)\b"
    r"|" + _bn("কত|কেমন|কোন|কে|কি|কী|কেন"), re.I)


def wants_bottom(message: str) -> bool:
    return bool(_BOTTOM_RE.search(message or ""))


def is_about_customers(message: str) -> bool:
    return bool(_CUSTOMER_RE.search(message or ""))


def is_plain_thanks(message: str) -> bool:
    """'Thanks, sales look great' is not a request for data."""
    text = message or ""
    return bool(_THANKS_RE.search(text)) and not _ASKS_RE.search(text)


def names_mentioned(message: str, names) -> list:
    """Known names (or an unambiguous part of one) in the question."""
    return list(dict.fromkeys(
        n for _, _, n in grounding.find_entities(message or "", names)))


def subject(message: str, *, employee_names, product_names, hints) -> str | None:
    """
    'stock' | 'product' | 'employee' | 'sales' | None.

    An explicit "who ..." / "which product ..." decides first, whichever
    comes first in the sentence: "Which employee sold the most products?"
    is about employees even though it says "products".
    """
    text = message or ""
    if is_plain_thanks(text) or is_about_customers(text):
        return None
    if _STOCK_RE.search(text):
        return "stock"
    who = _WHO_RE.search(text) or _KE_LATIN_RE.search(text)
    what = _WHAT_PRODUCT_RE.search(text)
    if who and what:
        return "employee" if who.start() <= what.start() else "product"
    if what:
        return "product"
    # "Who are you?" / "who won the world cup?" also start with who.
    if who and any(h.search(text) for h in hints.values()):
        return "employee"
    if hints["product"].search(text):
        return "product"
    if hints["employee"].search(text):
        return "employee"
    # A literal name outranks the sales words: "How much has Rahim SOLD
    # today?" is about Rahim, not the whole store.
    if names_mentioned(text, employee_names):
        return "employee"
    if names_mentioned(text, product_names):
        return "product"
    if hints["sales"].search(text):
        return "sales"
    return None
