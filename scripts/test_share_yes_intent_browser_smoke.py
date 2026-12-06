#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import signal
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from flask import Flask, jsonify, render_template
from playwright.sync_api import sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = PROJECT_ROOT / "app" / "video_shorts" / "templates"
SYSTEM_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


@contextmanager
def _hard_timeout(seconds: int):
    """Ensure a production smoke run cannot leave its browser tree behind."""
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


class _QuietRequestHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-") -> None:
        return None


def _create_app() -> Flask:
    app = Flask(__name__, template_folder=str(TEMPLATE_DIR))
    state = {"confirmed": False}
    app.jinja_env.globals["url_for"] = lambda _endpoint, **_values: "/favicon.ico"

    @app.get("/test")
    def test_lead_feed():
        shorts = [
            {"id": "test-short-1", "title": "TEST lead Short 1", "video_url": "", "poster_url": ""},
            {"id": "test-short-2", "title": "TEST lead Short 2", "video_url": "", "poster_url": ""},
            {"id": "test-short-3", "title": "TEST lead Short 3", "video_url": "", "poster_url": ""},
        ]
        return render_template(
            "lead_feed.html",
            shorts=shorts,
            first_short=shorts[0],
            yes_intent_event_url="/event",
            lead_feed_event_url="/feed-event",
            yes_intent_confirmed=state["confirmed"],
            admin_preview=False,
            lead_feed_tracking={"autopilot_lead_id": "test-lead"},
        )

    @app.get("/admin-preview")
    def admin_preview():
        shorts = [{"id": "test-short-1", "title": "TEST lead Short 1", "video_url": "", "poster_url": ""}]
        return render_template(
            "lead_feed.html",
            shorts=shorts,
            first_short=shorts[0],
            yes_intent_event_url="/event",
            lead_feed_event_url="/feed-event",
            yes_intent_confirmed=False,
            admin_preview=True,
            lead_feed_tracking={"autopilot_lead_id": "test-lead"},
        )

    @app.post("/event")
    def yes_event():
        time.sleep(0.7)
        state["confirmed"] = True
        return jsonify(ok=True, recorded=True, confirmed=True)

    @app.post("/feed-event")
    def feed_event():
        return "", 204

    @app.post("/reset")
    def reset():
        state["confirmed"] = False
        return jsonify(ok=True)

    return app


def _show_card(page) -> None:
    page.evaluate(
        """
        document.getElementById('leadFeedLanding')?.classList.add('is-hidden');
        document.querySelector('[data-feed-item-type="card_a"]')?.scrollIntoView();
        """
    )
    page.wait_for_timeout(100)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="/tmp/minti-yes-intent-browser")
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=int(os.getenv("BROWSER_SMOKE_TIMEOUT_SECONDS", "300")),
    )
    args = parser.parse_args()
    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    app = _create_app()
    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=_QuietRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        with _hard_timeout(args.timeout_seconds):
            # The context manager always stops the Playwright driver.
            with sync_playwright() as playwright:
                browser = None
                try:
                    launch_options = {"headless": True}
                    if SYSTEM_CHROME.exists():
                        launch_options["executable_path"] = str(SYSTEM_CHROME)
                    browser = playwright.chromium.launch(**launch_options)
                    for label, viewport in (
                        ("desktop", {"width": 1280, "height": 900}),
                        ("mobile", {"width": 390, "height": 844}),
                    ):
                        context = None
                        page = None
                        try:
                            context = browser.new_context(viewport=viewport)
                            page = context.new_page()
                            page.request.post(f"{base_url}/reset")
                            page.goto(f"{base_url}/test", wait_until="networkidle")
                            _show_card(page)
                            page.screenshot(path=str(output_dir / f"{label}-01-before.png"))

                            page.locator("[data-trial-cta]").first.click()
                            page.wait_for_timeout(120)
                            page.screenshot(path=str(output_dir / f"{label}-02-loading.png"))
                            page.get_by_text("Got it! We'll email your Shorts within 24 hours.").first.wait_for()
                            page.screenshot(path=str(output_dir / f"{label}-03-confirmed.png"))

                            page.reload(wait_until="networkidle")
                            _show_card(page)
                            page.get_by_text("Got it! We'll email your Shorts within 24 hours.").first.wait_for()
                            page.screenshot(path=str(output_dir / f"{label}-04-reload-confirmed.png"))

                            page.goto(f"{base_url}/admin-preview", wait_until="networkidle")
                            _show_card(page)
                            page.get_by_text("Admin preview").wait_for()
                            page.screenshot(path=str(output_dir / f"{label}-05-admin-preview.png"))
                        finally:
                            _close_safely(page)
                            _close_safely(context)
                finally:
                    _close_safely(browser)
    finally:
        server.shutdown()
        thread.join(timeout=5)

    print(f"BROWSER_SMOKE_OK {output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
