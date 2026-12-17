"""Integration tests.

These run the real FastAPI app against an in-memory Redis (``fakeredis``),
with the real sessions, CSRF checks and rate limits. Calls out to Iris and
Canvas are mocked with ``respx`` or the fakes in ``iris_fakes.py``. They
catch what unit tests can't: a wrong URL, a missing CSRF token, a wrong key.
"""
