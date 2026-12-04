"""A ``contexts`` row inserted with SQL, for migration tests (#3091).

Migration tests seed rows at older revisions, before columns the ORM model of
``Context`` has today exist (``store_turns`` and its siblings, f78). An ORM
insert names every mapped column; this one names only those passed.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text


def insert_context(db: Any, **values: Any) -> None:
    """INSERT INTO contexts with exactly ``values``' columns (a sync Session or Connection)."""
    columns = ", ".join(values)
    params = ", ".join(f":{name}" for name in values)
    db.execute(text(f"INSERT INTO contexts ({columns}) VALUES ({params})"), values)
