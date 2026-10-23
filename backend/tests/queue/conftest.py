import pytest


@pytest.fixture(autouse=True)
def _queue_tests_use_clean_test_db(clean_db):
    """Queue tests talk to the database through driftwatch.db directly (no `session`
    fixture), so make sure they always run against the cleaned test database."""
