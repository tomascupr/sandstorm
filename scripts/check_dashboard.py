"""Run with uv run --locked --extra dev --with playwright python scripts/check_dashboard.py.

Uses a local Chrome install by default. Set BROWSER_CHANNEL=chromium for Playwright's
bundled Chromium. Pass a directory as the first argument to save screenshots.
"""

import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

KEY = "test-dashboard-key-for-the-isolated-server"
HOST = "http://127.0.0.1:8000"


def check(directory: Path, screenshots: Path | None) -> None:
    os.chdir(directory)
    for name in tuple(os.environ):
        if name.startswith(("SANDSTORM_", "SLACK_", "OTEL_", "E2B_")):
            del os.environ[name]
    os.environ["SANDSTORM_API_KEY"] = KEY
    # Import after changing directory to avoid loading a project's settings or run log.
    from sandstorm import cancellation, main

    with TestClient(main.app) as client, sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("BROWSER_CHANNEL", "chrome"))
        page = browser.new_page(reduced_motion="reduce")
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        # No browser request leaves this process, even on a rendering bug.
        def serve(route):
            request = route.request
            if not request.url.startswith(HOST + "/"):
                errors.append("Unexpected request")
                route.abort()
                return
            url = urlsplit(request.url)
            assert KEY not in request.url
            response = client.request(
                request.method, url.path + "?" + url.query, headers=request.headers
            )
            route.fulfill(
                status=response.status_code,
                headers=dict(response.headers),
                body=response.content,
            )

        page.route("**/*", serve)

        def capture(name):
            if screenshots:
                page.screenshot(path=screenshots / f"{name}.png")

        page.goto(HOST)
        expect(page.get_by_text("Unlock history")).to_be_visible()
        capture("locked")
        password = page.get_by_label("Sandstorm API key")
        page.get_by_role("button", name="Show key").click()
        expect(password).to_have_attribute("type", "text")
        password.fill("wrong")
        password.press("Enter")
        expect(page.locator("#notice")).to_contain_text("rejected")
        expect(password).to_have_attribute("type", "password")
        expect(page.get_by_role("button", name="Show key")).to_be_visible()
        password.fill(KEY)
        password.press("Enter")
        expect(page.get_by_text("No runs yet")).to_be_visible()
        assert not page.evaluate("localStorage.length + sessionStorage.length")
        assert KEY not in page.content()
        capture("empty")

        runs = main.run_store
        runs.create("92d775cd", "Summarize last quarter's dispatch delays", "sonnet")
        runs.complete("92d775cd", 0.0519, 4, 7.6)
        runs.create(
            "trigger-report-9841",
            "Prepare the evening operations report",
            "opus",
            team_id="__trigger__",
        )
        runs.fail("trigger-report-9841", "cancelled by user", 8.2)
        runs.create("cade14b34211", "Compare the two proposals", "sonnet", files_count=2)
        runs.fail("cade14b34211", "File could not be opened", 23.1)
        runs.create("bc431f20", "Check which milestones are still blocked", "haiku")
        runs.complete("bc431f20", 0.0132, 1, 2.8)
        runs.create("87db2e91", "Review weekly sales by region", "sonnet", thread_ts="341.1")
        runs.complete("87db2e91", 0.0824, 6, 32)
        runs.create(
            "a8fecd21", "Draft a rollout plan for the locker pilot", "sonnet", thread_ts="342.1"
        )
        signal = cancellation.register_run("a8fecd21")
        refresh = page.get_by_role("button", name="Refresh now")
        refresh.click()
        expect(page.locator(".request")).to_have_count(6)
        for width, height in ((1440, 960), (768, 1024), (390, 844), (320, 680)):
            page.set_viewport_size({"width": width, "height": height})
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
            page.evaluate("scrollTo(0, 0)")
            capture(str(width))
            last = page.locator(".request").last
            last.scroll_into_view_if_needed()
            expect(last).to_be_in_viewport()
            if width < 800:
                capture(f"{width}-rows")
        # A background update changes the row order while the keyboard stays on one run.
        focused = page.locator('[data-id="a8fecd21"]')
        focused.focus()
        runs.create("literal", '<b id="should-not-render">Only text</b>', "sonnet")
        refresh.evaluate("button => button.click()")
        expect(page.locator(".request")).to_have_count(7)
        expect(focused).to_be_focused()
        assert not page.locator("#should-not-render").count()
        page.get_by_role("button", name="Failed", exact=False).click()
        expect(page.locator(".request")).to_have_count(1)
        page.locator(".request").click()
        expect(page.get_by_role("dialog")).to_contain_text("File could not be opened")
        capture("detail")
        page.keyboard.press("Escape")
        expect(page.locator(".request")).to_be_focused()
        page.get_by_role("searchbox").fill("locker")
        page.get_by_text("Clear filters").click()
        page.get_by_label("Source", exact=True).select_option("slack")
        expect(page.locator(".request")).to_have_count(2)
        page.locator(".request").first.click()
        page.get_by_text("Stop run", exact=True).click()
        expect(page.get_by_text("Keep running")).to_be_focused()
        assert not signal.is_set()
        page.get_by_text("Confirm stop").click()
        expect(page.locator("#outcome")).to_contain_text("Stop requested")
        assert signal.is_set()
        cancellation.unregister_run("a8fecd21")
        page.get_by_text("Close", exact=True).click()
        page.get_by_label("Source", exact=True).select_option("all")
        page.get_by_text("Lock", exact=True).click()
        expect(password).to_have_value("")
        assert "a8fecd21" not in page.content()
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    output = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None
    with tempfile.TemporaryDirectory() as work:
        check(Path(work), output)
    print("Dashboard browser checks passed.")
