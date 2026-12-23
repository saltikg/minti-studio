import json

import pytest

from app.video_shorts.services import niche_short_ideas


def test_validate_generated_idea_enforces_shape_and_original_wording():
    payload = {
        "why_it_worked": "It opens with a sharp question, builds tension through three clear steps, and closes with a practical takeaway.",
        "format": "Tip",
        "your_version": {
            "title": "A safer question to ask",
            "first_line": "What changes when you pause first?",
            "beats": ["Name the common assumption", "Show the hidden tradeoff", "Offer one next step"],
            "ideal_length": "35–45 seconds",
        },
    }
    result = niche_short_ideas._validate_generated_idea(
        payload, "This transcript uses completely different language throughout the source video."
    )
    assert result["format_tag"] == "Tip"
    assert len(result["beats"]) == 3
    assert result["ideal_length"] == "35–45 seconds"

    payload["your_version"]["first_line"] = "one two three four five six seven"
    with pytest.raises(niche_short_ideas.NicheShortIdeasError, match="copied"):
        niche_short_ideas._validate_generated_idea(
            payload, "zero one two three four five six seven eight"
        )


def test_validate_generated_idea_enforces_customer_text_limits():
    payload = {
        "why_it_worked": " ".join(f"word{index}" for index in range(21)),
        "format": "Tip",
        "your_version": {
            "title": "Short useful title",
            "first_line": "A fresh opening line",
            "beats": ["First point", "Second point", "Third point"],
            "ideal_length": "30–40 seconds",
        },
    }
    with pytest.raises(niche_short_ideas.NicheShortIdeasError, match="1–20 words"):
        niche_short_ideas._validate_generated_idea(payload, "unrelated transcript")

    payload["why_it_worked"] = "A concise hook and structure make the useful message easy to follow."
    payload["your_version"]["title"] = "one two three four five six seven eight nine"
    with pytest.raises(niche_short_ideas.NicheShortIdeasError, match="at most 8 words"):
        niche_short_ideas._validate_generated_idea(payload, "unrelated transcript")

    payload["your_version"]["title"] = "Short useful title"
    payload["your_version"]["beats"][0] = "one two three four five six seven eight nine ten eleven twelve thirteen"
    with pytest.raises(niche_short_ideas.NicheShortIdeasError, match="at most 12 words"):
        niche_short_ideas._validate_generated_idea(payload, "unrelated transcript")


def test_clip_beats_get_explicit_source_segment_markers_within_limit():
    beats = niche_short_ideas._mark_clip_source_segments([
        "Duanın faydasını ve günlük uygulamasını açıklayan konuşmayı bul",
        "Mevcut kayıttaki kapanış çağrısını seç",
    ], "tr")

    assert all(beat.startswith("Sohbet kesiti:") for beat in beats)
    assert all(len(niche_short_ideas._words(beat)) <= 12 for beat in beats)


def test_generate_idea_uses_one_gpt_41_call_and_niche_language():
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            content = json.dumps({
                "why_it_worked": "The direct hook creates curiosity, then a compact progression delivers a useful payoff without detours.",
                "format": "Story",
                "topic_check": {"same_topic": True, "fits_niche": True, "reason": "Same dua teaching"},
                "your_version": {
                    "title": "Sabırla gelen beklenmedik cevap",
                    "first_line": "Cevabın geciktiğini düşündüğünüz oldu mu?",
                    "beats": ["Bekleyişi anlatan sohbet kesiti", "Yanlış beklentiyi açıklayan kayıt bölümü", "Dersi bağlayan konuşma kesiti"],
                    "ideal_length": "roughly a minute",
                },
            }, ensure_ascii=False)
            message = type("Message", (), {"content": content})()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 200, "completion_tokens": 100})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = niche_short_ideas._generate_idea(
        {"title": "Source", "duration_s": 58, "outlier_ratio": 12.4},
        {"transcript": "Kaynak metin burada tamamen farklı ifadelerle devam ediyor."},
        {"language": "tr", "description": "Religious talks", "core_topics": ["dua"]},
        {"channel_name": "Hoca", "channel_description": "Sohbet clips", "recent_short_titles": ["Dua"], "is_clip_channel": True},
        client,
    )

    assert len(calls) == 1
    assert calls[0]["model"] == "gpt-4.1"
    request = json.loads(calls[0]["messages"][1]["content"])
    assert request["niche"]["language"] == "tr"
    assert request["brand"]["channel_name"] == "Hoca"
    assert result["format_tag"] == "Story"
    assert result["ideal_length"] == "48–68 seconds"
    assert result["llm_cost_usd"] == pytest.approx(0.0012)


def test_health_idea_requires_editorial_beats_not_clinical_instructions():
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            content = json.dumps({
                "why_it_worked": "A specific misconception hook makes the physician's explanation immediately relevant and easy to follow.",
                "format": "Tip",
                "topic_check": {
                    "same_topic": True,
                    "fits_niche": True,
                    "sensitive_safe_structure": True,
                    "reason": "Same HRT misconception",
                },
                "your_version": {
                    "title": "The HRT mistake I see most",
                    "first_line": "This HRT assumption deserves a closer look.",
                    "beats": [
                        "Name the common HRT misconception",
                        "Explain the nuance in your words",
                        "Say when to talk to a doctor",
                    ],
                    "ideal_length": "35–50 seconds",
                },
            })
            message = type("Message", (), {"content": content})()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 100, "completion_tokens": 50})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = niche_short_ideas._generate_idea(
        {"title": "The biggest HRT misconception", "duration_s": 42, "outlier_ratio": 8.1},
        {"transcript": "A physician explains a common misconception using different source wording."},
        {"slug": "test-niche", "language": "en", "description": "A sensitive education niche", "core_topics": ["topic"], "sensitive_domain": "health"},
        {"channel_name": "Shelley", "channel_description": "Physician explaining hormones", "recent_short_titles": []},
        client,
    )

    request = json.loads(calls[0]["messages"][1]["content"])
    assert request["niche"]["sensitive_domain"] == "health"
    assert "Never give clinical instructions" in calls[0]["messages"][0]["content"]
    assert result["beats"][2] == "Say when to talk to a doctor"


def test_generate_idea_regenerates_once_when_topic_check_fails():
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            same_topic = len(calls) == 2
            content = json.dumps({
                "why_it_worked": "The specific promise creates curiosity and the short progression turns it into an immediately usable practice.",
                "format": "Tip",
                "topic_check": {
                    "same_topic": same_topic,
                    "fits_niche": same_topic,
                    "reason": "Same dua practice" if same_topic else "Drifted to a generic habit",
                },
                "your_version": {
                    "title": "Kaderi güzelleştiren dua",
                    "first_line": "Her gün okuyabileceğiniz bu duayı biliyor musunuz?",
                    "beats": ["Duanın faydasını açıkla", "Nasıl okunacağını söyle", "Düzenli okumaya davet et"],
                    "ideal_length": "35–50 saniye",
                },
            }, ensure_ascii=False)
            message = type("Message", (), {"content": content})()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 100, "completion_tokens": 50})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = niche_short_ideas._generate_idea(
        {"title": "Kaderi güzelleştiren dua", "duration_s": 42, "outlier_ratio": 8.1},
        {"transcript": "Kaynak dua metni burada farklı kelimelerle uzun biçimde anlatılıyor."},
        {"language": "tr", "description": "Dini sohbetler", "core_topics": ["dua", "zikir"]},
        {"channel_name": "Hoca", "channel_description": "Sohbet kesitleri", "recent_short_titles": ["Duanın gücü"]},
        client,
    )

    assert len(calls) == 2
    assert "Regenerate once" in calls[1]["messages"][-1]["content"]
    assert result["regeneration_count"] == 1
    assert result["llm_cost_usd"] == pytest.approx(0.0012)


def test_generate_idea_regenerates_once_when_output_validation_fails():
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            content = json.dumps({
                "why_it_worked": (
                    "Güçlü bir açılış izleyicinin dikkatini hemen çekiyor."
                    if len(calls) == 1 else
                    "A specific promise creates curiosity, followed by a practical sequence and a concise call to action."
                ),
                "format": "Tip",
                "topic_check": {"same_topic": True, "fits_niche": True, "reason": "Same teaching"},
                "your_version": {
                    "title": "Duanın günlük hayattaki yeri",
                    "first_line": "Bu duayı hangi niyetle okuyorsunuz?",
                    "beats": ["Faydasını açıkla", "Uygulamayı anlat", "Okumaya davet et"],
                    "ideal_length": "35–50 saniye",
                },
            }, ensure_ascii=False)
            message = type("Message", (), {"content": content})()
            choice = type("Choice", (), {"message": message})()
            usage = type("Usage", (), {"prompt_tokens": 100, "completion_tokens": 50})()
            return type("Response", (), {"choices": [choice], "usage": usage})()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    result = niche_short_ideas._generate_idea(
        {"title": "Duanın faydası", "duration_s": 42, "outlier_ratio": 8.1},
        {"transcript": "Kaynak dua metni burada farklı kelimelerle uzun biçimde anlatılıyor."},
        {"language": "tr", "description": "Dini sohbetler", "core_topics": ["dua"]},
        {"channel_name": "Hoca", "channel_description": "Sohbet kesitleri", "recent_short_titles": []},
        client,
    )

    assert len(calls) == 2
    assert "why_it_worked must be English" in calls[1]["messages"][-1]["content"]
    assert result["regeneration_count"] == 1


def test_non_english_niche_still_requires_english_analysis():
    payload = {
        "why_it_worked": "Güçlü bir açılış ile izleyicinin ilgisini hemen çekti.",
        "format": "Tip",
        "your_version": {
            "title": "Yeni bir başlık", "first_line": "İlk cümle burada",
            "beats": ["Birinci adım", "İkinci adım", "Son adım"],
            "ideal_length": "40",
        },
    }
    with pytest.raises(niche_short_ideas.NicheShortIdeasError, match="must be English"):
        niche_short_ideas._validate_generated_idea(
            payload, "Tamamen farklı kaynak metni", niche_language="tr"
        )


def test_customer_loader_never_selects_transcript(monkeypatch):
    queries = []

    class Result:
        description = [(name,) for name in (
            "source_video_id", "source_channel_title", "source_title", "source_views",
            "source_ratio", "source_url", "source_duration_s", "selected_rank",
            "why_it_worked", "idea_title", "first_line", "beats_json", "ideal_length", "format_tag",
        )]

        def __init__(self, rows):
            self.rows = rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

        def fetchall(self):
            return self.rows

    class Connection:
        def execute(self, sql, params=None):
            queries.append(sql)
            if "MAX(as_of)" in sql:
                return Result([("2026-11-28",)])
            return Result([("vid", "Channel", "Source", 1000, 5.0, "url", 42, 1,
                            "Why", "Idea", "Hook", '["a","b","c"]', "35–45 seconds", "Tip")])

    monkeypatch.setattr(niche_short_ideas, "table_columns", lambda *_args: {"source_video_id"})
    _as_of, rows = niche_short_ideas.load_niche_short_ideas(Connection(), 1, "brand-1")

    assert rows[0]["beats"] == ["a", "b", "c"]
    assert all("transcript" not in query.casefold() for query in queries)


def test_transcription_rotates_proxy_session_before_whisper(monkeypatch, tmp_path):
    audio = tmp_path / "source.m4a"
    audio.write_bytes(b"audio")
    attempts = []

    def download(_url, _video_id):
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError("temporary bot check")
        return audio, True, False

    monkeypatch.setattr("app.video_shorts.worker._download_youtube_audio_with_proxy", download)
    monkeypatch.setattr(
        "app.video_shorts.services.transcript_service._transcribe_with_whisper",
        lambda *_args, **_kwargs: ("Original transcript", [{"lang": "en"}]),
    )

    result = niche_short_ideas._transcribe_source("video-1", 60, "en")

    assert len(attempts) == 3
    assert result["transcript"] == "Original transcript"
    assert result["whisper_cost_usd"] == pytest.approx(0.006)


def test_source_rows_use_only_three_real_standouts(monkeypatch):
    pool = [
        {"youtube_channel_id": f"channel-{index}", "title": f"Channel {index}"}
        for index in range(1, 6)
    ]
    rows = [
        {
            "video_id": f"video-{index}",
            "youtube_channel_id": f"channel-{index}",
            "selection_label": "" if index <= 4 else "Top Shorts this week",
        }
        for index in range(1, 6)
    ]

    class Connection:
        def close(self):
            pass

    monkeypatch.setattr(niche_short_ideas, "_current_pool", lambda _slug: ({"id": 7}, pool))
    monkeypatch.setattr(niche_short_ideas, "get_db_readonly", Connection)
    monkeypatch.setattr(
        niche_short_ideas, "load_latest_niche_outliers", lambda *_args, **_kwargs: ("2026-12-07", rows)
    )
    monkeypatch.setattr(niche_short_ideas, "niche_views_floor", lambda _niche: 1000)
    monkeypatch.setattr(niche_short_ideas, "customer_visible_outlier_rows", lambda value, **_kwargs: value)

    _niche, _as_of, selected = niche_short_ideas._source_rows("test")

    assert [row["video_id"] for row in selected] == ["video-1", "video-2", "video-3"]
    assert [row["source_channel_title"] for row in selected] == ["Channel 1", "Channel 2", "Channel 3"]


def test_enqueue_hash_changes_with_standout_set_not_trigger_key(monkeypatch):
    captured = []

    class Result:
        def fetchone(self):
            return ("owner-1",)

    class Connection:
        def execute(self, *_args, **_kwargs):
            return Result()

        def close(self):
            pass

    monkeypatch.setattr(niche_short_ideas, "get_db_readonly", Connection)
    sources = [{"video_id": "b"}, {"video_id": "a"}]
    monkeypatch.setattr(
        niche_short_ideas, "_source_rows", lambda _slug: ({"id": 7}, "2026-12-07", sources)
    )
    monkeypatch.setattr(
        niche_short_ideas, "_idea_definition", lambda niche: {**niche, "identity_version": 4}
    )

    def enqueue(**kwargs):
        captured.append(kwargs)
        return {"kind": "queued"}

    monkeypatch.setattr("app.video_shorts.services.render_jobs.enqueue_worker_job", enqueue)

    niche_short_ideas.enqueue_niche_short_ideas("test", run_key="weekly")
    niche_short_ideas.enqueue_niche_short_ideas("test", run_key="daily")
    sources.append({"video_id": "c"})
    niche_short_ideas.enqueue_niche_short_ideas("test", run_key="daily-2")

    assert captured[0]["input_hash"] == captured[1]["input_hash"]
    assert captured[2]["input_hash"] != captured[1]["input_hash"]
    assert captured[0]["payload"]["standout_source_ids"] == ["a", "b"]
    assert captured[0]["payload"]["identity_version"] == 4


def test_compute_ideas_keeps_success_when_another_source_fails(monkeypatch):
    sources = [
        {"video_id": "bad", "title": "Bad", "source_channel_title": "One",
         "youtube_channel_id": "c1", "duration_s": 30, "views": 1000, "outlier_ratio": 5},
        {"video_id": "good", "title": "Good", "source_channel_title": "Two",
         "youtube_channel_id": "c2", "duration_s": 30, "views": 2000, "outlier_ratio": 4},
    ]
    attempts = []

    class Connection:
        backend_name = "postgres"

        def execute(self, *_args, **_kwargs):
            return None

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(
        niche_short_ideas, "_source_rows", lambda _slug: ({"id": 7, "language": "en"}, "2026-12-07", sources)
    )
    monkeypatch.setattr(
        niche_short_ideas, "_idea_definition",
        lambda niche: {**niche, "identity_version": 5, "description": "Midlife", "core_topics": ["HRT"]},
    )
    monkeypatch.setattr(
        niche_short_ideas, "_brand_profiles",
        lambda _niche_id: [{"brand_id": "brand", "brand_name": "Brand"}],
    )
    monkeypatch.setattr(niche_short_ideas, "get_db_readonly", Connection)
    monkeypatch.setattr(niche_short_ideas, "get_db", Connection)
    monkeypatch.setattr(niche_short_ideas, "table_columns", lambda *_args: {"id"})
    monkeypatch.setattr(
        niche_short_ideas, "_cached_transcript", lambda _video_id: {"transcript": "source"}
    )
    monkeypatch.setattr(
        niche_short_ideas, "_persist_attempts", lambda _niche, _as_of, rows: attempts.extend(rows)
    )

    def generate(source, *_args, **_kwargs):
        if source["video_id"] == "bad":
            raise niche_short_ideas.NicheShortIdeaValidationError(
                "off topic", flags={"fits_niche": False}, input_tokens=10, output_tokens=2,
            )
        return {
            "why_it_worked": "Clear hook", "idea_title": "Useful idea", "first_line": "Start here",
            "beats": ["One", "Two", "Three"], "ideal_length": "30–40 seconds",
            "format_tag": "Tip", "regeneration_count": 0, "llm_input_tokens": 20,
            "llm_output_tokens": 5, "llm_cost_usd": .001,
            "validation_flags": {"fits_niche": True},
        }

    monkeypatch.setattr(niche_short_ideas, "_generate_idea", generate)

    result = niche_short_ideas.compute_niche_short_ideas("test", client=object())

    assert result["idea_count"] == 1
    assert result["failure_count"] == 1
    assert [item["status"] for item in attempts] == ["failed", "generated"]
    assert attempts[0]["validation_flags"] == {"fits_niche": False}
