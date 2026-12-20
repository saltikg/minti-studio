"""Small JSON subprocess boundary for heavyweight, optional alignment dependencies."""
from __future__ import annotations

import json
import resource
import sys
import time


def whisperx_align(audio_path: str, text: str, language: str):
    import whisperx

    audio = whisperx.load_audio(audio_path)
    model, metadata = whisperx.load_align_model(language_code=language or "en", device="cpu")
    result = whisperx.align(
        [{"text": text, "start": 0.0, "end": len(audio) / 16000.0}],
        model, metadata, audio, "cpu", return_char_alignments=False,
    )
    return result.get("word_segments") or []


def mms_align(audio_path: str, text: str, language: str):
    import torch
    from ctc_forced_aligner import (
        generate_emissions, get_alignments, get_spans, load_alignment_model,
        load_audio, postprocess_results, preprocess_text,
    )

    model, tokenizer = load_alignment_model("cpu", dtype=torch.float32)
    waveform = load_audio(audio_path, model.dtype, model.device)
    emissions, stride = generate_emissions(model, waveform, batch_size=1)
    iso3 = {"hi": "hin", "en": "eng"}.get((language or "").lower(), language or "eng")
    tokens, normalized = preprocess_text(text, romanize=True, language=iso3)
    segments, scores, blank = get_alignments(emissions, tokens, tokenizer)
    spans = get_spans(tokens, segments, blank)
    return postprocess_results(normalized, spans, stride, scores)


def main() -> None:
    engine, audio_path, language = sys.argv[1:4]
    text = sys.stdin.read()
    started, cpu_started = time.monotonic(), time.process_time()
    words = mms_align(audio_path, text, language) if engine == "mms_ctc" else whisperx_align(audio_path, text, language)
    print("WORD_TIMING_JSON=" + json.dumps({
        "words": words,
        "metrics": {
            "runtime_seconds": time.monotonic() - started,
            "cpu_seconds": time.process_time() - cpu_started,
            "peak_ram_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        },
    }, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
