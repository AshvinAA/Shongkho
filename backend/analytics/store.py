"""
Store-scoped reads shared by the batch pipeline (Track A) and the
assistant tools (Track B).

Why this module exists: both tracks used to load full ORM Sale rows and
then touch `sale.items`, which lazy-loads ONE QUERY PER SALE. Against a
remote database a month of sales meant thousands of round trips. Every
read here is a fixed number of queries no matter how many sales exist.
"""
from datetime import date, datetime, time

import models


def participants(db, owner_id: int) -> list:
    """Everyone whose sales belong to this store: employees + the owner."""
    people = list(
        db.query(models.Employee).filter(
            models.Employee.employer_id == owner_id).all()
    )
    owner = db.query(models.Owner).filter(
        models.Owner.user_id == owner_id).first()
    if owner:
        people.append(owner)
    return people


def sale_scope(db, people: list):
    """
    SQL condition selecting this store's sales.

    Deleting an employee detaches their sales (employee_id = NULL), so a
    plain "employee_id IN (...)" silently dropped that revenue from every
    chart and answer. Detached rows carry no store marker, so they are
    counted only when there is exactly one owner and thus no ambiguity;
    with several stores they stay out rather than leak across.
    """
    ids = [p.user_id for p in people]
    condition = models.Sale.employee_id.in_(ids)
    if ids and db.query(models.Owner.user_id).count() == 1:
        condition = condition | models.Sale.employee_id.is_(None)
    return condition


class SaleRow:
    """Lightweight stand-in for a Sale row (what the aggregators read)."""

    __slots__ = ("transaction_id", "employee_id", "date", "time",
                 "total_revenue", "total_profit", "items")

    def __init__(self, row):
        self.transaction_id = row.transaction_id
        self.employee_id = row.employee_id
        self.date = row.date
        self.time = row.time or time.min
        self.total_revenue = row.total_revenue
        self.total_profit = row.total_profit
        self.items = []


def load_sales(db, people: list, start: date, end: date):
    """
    (sales, product_names) for start <= sale.date < end, items attached.

    Two data queries in total: the sales, then their items joined to the
    product names.
    """
    if isinstance(start, datetime):
        start = start.date()
    if isinstance(end, datetime):
        end = end.date()
    where = (models.Sale.date >= start, models.Sale.date < end,
             sale_scope(db, people))

    sales = {
        row.transaction_id: SaleRow(row)
        for row in db.query(
            models.Sale.transaction_id, models.Sale.employee_id,
            models.Sale.date, models.Sale.time,
            models.Sale.total_revenue, models.Sale.total_profit,
        ).filter(*where)
    }
    names = {}
    if sales:
        items = (
            db.query(
                models.SaleItem.transaction_id, models.SaleItem.product_id,
                models.SaleItem.quantity,
                models.SaleItem.retail_price_at_sale,
                models.SaleItem.cost_price_at_sale,
                models.Product.product_name,
            )
            .join(models.Sale,
                  models.Sale.transaction_id == models.SaleItem.transaction_id)
            .outerjoin(models.Product,
                       models.Product.product_id == models.SaleItem.product_id)
            .filter(*where)
        )
        for item in items:
            sale = sales.get(item.transaction_id)
            if sale is None:
                continue  # sold between the two reads
            sale.items.append(item)
            if item.product_name:
                names[item.product_id] = item.product_name
    return list(sales.values()), names
