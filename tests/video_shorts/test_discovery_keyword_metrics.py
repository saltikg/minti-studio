import duckdb

from app.video_shorts.services.discovery_keyword_metrics import load_discovery_keyword_metrics


def test_keyword_metrics_use_latest_run_and_last_ten_per_group():
    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE keyword_queue (id BIGINT, keyword VARCHAR, keyword_group VARCHAR)")
    conn.execute(
        """CREATE TABLE discovery_run_keyword_stats (
            id BIGINT, keyword_queue_id BIGINT, keyword VARCHAR, unique_results INTEGER,
            raw_results INTEGER, new_candidates INTEGER, icp_fit INTEGER, run_started_at TIMESTAMP
        )"""
    )
    for index in range(1, 12):
        conn.execute("INSERT INTO keyword_queue VALUES (?, ?, 'functional_integrative')", [index, f"keyword {index}"])
        conn.execute(
            "INSERT INTO discovery_run_keyword_stats VALUES (?, ?, ?, 20, 40, ?, ?, ?)",
            [index, index, f"keyword {index}", index % 3, index % 2, f"2026-12-{index:02d} 12:00:00"],
        )
    conn.execute(
        "INSERT INTO discovery_run_keyword_stats VALUES (99, 11, 'keyword 11', 10, 40, 5, 3, '2026-12-12 12:00:00')"
    )

    metrics, summaries = load_discovery_keyword_metrics(conn)

    assert metrics[11] == {"unique_results": 10, "new_channels": 5, "new_rate": 50.0, "icp_new": 3}
    summary = summaries[0]
    assert summary["keyword_group"] == "functional_integrative"
    assert summary["sample_size"] == 10
    assert summary["saturated"] is False
