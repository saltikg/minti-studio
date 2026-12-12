#!/usr/bin/env python3
"""Add keyword groups and load the first manual discovery niche sprint."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from app import create_app
from app.video_shorts.services.db import get_db, table_columns


QUEUED_GROUPS = {
    "functional_integrative": [
        "mind body syndrome",
        "pain neuroscience education",
        "TMS tension myositis syndrome",
        "somatic tracking",
        "chronic back pain brain",
        "fibromyalgia doctor explains",
    ],
    "dental": [
        "orthodontics resident",
        "dentist answers questions",
        "tooth sensitivity dentist",
        "root canal explained dentist",
        "kids orthodontics when to start",
        "teeth grinding dentist",
    ],
    "physical_therapy": [
        "doctor of physical therapy",
        "low back pain exercises physio",
        "rotator cuff physio",
        "plantar fasciitis physical therapist",
        "hip pain physical therapy",
        "vertigo physical therapist",
        "posture physical therapist",
    ],
    "mental_health": [
        "mental health doctor tips",
        "emotional regulation psychologist",
        "CBT therapist explains",
        "therapist explains attachment",
        "burnout psychologist",
        "psychiatric medication explained",
        "OCD therapist explains",
    ],
    "cardiology": [
        "preventive cardiologist",
        "heart disease prevention doctor",
        "statins explained doctor",
        "AFib explained cardiologist",
        "cholesterol cardiologist",
    ],
    "metabolic_endocrine": [
        "PCOS doctor explains",
        "obesity medicine doctor",
        "metabolic health physician",
        "prediabetes doctor",
        "type 2 diabetes doctor",
        "ozempic doctor explains",
    ],
    "gastro": [
        "gut brain connection doctor",
        "celiac disease doctor",
        "colonoscopy doctor explains",
        "bloating doctor explains",
        "microbiome doctor explains",
        "acid reflux doctor",
        "SIBO doctor",
    ],
    "urology": ["prostate doctor explains"],
}

SPRINT1_KEYWORDS = [
    "functional medicine doctor explains",
    "functional medicine doctor gut health",
    "functional medicine doctor thyroid",
    "functional medicine doctor hormones",
    "functional medicine doctor autoimmune",
    "functional medicine doctor inflammation",
    "functional medicine doctor fatigue",
    "functional medicine doctor blood work",
    "functional medicine doctor supplements",
    "functional medicine doctor anxiety",
    "functional medicine doctor weight loss",
    "functional medicine doctor insulin resistance",
    "functional medicine doctor menopause",
    "functional medicine doctor skin",
    "functional medicine doctor brain fog",
    "functional medicine doctor histamine",
    "functional medicine doctor mold toxicity",
    "functional medicine doctor leaky gut",
    "functional medicine doctor SIBO",
    "functional medicine doctor detox",
    "functional medicine practitioner explains",
    "functional medicine practitioner gut health",
    "functional medicine practitioner hormones",
    "integrative medicine doctor explains",
    "integrative medicine doctor inflammation",
    "integrative medicine doctor longevity",
    "integrative medicine doctor sleep",
    "integrative medicine doctor anxiety",
    "integrative doctor autoimmune",
    "integrative psychiatrist explains",
    "integrative cardiologist",
    "integrative gastroenterologist",
    "naturopathic doctor explains",
    "naturopathic doctor hormones",
    "naturopathic doctor gut health",
    "naturopathic doctor thyroid",
    "naturopathic doctor PCOS",
    "holistic doctor explains",
    "holistic doctor gut health",
    "root cause medicine doctor",
    "lifestyle medicine doctor",
    "lifestyle medicine physician explains",
    "longevity doctor explains",
    "preventive medicine doctor",
    "osteopathic doctor explains",
    "doctor explains lab results",
    "doctor explains vitamin D",
    "doctor explains magnesium",
    "doctor explains gut microbiome",
    "doctor explains chronic inflammation",
    "doctor explains Hashimoto's",
    "doctor explains metabolic health",
    "doctor explains hormone testing",
    "mind body doctor explains",
    "mind body medicine doctor",
    "chronic illness doctor explains",
    "functional medicine doctor podcast",
    "integrative medicine podcast doctor",
    "naturopathic doctor podcast",
    "functional medicine doctor Q&A",
]


def _normalized(value: object) -> str:
    return str(value or "").strip().casefold()


def _tag_targets(conn) -> dict[str, tuple[int, str, str, int]]:
    requested = [_normalized(keyword) for values in QUEUED_GROUPS.values() for keyword in values]
    placeholders = ",".join("?" for _ in requested)
    rows = conn.execute(
        f"""
        SELECT id, keyword, status, source, COALESCE(priority, 0)
        FROM keyword_queue
        WHERE lower(trim(keyword)) IN ({placeholders})
        ORDER BY id
        """,
        requested,
    ).fetchall()
    matches: dict[str, tuple[int, str, str, int]] = {}
    duplicates: list[str] = []
    for row in rows:
        key = _normalized(row[1])
        if key in matches:
            duplicates.append(str(row[1]))
        matches[key] = (int(row[0]), str(row[2] or ""), str(row[3] or ""), int(row[4] or 0))
    missing = [keyword for keyword in requested if keyword not in matches]
    ineligible = [
        keyword
        for keyword, (_row_id, status, source, _priority) in matches.items()
        if status != "queued" or source != "manual"
    ]
    if missing or duplicates or ineligible or len(matches) != 45:
        raise RuntimeError(
            json.dumps(
                {
                    "error": "queued_manual_tag_set_mismatch",
                    "expected": 45,
                    "matched": len(matches),
                    "missing": missing,
                    "duplicates": duplicates,
                    "not_queued_manual": ineligible,
                },
                ensure_ascii=False,
            )
        )
    return matches


def _report(conn, *, schema_added: list[str], tagged: int, inserted: int, skipped: list[str], applied: bool) -> dict[str, object]:
    group_rows = conn.execute(
        """
        SELECT COALESCE(keyword_group, '(ungrouped)'), COUNT(*)
        FROM keyword_queue
        WHERE status = 'queued'
        GROUP BY keyword_group
        ORDER BY COALESCE(keyword_group, '(ungrouped)')
        """
    ).fetchall()
    first_rows = conn.execute(
        """
        SELECT keyword, keyword_group, priority
        FROM keyword_queue
        WHERE status = 'queued' AND source = 'manual'
        ORDER BY priority DESC, created_at ASC, id ASC
        LIMIT 10
        """
    ).fetchall()
    searched_grouped = int(
        conn.execute(
            "SELECT COUNT(*) FROM keyword_queue WHERE status='searched' AND keyword_group IS NOT NULL"
        ).fetchone()[0]
        or 0
    )
    return {
        "applied": applied,
        "schema_added": schema_added,
        "tagged_count": tagged,
        "inserted_count": inserted,
        "skipped_duplicates": skipped,
        "queue_totals_by_group": {str(row[0]): int(row[1]) for row in group_rows},
        "first_10_pick_order": [
            {"keyword": str(row[0]), "keyword_group": str(row[1] or ""), "priority": int(row[2] or 0)}
            for row in first_rows
        ],
        "searched_with_nonnull_group": searched_grouped,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if sum(len(values) for values in QUEUED_GROUPS.values()) != 45 or len(SPRINT1_KEYWORDS) != 60:
        raise RuntimeError("Keyword constants do not match the requested 45 + 60 rows.")

    app = create_app()
    with app.app_context():
        conn = get_db()
        try:
            matches = _tag_targets(conn)
            if not args.apply:
                conn.rollback()
                print(json.dumps({"applied": False, "tag_targets": len(matches), "sprint_rows": 60}, ensure_ascii=False))
                return 0

            schema_added: list[str] = []
            columns = table_columns(conn, "keyword_queue")
            if "keyword_group" not in columns:
                conn.execute("ALTER TABLE keyword_queue ADD COLUMN keyword_group TEXT NULL")
                schema_added.append("keyword_group")
            if "priority" not in columns:
                conn.execute("ALTER TABLE keyword_queue ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
                schema_added.append("priority")
            else:
                if int(conn.execute("SELECT COUNT(*) FROM keyword_queue WHERE priority IS NULL").fetchone()[0] or 0):
                    raise RuntimeError("Cannot enforce priority NOT NULL: existing null values found.")
                conn.execute("ALTER TABLE keyword_queue ALTER COLUMN priority SET DEFAULT 0")
                conn.execute("ALTER TABLE keyword_queue ALTER COLUMN priority SET NOT NULL")

            tagged = 0
            for group, keywords in QUEUED_GROUPS.items():
                priority = 10 if group == "functional_integrative" else 0
                for keyword in keywords:
                    row_id = matches[_normalized(keyword)][0]
                    result = conn.execute(
                        """
                        UPDATE keyword_queue
                        SET keyword_group = ?, priority = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                          AND (keyword_group IS DISTINCT FROM ? OR priority IS DISTINCT FROM ?)
                        """,
                        [group, priority, row_id, group, priority],
                    )
                    tagged += max(0, int(result.rowcount or 0))

            existing_rows = conn.execute("SELECT keyword FROM keyword_queue ORDER BY id").fetchall()
            existing = {_normalized(row[0]): str(row[0]) for row in existing_rows}
            skipped: list[str] = []
            inserted = 0
            base_created_at = datetime.now(timezone.utc).replace(tzinfo=None)
            for position, keyword in enumerate(SPRINT1_KEYWORDS):
                key = _normalized(keyword)
                if key in existing:
                    skipped.append(keyword)
                    continue
                conn.execute(
                    """
                    INSERT INTO keyword_queue (
                        keyword, source, status, keyword_group, priority, created_at, updated_at
                    ) VALUES (?, 'manual', 'queued', 'functional_integrative', 10, ?, CURRENT_TIMESTAMP)
                    """,
                    [keyword, base_created_at + timedelta(microseconds=position)],
                )
                existing[key] = keyword
                inserted += 1

            report = _report(
                conn,
                schema_added=schema_added,
                tagged=tagged,
                inserted=inserted,
                skipped=skipped,
                applied=True,
            )
            if report["searched_with_nonnull_group"] != 0:
                raise RuntimeError("Guard failed: an already-searched keyword has a non-null keyword_group.")
            first_groups = {item["keyword_group"] for item in report["first_10_pick_order"]}
            if first_groups != {"functional_integrative"}:
                raise RuntimeError("Guard failed: first 10 queued keywords are not functional_integrative.")
            conn.commit()
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
