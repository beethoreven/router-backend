"""全知筆記 (all-know-note) backend, mounted at /all-know-note.

Settings come from ALL_KNOW_NOTE__* environment variables via the AppSettings passed to create_app.
Imports inside this package are relative (`from . import x`) or `apps.all_know_note.x`, never a bare
`db` / `config`: every project has packages with those names, and in one process the second
import would silently get the first project's module (tests/test_isolation.py checks this).
"""
