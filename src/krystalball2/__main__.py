from __future__ import annotations

# --- Compatibility shim (must run early) ---
# Some legacy code calls sqlalchemy.coalesce(...). SQLAlchemy exposes this via func.coalesce.
import sqlalchemy as sqlalchemy
from sqlalchemy import func as _sa_func

if not hasattr(sqlalchemy, "coalesce"):
    sqlalchemy.coalesce = _sa_func.coalesce
# --- end shim ---

from krystalball2.main import main

if __name__ == "__main__":
    main()
