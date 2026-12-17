#!/usr/bin/env python3
"""Re-render frozen scheduled/held outreach emails without changing variant IDs."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from app import create_app
from app.video_shorts.services.db import get_db
from app.video_shorts.services.outreach_email_send import (
    ensure_outreach_scheduled_email_schema,
    materialize_scheduled_outreach_render,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    app = create_app()
    with app.app_context():
        conn = get_db()
        try:
            ensure_outreach_scheduled_email_schema(conn)
            rows = conn.execute(
                """
                SELECT id, status, COALESCE(sequence_number, CASE WHEN stage='first' THEN 1 ELSE 2 END),
                       COALESCE(subject_id, ''), COALESCE(variant_ids, '')
                FROM outreach_scheduled_emails
                WHERE status IN ('scheduled', 'held') AND sent_at IS NULL
                ORDER BY scheduled_at, id
                """
            ).fetchall()
            report = {
                "applied": args.apply,
                "count": len(rows),
                "by_status": dict(Counter(str(row[1]) for row in rows)),
                "by_sequence": dict(Counter(f"S{int(row[2])}" for row in rows)),
            }
            if args.apply:
                for row in rows:
                    before_ids = (str(row[3] or ""), str(row[4] or ""))
                    materialize_scheduled_outreach_render(conn, schedule_id=int(row[0]), force=True)
                    after = conn.execute(
                        "SELECT COALESCE(subject_id, ''), COALESCE(variant_ids, '') FROM outreach_scheduled_emails WHERE id=?",
                        [row[0]],
                    ).fetchone()
                    after_ids = (str(after[0] or ""), str(after[1] or ""))
                    if after_ids != before_ids:
                        raise RuntimeError(f"variant_ids_changed schedule_id={row[0]} before={before_ids} after={after_ids}")
                conn.commit()
            else:
                conn.rollback()
            print(json.dumps(report, indent=2, sort_keys=True))
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
