from __future__ import annotations


UNAVAILABLE_GENERATION_STATUSES = (
    "pending",
    "queued",
    "processing",
    "rendering",
    "failed",
    "error",
    "hidden",
    "deleted",
    "cancelled",
    "canceled",
)


def ready_generated_short_predicate(
    generated_alias: str = "gv",
    asset_alias: str = "render_asset",
) -> str:
    """Return the shared DB rule for a playable generated Short."""
    unavailable = ", ".join(f"'{status}'" for status in UNAVAILABLE_GENERATION_STATUSES)
    return f"""
      NULLIF(trim(coalesce({generated_alias}.clip_filename, '')), '') IS NOT NULL
      AND NULLIF(trim(coalesce({generated_alias}.storage_file_key, '')), '') IS NOT NULL
      AND lower(coalesce({generated_alias}.generation_status, 'created')) NOT IN ({unavailable})
      AND lower(coalesce({asset_alias}.status, 'active')) = 'active'
      AND {asset_alias}.size_bytes > 0
    """
