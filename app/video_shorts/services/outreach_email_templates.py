from __future__ import annotations

import html
import re
import secrets
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.video_shorts.services.trial_copy import trial_duration_text


OutreachLanguage = Literal["EN", "TR"]
OutreachStage = Literal["first", "followup"]
OutreachFollowupBucket = Literal[
    "hot_repeat",
    "watched_no_convert",
    "visited_once",
    "sent_no_visit",
    "scheduled",
]

S1_TEMPLATE_STANDARD = "standard"
S1_TEMPLATE_SHORTS_POSTER = "shorts_poster"
SHORTS_POSTER_SUBJECTS = {
    "SP1": "Keep your Shorts going, without the hours",
    "SP2": "{first_name}, more Shorts from the videos you already make",
    "SP3": "Your next Shorts, already edited",
}
SHORTS_POSTER_OPEN_BLOCKS = {
    "PO1": (
        "I saw you've been posting Shorts consistently — {shorts_15d} in the "
        "last two weeks. That's a lot of editing time."
    ),
    "PO2": (
        "You're already posting Shorts, so instead of pitching you on them, "
        "we made a few from one of your recent videos."
    ),
}
SHORTS_POSTER_PITCH_BLOCKS = {
    "PW1": (
        "Minti is a tool plus real editors. AI finds the best moments in your long "
        "videos; our editors finish each Short by hand — hook, captions, clean "
        "cuts, final review. You keep your pace, without spending your week editing."
    ),
    "PW2": (
        "Most creators who post Shorts regularly either spend hours editing or "
        "pay an editor. We do it for you every month, from the long videos you "
        "already make, and a real editor reviews every Short before it goes out."
    ),
}


@dataclass(frozen=True)
class OutreachEmailTemplate:
    key: str
    subject: str
    text: str


LONGFORM_NO_SHORTS_MIN_LONGFORM_60D = 2
LONGFORM_NO_SHORTS_MAX_SHORTS_15D = 0
LONGFORM_NO_SHORTS_SIGNAL_EN = (
    "I noticed you seem to publish long-form consistently, while Shorts don't look like a regular "
    "part of the rhythm yet. That's exactly the gap Minti is built to handle."
)

FIRST_OUTREACH_SUBJECTS = {
    "S1": "I turned your video into Shorts",
    "S2": "{first_name}, your Shorts are ready",
    "S3": 'Made some Shorts from "{video_title_short}"',
    "S4": "Edited Shorts from your video",
    "S5": "Shorts, without the editing hours",
}
FIRST_OUTREACH_OPEN_BLOCKS = {
    "O1": "We took one of your recent videos and edited a few Shorts from it.",
    "O2": "Minti Studio picked one of your recent videos and turned it into a few ready-to-post Shorts.",
    "O3": "Instead of explaining what Minti Studio does, we made a few Shorts from one of your recent videos.",
}
FIRST_OUTREACH_LINK_BLOCKS = {
    "L1": "Here's the first one: {short_title}\n{link}",
    "L2": "Here's the first one: {short_title}\n{link}",
}
FIRST_OUTREACH_WHAT_BLOCKS = {
    "W1": "Making Shorts takes hours most creators don't have. We pick the best moments from your long videos and edit them into ready-to-post Shorts every month.",
    "W2": "Shorts bring in viewers who'd never find your long videos. We turn your best moments into finished Shorts every month, so your channel keeps reaching new people.",
    "W3": "Not just an AI clipping tool. Our editors use AI to find the best moments, then finish each Short by hand: hook title, captions, clean cuts, and a final review before it goes out.",
}
FIRST_OUTREACH_NICHE_LINE = (
    "We also track the channels in your niche and show you each week which Shorts are working for them."
)
FIRST_OUTREACH_CLOSE_BLOCKS = {
    "C1": 'Want the rest? Just reply "yes". The first month is free.',
    "C2": 'Reply "yes" and we\'ll send the others over. The first month is on us.',
}

SHORTS_POSTER_CLOSE_BLOCKS = {
    "PC1": 'Want us to take this off your plate? Just reply "yes". The first month is free.',
    "PC2": FIRST_OUTREACH_CLOSE_BLOCKS["C2"],
}


OUTREACH_EMAIL_TEMPLATES: dict[str, OutreachEmailTemplate] = {
    "FIRST_EN": OutreachEmailTemplate(
        key="FIRST_EN",
        subject="I turned your video into Shorts",
        text="""Hi [Name],

I'm the founder of Minti Studio, based in San Francisco. Think of Minti as a Shorts assistant for your channel: it watches what's working in your niche, turns your long videos into Shorts, posts them for you and reports back every week. A person reviews every Short before it goes out.

Instead of explaining, I took one of your recent videos and made you a batch of Shorts. Here's the first:

[video_title]
[link]

[signal]

You keep making your long videos; Minti handles the Shorts.

First month free, no account access needed to start, cancel anytime.

Take a look at your first Short — the rest are inside. Or reply with any questions.

Best,
Gokhan
mintistudio.com""",
    ),
    "FIRST_TR": OutreachEmailTemplate(
        key="FIRST_TR",
        subject="Videonuzdan hazırladığımız kısa bir örnek",
        text="""Merhaba [Name],

San Francisco'da Minti Studio adında bir video platformu geliştiriyoruz. Ne yaptığımızı uzun uzun anlatmak yerine, nasıl çalıştığını doğrudan kendi içeriğiniz üzerinden göstermek istedim.

Kanalınızdaki videonuzdan, sizin için hazırladığımız kısa bir örnek:

[video_title]
[link]

Buradaki örnekte uzun videonuzun içinden kısa videoya uygun bir bölüm Minti ile seçilerek altyazılı, dikey bir videoya dönüştürüldü.

Minti klip üretmekle kalmıyor - YouTube, Instagram ve Facebook'a yayınlıyor; yorumları yönetiyor ve hepsinin performansını tek yerden karşılaştırıyorsunuz.

Kendi videolarınızla denemek isterseniz, örnek sayfasındaki "Let us do it for you" butonuna basmanız yeterli. [trial] ücretsiz erişim otomatik olarak tanımlanıyor.

Herhangi bir sorunuz olursa memnuniyetle yardımcı olurum.

Selamlar,
Gokhan Saltik
Founder, Minti Studio
mintistudio.com""",
    ),
    "FOLLOWUP_EN": OutreachEmailTemplate(
        key="FOLLOWUP_EN",
        subject='Your Shorts from "[video_title]"',
        text="""Hi [Name],

We turned your video "[video_title]" into [N] Shorts — captioned and ready to post:
[link]

I'm Gokhan from Minti Studio. We make Shorts for long-form creators every week, so you can stay focused on your videos.

Want us to do the same for your next video? Just reply "yes". First month is free.

Gokhan""",
    ),
    "FOLLOWUP_TR": OutreachEmailTemplate(
        key="FOLLOWUP_TR",
        subject="Videonuzdan yaptığım Short'u gördünüz mü?",
        text="""Merhaba [Name],

Videonuzdan yaptığım Short gözden kaçmış olabilir. İşte burada:

[video_title]
[link]

Devam etmek isterseniz, kendi Short'larınızı aynı şekilde oluşturabilirsiniz - o sayfada "Let us do it for you" butonuna dokunmanız yeterli. [trial] ücretsiz, kayıt yok.

İyi çalışmalar,
Gokhan""",
    ),
}


OUTREACH_BUCKET_FOLLOWUP_TEMPLATES: dict[str, OutreachEmailTemplate] = {
    "SENT_NO_VISIT_SEQ2_EN": OutreachEmailTemplate(
        key="SENT_NO_VISIT_SEQ2_EN",
        subject="The Short I made from your video",
        text="""Hi [Name], a little while back I turned one of your videos into a Short - it might've slipped past you. Takes 30 seconds to see: [link].

[signal]

Not for you? Just reply and I'll stop.""",
    ),
    "SENT_NO_VISIT_SEQ3_EN": OutreachEmailTemplate(
        key="SENT_NO_VISIT_SEQ3_EN",
        subject="I'll close the loop on this",
        text="""Hi [Name], last one from me - your Short is still up if you'd like a look: [link].

[signal]

No reply and I won't email again.""",
    ),
    "VISITED_ONCE_EN": OutreachEmailTemplate(
        key="VISITED_ONCE_EN",
        subject="There are more Shorts inside",
        text="""Hi [Name],

Thanks for checking out the Short from "[video_title]" — there are more from the same video, all ready.

[signal]

Want them sent to you? Reply "yes" and we'll email them ready to post — you just publish. First month free, no account access.

See them all here: [link]

Best,
Gokhan""",
    ),
    "WATCHED_NO_CONVERT_EN": OutreachEmailTemplate(
        key="WATCHED_NO_CONVERT_EN",
        subject="Want the rest of your Shorts?",
        text="""Hi [Name],

You watched the Short we made from "[video_title]" — glad it landed. We turned the best moments into a set of ready-to-post Shorts for you.

[signal]

Want them? Reply "yes" and we'll email them all ready to post — you just publish. No account access, first month free.

See them here: [link]

Best,
Gokhan""",
    ),
    "WATCHED_NO_CONVERT_2MO_EN": OutreachEmailTemplate(
        key="WATCHED_NO_CONVERT_2MO_EN",
        subject="Your Shorts are ready — extra month's on us",
        text="""Hi [Name],

You watched the Short we made from "[video_title]" — we turned the best moments into ready-to-post Shorts for you, and your complimentary access is still on, [trial] free.

[signal]

Want them? Reply "yes" and we'll email them all ready to post — you just publish. No account access needed.

See them here: [link]

Best,
Gokhan""",
    ),
    "HOT_REPEAT_EN": OutreachEmailTemplate(
        key="HOT_REPEAT_EN",
        subject="Ready when you are",
        text="""Hi [Name],

Looks like you came back for another look — happy to just get you started.

[signal]

Reply "yes" and we'll email you your Shorts ready to post — you just publish. First month free, no account access, cancel anytime.

[link]

Best,
Gokhan""",
    ),
}


_NAME_PREFIXES = {
    "dr",
    "doctor",
    "mr",
    "mrs",
    "ms",
    "miss",
    "prof",
    "professor",
    "coach",
    "by",
}
_NON_PERSON_FIRST_TOKENS = {
    "a",
    "an",
    "admin",
    "autism",
    "customer",
    "customerservice",
    "feedback",
    "god",
    "hello",
    "info",
    "inquiries",
    "media",
    "pcfgstudy",
    "speaking",
    "sfu",
    "support",
    "team",
    "the",
    "to",
}
_NAME_SUFFIX_TOKENS = {
    "astrologer",
    "business",
    "co",
    "company",
    "creator",
    "inc",
    "llc",
    "official",
    "psychic",
    "team",
}

_MINTISTUDIO_URL_RE = re.compile(
    r"https?://(?:www\.)?mintistudio\.com(?:/[^\s<>\"']*)?",
    re.IGNORECASE,
)


def normalize_outreach_utm_campaign(value: object) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return normalized[:100] or "outreach"


def add_outreach_utms_to_url(url: object, *, campaign: object) -> str:
    clean_url = str(url or "").strip()
    parsed = urlsplit(clean_url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return clean_url
    if (parsed.hostname or "").lower() not in {"mintistudio.com", "www.mintistudio.com"}:
        return clean_url
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in {"utm_source", "utm_medium", "utm_campaign"}
    ]
    query.extend(
        [
            ("utm_source", "outreach"),
            ("utm_medium", "email"),
            ("utm_campaign", normalize_outreach_utm_campaign(campaign)),
        ]
    )
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def add_outreach_utms_to_text(text: object, *, campaign: object) -> str:
    def replace(match: re.Match[str]) -> str:
        raw_url = match.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,;:!?)":
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        return add_outreach_utms_to_url(raw_url, campaign=campaign) + trailing

    return _MINTISTUDIO_URL_RE.sub(replace, str(text or ""))


def clean_outreach_share_url(url: object) -> str:
    """Remove tracking query keys from /w/ links while preserving other parameters."""
    clean_url = str(url or "").strip()
    parsed = urlsplit(clean_url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return clean_url
    if (parsed.hostname or "").lower() not in {"mintistudio.com", "www.mintistudio.com"}:
        return clean_url
    if not parsed.path.startswith("/w/"):
        return clean_url
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in {"utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def clean_outreach_share_links_in_text(text: object) -> str:
    def replace(match: re.Match[str]) -> str:
        raw_url = match.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,;:!?)":
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        return clean_outreach_share_url(raw_url) + trailing

    return _MINTISTUDIO_URL_RE.sub(replace, str(text or ""))


def outreach_greeting_name(recipient_name: object, *, language: object = "EN") -> str:
    """Return a safe first name for outreach greetings, or a generic fallback."""
    normalized_language = normalize_outreach_template_language(language)
    fallback = "" if normalized_language == "EN" else "there"
    raw_name = str(recipient_name or "").strip()
    if not raw_name:
        return fallback
    candidate = re.split(r"\s[-|]\s|[-|]", raw_name, maxsplit=1)[0]
    candidate = re.sub(r"\([^)]*\)", " ", candidate)
    candidate = re.sub(r"[\[\]{}\"“”‘’]", " ", candidate)
    candidate = re.sub(r"\s+", " ", candidate).strip(" ,.;:/")
    if not candidate:
        return fallback
    tokens = [token.strip(" ,.;:/") for token in candidate.split() if token.strip(" ,.;:/")]
    while tokens and tokens[0].strip(".").lower() in _NAME_PREFIXES:
        tokens.pop(0)
    while tokens and tokens[-1].strip(".").lower() in _NAME_SUFFIX_TOKENS:
        tokens.pop()
    if not tokens:
        return fallback
    first = tokens[0].strip(" ,.;:/")
    first_key = first.strip(".").lower()
    if first_key in _NON_PERSON_FIRST_TOKENS:
        return fallback
    if not re.fullmatch(r"[A-Za-z][A-Za-z'’]*", first):
        return fallback
    if first.isupper() and len(first) > 3:
        return fallback
    if normalized_language == "TR" and first_key == "merhaba":
        return fallback
    return first


def _replace_greeting_name(text: str, safe_name: str, *, language: OutreachLanguage) -> str:
    if safe_name:
        return text.replace("[Name]", safe_name)
    if language == "EN":
        return (
            text.replace("Hi [Name],", "Hi")
            .replace("Hi [Name]", "Hi")
            .replace("[Name]", "")
        )
    return text.replace("[Name]", safe_name)


def normalize_outreach_template_language(value: object) -> OutreachLanguage:
    return "TR" if str(value or "").strip().upper() == "TR" else "EN"


def normalize_outreach_template_stage(value: object) -> OutreachStage:
    return "followup" if str(value or "").strip().lower() == "followup" else "first"


def normalize_s1_template(value: object) -> str:
    return (
        S1_TEMPLATE_SHORTS_POSTER
        if str(value or "").strip().lower() == S1_TEMPLATE_SHORTS_POSTER
        else S1_TEMPLATE_STANDARD
    )


def normalize_outreach_followup_bucket(value: object) -> OutreachFollowupBucket:
    normalized = str(value or "").strip().lower()
    if normalized in {"hot_repeat", "watched_no_convert", "visited_once", "sent_no_visit"}:
        return normalized  # type: ignore[return-value]
    return "scheduled"


def outreach_template_key(*, stage: object, language: object) -> str:
    normalized_stage = normalize_outreach_template_stage(stage)
    normalized_language = normalize_outreach_template_language(language)
    return f"{normalized_stage.upper()}_{normalized_language}"


def _coerce_optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def should_include_longform_no_shorts_signal(
    *,
    language: object = "EN",
    longform_last_60d: object = None,
    shorts_last_15d: object = None,
) -> bool:
    if normalize_outreach_template_language(language) != "EN":
        return False
    longform_count = _coerce_optional_int(longform_last_60d)
    shorts_count = _coerce_optional_int(shorts_last_15d)
    if longform_count is None or shorts_count is None:
        return False
    return (
        longform_count >= LONGFORM_NO_SHORTS_MIN_LONGFORM_60D
        and shorts_count <= LONGFORM_NO_SHORTS_MAX_SHORTS_15D
    )


def longform_no_shorts_signal_text(
    *,
    language: object = "EN",
    longform_last_60d: object = None,
    shorts_last_15d: object = None,
) -> str:
    if not should_include_longform_no_shorts_signal(
        language=language,
        longform_last_60d=longform_last_60d,
        shorts_last_15d=shorts_last_15d,
    ):
        return ""
    return LONGFORM_NO_SHORTS_SIGNAL_EN


def _normalize_template_spacing(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", str(text or "")).strip()


def _simple_html_email(
    *,
    subject: str,
    body_text: str,
    share_link_url: str = "",
    share_link_label: str = "",
) -> str:
    paragraphs = []
    clean_share_url = clean_outreach_share_url(share_link_url)
    escaped_share_url = html.escape(clean_share_url, quote=True)
    share_anchor = (
        f'<a href="{escaped_share_url}">{html.escape(share_link_label)}</a>'
        if clean_share_url and share_link_label
        else ""
    )
    for block in body_text.split("\n\n"):
        escaped_lines = []
        for line in str(block or "").split("\n"):
            raw_line = line.strip()
            escaped_line = html.escape(line)
            if share_anchor and clean_share_url in line:
                escaped_line = escaped_line.replace(escaped_share_url, share_anchor)
                escaped_lines.append(escaped_line)
            elif raw_line.startswith(("http://", "https://")):
                safe_url = html.escape(raw_line, quote=True)
                escaped_lines.append(f'<a href="{safe_url}">{safe_url}</a>')
            else:
                escaped_lines.append(escaped_line)
        escaped = "<br>".join(escaped_lines)
        paragraphs.append(f"<p>{escaped}</p>")
    return "\n".join(paragraphs)


def _finalize_outreach_email(rendered: dict[str, str], *, utm_campaign: object) -> dict[str, str]:
    finalized = dict(rendered)
    finalized["text"] = clean_outreach_share_links_in_text(finalized.get("text", ""))
    share_match = next(
        (
            match.group(0).rstrip(".,;:!?)")
            for match in _MINTISTUDIO_URL_RE.finditer(finalized["text"])
            if urlsplit(match.group(0).rstrip(".,;:!?)")).path.startswith("/w/")
        ),
        "",
    )
    link_label = "Watch the Short →" if finalized.get("stage") == "first" else "See your Shorts →"
    finalized["html"] = _simple_html_email(
        subject=finalized.get("subject", ""),
        body_text=finalized["text"],
        share_link_url=share_match,
        share_link_label=link_label,
    )
    return finalized


def shorten_outreach_video_title(value: object, *, max_chars: int = 40) -> str:
    title = re.sub(r"\s+", " ", str(value or "")).strip() or "your video"
    if len(title) <= max_chars:
        return title
    cut_at = max_chars - 1
    prefix = title[:cut_at].rstrip()
    cut_mid_word = bool(prefix and cut_at < len(title) and prefix[-1].isalnum() and title[cut_at].isalnum())
    if cut_mid_word and " " in prefix:
        prefix = prefix.rsplit(" ", 1)[0].rstrip()
    prefix = re.sub(r"[\s:\-–—|,;]+$", "", prefix)
    fallback = re.sub(r"[\s:\-–—|,;]+$", "", title[: max_chars - 1].rstrip())
    return f"{prefix or fallback}…"


def _first_outreach_variant_selection(
    *,
    first_name: str,
    variant_ids: object = None,
) -> tuple[str, str, str, str, str]:
    requested = [part.strip().upper() for part in str(variant_ids or "").split("/") if part.strip()]
    requested_by_prefix = {part[:1]: part for part in requested}

    def choose(prefix: str, options: dict[str, str]) -> str:
        requested_id = requested_by_prefix.get(prefix, "")
        if requested_id in options and not (requested_id == "S2" and not first_name):
            return requested_id
        available = [key for key in options if not (key == "S2" and not first_name)]
        return secrets.choice(available)

    return (
        choose("S", FIRST_OUTREACH_SUBJECTS),
        choose("O", FIRST_OUTREACH_OPEN_BLOCKS),
        choose("L", FIRST_OUTREACH_LINK_BLOCKS),
        choose("W", FIRST_OUTREACH_WHAT_BLOCKS),
        choose("C", FIRST_OUTREACH_CLOSE_BLOCKS),
    )


def render_first_outreach_email_variant(
    *,
    recipient_name: object,
    share_url: str,
    video_title: object,
    short_title: object,
    postal_address: object = "",
    variant_ids: object = None,
    utm_campaign: object = "outreach",
) -> dict[str, str]:
    first_name = outreach_greeting_name(recipient_name, language="EN")
    subject_id, open_id, link_id, what_id, close_id = _first_outreach_variant_selection(
        first_name=first_name,
        variant_ids=variant_ids,
    )
    clean_video_title = shorten_outreach_video_title(video_title)
    clean_short_title = re.sub(r"\s+", " ", str(short_title or "")).strip() or "Your Short"
    clean_link = str(share_url or "").strip()
    subject = FIRST_OUTREACH_SUBJECTS[subject_id].format(
        first_name=first_name,
        video_title_short=clean_video_title,
    )
    blocks = [
        f"Hi {first_name}," if first_name else "Hi there,",
        FIRST_OUTREACH_OPEN_BLOCKS[open_id],
        FIRST_OUTREACH_LINK_BLOCKS[link_id].format(short_title=clean_short_title, link=clean_link),
        FIRST_OUTREACH_WHAT_BLOCKS[what_id],
        FIRST_OUTREACH_NICHE_LINE,
        FIRST_OUTREACH_CLOSE_BLOCKS[close_id],
        "Gokhan Saltik\nMinti Studio",
    ]
    clean_postal_address = re.sub(r"\s+", " ", str(postal_address or "")).strip()
    if clean_postal_address:
        blocks.append(clean_postal_address)
    blocks.append('Not interested? Just reply "no" and we won\'t email you again.')
    text = "\n\n".join(blocks)
    selected_ids = "/".join((subject_id, open_id, link_id, what_id, close_id))
    return _finalize_outreach_email({
        "key": "FIRST_EN_VARIANT",
        "stage": "first",
        "language": "EN",
        "subject": subject,
        "text": text,
        "html": _simple_html_email(subject=subject, body_text=text),
        "subject_id": subject_id,
        "variant_ids": selected_ids,
    }, utm_campaign=utm_campaign)


def render_shorts_poster_first_email(
    *,
    recipient_name: object,
    share_url: str,
    shorts_last_15d: object,
    short_title: object = "",
    postal_address: object = "",
    subject_id: object = None,
    variant_ids: object = None,
    utm_campaign: object = "outreach",
) -> dict[str, str]:
    shorts_count = _coerce_optional_int(shorts_last_15d)
    if shorts_count is None or shorts_count <= 0:
        raise ValueError("shorts_poster_requires_positive_shorts_count")
    first_name = outreach_greeting_name(recipient_name, language="EN")
    requested = {
        part.strip().upper()
        for part in str(variant_ids or subject_id or "").split("/")
        if part.strip()
    }

    def choose(options: dict[str, str], *, exclude: set[str] | None = None) -> str:
        excluded = exclude or set()
        requested_id = next((key for key in options if key in requested and key not in excluded), "")
        if requested_id:
            return requested_id
        return secrets.choice([key for key in options if key not in excluded])

    excluded_subjects = {"SP2"} if not first_name else set()
    selected_subject_id = choose(SHORTS_POSTER_SUBJECTS, exclude=excluded_subjects)
    open_id = choose(SHORTS_POSTER_OPEN_BLOCKS)
    link_id = "L1"
    pitch_id = choose(SHORTS_POSTER_PITCH_BLOCKS)
    close_id = choose(SHORTS_POSTER_CLOSE_BLOCKS)
    subject = SHORTS_POSTER_SUBJECTS[selected_subject_id].format(first_name=first_name)
    clean_short_title = re.sub(r"\s+", " ", str(short_title or "")).strip() or "Your Short"
    clean_link = str(share_url or "").strip()
    blocks = [
        f"Hi {first_name}," if first_name else "Hi there,",
        SHORTS_POSTER_OPEN_BLOCKS[open_id].format(shorts_15d=shorts_count),
        FIRST_OUTREACH_LINK_BLOCKS[link_id].format(short_title=clean_short_title, link=clean_link),
        SHORTS_POSTER_PITCH_BLOCKS[pitch_id],
        FIRST_OUTREACH_NICHE_LINE,
        SHORTS_POSTER_CLOSE_BLOCKS[close_id],
        "Gokhan Saltik\nMinti Studio",
    ]
    clean_postal_address = re.sub(r"\s+", " ", str(postal_address or "")).strip()
    if clean_postal_address:
        blocks.append(clean_postal_address)
    blocks.append('Not interested? Just reply "no" and we won\'t email you again.')
    text = "\n\n".join(blocks)
    selected_ids = "/".join((selected_subject_id, open_id, link_id, pitch_id, close_id))
    return _finalize_outreach_email(
        {
            "key": "SHORTS_POSTER_EN",
            "stage": "first",
            "language": "EN",
            "subject": subject,
            "text": text,
            "html": _simple_html_email(subject=subject, body_text=text),
            "subject_id": selected_subject_id,
            "variant_ids": selected_ids,
            "s1_template": S1_TEMPLATE_SHORTS_POSTER,
        },
        utm_campaign=utm_campaign,
    )


def _format_followup_generated_shorts_phrase(value: object) -> str:
    try:
        count = int(value or 0)
    except (TypeError, ValueError):
        count = 0
    count = max(1, count)
    return "1 Short" if count == 1 else f"{count} Shorts"


def _format_followup_availability_sentence(value: object) -> str:
    try:
        count = int(value or 0)
    except (TypeError, ValueError):
        count = 0
    return "It's still here if you want it" if max(1, count) == 1 else "They're still here if you want them"


def _followup_one_subject(video_title: str) -> str:
    prefix = 'Your Shorts from "'
    suffix = '"'
    max_title_length = 80 - len(prefix) - len(suffix)
    subject_title = video_title
    if len(subject_title) > max_title_length:
        truncated = re.sub(r"[\s:\-–—|,;]+$", "", subject_title[: max_title_length - 1].rstrip())
        subject_title = f"{truncated}…"
    return f"{prefix}{subject_title}{suffix}"


def _render_followup_en_email(
    *,
    template: OutreachEmailTemplate,
    recipient_name: object,
    share_url: str,
    video_title: object = "",
    generated_count: object = None,
    free_tool_url: object = "",
    sequence_number: object = None,
    channel_name: object = "",
    s1_template: object = S1_TEMPLATE_STANDARD,
    utm_campaign: object = "outreach",
) -> dict[str, str]:
    safe_name = outreach_greeting_name(recipient_name, language="EN")
    greeting_line = f"Hi {safe_name}," if safe_name else "Hi there,"
    safe_video_title = str(video_title or "").strip() or "your video"
    subject = _followup_one_subject(safe_video_title)
    text_template = template.text
    try:
        normalized_sequence = int(sequence_number or 2)
    except (TypeError, ValueError):
        normalized_sequence = 2
    normalized_s1_template = normalize_s1_template(s1_template)
    subject_id = "FU2"
    variant_ids = "FU2_BODY"
    template_key = template.key
    if normalized_s1_template == S1_TEMPLATE_SHORTS_POSTER:
        template_key = "SHORTS_POSTER_FOLLOWUP_EN"
        subject_id = "SPFU2"
        variant_ids = "SPFU2_BODY"
        text_template = """Hi [Name],

Quick follow-up. The Shorts we made from "[video_title]" are here:
[link]

You're already doing the hard part, showing up on Shorts. We can handle the editing: every new long video turned into ready-to-post Shorts, reviewed by an editor, on your schedule.

Same pace, a few hours back each week.

Want us to take over the editing? Just reply "yes". First month is free.

Gokhan"""
    if normalized_sequence >= 3 and normalized_s1_template == S1_TEMPLATE_SHORTS_POSTER:
        subject = "Which Shorts are winning in your niche?"
        subject_id = "SPFU3"
        variant_ids = "SPFU3_BODY"
        text_template = """Hi [Name],

Last note from me. Your Shorts from "[video_title]" are still here: [link]

Since you're already posting Shorts, this part might be the most useful: we track the channels in your niche and send you a weekly report, showing which Shorts are getting views right now, where you rank, and ideas for your next one. Then we make those Shorts for you from your own videos.

Want to try it? Reply with 2–3 channels you keep an eye on, and we'll set up your niche. First month free.

Gokhan"""
    elif normalized_sequence >= 3:
        subject = "Who's winning Shorts in your niche?"
        subject_id = "FU3"
        variant_ids = "FU3_BODY"
        text_template = """Hi [Name],

Last note from me. Your Shorts from "[video_title]" are still here: [link]

Here's the other half of what we do: we build your niche together. You tell us the creators you watch, we add the rest. From then on Minti tracks them automatically and sends you a weekly report — where you rank, which Shorts are winning right now, and ideas for your next one. Then we make those Shorts for you from your own videos.

Want to try it? Reply with 2–3 channels you keep an eye on, and we'll set up your niche — first month free.

Gokhan"""
    text = _normalize_template_spacing(
        text_template.replace("Hi [Name],", greeting_line)
        .replace("[N] Shorts", _format_followup_generated_shorts_phrase(generated_count))
        .replace("[generated_shorts_phrase]", _format_followup_generated_shorts_phrase(generated_count))
        .replace("[generated_availability_sentence]", _format_followup_availability_sentence(generated_count))
        .replace("[link]", str(share_url or "").strip())
        .replace("[free_tool_url]", str(free_tool_url or "").strip())
        .replace("[video_title]", safe_video_title)
    )
    return _finalize_outreach_email({
        "key": template_key,
        "stage": "followup",
        "language": "EN",
        "subject": subject,
        "text": text,
        "html": _simple_html_email(subject=subject, body_text=text),
        "subject_id": subject_id,
        "variant_ids": variant_ids,
        "s1_template": normalized_s1_template,
    }, utm_campaign=utm_campaign)


def render_outreach_email(
    *,
    stage: object,
    language: object,
    recipient_name: object,
    share_url: str,
    trial_days: object,
    video_title: object = "",
    longform_last_60d: object = None,
    shorts_last_15d: object = None,
    generated_count: object = None,
    free_tool_url: object = "",
    channel_name: object = "",
    short_title: object = "",
    postal_address: object = "",
    variant_ids: object = None,
    utm_campaign: object = "outreach",
    s1_template: object = S1_TEMPLATE_STANDARD,
    s1_subject_id: object = None,
    sequence_number: object = None,
) -> dict[str, str]:
    normalized_stage = normalize_outreach_template_stage(stage)
    normalized_language = normalize_outreach_template_language(language)
    key = outreach_template_key(stage=normalized_stage, language=normalized_language)
    template = OUTREACH_EMAIL_TEMPLATES.get(key) or OUTREACH_EMAIL_TEMPLATES["FIRST_EN"]
    if normalized_stage == "first" and normalized_language == "EN":
        if normalize_s1_template(s1_template) == S1_TEMPLATE_SHORTS_POSTER:
            shorts_count = _coerce_optional_int(shorts_last_15d)
            if shorts_count is not None and shorts_count > 0:
                return render_shorts_poster_first_email(
                    recipient_name=recipient_name,
                    share_url=share_url,
                    shorts_last_15d=shorts_count,
                    short_title=short_title,
                    postal_address=postal_address,
                    subject_id=s1_subject_id,
                    variant_ids=variant_ids,
                    utm_campaign=utm_campaign,
                )
        return render_first_outreach_email_variant(
            recipient_name=recipient_name,
            share_url=share_url,
            video_title=video_title,
            short_title=short_title,
            postal_address=postal_address,
            variant_ids=variant_ids,
            utm_campaign=utm_campaign,
        )
    if normalized_stage == "followup" and normalized_language == "EN":
        return _render_followup_en_email(
            template=template,
            recipient_name=recipient_name,
            share_url=share_url,
            video_title=video_title,
            generated_count=generated_count,
            free_tool_url=free_tool_url,
            channel_name=channel_name,
            sequence_number=sequence_number,
            s1_template=s1_template,
            utm_campaign=utm_campaign,
        )
    safe_name = outreach_greeting_name(recipient_name, language=normalized_language)
    trial_phrase = trial_duration_text(trial_days, normalized_language)
    safe_video_title = str(video_title or "").strip()
    signal_text = longform_no_shorts_signal_text(
        language=normalized_language,
        longform_last_60d=longform_last_60d,
        shorts_last_15d=shorts_last_15d,
    )
    text = _normalize_template_spacing(
        _replace_greeting_name(template.text, safe_name, language=normalized_language)
        .replace("[link]", str(share_url or "").strip())
        .replace("[trial]", trial_phrase)
        .replace("[signal]", signal_text)
        .replace("[video_title]\n", f"{safe_video_title}\n" if safe_video_title else "")
        .replace("[video_title]", safe_video_title)
    )
    return _finalize_outreach_email({
        "key": template.key,
        "stage": normalized_stage,
        "language": normalized_language,
        "subject": template.subject,
        "text": text,
        "html": _simple_html_email(subject=template.subject, body_text=text),
    }, utm_campaign=utm_campaign)


def render_bucket_followup_outreach_email(
    *,
    bucket: object,
    sequence_number: object,
    language: object,
    recipient_name: object,
    share_url: str,
    trial_days: object = None,
    video_title: object = "",
    longform_last_60d: object = None,
    shorts_last_15d: object = None,
    generated_count: object = None,
    free_tool_url: object = "",
    channel_name: object = "",
    s1_template: object = S1_TEMPLATE_STANDARD,
    utm_campaign: object = "outreach",
) -> dict[str, str]:
    normalized_language = normalize_outreach_template_language(language)
    normalized_bucket = normalize_outreach_followup_bucket(bucket)
    if normalized_language == "EN":
        rendered = _render_followup_en_email(
            template=OUTREACH_EMAIL_TEMPLATES["FOLLOWUP_EN"],
            recipient_name=recipient_name,
            share_url=share_url,
            video_title=video_title,
            generated_count=generated_count,
            free_tool_url=free_tool_url,
            sequence_number=sequence_number,
            channel_name=channel_name,
            s1_template=s1_template,
            utm_campaign=utm_campaign,
        )
        rendered["bucket"] = normalized_bucket
        return rendered
    try:
        normalized_sequence = int(sequence_number or 2)
    except (TypeError, ValueError):
        normalized_sequence = 2
    try:
        normalized_trial_days = int(trial_days or 0)
    except (TypeError, ValueError):
        normalized_trial_days = 0
    if normalized_bucket == "sent_no_visit":
        key = "SENT_NO_VISIT_SEQ3_EN" if normalized_sequence >= 3 else "SENT_NO_VISIT_SEQ2_EN"
    elif normalized_bucket == "visited_once":
        key = "VISITED_ONCE_EN"
    elif normalized_bucket == "watched_no_convert":
        key = "WATCHED_NO_CONVERT_2MO_EN" if normalized_trial_days >= 60 else "WATCHED_NO_CONVERT_EN"
    elif normalized_bucket == "hot_repeat":
        key = "HOT_REPEAT_EN"
    else:
        key = "SENT_NO_VISIT_SEQ3_EN" if normalized_sequence >= 3 else "SENT_NO_VISIT_SEQ2_EN"
    template = OUTREACH_BUCKET_FOLLOWUP_TEMPLATES[key]
    safe_name = outreach_greeting_name(recipient_name, language=normalized_language)
    safe_video_title = str(video_title or "").strip() or "your video"
    trial_phrase = trial_duration_text(trial_days, normalized_language)
    signal_text = longform_no_shorts_signal_text(
        language=normalized_language,
        longform_last_60d=longform_last_60d,
        shorts_last_15d=shorts_last_15d,
    )
    text = _normalize_template_spacing(
        _replace_greeting_name(template.text, safe_name, language=normalized_language)
        .replace("[link]", str(share_url or "").strip())
        .replace("[trial]", trial_phrase)
        .replace("[signal]", signal_text)
        .replace("[video_title]", safe_video_title)
    )
    return _finalize_outreach_email({
        "key": template.key,
        "stage": "followup",
        "language": normalized_language,
        "bucket": normalized_bucket,
        "subject": template.subject,
        "text": text,
        "html": _simple_html_email(subject=template.subject, body_text=text),
    }, utm_campaign=utm_campaign)


def render_outreach_clipboard_text(
    *,
    stage: object,
    language: object,
    recipient_name: object,
    share_url: str,
    trial_days: object,
    video_title: object = "",
    longform_last_60d: object = None,
    shorts_last_15d: object = None,
    generated_count: object = None,
    free_tool_url: object = "",
    channel_name: object = "",
    utm_campaign: object = "outreach",
) -> str:
    rendered = render_outreach_email(
        stage=stage,
        language=language,
        recipient_name=recipient_name,
        share_url=share_url,
        trial_days=trial_days,
        video_title=video_title,
        longform_last_60d=longform_last_60d,
        shorts_last_15d=shorts_last_15d,
        generated_count=generated_count,
        free_tool_url=free_tool_url,
        channel_name=channel_name,
        utm_campaign=utm_campaign,
    )
    return f"Subject: {rendered['subject']}\n\n{rendered['text']}"
