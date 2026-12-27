"""
Regression tests for data-correctness fixes outside the assistant:
checkout, staff deletion/demotion, phone changes, timestamps, clock.
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import clock  # noqa: E402
import models  # noqa: E402
import models_staff  # noqa: E402
from analytics import tools  # noqa: E402


def _checkout(client, customer, *items):
    return client.post("/api/v1/checkout/", json={
        "customer_id": customer["customer_id"], "payment_method": "Cash",
        "items": [{"product_id": p, "quantity": q} for p, q in items]})


class TestCheckout:
    def test_same_product_on_two_lines_is_merged(self, client, employee,
                                                 product, customer):
        pid = product["product_id"]
        r = _checkout(client, customer, (pid, 1), (pid, 2))
        assert r.status_code == 200, r.json()
        assert [i["quantity"] for i in r.json()["items"]] == [3]
        assert r.json()["total_revenue"] == 180.0

    def test_split_lines_cannot_oversell(self, client, employee, product, customer):
        pid = product["product_id"]
        assert _checkout(client, customer, (pid, 60), (pid, 60)).status_code == 400


class TestStaffRemoval:
    def test_deleting_staff_keeps_their_revenue_in_analytics(
            self, client, owner_client, employee, product, customer, db_session):
        _checkout(client, customer, (product["product_id"], 2))
        today = clock.today().isoformat()
        args = {"start": today, "end": today}
        owner_id = db_session.query(models.Owner).one().user_id
        before = tools.execute(db_session, owner_id, "get_sales_metrics", args)
        db_session.rollback()
        owner_client.delete(f"/api/v1/employees/{employee['user_id']}")
        after = tools.execute(db_session, owner_id, "get_sales_metrics", args)
        assert before["totals"] == after["totals"]
        assert after["totals"]["revenue"] == 120.0

    def test_delete_leaves_no_dangling_rows(self, client, owner_client, owner,
                                            employee, db_session):
        sent = client.post("/api/v1/chat/messages", json={"body": "hi"}).json()
        owner_client.post("/api/v1/chat/messages", json={
            "body": "hello", "reply_to_id": sent["message_id"]})
        db_session.add(models_staff.StaffWarning(
            employee_id=employee["user_id"], issued_by=owner["user_id"], reason="x"))
        db_session.commit()
        r = owner_client.delete(f"/api/v1/employees/{employee['user_id']}")
        assert r.status_code == 200
        assert db_session.query(models_staff.StaffWarning).count() == 0
        left = owner_client.get("/api/v1/chat/messages").json()
        assert [m["body"] for m in left] == ["hello"]

    def test_demoted_owner_does_not_strand_their_staff(
            self, client, owner_client, owner, employee, db_session):
        second = owner_client.post("/api/v1/auth/register/owner", json={
            "name": "Second", "phone_number": "01600000001",
            "password": "secret123", "role": "owner"}).json()
        client.post("/api/v1/auth/login", json={
            "phone_number": "01600000001", "password": "secret123"})
        r = client.put(f"/api/v1/employees/{owner['user_id']}",
                       json={"role": "employee"})
        assert r.status_code == 200, r.json()
        staff = db_session.get(models.Employee, employee["user_id"])
        assert staff.employer_id == second["user_id"]


class TestChatPolling:
    def test_catching_up_skips_nothing_and_names_the_quoted(
            self, client, owner_client, employee):
        first = client.post("/api/v1/chat/messages", json={"body": "m0"}).json()
        for i in range(1, 6):
            owner_client.post("/api/v1/chat/messages", json={
                "body": f"m{i}", "reply_to_id": first["message_id"]})
        seen, last = [], first["message_id"]
        while True:
            rows = owner_client.get(
                f"/api/v1/chat/messages?after_id={last}&limit=2").json()
            if not rows:
                break
            seen += rows
            last = rows[-1]["message_id"]
        assert [m["body"] for m in seen] == ["m1", "m2", "m3", "m4", "m5"]
        assert employee["name"] in str(seen[0]["reply_to"])


class TestAccounts:
    def test_owner_cannot_give_two_people_one_phone(self, client, owner_client,
                                                    employee):
        url = f"/api/v1/employees/{employee['user_id']}"
        assert owner_client.put(
            url, json={"phone_number": "01700000001"}).status_code == 400
        r = owner_client.put(url, json={"phone_number": "019 1111-2222"})
        assert r.json()["phone_number"] == "01911112222"

    def test_customer_without_phone_is_a_clean_error(self, client, owner):
        r = client.post("/api/v1/customers/", json={"name": "No Phone"})
        assert r.status_code == 422

    def test_login_carries_what_the_ui_needs(self, owner):
        assert owner["assistant_language"] == "auto"
        assert "photo" in owner


class TestClock:
    def test_store_time_is_dhaka_by_default(self, monkeypatch):
        monkeypatch.delenv("STORE_TIMEZONE")
        gap = clock.now() - datetime.utcnow()
        assert abs(gap.total_seconds() - 6 * 3600) < 5

    def test_utc_marker(self):
        assert clock.utc_iso(datetime(2026, 1, 2, 3, 4)) == "2026-01-02T03:04:00Z"
        assert clock.utc_iso(None) is None


class TestSessionKey:
    def test_public_placeholder_is_never_used(self, monkeypatch):
        import main
        monkeypatch.setenv("SESSION_SECRET_KEY", "change-me-in-production")
        monkeypatch.setenv("SQLALCHEMY_DATABASE_URL",
                           "mysql+pymysql://u:s3cret@host:4000/db")
        first = main._session_secret()
        assert first == main._session_secret()  # same on every instance
        assert "s3cret" not in first and first != "change-me-in-production"
        monkeypatch.setenv("SESSION_SECRET_KEY", "a-real-key")
        assert main._session_secret() == "a-real-key"
