#!/usr/bin/env python3
"""Browser smoke test for the shared Crop/Edit Shorts design preview."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs

os.environ.setdefault("GENERATE_V2_ALL", "true")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.sync_api import Browser, Page, sync_playwright
from werkzeug.serving import make_server

from app import create_app
from app.video_shorts.services.db import get_db_readonly


VIEWPORTS = ((1280, 720), (1920, 1080), (2560, 1440))
DPRS = (1, 2)
SPLIT_FRAME_DIR = Path(os.environ["SPLIT_CAPTION_SMOKE_DIR"]) if os.environ.get("SPLIT_CAPTION_SMOKE_DIR") else None
TRIM_FOCUSED_SMOKE_DIR = (
    Path(os.environ["TRIM_FOCUSED_SMOKE_DIR"])
    if os.environ.get("TRIM_FOCUSED_SMOKE_DIR") else None
)
GENERATE_LAYOUT_SMOKE_DIR = (
    Path(os.environ["GENERATE_LAYOUT_SMOKE_DIR"])
    if os.environ.get("GENERATE_LAYOUT_SMOKE_DIR") else None
)


@contextmanager
def _hard_timeout(seconds: int):
    """Ensure a production smoke run cannot outlive its browser cleanup."""
    if not hasattr(signal, "SIGALRM") or seconds <= 0:
        yield
        return
    previous_handler = signal.getsignal(signal.SIGALRM)

    def _raise_timeout(_signum, _frame):
        raise TimeoutError(f"Browser smoke exceeded {seconds} seconds")

    signal.signal(signal.SIGALRM, _raise_timeout)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)


def _close_safely(resource) -> None:
    if resource is None:
        return
    try:
        resource.close()
    except Exception:
        pass


def _admin_video_context(
    video_id: int | None,
    *,
    allow_customer_scope: bool = False,
) -> tuple[int, str, str]:
    if allow_customer_scope and video_id is None:
        raise RuntimeError("--allow-customer-scope requires an explicit --video-id")
    conn = get_db_readonly()
    try:
        where = "AND v.id = ?" if video_id is not None else ""
        role_where = "" if allow_customer_scope else (
            "AND lower(COALESCE(u.role, '')) IN ('admin', 'superadmin')"
        )
        params = [video_id] if video_id is not None else []
        row = conn.execute(
            f"""
            SELECT v.id, CAST(v.owner_user_id AS VARCHAR), CAST(v.brand_id AS VARCHAR)
            FROM youtube_videos v
            JOIN shorts_users u
              ON CAST(u.id AS VARCHAR) = CAST(v.owner_user_id AS VARCHAR)
            WHERE COALESCE(v.transcript_status, '') = 'done'
              {role_where}
              {where}
            ORDER BY v.id DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if not row:
            target = f" {video_id}" if video_id is not None else ""
            raise RuntimeError(f"No transcript-ready admin test video{target} was found")
        brand_id = str(row[2] or "").strip()
        if not brand_id:
            brand = conn.execute(
                """
                SELECT CAST(id AS VARCHAR)
                FROM shorts_brands
                WHERE CAST(owner_user_id AS VARCHAR) = ?
                ORDER BY COALESCE(is_default, false) DESC, created_at
                LIMIT 1
                """,
                [str(row[1])],
            ).fetchone()
            brand_id = str(brand[0] if brand else "").strip()
        if not brand_id:
            raise RuntimeError("Admin test video has no usable brand")
        return int(row[0]), str(row[1]), brand_id
    finally:
        conn.close()


def _latest_saved_hook_plan(video_id: int, clip_title: str | None = None) -> dict:
    conn = get_db_readonly()
    try:
        rows = conn.execute(
            """
            SELECT gv.raw_plan_entry_json
            FROM shorts_generated_videos gv
            JOIN youtube_videos v ON CAST(v.video_id AS VARCHAR) = CAST(gv.source_video_id AS VARCHAR)
            WHERE v.id = ?
            ORDER BY gv.updated_at DESC
            LIMIT 20
            """,
            [video_id],
        ).fetchall()
        for (raw_entry,) in rows:
            entry = raw_entry if isinstance(raw_entry, dict) else json.loads(raw_entry or "{}")
            if clip_title and str(entry.get("title") or "").strip().casefold() != clip_title.strip().casefold():
                continue
            ranges = entry.get("edit_keep_ranges") or []
            if any(isinstance(part, dict) and part.get("role") == "hook" for part in ranges):
                return {
                    "plan_index": int(entry.get("plan_index") or 0),
                    "title": str(entry.get("title") or "Hook smoke"),
                    "start": float(entry.get("start") or 0),
                    "end": float(entry.get("end") or 0),
                    "ranges": ranges,
                }
    finally:
        conn.close()
    title_note = f" titled {clip_title!r}" if clip_title else ""
    raise RuntimeError(f"No saved hook plan found for video {video_id}{title_note}")


@contextmanager
def _test_server(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _wait_for_preset(page: Page, preset: str) -> None:
    page.wait_for_function(
        """preset => {
          const el = ['shorts-preview-subtitle-band', 'orig-preview-caption']
            .map(id => document.getElementById(id))
            .find(node => node?.dataset.paintPreset === preset && node.querySelector('svg'));
          return !!el;
        }""",
        arg=preset,
        timeout=10_000,
    )


def _select_style(page: Page, key: str) -> None:
    selector = f"[data-style-template-card][data-style-template-key='{key}']"
    card = page.locator(selector)
    assert card.count() == 1, {"style": key, "card_count": card.count()}
    card.evaluate("element => element.click()")
    page.wait_for_function(
        "preset => document.getElementById('subtitlePresetValue')?.value === preset",
        arg=key,
        timeout=10_000,
    )
    _wait_for_preset(page, key)


def _caption_effect(page: Page) -> dict:
    return page.evaluate(
        r"""() => {
          const band = ['shorts-preview-subtitle-band', 'orig-preview-caption']
            .map(id => document.getElementById(id))
            .find(el => el?.querySelector('svg') && getComputedStyle(el).display !== 'none'
              && !el.classList.contains('is-caption-paint-inactive'));
          const svg = band?.querySelector(':scope > svg');
          const active = svg?.querySelector('text[data-preview-run-active="1"]:not([data-preview-shadow="1"])');
          const fill = active?.getAttribute('fill') || '';
          const match = fill.match(/^url\(#(.+)\)$/);
          const gradient = match ? svg.querySelector(`#${CSS.escape(match[1])}`) : null;
          return {
            preset: band?.dataset.paintPreset || '',
            fill,
            stops: Array.from(gradient?.querySelectorAll('stop') || []).map(stop =>
              (stop.getAttribute('stop-color') || '').toUpperCase()),
            rects: Array.from(svg?.querySelectorAll('rect') || []).map(rect =>
              (rect.getAttribute('fill') || '').toUpperCase()),
            visible: !!band && band.getBoundingClientRect().height > 0,
          };
        }"""
    )


def _print_pass(variant: str, label: str) -> None:
    print(f"PASS [{variant}] {label}")


def _ensure_smoke_active_clip(page: Page) -> str:
    plan_index = page.evaluate(
        """async () => {
          const panel = document.getElementById('clip-management-panel');
          const repository = document.getElementById('clip-card-repository') || panel;
          const rail = document.getElementById('clip-rail-list');
          if (!panel || !repository) throw new Error('Smoke page has no clip panel');
          let card = document.querySelector('.clip-card.is-active[data-plan-index]')
            || document.querySelector('.clip-card[data-plan-index]');
          if (!card) {
            card = document.createElement('div');
            card.className = 'clip-card';
            card.dataset.planIndex = 'smoke-preview';
            card.dataset.status = 'created';
            card.innerHTML = `
              <input type="hidden" name="plan_index" value="smoke-preview">
              <div class="clip-card-body"><div class="clip-card-media">
                <div class="generate-v2-media-shell"><div class="generate-v2-media-column">
                  <video src="/smoke-preview.mp4" muted></video>
                  <div class="generate-v2-schedule-row">
                    <button type="button" class="btn btn-sm generate-v2-tile generate-v2-schedule-primary">Schedule</button>
                  </div>
                  <div class="clip-card-media-actions generate-v2-primary-actions">
                    <button type="button" class="btn btn-sm generate-v2-tile">Open</button>
                    <button type="button" class="btn btn-sm generate-v2-tile">Download</button>
                    <button type="button" class="btn btn-sm generate-v2-tile">Cover</button>
                  </div>
                </div></div>
              </div></div>`;
            repository.appendChild(card);
            if (rail && !rail.querySelector("[data-plan-index='smoke-preview']")) {
              const item = document.createElement('div');
              item.className = 'clip-rail-item';
              item.dataset.planIndex = 'smoke-preview';
              rail.appendChild(item);
            }
          }
          const plan = String(card.dataset.planIndex || '').trim();
          await window.setGenerateV2ActiveTab('shorts', {
            persist: false,
            selectedPlanIndex: plan,
          });
          return plan;
        }"""
    )
    page.wait_for_function(
        """plan => {
          const panel = document.getElementById('clip-management-panel');
          const selected = Array.from(document.querySelectorAll('.clip-card.is-active[data-plan-index]'))
            .filter(card => String(card.dataset.planIndex || '').trim() === plan);
          return panel?.dataset.activePlanIndex === plan && selected.length === 1;
        }""",
        arg=plan_index,
        timeout=10_000,
    )
    return str(plan_index)


def _assert_make_clip_add_keeps_exact_word_indexes(page: Page, variant: str) -> None:
    page.evaluate("() => window.setGenerateV2ActiveTab('transcript', {persist: false})")
    page.wait_for_selector("[data-generate-v2-text-document] .generate-v2-text-word")
    result = page.evaluate(
        """() => {
          const documentEl = document.querySelector('[data-generate-v2-text-document]');
          const paragraph = Array.from(documentEl.querySelectorAll('.generate-v2-text-paragraph'))
            .find(node => node.querySelectorAll('.generate-v2-text-word').length >= 2);
          const spans = Array.from(paragraph?.querySelectorAll('.generate-v2-text-word') || []);
          if (spans.length < 2) return {error: 'no selectable transcript sentence'};
          const first = spans[0];
          const last = spans[spans.length - 1];
          const selection = window.getSelection();
          const range = document.createRange();
          range.setStart(first.firstChild, 0);
          range.setEnd(last.firstChild, last.firstChild.textContent.length);
          selection.removeAllRanges();
          selection.addRange(range);
          documentEl.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
          const add = document.querySelector('[data-generate-v2-text-add]');
          if (!add || add.disabled) return {error: 'Add button unavailable'};
          add.click();
          const part = window.__generateV2TextParts?.[0] || null;
          const highlighted = Array.from(documentEl.querySelectorAll('.generate-v2-text-word.is-added'))
            .map(node => Number(node.dataset.wordIndex));
          return {
            first: Number(first.dataset.wordIndex),
            last: Number(last.dataset.wordIndex),
            part,
            highlighted,
          };
        }"""
    )
    assert not result.get("error"), result
    expected = list(range(result["first"], result["last"] + 1))
    assert result["part"]["start_word_index"] == result["first"], result
    assert result["part"]["end_word_index"] == result["last"], result
    assert result["highlighted"] == expected, result
    _print_pass(variant, "Make a Clip Add preserves exact selected word indexes")
    page.evaluate("() => document.querySelector('[data-generate-v2-text-clear-parts]')?.click()")
    page.evaluate("() => window.setGenerateV2ActiveTab('edit', {persist: false})")
    page.wait_for_function("() => window.__generateV2EditModeActive === true")


def _assert_make_clip_hook_is_first(page: Page, variant: str) -> None:
    page.evaluate("() => window.setGenerateV2ActiveTab('transcript', {persist: false})")
    page.wait_for_selector("[data-generate-v2-text-document] .generate-v2-text-word")
    page.evaluate("() => document.querySelector('[data-generate-v2-text-clear-parts]')?.click()")
    result = page.evaluate(
        """() => {
          const editor = document.querySelector('[data-generate-v2-text-document]');
          const initialWords = Array.from(editor?.querySelectorAll('.generate-v2-text-word') || []);
          if (initialWords.length < 12) return {error: 'not enough transcript words for hook smoke'};
          const expected = initialWords.length >= 344
            ? {normalFirst: 305, hookFirst: 320, hookLast: 331, normalLast: 343}
            : {normalFirst: 0, hookFirst: 4, hookLast: 7, normalLast: 11};
          const selectAndClick = (first, last, selector) => {
            const words = Array.from(editor.querySelectorAll('.generate-v2-text-word'));
            const selection = window.getSelection();
            const range = document.createRange();
            range.setStart(words[first].firstChild, 0);
            range.setEnd(words[last].firstChild, words[last].firstChild.textContent.length);
            selection.removeAllRanges();
            selection.addRange(range);
            editor.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
            const button = document.querySelector(selector);
            if (!button || button.disabled) throw new Error(`${selector} unavailable`);
            button.click();
          };
          selectAndClick(expected.normalFirst, expected.hookFirst - 1, '[data-generate-v2-text-add]');
          selectAndClick(expected.hookLast + 1, expected.normalLast, '[data-generate-v2-text-add]');
          selectAndClick(expected.hookFirst, expected.hookLast, '[data-generate-v2-text-hook]');
          const parts = window.__generateV2TextParts || [];
          const liveWords = Array.from(editor.querySelectorAll('.generate-v2-text-word'));
          return {
            parts,
            hookHighlighted: liveWords.slice(expected.hookFirst, expected.hookLast + 1).every(word =>
              word.classList.contains('is-hook') && word.classList.contains('is-added')),
            summary: document.querySelector('[data-generate-v2-text-parts-summary]')?.textContent || '',
            note: document.querySelector('.generate-v2-text-hook-copy-note')?.textContent || '',
            replayChecked: document.querySelector('[data-generate-v2-hook-replay]')?.checked,
            expected,
          };
        }"""
    )
    assert not result.get("error"), result
    assert len(result["parts"]) == 2 and result["parts"][0].get("role") == "hook", result
    assert result["parts"][0].get("transition") == "flash", result
    assert result["parts"][0].get("start_word_index") == result["expected"]["hookFirst"], result
    assert result["parts"][0].get("end_word_index") == result["expected"]["hookLast"], result
    assert result["parts"][1].get("start_word_index") == result["expected"]["normalFirst"], result
    assert result["parts"][1].get("end_word_index") == result["expected"]["normalLast"], result
    assert result["hookHighlighted"], result
    assert result["summary"].startswith("Hook "), result
    assert "Also play in place" in result["note"], result
    assert result["replayChecked"] is True, result

    replay_cases = page.evaluate(
        """() => {
          const words = getGenerateV2WordTimestamps();
          if (words.length < 10) return {error: 'not enough transcript words'};
          const body = rangesFromWordIndexes(words, new Set(Array.from({length: 10}, (_, index) => index)));
          const midOn = clipKeepRangesWithHook(words, body, 4, 5);
          const midOff = midOn.map(part => part.role === 'hook' ? {...part, hook_replay: false} : part);
          const firstOff = clipKeepRangesWithHook(words, body, 0, 1);
          return {
            midOnReplay: midOn[0]?.hook_replay,
            midOnDuration: clipKeepRangesDuration(midOn),
            midOffDuration: clipKeepRangesDuration(midOff),
            midOffIndexes: effectiveClipKeepRanges(midOff).map(part =>
              [part.start_word_index, part.end_word_index]),
            firstReplay: firstOff[0]?.hook_replay,
            firstIndexes: effectiveClipKeepRanges(firstOff).map(part =>
              [part.start_word_index, part.end_word_index]),
          };
        }"""
    )
    assert not replay_cases.get("error"), replay_cases
    assert replay_cases["midOnReplay"] is True, replay_cases
    assert replay_cases["midOnDuration"] > replay_cases["midOffDuration"], replay_cases
    assert replay_cases["midOffIndexes"] == [[4, 5], [0, 3], [6, 9]], replay_cases
    assert replay_cases["firstReplay"] is False, replay_cases
    assert replay_cases["firstIndexes"] == [[0, 1], [2, 9]], replay_cases

    page.evaluate(
        """() => {
          const originalFetch = window.fetch.bind(window);
          window.__hookSmokePreview = null;
          window.fetch = async (...args) => {
            const [input, options] = args;
            const response = await originalFetch(...args);
            if (String(input).includes('preview-keep-ranges')) {
              window.__hookSmokePreview = {
                request: JSON.parse(String(options?.body || '{}')),
                response: await response.clone().json(),
              };
            }
            return response;
          };
          document.querySelector('[data-generate-v2-text-preview-all]')?.click();
        }"""
    )
    page.wait_for_function("() => !!window.__hookSmokePreview", timeout=10_000)
    preview = page.evaluate("() => window.__hookSmokePreview")
    request_ranges = preview["request"]["ranges"]
    resolved_ranges = preview["response"]["ranges"]
    assert len(request_ranges) == 2 and request_ranges[0].get("role") == "hook", preview
    assert request_ranges[1].get("start_word_index") == result["expected"]["normalFirst"], preview
    assert request_ranges[1].get("end_word_index") == result["expected"]["normalLast"], preview
    assert len(resolved_ranges) == 2 and resolved_ranges[0].get("role") == "hook", preview
    assert resolved_ranges[0]["start"] > resolved_ranges[1]["start"], preview
    _print_pass(variant, "Make a Clip hook copies into normal flow and previews hook then 305-343")
    page.evaluate("() => document.querySelector('[data-generate-v2-text-clear-parts]')?.click()")


def _assert_saved_hook_trim_preserves_hook(page: Page, variant: str, saved_plan: dict) -> None:
    result = page.evaluate(
        """async savedPlan => {
          const forms = Array.from(document.querySelectorAll('[data-edit-title-time-form]'));
          const savedHook = (savedPlan.ranges || []).find(part => part?.role === 'hook');
          let form = forms.find(candidate => {
            try {
              return JSON.parse(candidate.dataset.initialKeepRanges || '[]')
                .some(part => part?.role === 'hook'
                  && Number(part.start_word_index) === Number(savedHook?.start_word_index)
                  && Number(part.end_word_index) === Number(savedHook?.end_word_index));
            } catch (_) {
              return false;
            }
          });
          if (!form) {
            form = document.createElement('form');
            form.dataset.editTitleTimeForm = '1';
            form.dataset.planIndex = String(savedPlan.plan_index);
            form.dataset.editUrl = `/smoke/edit/${savedPlan.plan_index}`;
            form.dataset.initialStart = String(savedPlan.start);
            form.dataset.initialEnd = String(savedPlan.end);
            form.dataset.initialKeepRanges = JSON.stringify(savedPlan.ranges);
            form.dataset.readonly = '0';
            form.innerHTML = `
              <input name="title" value="">
              <input name="start" data-edit-start-input>
              <input name="end" data-edit-end-input>
              <input name="keep_ranges" data-edit-keep-ranges-input>
              <input name="selection_source" value="transcript_words">
              <div class="clip-text-trim-editor" data-clip-text-trim-editor></div>
              <div data-edit-duration-label></div>
              <div data-edit-duration-warning></div>
              <div data-edit-title-time-error></div>
              <button type="submit" data-edit-title-time-save>Save</button>`;
            form.querySelector('[name="title"]').value = savedPlan.title;
            form.querySelector('[data-edit-start-input]').value = String(savedPlan.start);
            form.querySelector('[data-edit-end-input]').value = String(savedPlan.end);
            document.body.appendChild(form);
            initGenerateV2ClipTitleTimeEditors();
          } else if (typeof mountGenerateV2ClipEditor === 'function') {
            mountGenerateV2ClipEditor(form.dataset.planIndex);
            form = document.querySelector(
              `#generate-v2-clip-editor-mount [data-edit-title-time-form][data-plan-index='${CSS.escape(String(savedPlan.plan_index))}']`,
            ) || form;
          }
          document.querySelectorAll('[data-trim-focused-smoke-target]').forEach(candidate => {
            delete candidate.dataset.trimFocusedSmokeTarget;
          });
          form.dataset.trimFocusedSmokeTarget = '1';
          renderClipTextTrimEditor(form);
          await Promise.resolve(document.fonts?.ready);
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          await new Promise(resolve => setTimeout(resolve, 150));
          const initial = JSON.parse(form.dataset.initialKeepRanges || '[]');
          const initialHook = initial.find(part => part?.role === 'hook');
          const expectedSaved = JSON.parse(form.querySelector('[data-edit-keep-ranges-input]')?.value || '[]');
          const highlighted = Array.from(form.querySelectorAll('.clip-text-trim-word.is-hook'))
            .map(word => Number(word.dataset.wordIndex));
          const block = form.querySelector('[data-clip-trim-hook-block]');
          const transition = form.querySelector('[data-edit-hook-transition]');
          const remove = form.querySelector('[data-edit-remove-hook]');
          const hookToggle = form.querySelector('[data-clip-trim-hook-toggle]');
          const hookCopy = form.querySelector('[data-clip-trim-hook-copy]');
          const focusedWordIndexes = Array.from(form.querySelectorAll('.clip-text-trim-word'))
            .map(word => Number(word.dataset.wordIndex));
          const expectedIntervals = clipTrimFocusedWordIntervals(
            getGenerateV2WordTimestamps(),
            expectedSaved,
            2,
            35,
          );
          const expectedFocusedIndexes = getGenerateV2WordTimestamps()
            .map((_word, index) => index)
            .filter(index => expectedIntervals.some(interval =>
              index >= interval.start && index <= interval.end));
          const editor = form.querySelector('[data-clip-text-trim-editor]');
          const scrollArea = form.querySelector('[data-clip-trim-scroll]');
          const firstHighlight = scrollArea?.querySelector(
            ".clip-text-trim-word.is-hook, .clip-text-trim-word[data-normal-kept='1']",
          );
          const scrollRect = scrollArea?.getBoundingClientRect();
          const firstContent = scrollArea?.firstElementChild;
          const firstContentGap = firstContent && scrollArea
            ? firstContent.offsetTop - scrollArea.clientTop
              - (parseFloat(getComputedStyle(scrollArea).paddingTop) || 0)
            : null;
          const firstHighlightTop = firstHighlight && scrollRect
            ? firstHighlight.getBoundingClientRect().top - scrollRect.top
            : null;
          const initialScrollTop = scrollArea?.scrollTop || 0;
          const summaryStyle = hookToggle ? getComputedStyle(hookToggle) : null;
          const summaryEllipsis = !!summaryStyle
            && summaryStyle.whiteSpace === 'nowrap'
            && summaryStyle.overflow === 'hidden'
            && summaryStyle.textOverflow === 'ellipsis';
          const summaryOverflowing = !!hookToggle
            && hookToggle.scrollWidth > hookToggle.clientWidth + 1;
          const summaryRect = hookToggle?.getBoundingClientRect();
          const hookHeadRect = hookToggle?.parentElement?.getBoundingClientRect();
          const hookActionsRect = form.querySelector('.clip-text-trim-hook-actions')
            ?.getBoundingClientRect();
          const summarySingleLine = !!summaryStyle && !!summaryRect
            && summaryRect.height <= (parseFloat(summaryStyle.lineHeight) || 20) * 1.5;
          const summaryWithinHook = !!summaryRect && !!hookHeadRect
            && summaryRect.left >= hookHeadRect.left - 1
            && summaryRect.right <= hookHeadRect.right + 1;
          const summaryFullWidth = !!summaryRect && !!hookHeadRect
            && Math.abs(summaryRect.left - hookHeadRect.left) <= 1
            && Math.abs(summaryRect.right - hookHeadRect.right) <= 1
            && summaryRect.width > 40;
          const controlsOnSecondRow = !!summaryRect && !!hookActionsRect
            && hookActionsRect.top >= summaryRect.bottom - 1;
          const summaryPresent = String(hookToggle?.textContent || '').startsWith('⚡ Hook ')
            && (hookToggle?.clientWidth || 0) > 40;
          const expectedHookText = highlighted
            .map(index => String(getGenerateV2WordTimestamps()[index]?.text || '').trim())
            .filter(Boolean)
            .join(' ');
          hookToggle?.click();
          const hookExpanded = hookToggle?.getAttribute('aria-expanded') === 'true'
            && !hookCopy?.classList.contains('d-none')
            && hookCopy?.textContent === expectedHookText;
          hookToggle?.click();
          const hookCompact = hookToggle?.getAttribute('aria-expanded') === 'false'
            && hookCopy?.classList.contains('d-none');
          const viewToggle = form.querySelector('[data-clip-trim-view-toggle]');
          viewToggle?.click();
          const fullWordCount = form.querySelectorAll('.clip-text-trim-word').length;
          const fullToggleText = form.querySelector('[data-clip-trim-view-toggle]')?.textContent || '';
          form.querySelector('[data-clip-trim-view-toggle]')?.click();
          const syntheticWords = Array.from({length: 150}, (_, index) => ({
            start: index,
            end: index + 0.5,
            text: `word${index}${index % 30 === 29 ? '.' : ''}`,
          }));
          const syntheticRange = {
            start: 90,
            end: 94.5,
            start_word_index: 90,
            end_word_index: 94,
          };
          const contextCapCase = clipTrimFocusedWordIntervals(
            syntheticWords,
            [syntheticRange],
            2,
            35,
          );
          const overlapCase = clipTrimFocusedWordIntervals(
            syntheticWords,
            [syntheticRange, {
              start: 100,
              end: 104.5,
              start_word_index: 100,
              end_word_index: 104,
            }],
            2,
            35,
          );
          return {
            planIndex: form.dataset.planIndex,
            initialHook,
            expectedSaved,
            highlighted,
            blockText: block?.textContent || '',
            transition: transition?.value || '',
            hasRemove: !!remove,
            focusedWordIndexes,
            expectedFocusedIndexes,
            expectedIntervalCount: expectedIntervals.length,
            gapCount: form.querySelectorAll('[data-clip-trim-gap]').length,
            viewportWidth: window.innerWidth,
            firstContentGap,
            firstHighlightTop,
            initialScrollTop,
            summaryEllipsis,
            summaryOverflowing,
            summarySingleLine,
            summaryWithinHook,
            summaryFullWidth,
            controlsOnSecondRow,
            summaryPresent,
            hookExpanded,
            hookCompact,
            fullWordCount,
            transcriptWordCount: getGenerateV2WordTimestamps().length,
            fullToggleText,
            contextCapCase,
            overlapCase,
          };
        }""",
        saved_plan,
    )
    assert not result.get("error"), result
    hook = result["initialHook"]
    expected_highlighted = list(range(hook["start_word_index"], hook["end_word_index"] + 1))
    assert result["highlighted"] == expected_highlighted, result
    assert "⚡ Hook" in result["blockText"], result
    assert result["transition"] == hook.get("transition", "flash"), result
    assert result["hasRemove"], result
    assert result["focusedWordIndexes"] == result["expectedFocusedIndexes"], result
    assert result["gapCount"] == max(0, result["expectedIntervalCount"] - 1), result
    assert result["firstContentGap"] is not None, result
    assert abs(result["firstContentGap"]) <= 3, result
    assert result["firstHighlightTop"] is not None, result
    if result["initialScrollTop"] > 0:
        assert 8 <= result["firstHighlightTop"] <= 30, result
    assert result["summaryEllipsis"], result
    assert result["summarySingleLine"], result
    assert result["summaryWithinHook"], result
    assert result["summaryFullWidth"], result
    assert result["controlsOnSecondRow"], result
    assert result["summaryPresent"], result
    assert result["hookExpanded"], result
    assert result["hookCompact"], result
    assert result["fullWordCount"] == result["transcriptWordCount"], result
    assert result["fullToggleText"] == "Back to focused view", result
    assert result["contextCapCase"] == [{
        "start": 55,
        "end": 129,
        "leadingEllipsis": True,
        "trailingEllipsis": True,
    }], result
    assert len(result["overlapCase"]) == 1, result

    if TRIM_FOCUSED_SMOKE_DIR:
        TRIM_FOCUSED_SMOKE_DIR.mkdir(parents=True, exist_ok=True)
        editor = page.locator(
            "[data-trim-focused-smoke-target='1'] [data-clip-text-trim-editor]"
        )
        page.wait_for_timeout(150)
        def capture_trim_frame(filename: str) -> None:
            editor.screenshot(path=str(TRIM_FOCUSED_SMOKE_DIR / filename))

        capture_trim_frame("trim-focused-open.png")
        sticky = page.evaluate(
            """() => {
              const form = document.querySelector('[data-trim-focused-smoke-target="1"]');
              const editor = form?.querySelector('[data-clip-text-trim-editor]');
              const fixed = form?.querySelector('[data-clip-trim-fixed]');
              const scroll = form?.querySelector('[data-clip-trim-scroll]');
              const before = fixed?.getBoundingClientRect().top;
              if (scroll) scroll.scrollTop = scroll.scrollHeight;
              return new Promise(resolve => requestAnimationFrame(() => resolve({
                before,
                after: fixed?.getBoundingClientRect().top,
                editorTop: editor?.getBoundingClientRect().top,
                editorScrollTop: editor?.scrollTop || 0,
                scrollTop: scroll?.scrollTop || 0,
              })));
            }""",
        )
        assert sticky["scrollTop"] > 0, sticky
        assert abs(sticky["after"] - sticky["before"]) <= 1, sticky
        assert sticky["editorScrollTop"] == 0, sticky
        assert abs(sticky["after"] - sticky["editorTop"]) <= 1, sticky
        capture_trim_frame("trim-focused-scrolled.png")

    page.evaluate(
        """() => {
          const form = document.querySelector('[data-trim-focused-smoke-target="1"]');
          const originalFetch = window.fetch.bind(window);
          window.__hookTrimSaveSmoke = null;
          window.fetch = async (input, options = {}) => {
            if (String(input) === String(form.dataset.editUrl)) {
              const body = new URLSearchParams(String(options.body || ''));
              window.__hookTrimSaveSmoke = JSON.parse(body.get('keep_ranges') || '[]');
              return new Response(JSON.stringify({success: true, message: 'Clip updated.'}), {
                status: 200, headers: {'Content-Type': 'application/json'},
              });
            }
            return originalFetch(input, options);
          };
          form.requestSubmit(form.querySelector('[data-edit-title-time-save]'));
        }""",
    )
    page.wait_for_function("() => Array.isArray(window.__hookTrimSaveSmoke)", timeout=5_000)
    saved = page.evaluate("() => window.__hookTrimSaveSmoke")
    assert saved == result["expectedSaved"], (saved, result["expectedSaved"])
    assert saved and saved[0].get("role") == "hook", saved
    assert saved[0].get("start_word_index") == hook["start_word_index"], saved
    assert saved[0].get("end_word_index") == hook["end_word_index"], saved
    assert saved[0].get("transition", "flash") == hook.get("transition", "flash"), saved
    _print_pass(
        variant,
        "saved hook trim is focused/compact, scrolls to kept text, and unchanged save preserves the plan",
    )


def _generate_layout_metrics(page: Page, tab: str) -> dict:
    return page.evaluate(
        """tab => {
          const rect = node => {
            const value = node?.getBoundingClientRect();
            return value ? {
              left: value.left,
              right: value.right,
              top: value.top,
              bottom: value.bottom,
              width: value.width,
              height: value.height,
            } : null;
          };
          const sidebar = document.querySelector('.vs-layout > .row > aside');
          const menu = sidebar?.querySelector('.vs-sidebar-menu');
          const main = document.querySelector('.vs-layout > .row > main.vs-content');
          const workbench = document.querySelector('[data-generate-v2-layout]');
          const right = document.querySelector(`[data-generate-v2-right="${tab}"].is-active`);
          const left = document.querySelector(
            `[data-generate-v2-panel="${tab}"].is-active`,
          );
          const media = tab === 'shorts'
            ? (document.querySelector('#generate-v2-selected-clip-mount .clip-card-media')
              || document.querySelector('[data-generate-v2-right="shorts"] .generate-v2-media-column'))
            : document.querySelector('[data-generate-v2-right="transcript"] [data-generate-v2-source-player-card]');
          const mediaVisual = tab === 'shorts'
            ? document.querySelector('[data-generate-v2-right="shorts"] .generate-v2-media-column > video')
            : document.querySelector('[data-generate-v2-right="transcript"] .trs-player-frame');
          const rightCard = right?.querySelector('.generate-v2-right-card');
          const sourceFrame = right?.querySelector('.trs-player-frame');
          const sourceMedia = sourceFrame?.querySelector('video, iframe');
          const schedule = right?.querySelector('.generate-v2-schedule-row');
          const actions = right?.querySelector('.generate-v2-primary-actions');
          const toggle = menu?.querySelector('.vs-generate-sidebar-toggle');
          const links = Array.from(menu?.querySelectorAll('.vs-sidebar-link') || []);
          const backdrop = document.querySelector('.vs-generate-sidebar-backdrop');
          const menuStyle = menu ? getComputedStyle(menu) : null;
          const backdropStyle = backdrop ? getComputedStyle(backdrop) : null;
          const rightRect = rect(right);
          const leftRect = rect(left);
          return {
            viewportWidth: window.innerWidth,
            sidebar: rect(sidebar),
            menu: rect(menu),
            main: rect(main),
            workbench: rect(workbench),
            right: rightRect,
            left: leftRect,
            media: rect(media),
            mediaVisual: rect(mediaVisual),
            schedule: rect(schedule),
            actions: rect(actions),
            rightCard: rect(rightCard),
            rightOverflow: rightCard ? rightCard.scrollHeight - rightCard.clientHeight : null,
            sourceFrame: rect(sourceFrame),
            sourceMedia: rect(sourceMedia),
            sourceOverflowX: sourceFrame ? sourceFrame.scrollWidth - sourceFrame.clientWidth : null,
            rightGap: rightRect ? window.innerWidth - rightRect.right : null,
            leftGap: rightRect && leftRect ? rightRect.left - leftRect.right : null,
            missingLabels: links.filter(link => !link.getAttribute('aria-label') || !link.getAttribute('title')).length,
            togglePresent: !!menu?.querySelector('.vs-generate-sidebar-toggle'),
            toggleIcon: toggle?.querySelector('.material-symbols-outlined')?.textContent?.trim() || '',
            toggleLabel: toggle?.getAttribute('aria-label') || '',
            toggleTitle: toggle?.getAttribute('title'),
            linksWithTitle: links.filter(link => !!link.getAttribute('title')).length,
            backdropVisible: !!backdrop?.classList.contains('is-visible'),
            backdropOpacity: backdropStyle?.opacity || '',
            menuBorderRight: menuStyle?.borderRightColor || '',
            menuShadow: menuStyle?.boxShadow || '',
            hookVisible: !!document.querySelector('#generate-v2-clip-editor-mount [data-clip-trim-hook-block]'),
            storageKey: menu?.dataset.generateRailStorageKey || '',
          };
        }""",
        tab,
    )


def _assert_generate_layout_widths(
    page: Page,
    variant: str,
    saved_plan: dict,
    width: int,
    height: int,
) -> None:
    mounted_plan_index = page.evaluate(
        """async savedPlan => {
          const savedHook = (savedPlan.ranges || []).find(part => part?.role === 'hook');
          let matchingForm = Array.from(document.querySelectorAll('[data-edit-title-time-form]')).find(form => {
            try {
              return JSON.parse(form.dataset.initialKeepRanges || '[]')
                .some(part => part?.role === 'hook'
                  && Number(part.start_word_index) === Number(savedHook?.start_word_index)
                  && Number(part.end_word_index) === Number(savedHook?.end_word_index));
            } catch (_) {
              return false;
            }
          });
          const planIndex = String(matchingForm?.dataset.planIndex || `layout-smoke-${savedPlan.plan_index}`);
          const previewPlanIndex = String(
            document.querySelector('.clip-card.is-active[data-plan-index]')?.dataset.planIndex
            || document.querySelector('.clip-card[data-plan-index]')?.dataset.planIndex
            || planIndex,
          );
          await window.setGenerateV2ActiveTab('shorts', {
            persist: false,
            selectedPlanIndex: previewPlanIndex,
          });
          if (!matchingForm) {
            matchingForm = document.createElement('form');
            matchingForm.className = 'clip-rail-edit-form is-mounted-in-v2-editor';
            matchingForm.dataset.editTitleTimeForm = '1';
            matchingForm.dataset.planIndex = planIndex;
            matchingForm.dataset.editUrl = `/smoke/edit/${planIndex}`;
            matchingForm.dataset.initialStart = String(savedPlan.start);
            matchingForm.dataset.initialEnd = String(savedPlan.end);
            matchingForm.dataset.initialKeepRanges = JSON.stringify(savedPlan.ranges);
            matchingForm.dataset.readonly = '0';
            matchingForm.innerHTML = `
              <div style="display:none">
                <input name="title" value="">
                <input name="start" data-edit-start-input>
                <input name="end" data-edit-end-input>
                <input name="keep_ranges" data-edit-keep-ranges-input>
                <input name="selection_source" value="transcript_words">
                <div data-edit-duration-label></div>
                <div data-edit-duration-warning></div>
                <div data-edit-title-time-error></div>
              </div>
              <div class="clip-text-trim-editor" data-clip-text-trim-editor></div>
              <div class="generate-v2-clip-editor-footer">
                <div class="generate-v2-clip-editor-footer-left">
                  <button type="button" class="btn btn-sm generate-v2-editor-delete-clip-btn">Delete clip</button>
                </div>
                <div class="generate-v2-clip-editor-footer-right">
                  <button type="submit" class="btn btn-sm btn-primary" data-edit-title-time-save>Save</button>
                </div>
              </div>
            `;
            matchingForm.querySelector('[name="title"]').value = savedPlan.title;
            matchingForm.querySelector('[data-edit-start-input]').value = String(savedPlan.start);
            matchingForm.querySelector('[data-edit-end-input]').value = String(savedPlan.end);
            document.body.appendChild(matchingForm);
            initGenerateV2ClipTitleTimeEditors();
          }
          if (!matchingForm.querySelector('.generate-v2-clip-editor-footer')) {
            matchingForm.insertAdjacentHTML('beforeend', `
              <div class="generate-v2-clip-editor-footer">
                <div class="generate-v2-clip-editor-footer-left">
                  <button type="button" class="btn btn-sm generate-v2-editor-delete-clip-btn">Delete clip</button>
                </div>
                <div class="generate-v2-clip-editor-footer-right">
                  <button type="submit" class="btn btn-sm btn-primary" data-edit-title-time-save>Save</button>
                </div>
              </div>
            `);
          }
          const editorMount = document.getElementById('generate-v2-clip-editor-mount');
          if (editorMount && !editorMount.contains(matchingForm)) {
            editorMount.replaceChildren(matchingForm);
          }
          document.getElementById('generate-v2-clip-editor-empty')?.classList.add('d-none');
          renderClipTextTrimEditor(matchingForm);
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          window.scrollTo(0, 0);
          return planIndex;
        }""",
        saved_plan,
    )
    page.wait_for_function(
        """planIndex => {
          const active = document.querySelector('[data-generate-v2-right="shorts"].is-active');
          const form = document.querySelector(`#generate-v2-clip-editor-mount [data-edit-title-time-form][data-plan-index="${planIndex}"]`);
          return !!active && !!form?.querySelector('[data-clip-trim-hook-block]');
        }""",
        arg=mounted_plan_index,
        timeout=10_000,
    )
    page.wait_for_timeout(180)
    shorts = _generate_layout_metrics(page, "shorts")
    assert shorts["sidebar"] and abs(shorts["sidebar"]["width"] - 64) <= 1, shorts
    assert shorts["menu"] and abs(shorts["menu"]["width"] - 64) <= 1, shorts
    assert shorts["right"] and abs(shorts["right"]["width"] - 380) <= 1, shorts
    assert shorts["rightGap"] is not None and abs(shorts["rightGap"]) <= 1, shorts
    assert shorts["leftGap"] is not None and abs(shorts["leftGap"]) <= 1, shorts
    assert shorts["missingLabels"] == 0, shorts
    assert shorts["togglePresent"], shorts
    assert shorts["hookVisible"], shorts
    assert shorts["storageKey"], shorts
    assert shorts["media"], shorts
    assert shorts["mediaVisual"], shorts
    assert abs(
        shorts["mediaVisual"]["width"] / shorts["mediaVisual"]["height"] - 9 / 16
    ) <= 0.01, shorts
    assert shorts["schedule"] and shorts["actions"] and shorts["rightCard"], shorts
    assert shorts["actions"]["bottom"] <= shorts["rightCard"]["bottom"] + 1, shorts

    trim_readability = page.evaluate(
        """() => {
          const form = document.querySelector('#generate-v2-clip-editor-mount [data-edit-title-time-form]');
          const editor = form?.querySelector('[data-clip-text-trim-editor]');
          const scroll = form?.querySelector('[data-clip-trim-scroll]');
          const footer = form?.querySelector('.generate-v2-clip-editor-footer');
          const muted = form?.querySelector('.clip-text-trim-word.is-muted:not(.is-hook)');
          const kept = form?.querySelector('.clip-text-trim-word[data-normal-kept="1"]:not(.is-hook)');
          const hook = form?.querySelector('.clip-text-trim-word.is-hook');
          const scrollStyle = scroll ? getComputedStyle(scroll) : null;
          const mutedStyle = muted ? getComputedStyle(muted) : null;
          const keptStyle = kept ? getComputedStyle(kept) : null;
          const editorRect = editor?.getBoundingClientRect();
          const footerRect = footer?.getBoundingClientRect();
          const probe = document.createElement('span');
          probe.style.cssText = 'position:absolute;visibility:hidden;width:75ch;font:inherit';
          scroll?.appendChild(probe);
          const maxTextWidth = probe.getBoundingClientRect().width;
          probe.remove();
          return {
            fontSize: scrollStyle?.fontSize || '',
            lineHeight: scrollStyle?.lineHeight || '',
            wordSpacing: scrollStyle?.wordSpacing || '',
            textWidth: scroll ? scroll.clientWidth
              - (parseFloat(scrollStyle.paddingLeft) || 0)
              - (parseFloat(scrollStyle.paddingRight) || 0) : 0,
            maxTextWidth,
            mutedColor: mutedStyle?.color || '',
            mutedDecoration: mutedStyle?.textDecorationLine || '',
            keptColor: keptStyle?.color || '',
            hasHookHighlight: !!hook && getComputedStyle(hook).backgroundColor !== 'rgba(0, 0, 0, 0)',
            footerGap: editorRect && footerRect ? footerRect.top - editorRect.bottom : null,
            editorHeight: editorRect?.height || 0,
          };
        }"""
    )
    assert trim_readability["fontSize"] == "17px", trim_readability
    assert abs(float(trim_readability["lineHeight"].removesuffix("px")) - 29.75) <= 0.2, trim_readability
    assert trim_readability["wordSpacing"] == "1px", trim_readability
    assert trim_readability["textWidth"] <= trim_readability["maxTextWidth"] + 2, trim_readability
    assert trim_readability["mutedColor"] == "rgb(91, 101, 115)", trim_readability
    assert trim_readability["mutedDecoration"] == "none", trim_readability
    assert trim_readability["keptColor"] == "rgb(243, 244, 246)", trim_readability
    assert trim_readability["footerGap"] is not None and trim_readability["footerGap"] <= 12, trim_readability

    if GENERATE_LAYOUT_SMOKE_DIR:
        GENERATE_LAYOUT_SMOKE_DIR.mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(GENERATE_LAYOUT_SMOKE_DIR / f"your-clips-hook-{width}x{height}.png"),
            full_page=False,
        )

    normal_clip = page.evaluate(
        """() => {
          const form = document.querySelector('#generate-v2-clip-editor-mount [data-edit-title-time-form]');
          const input = form?.querySelector('[data-edit-keep-ranges-input]');
          if (!form || !input) return false;
          const ranges = JSON.parse(input.value || '[]').filter(part => part?.role !== 'hook');
          if (!ranges.length) return false;
          input.value = JSON.stringify(ranges);
          renderClipTextTrimEditor(form);
          return !form.querySelector('[data-clip-trim-hook-block]');
        }"""
    )
    assert normal_clip, trim_readability
    page.wait_for_timeout(100)
    if GENERATE_LAYOUT_SMOKE_DIR:
        page.screenshot(
            path=str(GENERATE_LAYOUT_SMOKE_DIR / f"your-clips-normal-{width}x{height}.png"),
            full_page=False,
        )

    menu = page.locator(".vs-layout > .row > aside .vs-sidebar-menu")
    before_main_left = shorts["main"]["left"]
    before_workbench_width = shorts["workbench"]["width"]
    menu.hover()
    page.wait_for_timeout(220)
    expanded = _generate_layout_metrics(page, "shorts")
    assert expanded["menu"]["width"] >= 230, expanded
    assert abs(expanded["main"]["left"] - before_main_left) <= 1, expanded
    assert abs(expanded["workbench"]["width"] - before_workbench_width) <= 1, expanded
    assert expanded["toggleIcon"] == "chevron_left", expanded
    assert expanded["toggleLabel"] == "Collapse navigation", expanded
    assert expanded["toggleTitle"] is None, expanded
    assert expanded["linksWithTitle"] == 0, expanded
    assert expanded["backdropVisible"] and expanded["backdropOpacity"] == "1", expanded
    assert expanded["menuBorderRight"] == "rgb(39, 49, 63)", expanded
    assert expanded["menuShadow"] != "none", expanded
    if GENERATE_LAYOUT_SMOKE_DIR:
        page.screenshot(
            path=str(GENERATE_LAYOUT_SMOKE_DIR / f"sidebar-expanded-{width}x{height}.png"),
            full_page=False,
        )

    page.locator(".vs-generate-sidebar-backdrop").click(position={"x": width - 20, "y": height - 20})
    page.wait_for_timeout(220)
    backdrop_collapsed = _generate_layout_metrics(page, "shorts")
    assert not backdrop_collapsed["backdropVisible"], backdrop_collapsed
    assert backdrop_collapsed["menu"]["width"] <= 65, backdrop_collapsed
    assert backdrop_collapsed["linksWithTitle"] == len(
        page.locator(".vs-layout > .row > aside .vs-sidebar-link").all()
    ), backdrop_collapsed

    toggle = page.locator(".vs-generate-sidebar-toggle")
    toggle.click()
    page.wait_for_timeout(50)
    stored = page.evaluate(
        """key => ({
          value: window.localStorage.getItem(key),
          pinned: document.querySelector('.vs-sidebar-menu')?.classList.contains('is-pinned-expanded'),
        })""",
        shorts["storageKey"],
    )
    assert stored == {"value": "expanded", "pinned": True}, stored
    toggle.click()
    page.evaluate("() => document.activeElement?.blur()")
    page.mouse.move(width - 4, height - 4)
    page.wait_for_timeout(220)
    stored = page.evaluate(
        """key => ({
          value: window.localStorage.getItem(key),
          pinned: document.querySelector('.vs-sidebar-menu')?.classList.contains('is-pinned-expanded'),
        })""",
        shorts["storageKey"],
    )
    assert stored == {"value": "collapsed", "pinned": False}, stored
    collapsed = _generate_layout_metrics(page, "shorts")
    assert collapsed["toggleIcon"] == "chevron_right", collapsed
    assert collapsed["toggleLabel"] == "Expand navigation", collapsed
    assert collapsed["toggleTitle"] == "Expand navigation", collapsed

    page.evaluate(
        """async () => {
          await window.setGenerateV2ActiveTab('transcript', {persist: false});
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          window.scrollTo(0, 0);
        }"""
    )
    page.wait_for_function(
        """() => !!document.querySelector('[data-generate-v2-right="transcript"].is-active')""",
        timeout=10_000,
    )
    page.wait_for_timeout(180)
    transcript = _generate_layout_metrics(page, "transcript")
    assert transcript["right"] and abs(transcript["right"]["width"] - 380) <= 1, transcript
    assert transcript["rightGap"] is not None and abs(transcript["rightGap"]) <= 1, transcript
    assert transcript["leftGap"] is not None and abs(transcript["leftGap"]) <= 1, transcript
    assert transcript["media"] and transcript["media"]["width"] >= 340, transcript
    assert transcript["sourceFrame"] and transcript["sourceMedia"], transcript
    assert transcript["sourceFrame"]["right"] <= transcript["right"]["right"] + 1, transcript
    assert transcript["sourceMedia"]["right"] <= transcript["right"]["right"] + 1, transcript
    assert transcript["sourceMedia"]["right"] <= width + 1, transcript
    assert transcript["sourceOverflowX"] is not None and transcript["sourceOverflowX"] <= 1, transcript
    assert abs(
        transcript["sourceFrame"]["width"] / transcript["sourceFrame"]["height"] - 16 / 9
    ) <= 0.01, transcript
    make_clip_readability = page.evaluate(
        """() => {
          const documentEl = document.querySelector('[data-generate-v2-text-document]');
          const transcriptPanel = document.querySelector('[data-generate-v2-panel="transcript"].is-active');
          const transcriptCard = document.querySelector('[data-generate-v2-transcript-card]');
          const paragraph = documentEl?.querySelector('.generate-v2-text-paragraph');
          const timestamp = documentEl?.querySelector('.generate-v2-text-time');
          const documentStyle = documentEl ? getComputedStyle(documentEl) : null;
          const paragraphStyle = paragraph ? getComputedStyle(paragraph) : null;
          const timestampStyle = timestamp ? getComputedStyle(timestamp) : null;
          const probe = document.createElement('span');
          probe.style.cssText = 'position:absolute;visibility:hidden;width:75ch;font:inherit';
          paragraph?.appendChild(probe);
          const maxTextWidth = probe.getBoundingClientRect().width;
          probe.remove();
          return {
            fontSize: documentStyle?.fontSize || '',
            lineHeight: documentStyle?.lineHeight || '',
            wordSpacing: documentStyle?.wordSpacing || '',
            paragraphWidth: paragraph?.getBoundingClientRect().width || 0,
            maxTextWidth,
            paragraphLeft: paragraph?.getBoundingClientRect().left || 0,
            documentLeft: documentEl?.getBoundingClientRect().left || 0,
            documentPaddingLeft: parseFloat(documentStyle?.paddingLeft || '0') || 0,
            timestampFontSize: timestampStyle?.fontSize || '',
            timestampDisplay: timestampStyle?.display || '',
            paragraphMaxWidth: paragraphStyle?.maxWidth || '',
            documentRight: documentEl?.getBoundingClientRect().right || 0,
            panelRight: transcriptPanel?.getBoundingClientRect().right || 0,
            cardWidth: transcriptCard?.getBoundingClientRect().width || 0,
            panelWidth: transcriptPanel?.getBoundingClientRect().width || 0,
          };
        }"""
    )
    assert make_clip_readability["fontSize"] == "17px", make_clip_readability
    assert abs(float(make_clip_readability["lineHeight"].removesuffix("px")) - 29.75) <= 0.2, make_clip_readability
    assert make_clip_readability["wordSpacing"] == "1px", make_clip_readability
    assert make_clip_readability["paragraphWidth"] <= make_clip_readability["maxTextWidth"] + 2, make_clip_readability
    assert abs(
        make_clip_readability["paragraphLeft"]
        - make_clip_readability["documentLeft"]
        - make_clip_readability["documentPaddingLeft"]
    ) <= 2, make_clip_readability
    assert make_clip_readability["paragraphMaxWidth"].endswith("px"), make_clip_readability
    assert make_clip_readability["timestampFontSize"], make_clip_readability
    assert make_clip_readability["timestampDisplay"] != "none", make_clip_readability
    assert abs(make_clip_readability["documentRight"] - make_clip_readability["panelRight"]) <= 2, make_clip_readability
    assert abs(make_clip_readability["cardWidth"] - make_clip_readability["panelWidth"]) <= 2, make_clip_readability

    selection_popup = page.evaluate(
        """() => {
          const documentEl = document.querySelector('[data-generate-v2-text-document]');
          const words = Array.from(documentEl?.querySelectorAll('.generate-v2-text-word') || []);
          if (words.length < 2) return {error: 'not enough transcript words'};
          const selection = window.getSelection();
          const range = document.createRange();
          range.setStart(words[0].firstChild, 0);
          range.setEnd(words[1].firstChild, words[1].firstChild.textContent.length);
          selection.removeAllRanges();
          selection.addRange(range);
          documentEl.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
          const toolbar = document.getElementById('generate-v2-text-toolbar');
          const toolbarRect = toolbar?.getBoundingClientRect();
          const selectionRect = range.getBoundingClientRect();
          return {
            visible: !!toolbar?.classList.contains('is-visible'),
            toolbar: toolbarRect ? {left: toolbarRect.left, right: toolbarRect.right, top: toolbarRect.top} : null,
            selection: {left: selectionRect.left, top: selectionRect.top},
            viewportWidth: window.innerWidth,
          };
        }"""
    )
    assert not selection_popup.get("error"), selection_popup
    assert selection_popup["visible"] and selection_popup["toolbar"], selection_popup
    assert selection_popup["toolbar"]["left"] >= 8, selection_popup
    assert selection_popup["toolbar"]["right"] <= selection_popup["viewportWidth"], selection_popup
    assert selection_popup["toolbar"]["top"] <= selection_popup["selection"]["top"], selection_popup
    page.evaluate(
        """() => {
          window.getSelection()?.removeAllRanges();
          document.getElementById('generate-v2-text-toolbar')?.classList.remove('is-visible');
        }"""
    )
    if GENERATE_LAYOUT_SMOKE_DIR:
        page.screenshot(
            path=str(GENERATE_LAYOUT_SMOKE_DIR / f"make-a-clip-{width}x{height}.png"),
            full_page=False,
        )

    preview_started = page.evaluate(
        """async () => {
          const words = getGenerateV2TranscriptWords();
          if (!words.length || typeof window.__generateV2SetTextParts !== 'function') {
            return false;
          }
          const first = 0;
          let last = Math.min(words.length - 1, 1);
          while (last + 1 < words.length && Number(words[last]?.end || 0) - Number(words[first]?.start || 0) < 8) {
            last += 1;
          }
          window.__generateV2SetTextParts([{
            start: Number(words[first]?.start || 0),
            end: Number(words[last]?.end || words[last]?.start || 0),
            start_word_index: first,
            end_word_index: last,
          }]);
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          const button = document.querySelector('[data-generate-v2-text-preview-all]');
          if (!button || button.disabled) return false;
          button.click();
          return true;
        }"""
    )
    assert preview_started, transcript
    page.wait_for_function(
        """() => {
          const controls = document.querySelector('[data-generate-v2-text-preview-controls]');
          return controls && !controls.classList.contains('d-none');
        }""",
        timeout=10_000,
    )
    page.wait_for_timeout(180)
    playing = _generate_layout_metrics(page, "transcript")
    assert playing["sourceFrame"]["right"] <= playing["right"]["right"] + 1, playing
    assert playing["sourceMedia"]["right"] <= width + 1, playing
    assert playing["sourceOverflowX"] <= 1, playing
    if GENERATE_LAYOUT_SMOKE_DIR:
        page.screenshot(
            path=str(GENERATE_LAYOUT_SMOKE_DIR / f"make-a-clip-playing-{width}x{height}.png"),
            full_page=False,
        )
    _print_pass(
        variant,
        "preview actions fit the viewport and the 64px rail toggle matches its visible state",
    )


def _assert_trim_adds_hook_from_removed_words(page: Page, variant: str) -> None:
    result = page.evaluate(
        """() => {
          const words = getGenerateV2WordTimestamps();
          if (words.length < 40) return {error: 'not enough transcript words'};
          const selectedFirst = 15;
          const selectedLast = 18;
          const normalIndexes = new Set(Array.from({length: 40}, (_, index) => index)
            .filter(index => index < selectedFirst || index > selectedLast));
          const initialRanges = rangesFromWordIndexes(words, normalIndexes);
          const form = document.createElement('form');
          form.dataset.editTitleTimeForm = '1';
          form.dataset.planIndex = 'trim-hook-smoke';
          form.dataset.editUrl = '/smoke/edit/trim-hook-smoke';
          form.dataset.initialStart = String(initialRanges[0].start);
          form.dataset.initialEnd = String(initialRanges[initialRanges.length - 1].end);
          form.dataset.initialKeepRanges = JSON.stringify(initialRanges);
          form.dataset.readonly = '0';
          form.innerHTML = `
            <input name="title" value="Trim hook smoke">
            <input name="start" data-edit-start-input value="${initialRanges[0].start}">
            <input name="end" data-edit-end-input value="${initialRanges[initialRanges.length - 1].end}">
            <input name="keep_ranges" data-edit-keep-ranges-input value='${JSON.stringify(initialRanges)}'>
            <input name="selection_source" value="transcript_words">
            <div data-clip-timing-label>initial summary</div>
            <div data-clip-text-trim-editor></div>
            <div data-edit-duration-label></div>
            <div data-edit-duration-warning></div>
            <div data-edit-title-time-error></div>
            <button type="submit" data-edit-title-time-save>Save</button>`;
          document.body.appendChild(form);
          initGenerateV2ClipTitleTimeEditors();
          renderClipTextTrimEditor(form);
          const editor = form.querySelector('[data-clip-text-trim-editor]');
          const first = editor.querySelector(`[data-word-index='${selectedFirst}']`);
          const last = editor.querySelector(`[data-word-index='${selectedLast}']`);
          if (!first?.classList.contains('is-muted') || !last?.classList.contains('is-muted')) {
            return {error: 'selected words are not struck through'};
          }
          const durationBefore = clipKeepRangesDuration(initialRanges);
          const selection = window.getSelection();
          const domRange = document.createRange();
          domRange.setStart(first.firstChild, 0);
          domRange.setEnd(last.firstChild, last.firstChild.length);
          selection.removeAllRanges();
          selection.addRange(domRange);
          editor.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
          const hookButton = document.querySelector("#clip-text-trim-toolbar [data-trim-action='hook']");
          const hookButtonVisible = !!hookButton && !hookButton.classList.contains('d-none');
          hookButton?.click();
          const ranges = JSON.parse(form.querySelector('[data-edit-keep-ranges-input]').value || '[]');
          const hook = ranges[0];
          const normalRanges = ranges.filter(part => part.role !== 'hook');
          const normalIndexesAfter = Array.from(rangesToWordIndexSet(words, normalRanges));
          return {
            hookButtonVisible,
            ranges,
            selectedFirst,
            selectedLast,
            hookBlock: form.querySelector('[data-clip-trim-hook-block]')?.textContent || '',
            selectedNowKept: Array.from({length: selectedLast - selectedFirst + 1}, (_, offset) => selectedFirst + offset)
              .every(index => normalIndexesAfter.includes(index)),
            durationBefore,
            durationAfter: clipKeepRangesDuration(ranges),
            durationLabel: form.querySelector('[data-edit-duration-label]')?.textContent || '',
            summary: form.querySelector('[data-clip-timing-label]')?.textContent || '',
            hookFirst: hook?.start_word_index,
            hookLast: hook?.end_word_index,
          };
        }"""
    )
    assert not result.get("error"), result
    assert result["hookButtonVisible"], result
    assert result["ranges"] and result["ranges"][0].get("role") == "hook", result
    assert result["hookFirst"] == result["selectedFirst"], result
    assert result["hookLast"] == result["selectedLast"], result
    assert result["selectedNowKept"], result
    assert "⚡ Hook" in result["hookBlock"], result
    assert result["durationAfter"] > result["durationBefore"], result
    assert result["durationLabel"].startswith("Duration "), result
    assert result["summary"] != "initial summary", result

    page.evaluate(
        """() => {
          const form = document.querySelector("[data-edit-title-time-form][data-plan-index='trim-hook-smoke']");
          const originalFetch = window.fetch.bind(window);
          window.__trimAddHookSaveSmoke = null;
          window.fetch = async (input, options = {}) => {
            if (String(input) === String(form.dataset.editUrl)) {
              const body = new URLSearchParams(String(options.body || ''));
              window.__trimAddHookSaveSmoke = JSON.parse(body.get('keep_ranges') || '[]');
              return new Response(JSON.stringify({success: true, message: 'Clip updated.'}), {
                status: 200, headers: {'Content-Type': 'application/json'},
              });
            }
            return originalFetch(input, options);
          };
          form.requestSubmit(form.querySelector('[data-edit-title-time-save]'));
        }"""
    )
    page.wait_for_function("() => Array.isArray(window.__trimAddHookSaveSmoke)", timeout=5_000)
    saved = page.evaluate("() => window.__trimAddHookSaveSmoke")
    assert saved and saved[0].get("role") == "hook", saved
    assert saved[0].get("start_word_index") == result["selectedFirst"], saved
    assert saved[0].get("end_word_index") == result["selectedLast"], saved
    selected = set(range(result["selectedFirst"], result["selectedLast"] + 1))
    normal_parts = [part for part in saved if part.get("role") != "hook"]
    covered = set()
    for part in normal_parts:
        covered.update(range(part["start_word_index"], part["end_word_index"] + 1))
    assert selected <= covered, saved
    _print_pass(variant, "trim Hook restores removed words, updates summary, and saves hook first")


def _assert_trim_selection_keeps_exact_first_word(page: Page, variant: str) -> None:
    result = page.evaluate(
        """() => {
          const words = typeof getGenerateV2WordTimestamps === 'function'
            ? getGenerateV2WordTimestamps() : [];
          if (words.length < 3) return {skipped: 'no transcript words'};
          const first = 1;
          const last = Math.min(words.length - 1, 3);
          const ranges = typeof selectionToClipKeepRanges === 'function'
            ? selectionToClipKeepRanges(words, [{
            start: Number(words[0].start), end: Number(words[last].end)
          }], [first, last], 'keep-only') : null;
          return {first, last, ranges: ranges?.ranges || []};
        }"""
    )
    assert not result.get("skipped"), result
    ranges = result["ranges"]
    assert ranges and ranges[0]["start_word_index"] == result["first"], result
    assert ranges[0]["end_word_index"] == result["last"], result
    _print_pass(variant, "trim-view selection starts at the exact selected word")


def _assert_trim_restore_keeps_only_selected_words(page: Page, variant: str) -> None:
    result = page.evaluate(
        """() => {
          const words = typeof getGenerateV2WordTimestamps === 'function'
            ? getGenerateV2WordTimestamps() : [];
          if (words.length < 10) return {skipped: 'not enough transcript words'};
          const removedFirst = 4;
          const removedLast = 7;
          const initiallyKept = new Set(words.map((_, index) => index)
            .filter(index => index < removedFirst || index > removedLast));
          const initialRanges = rangesFromWordIndexes(words, initiallyKept);

          const editor = document.createElement('div');
          for (let index = removedFirst; index <= removedLast; index += 1) {
            const span = document.createElement('span');
            span.dataset.wordIndex = String(index);
            span.textContent = String(words[index].text || `word-${index}`);
            editor.appendChild(span);
          }
          document.body.appendChild(editor);
          const selectedFirst = editor.querySelector(`[data-word-index='${removedFirst + 1}']`);
          const selectedLast = editor.querySelector(`[data-word-index='${removedFirst + 2}']`);
          const selection = window.getSelection();
          const domRange = document.createRange();
          domRange.setStart(selectedFirst.firstChild, Math.min(1, selectedFirst.textContent.length));
          domRange.setEnd(selectedLast.firstChild, Math.max(1, selectedLast.textContent.length - 1));
          selection.removeAllRanges();
          selection.addRange(domRange);
          const selected = normalizeWordSelectionFromEditor(editor);
          const restored = selectionToClipKeepRanges(words, initialRanges, selected, 'restore');
          const restoredIndexes = Array.from(rangesToWordIndexSet(words, restored?.ranges || []));
          const mixed = selectionToClipKeepRanges(
            words, initialRanges, [removedFirst - 1, removedFirst, removedFirst + 1], 'restore');
          const mixedIndexes = Array.from(rangesToWordIndexSet(words, mixed?.ranges || []));
          const savedJson = JSON.stringify(restored?.ranges || []);
          const reloadedIndexes = Array.from(rangesToWordIndexSet(
            words, normalizeClipKeepRanges(JSON.parse(savedJson))));
          const removeSelected = [removedFirst - 2, removedFirst - 1];
          const removed = selectionToClipKeepRanges(words, initialRanges, removeSelected, 'remove');
          const removedIndexes = Array.from(rangesToWordIndexSet(words, removed?.ranges || []));
          editor.remove();
          selection.removeAllRanges();
          return {selected, restoredIndexes, mixedIndexes, reloadedIndexes, removedIndexes, removeSelected,
            removedFirst, removedLast, wordCount: words.length};
        }"""
    )
    assert not result.get("skipped"), result
    expected_selected = [result["removedFirst"] + 1, result["removedFirst"] + 2]
    expected_restored = [
        index for index in range(result["wordCount"])
        if index < result["removedFirst"] or index > result["removedLast"]
        or index in expected_selected
    ]
    expected_initial = [
        index for index in range(result["wordCount"])
        if index < result["removedFirst"] or index > result["removedLast"]
    ]
    expected_mixed = sorted(set(expected_initial + [result["removedFirst"], result["removedFirst"] + 1]))
    expected_after_remove = [index for index in expected_initial if index not in result["removeSelected"]]
    assert result["selected"] == expected_selected, result
    assert result["restoredIndexes"] == expected_restored, result
    assert result["mixedIndexes"] == expected_mixed, result
    assert result["reloadedIndexes"] == expected_restored, result
    assert result["removedIndexes"] == expected_after_remove, result
    _print_pass(variant, "trim Restore snaps partial words and restores only selected removed words")
    _print_pass(variant, "trim Restore exact kept ranges survive save/reload serialization")
    _print_pass(variant, "trim Restore in mixed selection changes only removed words")
    _print_pass(variant, "trim Remove changes only selected kept words")


def _assert_stubbed_regenerate(page: Page, variant: str) -> None:
    card = page.locator(".clip-card:has(video):has(.generate-v2-regenerate-btn)").first
    if card.count() == 0:
        # The smoke server may not have the production media mount, even when
        # the selected clip is rendered in production. Hydrate one existing
        # card with the same controls so the real regenerate client flow can
        # still be exercised without starting a render.
        card = page.locator(".clip-card[data-plan-index]").first
        if card.count() == 0:
            page.evaluate(
                """() => {
                  const repository = document.getElementById('clip-card-repository')
                    || document.getElementById('clip-management-panel');
                  if (!repository) throw new Error('Smoke page has no clip card repository');
                  const card = document.createElement('div');
                  card.className = 'clip-card';
                  card.dataset.planIndex = 'smoke-regenerate';
                  card.dataset.regenerateUrl = `${window.location.pathname}/clip/smoke-regenerate/regenerate`;
                  card.innerHTML = '<div class="clip-card-media"></div>';
                  repository.appendChild(card);
                }"""
            )
            card = page.locator(".clip-card[data-plan-index='smoke-regenerate']")
        assert card.count() == 1, "Could not prepare a clip card for regenerate smoke testing"
        card.evaluate(
            """card => {
              card.dataset.status = 'created';
              card.dataset.outdated = '0';
              if (!card.dataset.regenerateUrl) {
                card.dataset.regenerateUrl = `${window.location.pathname}/clip/${card.dataset.planIndex}/regenerate`;
              }
              const media = card.querySelector('.clip-card-media');
              if (!media) throw new Error('Smoke clip card has no media container');
              media.innerHTML = `
                <div class="generate-v2-media-shell">
                  <div class="generate-v2-media-column">
                    <video src="/smoke-initial.mp4?v=smoke-regenerate-v1"
                      poster="/smoke-initial.jpg?v=smoke-regenerate-v1"></video>
                    <div class="generate-v2-render-overlay d-none">
                      <span class="generate-v2-render-overlay-label"></span>
                    </div>
                    <div class="clip-card-media-actions generate-v2-primary-actions">
                      <a class="generate-v2-open-btn" href="/smoke-initial.mp4?v=smoke-regenerate-v1"></a>
                      <a class="generate-v2-download-btn" href="/smoke-download?v=smoke-regenerate-v1"></a>
                      <button type="button" class="generate-v2-regenerate-btn"
                        data-plan-index="${card.dataset.planIndex}"
                        data-regenerate-url="${card.dataset.regenerateUrl}">
                        <i class="bi bi-arrow-clockwise"></i><span>Regenerate</span>
                      </button>
                    </div>
                  </div>
                </div>`;
              initGenerateV2RegenerateControls();
            }"""
        )
    plan_index = str(card.get_attribute("data-plan-index") or "").strip()
    assert plan_index, "Rendered clip card has no plan index"
    initial_src = str(card.locator("video").get_attribute("src") or "")
    initial_poster = str(card.locator("video").get_attribute("poster") or "")
    assert initial_src, "Rendered clip card has no video URL"
    new_version = "smoke-regenerate-v2"
    separator = "&" if "?" in initial_src else "?"
    new_src = f"{initial_src}{separator}smoke_version={new_version}"
    poster_separator = "&" if "?" in initial_poster else "?"
    new_poster = (
        f"{initial_poster}{poster_separator}smoke_version={new_version}"
        if initial_poster else ""
    )
    status_calls = {"count": 0}

    def fulfill_regenerate(route) -> None:
        route.fulfill(
            status=202,
            content_type="application/json",
            body='{"success":true,"job_id":"stub-regenerate-job","status":"processing"}',
        )

    def fulfill_status(route) -> None:
        status_calls["count"] += 1
        if status_calls["count"] == 1:
            route.fulfill(
                status=200,
                content_type="application/json",
                body='{"id":"stub-regenerate-job","status":"processing"}',
            )
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            json={
                "id": "stub-regenerate-job",
                "status": "done",
                "media": {
                    "plan_index": plan_index,
                    "clip_filename": f"stub-{plan_index}.mp4",
                    "media_version": new_version,
                    "video_url": new_src,
                    "poster_url": new_poster,
                    "download_url": f"/stub-download/{plan_index}?v={new_version}",
                    "needs_regenerate": False,
                    "regenerate_reason": "",
                },
            },
        )

    regenerate_pattern = "**/video_shorts/generate/*/clip/*/regenerate"
    status_pattern = "**/*stub-regenerate-job*"
    # The terminal handler refreshes the card from the page before reapplying
    # terminal media. Make that stubbed server page represent the completed
    # render, as the real endpoint does.
    page_html = page.content()
    page_html = page_html.replace(
        f'data-plan-index="{plan_index}"',
        f'data-plan-index="{plan_index}" data-media-version="{new_version}"',
    )
    for old_url, completed_url in ((initial_src, new_src), (initial_poster, new_poster)):
        if not old_url or not completed_url:
            continue
        page_html = page_html.replace(old_url, completed_url)
        page_html = page_html.replace(
            old_url.replace("&", "&amp;"), completed_url.replace("&", "&amp;")
        )

    def fulfill_page_refresh(route) -> None:
        route.fulfill(status=200, content_type="text/html", body=page_html)

    page.route(regenerate_pattern, fulfill_regenerate)
    page.route(status_pattern, fulfill_status)
    page.route(page.url, fulfill_page_refresh)
    page.on("dialog", lambda dialog: dialog.accept())
    try:
        card.locator(".generate-v2-regenerate-btn").evaluate("button => button.click()")
        for _ in range(100):
            if status_calls["count"] >= 2:
                break
            page.wait_for_timeout(100)
        assert status_calls["count"] >= 2, status_calls
        page.wait_for_function(
            """({plan, version}) => {
              const card = document.querySelector(`.clip-card[data-plan-index='${plan}']`);
              const video = card?.querySelector('video');
              return card?.dataset.mediaVersion === version
                && video?.getAttribute('src')?.includes(`smoke_version=${version}`);
            }""",
            arg={"plan": plan_index, "version": new_version},
            timeout=30_000,
        )
        result = page.evaluate(
            """({plan, version}) => {
              const card = document.querySelector(`.clip-card[data-plan-index='${plan}']`);
              const overlay = card?.querySelector('.generate-v2-render-overlay');
              const video = card?.querySelector('video');
              return {
                hasCard: !!card,
                isRendering: card?.querySelector('.generate-v2-media-column')?.classList.contains('is-rendering'),
                overlayHidden: overlay?.classList.contains('d-none'),
                mediaVersion: card?.dataset.mediaVersion || '',
                videoSrc: video?.getAttribute('src') || '',
                expectedVersion: version,
              };
            }""",
            arg={"plan": plan_index, "version": new_version},
        )
        assert result["hasCard"] and not result["isRendering"], result
        assert result["overlayHidden"], result
        assert result["mediaVersion"] == new_version, result
        assert f"smoke_version={new_version}" in result["videoSrc"], result
        _print_pass(variant, "stubbed regenerate processing-to-done clears overlay and updates media version")
    finally:
        page.unroute(page.url, fulfill_page_refresh)
        page.unroute(status_pattern, fulfill_status)
        page.unroute(regenerate_pattern, fulfill_regenerate)


def _assert_server_geometry_round_trip(page: Page, variant: str, kind: str) -> None:
    result = page.evaluate(
        """kind => {
          const ids = kind === 'title'
            ? ['shorts-preview-title-band', 'orig-preview-title']
            : ['shorts-preview-subtitle-band', 'orig-preview-caption'];
          const band = ids.map(id => document.getElementById(id)).find(el => {
            if (el?.dataset.captionDomOwner !== 'measured-svg') return false;
            const rect = el.getBoundingClientRect();
            const style = getComputedStyle(el);
            return rect.width > 0 && rect.height > 0 && style.display !== 'none'
              && style.visibility !== 'hidden'
              && !el.classList.contains('is-caption-paint-inactive');
          });
          const geometry = window.getCropEditorPreviewGeometry?.();
          if (!band || !geometry?.frame) return {error: 'missing active measured band or geometry'};
          const bandRect = band.getBoundingClientRect();
          const frameRect = geometry.frame.getBoundingClientRect();
          const expected = JSON.parse(band.dataset.renderBbox || '[]');
          const actual = [
            geometry.clientToRenderX(bandRect.left - frameRect.left),
            geometry.clientToRenderY(bandRect.top - frameRect.top),
            geometry.clientToRenderX(bandRect.right - frameRect.left),
            geometry.clientToRenderY(bandRect.bottom - frameRect.top),
          ];
          return {expected, actual, renderWidth: geometry.renderWidth,
            renderHeight: geometry.renderHeight, dpr: window.devicePixelRatio};
        }""",
        kind,
    )
    assert not result.get("error"), result
    expected = result["expected"]
    actual = result["actual"]
    assert len(expected) == 4, result
    expected_values = (expected[0], expected[1], expected[2] - expected[0])
    actual_values = (actual[0], actual[1], actual[2] - actual[0])
    tolerances = (result["renderWidth"] * 0.005, result["renderHeight"] * 0.005,
                  result["renderWidth"] * 0.005)
    deltas = tuple(abs(left - right) for left, right in zip(expected_values, actual_values))
    assert all(delta <= tolerance for delta, tolerance in zip(deltas, tolerances)), {
        "kind": kind, "expected_left_top_width": expected_values,
        "actual_left_top_width": actual_values, "deltas": deltas,
        "tolerances": tolerances, "dpr": result["dpr"],
    }
    _print_pass(variant, f"{kind} band render-coordinate round trip")


def _assert_auto_layout_caption_drag_persists(
    page: Page, variant: str, coordinate_height: int
) -> None:
    export_label = "1080" if coordinate_height == 1920 else "720"
    page.wait_for_function(
        """() => {
          const panel = document.getElementById('clip-management-panel');
          const active = String(panel?.dataset.activePlanIndex || '').trim();
          if (!active) return false;
          const cards = Array.from(document.querySelectorAll('.clip-card[data-plan-index]'));
          const selected = cards.filter(card => String(card.dataset.planIndex || '').trim() === active);
          return selected.length === 1 && selected[0].classList.contains('is-active');
        }""",
        timeout=10_000,
    )
    continuity = page.evaluate(
        """() => ({
          expected: window.__previewSmokeExpectedPlanIndex || '',
          active: document.getElementById('clip-management-panel')?.dataset.activePlanIndex || '',
          gaps: window.__previewSmokeSelectionGaps || [],
        })"""
    )
    assert continuity["active"] == continuity["expected"], continuity
    assert not continuity["gaps"], continuity
    prepared = page.evaluate(
        """coordinateHeight => {
          const panel = document.getElementById('clip-management-panel');
          const active = panel?.dataset.activePlanIndex;
          const card = active
            ? document.querySelector(`.clip-card.is-active[data-plan-index="${CSS.escape(active)}"]`)
            : null;
          if (!card) return {
            error: 'no active clip card',
            panelPresent: !!panel,
            activePlanIndex: active || '',
            mountCards: document.querySelectorAll('#generate-v2-selected-clip-mount .clip-card').length,
            repositoryCards: document.querySelectorAll('#clip-card-repository .clip-card').length,
            allCards: document.querySelectorAll('.clip-card[data-plan-index]').length,
            railItems: document.querySelectorAll('#clip-rail-list .clip-rail-item').length,
            autoSuggestActive: document.querySelector("#clip-workbench-shell[data-generate-v2='1']")?.dataset.autoSuggestActive || '',
          };
          card.dataset.autoLayoutSegments = JSON.stringify([{
            start: 0, end: 9999, mode: 'fill', caption_top: coordinateHeight * 0.55,
            caption_block_height: coordinateHeight * 0.08, subscribe_top: null,
            coordinate_height: coordinateHeight,
          }]);
          const auto = document.querySelector(
            '#crop-aspect-selector .aspect-card[data-layout-mode="auto"][data-crop-aspect="portrait"]'
          );
          auto?.click();
          return {planIndex: card.dataset.planIndex, hasAutoControl: !!auto};
        }""",
        coordinate_height,
    )
    assert not prepared.get("error"), prepared
    assert prepared["hasAutoControl"], prepared
    page.wait_for_timeout(300)
    caption = page.locator(
        "#generate-v2-preview-slot [data-preview-element='subtitle']:visible"
    ).first
    caption.scroll_into_view_if_needed()
    box = caption.bounding_box()
    assert box, {"variant": variant, "export": export_label, "error": "caption not visible"}
    before_top = box["y"]
    caption.hover(position={"x": box["width"] / 2, "y": box["height"] / 2})
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2 - 36, steps=6)
    page.mouse.up()
    page.wait_for_function("() => window.isCropEditorDesignDirty?.() === true", timeout=5_000)
    committed = page.evaluate(
        """() => ({
          dirty: window.isCropEditorDesignDirty?.() === true,
          margin: document.querySelector('[name="sub_margin"]')?.value || '',
          dragging: document.querySelector('[data-preview-element="subtitle"].is-dragging') !== null,
        })"""
    )
    assert committed["dirty"] and committed["margin"] and not committed["dragging"], committed

    samples = []
    for _ in range(30):
        samples.append(caption.bounding_box()["y"])
        page.wait_for_timeout(100)
    assert max(samples) - min(samples) <= 2.5, {
        "variant": variant, "export": export_label, "caption_top_samples": samples
    }
    dropped_top = samples[-1]
    assert dropped_top <= before_top - 20, {
        "variant": variant, "export": export_label,
        "before_top": before_top, "dropped_top": dropped_top,
    }
    _print_pass(variant, f"auto-layout {export_label} caption drag stays dropped for 3s")

    settings = page.locator(".short-video-body").first
    save_url = str(settings.get_attribute("data-save-url") or "")
    assert save_url, {"variant": variant, "error": "missing design save URL"}
    captured: dict[str, str] = {}

    def fulfill_save(route, request) -> None:
        values = {key: items[-1] for key, items in parse_qs(request.post_data or "").items()}
        captured.update(values)
        layout = {
            "layout_mode": values.get("layout_mode", "auto"),
            "split_enabled": values.get("split_enabled") == "1",
            "crop_aspect": values.get("crop_aspect", "portrait"),
            "crop_locked": values.get("crop_locked") == "1",
            "user_reframed": values.get("user_reframed") == "1",
        }
        for name in (
            "crop_x_ratio", "crop_y_ratio", "crop_w_ratio", "crop_h_ratio",
            "crop2_x_ratio", "crop2_y_ratio", "crop2_w_ratio", "crop2_h_ratio",
        ):
            layout[name] = float(values.get(name, "0" if name.endswith(("x_ratio", "y_ratio")) else "1"))
        route.fulfill(status=200, content_type="application/json", json={
            "success": True, "layout": layout, "music": {}
        })

    page.route(f"**{save_url}", fulfill_save)
    try:
        save_debug = page.evaluate(
            """() => ({
              dirty: !!window.isCropEditorDesignDirty?.(),
              status: document.getElementById('crop-save-status')?.textContent || '',
              layoutMode: document.querySelector('[name="layout_mode"]:checked')?.value || '',
              splitEnabled: document.querySelector('[name="split_enabled"]')?.checked || false,
              serialized: window.serializeCropEditorDesignState?.() || '',
            })"""
        )
        page.evaluate("() => window.cropEditorSave()")
        try:
            page.wait_for_function(
                "() => document.getElementById('crop-save-status')?.textContent === 'Saved'",
                timeout=10_000,
            )
        except Exception as exc:
            after = page.evaluate(
                """() => ({
                  dirty: !!window.isCropEditorDesignDirty?.(),
                  status: document.getElementById('crop-save-status')?.textContent || '',
                  buttonText: document.getElementById('crop-save-btn')?.textContent || '',
                })"""
            )
            raise AssertionError({
                "variant": variant,
                "export": export_label,
                "before": save_debug,
                "after": after,
                "captured": captured,
            }) from exc
    finally:
        page.unroute(f"**{save_url}", fulfill_save)
    assert captured.get("subtitle_margin_custom") == "1", captured
    assert "sub_margin" in captured, captured
    _print_pass(variant, f"auto-layout {export_label} save marks subtitle_margin_custom")

    response = page.context.request.get(page.url)
    assert response.ok, {"variant": variant, "reload_status": response.status}
    reload_html = response.text().replace(
        'data-subtitle-margin-custom="0"', 'data-subtitle-margin-custom="1"'
    )
    reload_html = reload_html.replace('data-layout-mode="manual"', 'data-layout-mode="auto"')
    saved_margin = captured["sub_margin"]
    reload_html = re.sub(
        r'(<input[^>]*name="sub_margin"[^>]*value=")[^"]*(")',
        rf'\g<1>{saved_margin}\2',
        reload_html,
    )
    synthetic_segments = json.dumps([{
        "start": 0, "end": 9999, "mode": "fill",
        "caption_top": coordinate_height * 0.55,
        "caption_block_height": coordinate_height * 0.08,
        "subscribe_top": None,
        "coordinate_height": coordinate_height,
    }], separators=(",", ":"))
    reload_html = re.sub(
        r"data-auto-layout-segments='[^']*'",
        f"data-auto-layout-segments='{synthetic_segments}'",
        reload_html,
        count=1,
    )
    current_url = page.url

    def fulfill_reload(route) -> None:
        route.fulfill(status=200, content_type="text/html", body=reload_html)

    page.route(current_url, fulfill_reload)
    try:
        page.reload(wait_until="domcontentloaded")
        page.evaluate("() => window.setGenerateV2ActiveTab('edit', {persist: false})")
        page.wait_for_function("() => window.__generateV2EditModeActive === true", timeout=10_000)
        reloaded = page.locator("#shorts-preview-subtitle-band:visible, #orig-preview-caption:visible").first
        reloaded_samples = []
        for _ in range(30):
            reloaded_samples.append(reloaded.bounding_box()["y"])
            page.wait_for_timeout(100)
        reloaded_margin = page.locator('[name="sub_margin"]').first.input_value()
    finally:
        page.unroute(current_url, fulfill_reload)
    assert reloaded_margin == saved_margin, {
        "variant": variant, "export": export_label,
        "saved_margin": saved_margin, "reloaded_margin": reloaded_margin,
    }
    assert max(reloaded_samples) - min(reloaded_samples) <= 2.5, {
        "variant": variant, "export": export_label,
        "reloaded_caption_top_samples": reloaded_samples,
    }
    _print_pass(variant, f"auto-layout {export_label} caption stays dropped after save/reload for 3s")


def _assert_split_caption_straddles_divider(page: Page, variant: str) -> None:
    page.locator('#crop-aspect-selector .aspect-card[data-crop-aspect="portrait"][data-split-enabled="1"]').evaluate(
        "element => element.click()"
    )
    page.wait_for_timeout(250)

    def measure(text: str, expected_lines: int | None, frame_name: str | None = None) -> dict:
        previous_measured_text = page.evaluate(
            "() => document.getElementById('shorts-preview-subtitle-band')?.dataset.measuredText || ''"
        )
        page.evaluate(
            """text => {
              const panel = document.getElementById('clip-management-panel');
              const active = String(panel?.dataset.activePlanIndex || '').trim();
              const card = active
                ? document.querySelector(`.clip-card.is-active[data-plan-index="${CSS.escape(active)}"]`)
                : null;
              if (!card) throw new Error('No active clip for split caption smoke');
              card.dataset.previewCaption = text;
              window.refreshMeasuredDesignPreview?.({force: true});
            }""",
            text,
        )
        page.wait_for_function(
            """expected => {
              const band = document.getElementById('shorts-preview-subtitle-band');
              return band?.dataset.captionDomOwner === 'measured-svg'
                && String(band.dataset.measuredText || '') !== expected.previousText
                && (expected.lines === null || Number(band.dataset.lineCount) === expected.lines)
            }""",
            arg={"lines": expected_lines, "previousText": previous_measured_text},
            timeout=10_000,
        )
        if SPLIT_FRAME_DIR and frame_name:
            SPLIT_FRAME_DIR.mkdir(parents=True, exist_ok=True)
            page.locator("#shorts-preview-frame").screenshot(
                path=str(SPLIT_FRAME_DIR / frame_name)
            )
        return page.evaluate(
            """() => {
              const frame = document.getElementById('shorts-preview-frame').getBoundingClientRect();
              const bandElement = document.getElementById('shorts-preview-subtitle-band');
              const band = bandElement.getBoundingClientRect();
              const geometry = window.getCropEditorPreviewGeometry();
              return {
                lines: Number(bandElement?.dataset.lineCount),
                top: band.top - frame.top,
                bottom: band.bottom - frame.top,
                frameHeight: frame.height,
                renderHeight: geometry.renderHeight,
                lineGlyphBoxes: JSON.parse(bandElement?.dataset.lineGlyphBoxes || '[]'),
              };
            }"""
        )

    def assert_geometry(one_line: dict, two_lines: dict) -> None:
        divider_y = one_line["renderHeight"] * 0.5
        gap = one_line["renderHeight"] * 0.01
        tolerance = 2.0
        assert len(one_line["lineGlyphBoxes"]) == 1, one_line
        assert len(two_lines["lineGlyphBoxes"]) == 2, two_lines
        assert abs(one_line["lineGlyphBoxes"][0][3] - (divider_y - gap)) <= tolerance, one_line
        assert abs(two_lines["lineGlyphBoxes"][0][3] - (divider_y - gap)) <= tolerance, two_lines
        assert abs(two_lines["lineGlyphBoxes"][1][1] - (divider_y + gap)) <= tolerance, two_lines

    default_one_line = measure("Strong today", 1, "split-caption-default-1-line.png")
    default_two_lines = measure(
        "Progressive strength training improves mobility",
        2,
        "split-caption-default-2-lines.png",
    )
    assert_geometry(default_one_line, default_two_lines)

    page.locator("[name='sub_font_size']").evaluate(
        """field => { field.value = '72';
          field.dispatchEvent(new Event('input', {bubbles: true}));
          field.dispatchEvent(new Event('change', {bubbles: true})); }"""
    )
    large_one_line = measure("Strong today", 1, "split-caption-large-1-line.png")
    large_two_lines = measure(
        "Progressive progressive",
        2,
        "split-caption-large-2-lines.png",
    )
    assert_geometry(large_one_line, large_two_lines)
    _print_pass(variant, "split caption glyph lines straddle divider at default and large sizes")


def _run_variant(browser: Browser, *, base_url: str, cookie_name: str,
                 cookie_value: str, selected_video: int, width: int,
                 height: int, dpr: int, caption_save_only: bool = False) -> None:
    variant = f"{width}x{height} DPR{dpr}"
    context = browser.new_context(viewport={"width": width, "height": height},
                                  device_scale_factor=dpr)
    page = None
    try:
        context.add_cookies([{"name": cookie_name, "value": cookie_value, "url": base_url}])
        page = context.new_page()
        page.on("pageerror", lambda error: print(f"PAGE_ERROR [{variant}] {error}"))
        page.on(
            "console",
            lambda message: print(f"CONSOLE_ERROR [{variant}] {message.text}")
            if message.type == "error" else None,
        )
        page.goto(f"{base_url}/video_shorts/generate/{selected_video}", wait_until="domcontentloaded")
        page.wait_for_selector("#clip-workbench-shell[data-generate-v2='1']", timeout=15_000)
        smoke_plan_index = _ensure_smoke_active_clip(page)
        page.evaluate("() => window.setGenerateV2ActiveTab('edit', {persist: false})")
        page.wait_for_function("() => window.__generateV2EditModeActive === true")
        page.evaluate(
            """() => {
              const panel = document.getElementById('clip-management-panel');
              window.__previewSmokeExpectedPlanIndex = String(panel?.dataset.activePlanIndex || '').trim();
              window.__previewSmokeSelectionGaps = [];
              let pending = false;
              const verify = () => {
                pending = false;
                const expected = window.__previewSmokeExpectedPlanIndex;
                if (!expected) return;
                const active = String(
                  document.getElementById('clip-management-panel')?.dataset.activePlanIndex || ''
                ).trim();
                const matches = Array.from(document.querySelectorAll('.clip-card.is-active[data-plan-index]'))
                  .filter(card => String(card.dataset.planIndex || '').trim() === expected);
                if (active !== expected || matches.length !== 1) {
                  window.__previewSmokeSelectionGaps.push({active, matches: matches.length});
                }
              };
              new MutationObserver(() => {
                if (pending) return;
                pending = true;
                window.requestAnimationFrame(verify);
              }).observe(document.body, {childList: true, subtree: true, attributes: true,
                attributeFilter: ['class', 'data-active-plan-index']});
            }"""
        )
        assert page.evaluate("() => window.__previewSmokeExpectedPlanIndex") == smoke_plan_index
        page.wait_for_function(
            """() => ['shorts-preview-title-band', 'orig-preview-title']
              .some(id => document.getElementById(id)?.dataset.captionDomOwner === 'measured-svg')""",
            timeout=10_000,
        )
        page.wait_for_function(
            """() => ['shorts-preview-subtitle-band', 'orig-preview-caption']
              .some(id => document.getElementById(id)?.dataset.captionDomOwner === 'measured-svg')""",
            timeout=10_000,
        )
        if caption_save_only:
            _assert_auto_layout_caption_drag_persists(page, variant, 1280)
            print(f"CAPTION_SAVE_OK {variant}")
            return
        layer_order = page.evaluate(
            """() => {
              const visible = ids => ids.map(id => document.getElementById(id)).find(
                el => el?.dataset.captionDomOwner === 'measured-svg'
                  && getComputedStyle(el).display !== 'none');
              const title = visible(['shorts-preview-title-band', 'orig-preview-title']);
              const caption = visible(['shorts-preview-subtitle-band', 'orig-preview-caption']);
              return {
                title: Number(getComputedStyle(title).zIndex),
                caption: Number(getComputedStyle(caption).zIndex),
              };
            }"""
        )
        assert layer_order["title"] > layer_order["caption"], layer_order
        _print_pass(variant, "title preview layer stays above caption")

        reported_dpr = page.evaluate("() => window.devicePixelRatio")
        assert reported_dpr == dpr, (variant, reported_dpr)
        _print_pass(variant, "browser DPR")
        _assert_make_clip_hook_is_first(page, variant)
        _assert_make_clip_add_keeps_exact_word_indexes(page, variant)
        _assert_trim_selection_keeps_exact_first_word(page, variant)
        _assert_trim_restore_keeps_only_selected_words(page, variant)
        if width == 1280 and height == 720 and dpr == 1:
            # Exercise the split default before geometry round-trip checks mark
            # the caption position as a deliberate custom placement.
            _assert_split_caption_straddles_divider(page, variant)

        aspect = page.evaluate(
            """() => {
              const band = ['shorts-preview-title-band', 'orig-preview-title']
                .map(id => document.getElementById(id))
                .find(el => el?.dataset.captionDomOwner === 'measured-svg' && getComputedStyle(el).display !== 'none');
              const rect = band.getBoundingClientRect();
              const viewBox = band.querySelector(':scope > svg').viewBox.baseVal;
              return {band: rect.width / rect.height, viewBox: viewBox.width / viewBox.height};
            }"""
        )
        assert abs(aspect["band"] - aspect["viewBox"]) / aspect["viewBox"] <= 0.01, aspect
        _print_pass(variant, "title first-paint aspect matches viewBox")
        _assert_server_geometry_round_trip(page, variant, "title")
        _assert_server_geometry_round_trip(page, variant, "caption")

        nav_heights = page.eval_on_selector_all(
            ".generate-v2-editor-rail-btn",
            "elements => elements.map(element => element.getBoundingClientRect().height)",
        )
        assert nav_heights and max(nav_heights) <= 80, {"variant": variant, "heights": nav_heights}
        _print_pass(variant, "design nav item height <= 80px")

        _select_style(page, "electric_lime")
        effect = _caption_effect(page)
        assert "#C6F24D" in effect["stops"], effect
        _print_pass(variant, "Electric Lime resolves to the scoped lime gradient")
        _select_style(page, "blue_pop")
        effect = _caption_effect(page)
        assert "#2E7FFF" in effect["rects"], effect
        _print_pass(variant, "Blue Pop resolves to the blue active-word pill")
        _select_style(page, "silver_pop")
        effect = _caption_effect(page)
        assert "#FFFFFF" in effect["stops"] and "#B5BBC4" in effect["stops"], effect
        _print_pass(variant, "Silver Pop resolves to the scoped silver gradient")

        before_height = page.evaluate(
            """() => ['shorts-preview-subtitle-band', 'orig-preview-caption']
              .map(id => document.getElementById(id)).find(el => el?.dataset.captionDomOwner === 'measured-svg'
                && getComputedStyle(el).display !== 'none').getBoundingClientRect().height"""
        )
        page.locator("[name='sub_font_size']").evaluate(
            """field => { field.value = String(Number(field.value || 40) + 8);
              field.dispatchEvent(new Event('input', {bubbles: true}));
              field.dispatchEvent(new Event('change', {bubbles: true})); }"""
        )
        page.wait_for_function(
            """oldHeight => { const band = ['shorts-preview-subtitle-band', 'orig-preview-caption']
                .map(id => document.getElementById(id)).find(el => el?.dataset.captionDomOwner === 'measured-svg'
                  && getComputedStyle(el).display !== 'none');
              return band && Math.abs(band.getBoundingClientRect().height - oldHeight) > 1; }""",
            arg=before_height,
        )
        _print_pass(variant, "caption font-size change updates measured band height")

        _select_style(page, "electric_lime")
        title = page.locator("#shorts-preview-title-band:visible, #orig-preview-title:visible").first
        box = title.bounding_box()
        assert box
        before_top = box["y"]
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2 + 24, steps=4)
        page.mouse.up()
        page.wait_for_timeout(300)
        after_top = title.bounding_box()["y"]
        assert abs(after_top - before_top) > 5, (before_top, after_top)
        effect = _caption_effect(page)
        assert effect["visible"] and "#C6F24D" in effect["stops"], effect
        _print_pass(variant, "title drag stays committed and caption remains highlighted")

        duplicates = page.evaluate(
            """() => { const seen = new Set(); const duplicates = [];
              document.querySelectorAll('[id]').forEach(el => {
                if (seen.has(el.id)) duplicates.push(el.id); else seen.add(el.id); });
              return [...new Set(duplicates)]; }"""
        )
        assert not duplicates, duplicates
        _print_pass(variant, "page contains no duplicate DOM ids")
        duplicate_clip_plans = page.evaluate(
            """() => { const seen = new Set(); const duplicates = [];
              document.querySelectorAll('.clip-card[data-plan-index]').forEach(card => {
                const plan = String(card.dataset.planIndex || '').trim();
                if (!plan) return;
                if (seen.has(plan)) duplicates.push(plan); else seen.add(plan); });
              return [...new Set(duplicates)]; }"""
        )
        assert not duplicate_clip_plans, duplicate_clip_plans
        _print_pass(variant, "page contains one clip-card node per plan")
        if width == 1280 and height == 720 and dpr == 1:
            _assert_stubbed_regenerate(page, variant)
            _assert_auto_layout_caption_drag_persists(page, variant, 1280)
        if width == 1920 and height == 1080 and dpr == 1:
            _assert_auto_layout_caption_drag_persists(page, variant, 1920)
        print(f"VARIANT_OK {variant}")
    finally:
        _close_safely(page)
        _close_safely(context)


def run(
    video_id: int | None,
    headed: bool,
    *,
    hook_only: bool = False,
    trim_hook_only: bool = False,
    trim_focused_only: bool = False,
    generate_layout_only: bool = False,
    caption_save_only: bool = False,
    allow_customer_scope: bool = False,
    clip_title: str | None = None,
    viewport_width: int | None = None,
    viewport_height: int | None = None,
) -> None:
    app = create_app()
    selected_video, user_id, brand_id = _admin_video_context(
        video_id,
        allow_customer_scope=allow_customer_scope,
    )
    saved_hook_plan = (
        _latest_saved_hook_plan(selected_video, clip_title)
        if hook_only or trim_focused_only or generate_layout_only else None
    )
    client = app.test_client()
    with client.session_transaction(base_url="http://127.0.0.1") as session:
        session["vs_user_id"] = user_id
        session["vs_brand_id"] = brand_id
    cookie_name = app.config.get("SESSION_COOKIE_NAME", "session")
    cookie = client.get_cookie(cookie_name, domain="127.0.0.1") or client.get_cookie(cookie_name)
    if not cookie:
        raise RuntimeError("Could not create the smoke-test session cookie")

    with _test_server(app) as base_url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=not headed)
        try:
            if hook_only or trim_hook_only or trim_focused_only or generate_layout_only:
                context = browser.new_context(viewport={
                    "width": viewport_width or (1920 if trim_focused_only else 1280),
                    "height": viewport_height or (1080 if trim_focused_only else 720),
                })
                page = None
                try:
                    context.add_cookies([{"name": cookie_name, "value": cookie.value, "url": base_url}])
                    page = context.new_page()
                    page.goto(f"{base_url}/video_shorts/generate/{selected_video}", wait_until="domcontentloaded")
                    page.wait_for_selector("#clip-workbench-shell[data-generate-v2='1']", timeout=15_000)
                    _ensure_smoke_active_clip(page)
                    if trim_hook_only:
                        _assert_trim_adds_hook_from_removed_words(page, "trim-hook-only")
                        _assert_trim_selection_keeps_exact_first_word(page, "trim-hook-only")
                        _assert_trim_restore_keeps_only_selected_words(page, "trim-hook-only")
                    elif trim_focused_only:
                        _assert_saved_hook_trim_preserves_hook(page, "trim-focused-only", saved_hook_plan)
                    elif generate_layout_only:
                        _assert_generate_layout_widths(
                            page,
                            "generate-layout-only",
                            saved_hook_plan,
                            viewport_width or 1280,
                            viewport_height or 720,
                        )
                    else:
                        _assert_make_clip_hook_is_first(page, "hook-only")
                        _assert_saved_hook_trim_preserves_hook(page, "hook-only", saved_hook_plan)
                finally:
                    _close_safely(page)
                    _close_safely(context)
                label = (
                    "TRIM_HOOK_SMOKE_OK" if trim_hook_only
                    else (
                        "TRIM_FOCUSED_SMOKE_OK" if trim_focused_only
                        else ("GENERATE_LAYOUT_SMOKE_OK" if generate_layout_only else "HOOK_SMOKE_OK")
                    )
                )
                print(f"{label} video={selected_video} user={user_id} brand={brand_id}")
                return
            for width, height in VIEWPORTS:
                for dpr in DPRS:
                    _run_variant(browser, base_url=base_url, cookie_name=cookie.key,
                                 cookie_value=cookie.value, selected_video=selected_video,
                                 width=width, height=height, dpr=dpr,
                                 caption_save_only=caption_save_only)
                    if caption_save_only:
                        return
        finally:
            browser.close()
    print(f"SMOKE_OK video={selected_video} user={user_id} brand={brand_id} variants={len(VIEWPORTS) * len(DPRS)}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--video-id", type=int, help="Transcript-ready video owned by an admin user")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--hook-only", action="store_true", help="Run the Make a Clip hook ordering smoke only")
    parser.add_argument("--trim-hook-only", action="store_true",
                        help="Run only the trim-view add-hook/save regression")
    parser.add_argument("--trim-focused-only", action="store_true",
                        help="Run only the saved-hook focused trim-view regression")
    parser.add_argument("--generate-layout-only", action="store_true",
                        help="Run only the generate-page sidebar/preview width regression")
    parser.add_argument("--allow-customer-scope", action="store_true",
                        help="Allow an explicit customer video for read-only focused smoke")
    parser.add_argument("--clip-title",
                        help="Select an exact saved clip title for hook/focused smoke")
    parser.add_argument("--viewport-width", type=int,
                        help="Override browser viewport width for focused browser checks")
    parser.add_argument("--viewport-height", type=int,
                        help="Override browser viewport height for focused browser checks")
    parser.add_argument("--caption-save-only", action="store_true",
                        help="Run only the auto-layout caption drag/save regression")
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=int(os.getenv("BROWSER_SMOKE_TIMEOUT_SECONDS", "300")),
    )
    args = parser.parse_args()
    with _hard_timeout(args.timeout_seconds):
        run(args.video_id, args.headed, hook_only=args.hook_only, trim_hook_only=args.trim_hook_only,
            trim_focused_only=args.trim_focused_only,
            generate_layout_only=args.generate_layout_only,
            caption_save_only=args.caption_save_only,
            allow_customer_scope=args.allow_customer_scope,
            clip_title=args.clip_title,
            viewport_width=args.viewport_width,
            viewport_height=args.viewport_height)


if __name__ == "__main__":
    main()
