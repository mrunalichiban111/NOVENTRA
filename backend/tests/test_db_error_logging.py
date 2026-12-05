"""Database errors must not leak bound values (e.g. a waitlist email) into messages or logs."""

import logging

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from app import database
from app.models import WaitlistSignup

SECRET = "private.person@example.com"


def _fail_insert(url: str, **options):  # noqa: ANN003, ANN202
    eng = create_engine(url, **options)
    try:
        with eng.begin() as conn:
            # business_id does not exist -> foreign-key violation carrying the email parameter
            conn.execute(
                WaitlistSignup.__table__.insert().values(
                    business_id="00000000-0000-0000-0000-000000000001", email=SECRET
                )
            )
    except DBAPIError as exc:
        return exc
    finally:
        eng.dispose()
    raise AssertionError("expected a database error")


def test_app_engine_hides_parameters() -> None:
    assert database.ENGINE_OPTIONS["hide_parameters"] is True
    assert database.engine.hide_parameters is True


def test_error_text_and_logs_do_not_contain_the_email(db_url, engine, caplog) -> None:  # noqa: ANN001
    with caplog.at_level(logging.DEBUG):
        exc = _fail_insert(db_url, **database.ENGINE_OPTIONS)
        logging.getLogger("app").exception("db failure", exc_info=exc)
    assert SECRET not in str(exc) and SECRET not in caplog.text
    # (the exception object still carries .params in memory; it is just never rendered)


def test_control_unhidden_engine_would_leak(db_url, engine) -> None:  # noqa: ANN001
    """Proves the test above is meaningful: without the option the email is in the message."""
    with pytest.raises(AssertionError):
        assert SECRET not in str(_fail_insert(db_url))
