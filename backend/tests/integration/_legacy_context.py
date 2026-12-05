"""``contexts`` and ``workspaces`` rows inserted with SQL, for migration tests (#3091, #3114).

Migration tests seed rows at older revisions, before columns the ORM models
have today exist (``Context.store_turns`` and its siblings, f78;
``Workspace.eligible_on_grant``, f79). An ORM insert names every mapped column
with a Python default and returns every server default; these name only the
columns passed.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text


def insert_context(db: Any, **values: Any) -> None:
    """INSERT INTO contexts with exactly ``values``' columns (a sync Session or Connection)."""
    columns = ", ".join(values)
    params = ", ".join(f":{name}" for name in values)
    db.execute(text(f"INSERT INTO contexts ({columns}) VALUES ({params})"), values)


def insert_workspace(db: Any, **values: Any) -> None:
    """INSERT INTO workspaces with exactly ``values``' columns (a sync Session or Connection)."""
    columns = ", ".join(values)
    params = ", ".join(f":{name}" for name in values)
    db.execute(text(f"INSERT INTO workspaces ({columns}) VALUES ({params})"), values)
