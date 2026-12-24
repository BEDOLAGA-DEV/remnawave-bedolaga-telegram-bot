#!/usr/bin/env python
"""One-shot cleanup of request bodies already stored in admin_audit_log.

Before the audit log redacted bodies, every POST/PUT/PATCH/DELETE under
``require_permission`` stored its JSON body verbatim, including settings values
(provider keys, SMTP and panel passwords) that the settings API masks. This
script applies the same redaction as new rows get to the existing ones.

Usage:
    python -m scripts.redact_admin_audit_log            # dry run, writes nothing
    python -m scripts.redact_admin_audit_log --apply    # persist

The dry run prints only counts, never the stored values.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select

from app.database.database import AsyncSessionLocal
from app.database.models import AdminAuditLog
from app.services.audit_log_redaction import redact_audit_details


BATCH_SIZE = 500


async def redact_existing_rows(*, apply: bool) -> tuple[int, int]:
    """Return ``(scanned, changed)``; commit per batch when ``apply`` is set."""
    scanned = 0
    changed = 0
    last_id = 0
    async with AsyncSessionLocal() as db:
        while True:
            rows = (
                (
                    await db.execute(
                        select(AdminAuditLog)
                        .where(AdminAuditLog.id > last_id, AdminAuditLog.details.is_not(None))
                        .order_by(AdminAuditLog.id)
                        .limit(BATCH_SIZE)
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                break
            for row in rows:
                scanned += 1
                last_id = row.id
                cleaned = redact_audit_details(row.details, request_path=row.request_path)
                if cleaned != row.details:
                    changed += 1
                    if apply:
                        row.details = cleaned
            if apply:
                await db.commit()
    return scanned, changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--apply', action='store_true', help='persist the redaction (default: dry run)')
    args = parser.parse_args(argv)
    scanned, changed = asyncio.run(redact_existing_rows(apply=args.apply))
    mode = 'applied' if args.apply else 'dry run'
    print(f'admin_audit_log redaction ({mode}): scanned={scanned} rows_with_secrets={changed}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
