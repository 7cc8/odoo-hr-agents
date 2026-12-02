"""Single source of truth for databases where mutation is permitted."""

from __future__ import annotations

from collections.abc import Set as AbstractSet

ALLOWED_TEST_DBS = frozenset({
    "odooprosys-hr19-main-37916265",
    "edu-training1555",
})

# Dedicated isolated development databases (Section 1.1 of Phase 7 Plan)
ALLOWED_DEV_DBS = frozenset({
    "odooprosys-hr19-dev",
})


def require_allowed_write_db(
    db: str | None,
    error_cls: type[Exception],
    *,
    allowed_dbs: AbstractSet[str] | None = None,
    message: str | None = None,
) -> str:
    """Validate an exact, non-empty authorized Odoo database name for mutation."""
    target = db.strip() if isinstance(db, str) else ""
    allowed = (ALLOWED_TEST_DBS | ALLOWED_DEV_DBS) if allowed_dbs is None else allowed_dbs
    if not target or target not in allowed:
        raise error_cls(
            message
            or f"حارس البيئة: قاعدة البيانات '{'' if db is None else db}' غير مصرح بها للكتابة."
        )
    return target