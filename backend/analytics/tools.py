"""
Part B tool registry (docs/LLM_INTEGRATION.md §3.3).

A CLOSED registry of the read-only tools the conversational assistant
may call.
Contract highlights:

  - store_id is ALWAYS injected server-side (scope injection) — it is
    never an LLM-supplidable argument, in any tool. Every query is
    scoped to the owner's participant ids (employees + the owner).
  - Tools return PRE-AGGREGATED payloads — never raw rows — shaped like
    the dashboard sections. Aggregation happens in SQL: every tool is
    a fixed, small number of queries however many sales exist.
  - Bad arguments raise ValueError; the agent loop turns that error
    text into the tool observation so the model gets ONE counted
    corrective retry (doc §3.3 self-correction).
  - No LLM output is ever trusted here: dates are strictly parsed,
    metric/limit enums are explicit, unexpected errors are converted to
    model-safe ValueError text (no tracebacks into the chat).
"""
from datetime import date, datetime, timedelta

import clock
import models
from analytics import aggregators, grounding, store, timeutils
from sqlalchemy import func

# Hard ceiling on ranked product rows returned to the UI (mirrors the
# dashboard's TOP_N so the table component's expectations hold).
PRODUCT_LIMIT_CAP = 10

# Same threshold as the Dashboard's "Low Stock Alert" card.
LOW_STOCK_THRESHOLD = 5

DATE_FORMAT = "%Y-%m-%d"


# ---------------------------------------------------------
# Argument validation (model-facing error text)
# ---------------------------------------------------------
def _parse_date(value, name: str) -> date:
    """Strict ISO date parsing — the ValueError text goes to the model."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None or (isinstance(value, str) and not value.strip()):
        # Missing-arg error text is a corrective prompt, not a log line:
        # say exactly what to repeat and where the date comes from.
        raise ValueError(
            f"The '{name}' argument is MISSING. Repeat the call with 'start' "
            f"and 'end' as 'YYYY-MM-DD' strings — take them from the user's "
            f"question (e.g. 'today' means the context's 'today' field)."
        )
    if not isinstance(value, str):
        raise ValueError(
            f"{name} must be a 'YYYY-MM-DD' string, got {type(value).__name__}. "
            f"Repeat the call with {name} as an ISO 'YYYY-MM-DD' string."
        )
    try:
        return datetime.strptime(value.strip(), DATE_FORMAT).date()
    except ValueError:
        raise ValueError(
            f"{name} is not a valid date: got {value!r}. Repeat the call with "
            f"{name} as an ISO 'YYYY-MM-DD' string (YYYY-MM-DD, zero-padded)."
        ) from None


def _find_by_name(rows, name: str, what: str, attr: str):
    """
    Resolve a spoken name to one row: exact, then unambiguous short form
    ("Rahim" for "Rahim Uddin"), then a contains-match. ValueError text
    goes to the model when nobody matches.
    """
    needle = (name or "").strip().lower()
    if needle:
        by_name = {getattr(r, attr): r for r in rows if getattr(r, attr)}
        for full, row in by_name.items():
            if full.lower() == needle:
                return row
        for _, _, full in grounding.find_entities(name, by_name):
            return by_name[full]
        for full, row in by_name.items():
            if needle in full.lower():
                return row
    raise ValueError(
        f"no {what} matching {name!r} — ask the user or try another name"
    )


def _previous_range(s: date, e: date):
    """
    The like-for-like range before [s, e]: a week-to-date compares with
    the same weekdays last week, a month-to-date with the same days last
    month, anything else with the equally long stretch just before it.
    """
    span = (e - s).days + 1
    if s.weekday() == 0 and 1 < span <= 7:
        return s - timedelta(days=7), e - timedelta(days=7)
    if s.day == 1 and 1 < span and (e.year, e.month) == (s.year, s.month):
        prev_last = s - timedelta(days=1)
        whole_month = (e + timedelta(days=1)).day == 1
        last_day = prev_last.day if whole_month else min(e.day, prev_last.day)
        return prev_last.replace(day=1), prev_last.replace(day=last_day)
    return s - timedelta(days=span), s - timedelta(days=1)


# ---------------------------------------------------------
# Tool 1: sales metrics over an arbitrary range
# ---------------------------------------------------------
def get_sales_metrics(db, owner_id: int, start, end) -> dict:
    """
    Revenue/profit/orders bucketed across [start, end], scoped to the
    owner's store. Buckets follow timeutils.range_buckets resolution
    (daily/weekly/monthly, 60-bucket ceiling).

    Average order value and the previous like-for-like period are
    computed HERE because owners ask for them constantly and a model that
    has to work them out itself gets them wrong.
    """
    s = _parse_date(start, "start")
    e = _parse_date(end, "end")
    _start_dt, _end_dt, keys, labels = timeutils.range_buckets(s, e)
    prev_s, prev_e = _previous_range(s, e)

    # One row per DAY (not per sale), both ranges in a single query.
    by_day = (
        db.query(
            models.Sale.date,
            func.sum(models.Sale.total_revenue).label("revenue"),
            func.sum(models.Sale.total_profit).label("profit"),
            func.count(models.Sale.transaction_id).label("orders"),
        )
        .filter(models.Sale.date >= prev_s, models.Sale.date <= e,
                store.sale_scope(db, _participants(db, owner_id)))
        .group_by(models.Sale.date)
        .all()
    )

    cells = {k: {"revenue": 0.0, "profit": 0.0, "orders": 0} for k in keys}
    totals = {"revenue": 0.0, "profit": 0.0, "orders": 0}
    previous = {"revenue": 0.0, "profit": 0.0, "orders": 0}
    for row in by_day:
        targets = []
        if s <= row.date <= e:
            targets = [totals, cells[_bucket_key(
                datetime.combine(row.date, datetime.min.time()), keys)]]
        elif prev_s <= row.date <= prev_e:
            targets = [previous]
        for cell in targets:
            cell["revenue"] += row.revenue or 0.0
            cell["profit"] += row.profit or 0.0
            cell["orders"] += row.orders or 0

    def rounded(cell):
        return {"revenue": round(cell["revenue"], 2),
                "profit": round(cell["profit"], 2),
                "orders": cell["orders"]}

    series = [{"key": str(k), "label": labels[k], **rounded(cells[k])}
              for k in keys]
    totals, previous = rounded(totals), rounded(previous)

    # A day that is still open always looks "down" against a finished
    # one, so the percentage is only offered once the range is over.
    in_progress = e >= clock.today()
    change = None
    if not in_progress:
        change = {m: aggregators._pct(totals[m], previous[m])  # noqa: SLF001
                  for m in ("revenue", "profit", "orders")}

    return {
        "section": "sales_metrics",
        "range": {"start": s.isoformat(), "end": e.isoformat()},
        "totals": totals,
        "average_order_value": (round(totals["revenue"] / totals["orders"], 2)
                                if totals["orders"] else None),
        "still_in_progress": in_progress,
        "previous_period": {
            "range": {"start": prev_s.isoformat(), "end": prev_e.isoformat()},
            "totals": previous,
        },
        "change_pct": change,
        "series": series,
        "best": {
            "by_revenue": sorted(
                (c for c in series if c["orders"]),
                key=lambda c: c["revenue"], reverse=True)[:3],
        },
    }


# ---------------------------------------------------------
# Tool 2: employee performance over an arbitrary range
# ---------------------------------------------------------
def get_employee_performance(db, owner_id: int, start, end,
                             employee_name: str = None) -> dict:
    """
    Per-employee revenue/profit/orders across [start, end]. Optional
    `employee_name` narrows to one person; unknown names raise
    ValueError so the model can correct itself. No change_pct here: an
    arbitrary range has no like-for-like baseline.

    `no_sales` lists staff who sold NOTHING in the range. They used to be
    left out silently, so "who is my worst performer?" named the lowest
    seller and hid the person with zero.
    """
    s = _parse_date(start, "start")
    e = _parse_date(end, "end")
    timeutils.range_buckets(s, e)  # range validation only

    participants = _participants(db, owner_id)
    wanted = None
    if employee_name:
        wanted = _find_by_name(participants, employee_name, "employee", "name")
    scope = [wanted] if wanted else participants

    tally = {
        row.employee_id: row for row in db.query(
            models.Sale.employee_id,
            func.sum(models.Sale.total_revenue).label("revenue"),
            func.sum(models.Sale.total_profit).label("profit"),
            func.count(models.Sale.transaction_id).label("orders"),
        ).filter(
            models.Sale.date >= s, models.Sale.date <= e,
            models.Sale.employee_id.in_([p.user_id for p in scope]),
        ).group_by(models.Sale.employee_id)
    }

    lanes, no_sales = [], []
    for p in scope:
        cell = tally.get(p.user_id)
        if cell is None:
            if p.user_type != "owner" or wanted:
                no_sales.append(p.name)
            continue
        lanes.append({
            "employee_id": p.user_id,
            "name": p.name,
            "photo": p.photo,
            "is_owner": p.user_type == "owner",
            "orders": cell.orders,
            "revenue": round(cell.revenue or 0.0, 2),
            "profit": round(cell.profit or 0.0, 2),
        })
    lanes.sort(key=lambda lane: lane["revenue"], reverse=True)

    return {
        "section": "employee_performance",
        "range": {"start": s.isoformat(), "end": e.isoformat()},
        "employee_filter": wanted.name if wanted else None,
        "employees": lanes,
        "no_sales": no_sales,
    }


# ---------------------------------------------------------
# Tool 3: ranked products over an arbitrary range
# ---------------------------------------------------------
def get_top_products(db, owner_id: int, start, end,
                     metric: str = "revenue", limit=5,
                     order: str = "top", product_name: str = None) -> dict:
    """
    Ranked products across [start, end] by `metric` (revenue|profit|
    units), `limit` rows (<= 10).

    order="bottom" ranks the WORST sellers first and includes products
    that sold nothing. `product_name` looks up one product wherever it
    ranks ("is Ghee selling at all?" used to be unanswerable unless Ghee
    was in the top ten).
    """
    s = _parse_date(start, "start")
    e = _parse_date(end, "end")
    if metric not in ("revenue", "profit", "units"):
        raise ValueError(
            f"metric must be one of 'revenue', 'profit', 'units' — got {metric!r}"
        )
    if order not in ("top", "bottom"):
        raise ValueError(f"order must be 'top' or 'bottom' — got {order!r}")
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError(f"limit must be an integer — got {limit!r}") from None
    if not 1 <= limit <= PRODUCT_LIMIT_CAP:
        raise ValueError(f"limit must be between 1 and {PRODUCT_LIMIT_CAP}")
    timeutils.range_buckets(s, e)  # range validation only

    quantity = models.SaleItem.quantity
    price = models.SaleItem.retail_price_at_sale
    cost = models.SaleItem.cost_price_at_sale
    tally = {
        row.product_id: row for row in db.query(
            models.SaleItem.product_id,
            func.sum(quantity).label("units"),
            func.sum(price * quantity).label("revenue"),
            func.sum((price - cost) * quantity).label("profit"),
        )
        .join(models.Sale,
              models.Sale.transaction_id == models.SaleItem.transaction_id)
        .filter(models.Sale.date >= s, models.Sale.date <= e,
                store.sale_scope(db, _participants(db, owner_id)))
        .group_by(models.SaleItem.product_id)
    }
    catalogue = db.query(models.Product.product_id,
                         models.Product.product_name).all()

    wanted = None
    if product_name:
        wanted = _find_by_name(catalogue, product_name, "product",
                               "product_name")

    ranked = []
    for pid, name in catalogue:
        cell = tally.get(pid)
        if cell is None and order == "top" and (
                wanted is None or wanted.product_id != pid):
            continue
        revenue = float(cell.revenue or 0.0) if cell else 0.0
        profit = float(cell.profit or 0.0) if cell else 0.0
        ranked.append({
            "product_id": pid,
            "name": name,
            "units": int(cell.units or 0) if cell else 0,
            "revenue": round(revenue, 2),
            "profit": round(profit, 2),
            "margin_pct": round(profit / revenue * 100, 1) if revenue > 0 else None,
        })
    ranked.sort(key=lambda row: row[metric], reverse=order == "top")
    total_ranked = len(ranked)
    if wanted:
        ranked = [r for r in ranked if r["product_id"] == wanted.product_id]

    return {
        "section": "top_products",
        "range": {"start": s.isoformat(), "end": e.isoformat()},
        "metric": metric,
        "order": order,
        "product_filter": wanted.product_name if wanted else None,
        "products_ranked": total_ranked,
        "products": ranked[:limit],
    }


# ---------------------------------------------------------
# Tool 4: what is on the shelf right now
# ---------------------------------------------------------
def get_stock_levels(db, owner_id: int, product_name: str = None,
                     limit=10) -> dict:
    """
    Units on the shelf NOW, lowest first (no dates: stock has no history
    here). Stock questions used to be answered from units SOLD, because
    no tool knew the real stock.
    """
    try:
        limit = max(1, min(int(limit), PRODUCT_LIMIT_CAP))
    except (TypeError, ValueError):
        raise ValueError(f"limit must be an integer — got {limit!r}") from None
    rows = db.query(models.Product.product_name,
                    models.Product.stock_quantity).all()
    low = [r for r in rows if (r.stock_quantity or 0) <= LOW_STOCK_THRESHOLD]
    out = [r for r in rows if (r.stock_quantity or 0) <= 0]
    wanted = None
    if product_name:
        wanted = _find_by_name(rows, product_name, "product", "product_name")
    picked = [wanted] if wanted else sorted(
        rows, key=lambda r: r.stock_quantity or 0)[:limit]
    return {
        "section": "stock_levels",
        "product_filter": wanted.product_name if wanted else None,
        "low_stock_threshold": LOW_STOCK_THRESHOLD,
        "low_stock_count": len(low),
        "out_of_stock_count": len(out),
        "products_total": len(rows),
        "products": [{"name": r.product_name,
                      "stock_quantity": r.stock_quantity or 0}
                     for r in picked],
    }


# ---------------------------------------------------------
# Registry (closed — doc §3.3)
# ---------------------------------------------------------
REGISTRY = {
    "get_sales_metrics": {
        "fn": get_sales_metrics,
        "description": (
            "Store-wide revenue/profit/orders over a date range, bucketed "
            "into days/weeks/months, plus average order value and the "
            "previous comparable period. Use for totals and trends."
        ),
        "args": ["start", "end"],
    },
    "get_employee_performance": {
        "fn": get_employee_performance,
        "description": (
            "Per-employee sales (revenue, profit, orders) over a range; "
            "no_sales lists staff who sold nothing. Optional "
            "employee_name narrows to one person."
        ),
        "args": ["start", "end", "employee_name?"],
    },
    "get_top_products": {
        "fn": get_top_products,
        "description": (
            "Products ranked by revenue, profit or units SOLD over a "
            "range. order='bottom' lists the worst sellers first. "
            "Optional product_name looks up one product."
        ),
        "args": ["start", "end", "metric?", "limit?", "order?",
                 "product_name?"],
    },
    "get_stock_levels": {
        "fn": get_stock_levels,
        "description": (
            "Units currently ON THE SHELF, lowest first, with low-stock "
            "and out-of-stock counts. Takes no dates. The only source "
            "for stock questions."
        ),
        "args": ["product_name?", "limit?"],
    },
}


def execute(db, owner_id: int, name: str, args: dict):
    """
    Run one tool by registry name with server-injected scope.

    Returns the tool payload dict. Raises ValueError on bad args (the
    agent loop returns the message to the model as the observation).
    Any unexpected error is also converted to ValueError with a
    model-safe message — tools never leak tracebacks into the chat.
    """
    entry = REGISTRY.get(name)
    if entry is None:
        raise ValueError(
            f"unknown tool {name!r} — available: {sorted(REGISTRY)}"
        )
    args = dict(args or {})
    args.pop("store_id", None)  # scope is injected, never supplied
    # The decision schema shares one argument bag between all tools, so an
    # argument of ANOTHER tool ("metric" on an employee call) is normal.
    # Dropping it beats failing the call and burning a whole LLM round.
    # Names no tool knows still error, so the model can correct itself.
    own = {a.rstrip("?") for a in entry["args"]}
    foreign = {a.rstrip("?") for e in REGISTRY.values() for a in e["args"]} - own
    args = {k: v for k, v in args.items()
            if v is not None and k not in foreign}
    try:
        return entry["fn"](db, owner_id, **args)
    except ValueError:
        raise
    except TypeError as exc:
        raise ValueError(f"bad arguments for {name}: {exc}") from None
    except Exception as exc:  # noqa: BLE001 - model-safe error text only
        raise ValueError(f"tool {name} failed: {type(exc).__name__}") from exc


# ---------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------
def _participants(db, owner_id):
    """Store participants: employees + the owner (same rule as Track A)."""
    return store.participants(db, owner_id)


def _bucket_key(when: datetime, keys):
    """
    Map a timestamp to the bucket plan's key. `keys` are homogeneous:

      monthly  -> keys are (year, month) tuples
      weekly   -> keys are dates spaced 7 days apart (Mondays)
      daily    -> keys are dates spaced 1 day apart
    """
    first = keys[0]
    if isinstance(first, tuple):  # monthly
        return (when.year, when.month)
    d = when.date()
    if (len(keys) > 1 and (keys[1] - keys[0]).days == 7):
        return d - timedelta(days=d.weekday())  # weekly: Monday anchor
    return d  # daily
