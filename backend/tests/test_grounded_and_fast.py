"""
Regression tests for the two reported problems: slow pages and Protik
stating things that are not true.

  - TestQueryCounts     reads stay a fixed number of queries as sales grow
  - TestPeriods         "last week" is answered with last week's data
  - TestSubject         questions reach the tool that can answer them
  - TestAttribution     right number, wrong person -> rejected
  - TestTrueReplies     correct replies are not thrown away
  - TestTurn            whole assistant turns with a scripted model
  - TestLlmBudget       retries share one deadline; fatal errors stop
"""
import os
import sys
import time
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import event

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import models  # noqa: E402
import services  # noqa: E402
from analytics import (  # noqa: E402
    assistant, grounding, insights, llm, pipeline, questions, tools)

TODAY = date.today()
NOON = datetime.combine(TODAY, datetime.min.time()).replace(hour=12)


def _seed(db, sales_per_person=2, days_ago=0):
    db.add(models.Owner(user_id=1, name="The Owner", user_type="owner",
                        phone_number="01700000001", password="x"))
    for uid, name in ((2, "Rahim Uddin"), (3, "Karim Ahmed"), (4, "Mim Rahman")):
        db.add(models.Employee(user_id=uid, name=name, user_type="employee",
                               password="x", employer_id=1))
    for pid, name, stock in ((1, "Mustard Oil 1L", 100), (2, "Milk Powder 500g", 3),
                             (3, "Ghee 500g", 40)):
        db.add(models.Product(product_id=pid, product_name=name, cost_price=30.0,
                              retail_price=50.0, stock_quantity=stock))
    _sales(db, sales_per_person, days_ago)


def _sales(db, sales_per_person, days_ago=0):
    when = NOON - timedelta(days=days_ago)
    # Mim never sells and Ghee is never sold.
    for uid, qty in ((2, 5), (3, 2)):
        for _ in range(sales_per_person):
            sale = models.Sale(employee_id=uid, payment_method="cash",
                               total_revenue=50.0 * qty, total_profit=20.0 * qty,
                               date=when.date(), time=when.time())
            sale.items.append(models.SaleItem(
                product_id=1 if uid == 2 else 2, quantity=qty,
                retail_price_at_sale=50.0, cost_price_at_sale=30.0))
            db.add(sale)
    db.commit()


def _count_queries(engine, fn):
    seen = []

    def hook(*args):
        seen.append(args[2])
    event.listen(engine, "before_cursor_execute", hook)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return len(seen)


class TestQueryCounts:
    """Each query is a network round trip to the cloud database."""

    @pytest.mark.parametrize("read", [
        lambda db: tools.get_top_products(db, 1, TODAY, TODAY),
        lambda db: tools.get_employee_performance(db, 1, TODAY, TODAY),
        lambda db: tools.get_sales_metrics(db, 1, TODAY, TODAY),
        lambda db: services.get_customers_with_spend(db),
        lambda db: services.get_sales_performance(db),
    ])
    def test_reads_do_not_grow_with_sales(self, db_session, db_engine, read):
        _seed(db_session)
        few = _count_queries(db_engine, lambda: read(db_session))
        _sales(db_session, 40)
        many = _count_queries(db_engine, lambda: read(db_session))
        assert many <= few and many <= 7

    def test_analysis_run_does_not_grow_with_sales(self, db_session, db_engine,
                                                   monkeypatch):
        monkeypatch.setattr(insights, "build_insights",
                            lambda bundle, period, **kw: {"summary": "x"})
        _seed(db_session)

        def run():
            run_id = pipeline.start_run(db_session, 1, "month")
            pipeline.execute_run(db_session, run_id, "month")
        few = _count_queries(db_engine, run)
        _sales(db_session, 40)
        assert _count_queries(db_engine, run) <= few + 1

    def test_existing_database_gains_the_indexes(self, db_engine):
        import database
        from sqlalchemy import inspect, text
        with db_engine.begin() as conn:
            conn.execute(text("DROP INDEX ix_sales_date_employee"))
        database._ensure_indexes(db_engine)
        names = {i["name"] for i in inspect(db_engine).get_indexes("sales")}
        assert "ix_sales_date_employee" in names
        # Second boot: nothing left to do.
        assert _count_ddl(db_engine, database._ensure_indexes) == 0
        assert _count_ddl(db_engine, database._ensure_columns) == 0


    def test_session_check_is_one_query(self, client, owner, db_engine):
        """Every page waits for /auth/me before it can load anything."""
        seen = []
        assert _count_queries(db_engine, lambda: seen.append(
            client.get("/api/v1/auth/me").json())) == 1
        assert seen[0]["assistant_language"] == "auto"


class TestStartup:
    """A cold start answers nobody until the schema check is done."""

    @staticmethod
    def _rows():
        import models_staff  # noqa: F401 - registers its tables
        for table in models.Base.metadata.sorted_tables:
            for column in table.columns:
                yield table.name, "", column.name, 0
            for index in table.indexes:
                for pos, column in enumerate(index.columns, 1):
                    yield table.name, index.name, column.name, pos

    def test_complete_schema_needs_nothing(self):
        import database
        assert database._missing_from_schema(self._rows()) == []

    def test_missing_pieces_are_found(self):
        import database
        rows = [r for r in self._rows()
                if (r[0], r[2]) != ("products", "photo")
                and r[1] != "ix_sales_date_employee"
                and r[0] != "staff_warnings"]
        missing = database._missing_from_schema(rows)
        assert {"products.photo", "ix_sales_date_employee",
                "staff_warnings.reason"} <= set(missing)

    def test_same_index_under_another_name_counts(self):
        import database
        rows = [(t, "other" if i == "ix_sales_date_employee" else i, c, p)
                for t, i, c, p in self._rows()]
        assert database._missing_from_schema(reversed(rows)) == []


class TestIdleConnections:
    @pytest.fixture()
    def pinged(self, tmp_path, monkeypatch):
        import database
        from sqlalchemy import create_engine
        engine = create_engine(f"sqlite:///{tmp_path / 'idle.db'}")
        database._check_idle_connections(engine)
        calls = []
        monkeypatch.setattr(engine.dialect, "do_ping",
                            lambda conn: calls.append(conn) or len(calls) > 1)
        yield engine, calls
        engine.dispose()

    def test_busy_connection_is_not_pinged(self, pinged):
        engine, calls = pinged
        for _ in range(3):
            engine.connect().close()
        assert calls == []

    def test_dead_idle_connection_is_replaced(self, pinged, monkeypatch):
        import database
        engine, calls = pinged
        with engine.connect() as conn:
            first = conn.connection.dbapi_connection
        later = time.time() + database.IDLE_CHECK_SECONDS + 1
        monkeypatch.setattr(database.time, "time", lambda: later)
        with engine.connect() as conn:  # the ping reports it dead
            assert conn.connection.dbapi_connection is not first
        assert calls == [first]


def _count_ddl(engine, fn):
    ddl = []

    def hook(conn, cur, statement, *a):
        if statement.split()[0].upper() in ("CREATE", "ALTER"):
            ddl.append(statement)
    event.listen(engine, "before_cursor_execute", hook)
    try:
        fn(engine)
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return len(ddl)


class TestPeriods:
    D = date(2026, 12, 24)  # a Thursday

    @pytest.mark.parametrize("text,start,end", [
        ("how did we do last week?", "2026-12-14", "2026-12-20"),
        ("sales this week", "2026-12-21", "2026-12-24"),
        ("last 7 days", "2026-12-18", "2026-12-24"),
        ("yesterday's revenue", "2026-12-23", "2026-12-23"),
        ("last month", "2026-11-01", "2026-11-30"),
        ("sales in september", "2026-09-01", "2026-09-30"),
        ("how was friday?", "2026-12-18", "2026-12-18"),
        ("গতকাল বিক্রি কেমন ছিল?", "2026-12-23", "2026-12-23"),
        ("গত সপ্তাহে কে ভালো করেছে?", "2026-12-14", "2026-12-20"),
        ("গত ৭ দিনে বিক্রি কত?", "2026-12-18", "2026-12-24"),
        ("goto mashe koto bikri holo", "2026-11-01", "2026-11-30"),
        ("between 2026-09-21 and 2026-09-27", "2026-09-21", "2026-09-27"),
    ])
    def test_named_period(self, text, start, end):
        got = questions.periods_in(text, self.D)[0]
        assert got == (date.fromisoformat(start), date.fromisoformat(end))

    @pytest.mark.parametrize("text", [
        "How may I improve?", "hello", "what should I push next week?",
        "who is my best seller?"])
    def test_no_period(self, text):
        assert questions.periods_in(text, self.D) == []

    def test_two_periods(self):
        assert len(questions.periods_in("this week vs last week", self.D)) == 2

    def test_like_for_like_previous_range(self):
        # Month to date compares with the same days of last month.
        assert tools._previous_range(date(2026, 12, 1), self.D) == (
            date(2026, 11, 1), date(2026, 11, 24))
        assert tools._previous_range(date(2026, 3, 1), date(2026, 3, 31)) == (
            date(2026, 2, 1), date(2026, 2, 28))


class TestSubject:
    @pytest.mark.parametrize("text,domain", [
        ("How much has Rahim sold today?", "employee"),
        ("Which employee sold the most products?", "employee"),
        ("Which product sold best?", "product"),
        ("Is ghee selling at all?", "product"),
        ("What is running low on stock?", "stock"),
        ("How many Milk Powder are left?", "stock"),
        ("Hello, how much did we sell today?", "sales"),
        ("আজ কে সবচেয়ে ভালো বিক্রি করেছে?", "employee"),
        ("Is the quality good?", None),
        ("Who are you?", None),
        ("thanks, sales look great", None),
        ("Who is the president?", None),
    ])
    def test_domain(self, db_session, text, domain):
        _seed(db_session)
        assert assistant._question_domain(db_session, 1, text) == domain


class TestAttribution:
    DATA = [{"section": "employee_performance", "employees": [
        {"employee_id": 7, "name": "Rahim Uddin", "revenue": 41050.0,
         "orders": 80, "profit": 9000.0},
        {"employee_id": 8, "name": "Karim Ahmed", "revenue": 20300.0,
         "orders": 41, "profit": 4100.0}],
        "no_sales": ["Mim Rahman"]}]

    @pytest.mark.parametrize("text,ok", [
        ("Rahim made 41050.0 across 80 orders.", True),
        ("Karim made 41050.0 across 80 orders.", False),
        ("Rahim made 41050.0, while Karim made 20300.0.", True),
        ("Rahim made 20300.0, while Karim made 41050.0.", False),
        ("Rahim beat Karim with 41050.0.", True),
        ("Rahim and Karim made 41050.0 and 20300.0 respectively.", True),
        ("Karim needs a hand. He closed 80 orders.", False),
        ("রহিম নয়, Karim-এর আয় 41050.0।", False),
    ])
    def test_number_owner(self, text, ok):
        assert grounding.attribution_ok(text, self.DATA) is ok

    @pytest.mark.parametrize("text,ok", [
        ("Rahim leads your staff.", True),
        ("Karim leads your staff.", False),
        ("Your top seller is Karim.", False),
        ("Mim trails the team.", True),
        ("Rahim is trailing the team.", False),
        ("Karim is not your top seller.", True),
        ("The best move for Karim is a short chat.", True),
    ])
    def test_ranking_claims(self, text, ok):
        assert grounding.ranking_ok(text, self.DATA) is ok

    def test_ids_are_not_facts(self):
        assert not insights._check_text(
            "Rahim closed 7 deals.", {"results": self.DATA}, "bundle")

    def test_percent_needs_a_percentage(self):
        bundle = {"current_dto": {"sales": {
            "current": {"orders": 5}, "change_pct": {"revenue": 12.5}}}}
        assert insights._check_text("Up 12.5%.", bundle, "bundle")
        assert not insights._check_text("Up 5%.", bundle, "bundle")
        assert not insights._check_text("Revenue fell 12.5%.", bundle, "bundle")
        assert insights._check_text(
            "Revenue is 12.5% better, keep it up.", bundle, "bundle")


class TestTrueReplies:
    DATA = [{"section": "top_products",
             "range": {"start": "2026-09-14", "end": "2026-09-20"},
             "products": [{"name": "Milk Powder 500g", "revenue": 512000.0,
                           "units": 37, "profit": 9000.0, "margin_pct": 21.4}]}]

    @pytest.mark.parametrize("text", [
        "Milk Powder 500g sold 37 units.",
        "Over the last 7 days Milk Powder 500g sold 37 units.",
        "From 2026-09-14 to 2026-09-20 it sold 37 units.",
        "On Sep 14 things were calm; 37 units moved.",
        "Milk Powder made 5.12 lakh.",
        "Your top 3 products need no change.",
    ])
    def test_accepted(self, text):
        assert insights._check_text(text, {"results": self.DATA}, "bundle")

    @pytest.mark.parametrize("text", [
        "Milk Powder made 9.9 lakh.", "It sold 500 units.",
        "On 2026-10-30 it sold 37 units."])
    def test_rejected(self, text):
        assert not insights._check_text(text, {"results": self.DATA}, "bundle")


class Script:
    def __init__(self, *decisions):
        self.decisions, self.contexts = list(decisions), []

    def __call__(self, context, tools_summary, **kw):
        import copy
        self.contexts.append(copy.deepcopy(context))
        if not self.decisions:
            raise llm.ChatDecisionError("script exhausted")
        return self.decisions.pop(0)


def _final(text):
    return {"action": "final", "message": text}


@pytest.fixture()
def ask(db_session, monkeypatch):
    monkeypatch.setattr(llm, "is_configured", lambda: True)

    def run(question, *decisions, **kw):
        script = Script(*decisions)
        monkeypatch.setattr(llm, "chat_decide", script)
        out = assistant.handle_message(db_session, 1, question, **kw)
        assert out["meta"]["shipped_grounded"] is True
        return out, script
    return run


class TestTurn:
    def test_data_is_there_in_round_one(self, db_session, ask):
        _seed(db_session)
        out, script = ask("Who sold the most today?",
                          _final("Rahim leads with 500.0 — ask him to coach."))
        assert out["message"].startswith("Rahim leads with 500.0")
        assert out["meta"]["rounds_used"] == 1
        assert out["meta"]["prefetched"] is True
        seen = script.contexts[0]["tool_results"][0]["result"]
        assert "employee_id" not in str(seen) and "photo" not in str(seen)

    def test_repeated_tool_call_is_not_paid_twice(self, db_session, ask):
        _seed(db_session)
        iso = TODAY.isoformat()
        out, _ = ask("Who sold the most today?",
                     {"action": "tool", "tool": "get_employee_performance",
                      "args": {"start": iso, "end": iso}},
                     _final("Rahim leads with 500.0."))
        assert len(out["tool_calls"]) == 1

    def test_period_named_by_the_owner_beats_the_models_dates(
            self, db_session, ask):
        _seed(db_session, days_ago=1)
        out, _ = ask("How were sales yesterday?",
                     {"action": "tool", "tool": "get_sales_metrics",
                      "args": {"start": "2023-01-01", "end": "2023-01-07"}},
                     _final("You took 700.0 yesterday."))
        day = (TODAY - timedelta(days=1)).isoformat()
        assert {c["args"]["start"] for c in out["tool_calls"]} == {day}

    def test_provider_down_still_answers_the_right_period(self, db_session, ask):
        _seed(db_session, days_ago=1)
        out, _ = ask("How were sales yesterday?")
        assert out["message"] == ("Your store took 700.0 in revenue across 4 "
                                  "orders (profit 280.0) yesterday.")

    def test_wrong_person_is_corrected_then_replaced(self, db_session, ask):
        _seed(db_session)
        out, script = ask("Who sold the most today?",
                          _final("Karim leads with 500.0 today."),
                          _final("Karim is your star with 500.0."))
        assert out["meta"]["attribution_retried"] is True
        assert "WRONG person" in str(script.contexts[1]["tool_results"])
        assert out["message"].startswith("Rahim Uddin leads your staff with 500.0")

    def test_zero_sales_staff_are_not_hidden(self, db_session, ask):
        _seed(db_session)
        out, _ = ask("Who is my worst employee today?")
        assert "No sales at all from Mim Rahman" in out["message"]
        assert "Karim" not in out["message"]

    def test_worst_product_includes_unsold(self, db_session, ask):
        _seed(db_session)
        out, _ = ask("What is my worst selling product today?")
        assert "Ghee 500g" in out["message"]
        assert "top product" not in out["message"]

    def test_stock_comes_from_the_shelf(self, db_session, ask):
        _seed(db_session)
        out, _ = ask("What is running low on stock?")
        assert out["tool_calls"][0] == {"tool": "get_stock_levels", "args": {}}
        assert out["message"] == "Restock these first: Milk Powder 500g (3)."

    def test_greeting_plus_question_keeps_its_answer(self, db_session, ask):
        _seed(db_session)
        out, _ = ask("Hello, how much did we sell today?",
                     _final("You took 700.0 today so far."))
        assert out["message"] == "You took 700.0 today so far."

    def test_greeting_fetches_nothing(self, db_session, ask):
        _seed(db_session)
        out, _ = ask("how are you", _final("Doing great, all 3 of me!"),
                     _final("Great, ready when you are."))
        assert out["tool_calls"] == []
        assert out["message"] == "Great, ready when you are."

    def test_customers_and_predictions_need_no_model(self, db_session, ask):
        _seed(db_session)
        for question, expected in (
                ("Who is my best customer?", assistant.CUSTOMER_REDIRECT),
                ("How much will we sell next month?",
                 assistant.PREDICTION_REDIRECT)):
            out, script = ask(question)
            assert out["message"] == expected and script.contexts == []

    def test_follow_up_inherits_subject(self, db_session, ask):
        _seed(db_session, days_ago=1)
        ask("Who sold the most today?")
        out, _ = ask("and yesterday?")
        assert out["tool_calls"][0]["tool"] == "get_employee_performance"
        assert "Rahim Uddin leads" in out["message"]

    def test_bangla_question_gets_bangla_template(self, db_session, ask):
        _seed(db_session)
        out, _ = ask("আজ বিক্রি কেমন হয়েছে?")
        assert "700.0" in out["message"] and "অর্ডার" in out["message"]

    def test_fixed_lines_do_not_reenter_the_prompt(self, db_session, ask):
        _seed(db_session)
        assistant.persist_turn(db_session, 1, "assistant",
                               assistant.NARRATION_FALLBACK)
        _, script = ask("how are you", _final("Great!"))
        assert assistant.NARRATION_FALLBACK not in str(script.contexts[0])

    def test_time_budget_ends_the_turn_with_an_answer(self, db_session, ask,
                                                      monkeypatch):
        _seed(db_session)
        monkeypatch.setattr(llm, "budget_seconds", lambda: 0.0)
        out, script = ask("How are sales today?", _final("999.0 today!"),
                          _final("888.0 today!"))
        assert len(script.contexts) == 1
        assert out["message"].startswith("Your store took 700.0")


class TestAnswerFromData:
    def test_seeded_conversation_quotes_the_store(self, db_session):
        _seed(db_session)
        msg, calls = assistant.answer_from_data(
            db_session, 1, "Who is selling the most this week?")
        assert "Rahim Uddin leads" in msg
        assert [c["tool"] for c in calls] == ["get_employee_performance"]
        msg, _ = assistant.answer_from_data(
            db_session, 1, "Is Ghee 500g selling at all?")
        assert msg.startswith("Ghee 500g has not sold at all over the past month")


class TestLlmBudget:
    class Client:
        attempt_timeout_cap, min_attempt_timeout = 5.0, 0.0
        last_error, retry_after_s, fatal = "nope", None, False

        def __init__(self, *replies, **attrs):
            self.replies, self.calls = list(replies), 0
            self.__dict__.update(attrs)

        def generate_json(self, prompt, schema, *, timeout_s, **kw):
            self.calls += 1
            return self.replies.pop(0) if self.replies else None

    def test_fatal_error_is_not_retried(self):
        client = self.Client(fatal=True)
        with pytest.raises(llm.ChatDecisionError):
            llm.chat_decide({}, "", client=client)
        with pytest.raises(llm.LlmBudgetExceeded):
            llm.generate_json("p", {}, client=client)
        assert client.calls == 2

    def test_rate_limit_is_left_to_the_loop(self):
        client = self.Client(retry_after_s=3.0)
        with pytest.raises(llm.ChatDecisionError) as err:
            llm.chat_decide({}, "", client=client)
        assert client.calls == 1 and err.value.rate_limit_wait_s == 3.0

    def test_invalid_answer_is_asked_again_without_sleeping(self, monkeypatch):
        monkeypatch.setattr(llm.time, "sleep",
                            lambda s: pytest.fail("slept after a delivered answer"))
        client = self.Client({"action": "dance"},
                             {"action": "final", "message": "hi"})
        assert llm.chat_decide({}, "", client=client)["message"] == "hi"

    def test_spent_deadline_makes_no_call(self):
        client = self.Client()
        with pytest.raises(llm.ChatDecisionError):
            llm.chat_decide({}, "", client=client, deadline=time.monotonic() - 1)
        assert client.calls == 0
