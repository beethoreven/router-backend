"""你在哪兒 (find-my-family) backend, mounted at /find-my-family.

Family members' phones report where they are; the family map and the 24-hour trails are read from
here. Settings come from FIND_MY_FAMILY__* environment variables via the AppSettings passed to
create_app. Imports inside this package are relative (`from . import x`), never a bare `db` /
`config` (tests/test_isolation.py checks this).
"""
