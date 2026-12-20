"""``contexts``, ``workspaces`` and ``users`` rows inserted with SQL, for migration
tests (#3091, #3114, #3260).

Migration tests seed rows at older revisions, before columns the ORM models
have today exist (``Context.store_turns`` and its siblings, f78;
``Workspace.eligible_on_grant``, f79; ``User.daily_limit_resets_used``, f91).
An ORM insert names every mapped column with a Python default and returns every
server default; these name only the columns passed.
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


# NOT NULL ``users`` columns whose default lives on the ORM model only, not in
# the database: a SQL insert has to name them.
_USER_DEFAULTS: dict[str, Any] = {
    "timezone": "UTC",
    "locale": "en",
    "role": "user",
    "is_initial_admin": False,
}


def insert_user(db: Any, **values: Any) -> None:
    """INSERT INTO users with ``values``' columns plus the ORM-only defaults
    (a sync Session or Connection)."""
    row = {**_USER_DEFAULTS, **values}
    columns = ", ".join(row)
    params = ", ".join(f":{name}" for name in row)
    db.execute(text(f"INSERT INTO users ({columns}) VALUES ({params})"), row)
