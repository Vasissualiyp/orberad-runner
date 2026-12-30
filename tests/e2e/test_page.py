"""What a person sees of the runner in a browser: its settings and the note of a finished run, on
a real server. Pictures go to test-results/shots/."""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")

from orberad.testing import browser, web
from playwright.sync_api import expect

from realserver import SHOTS, make_home, orberad_json, repository, task_file

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(600)]

SIZES = {"desktop": browser.DESKTOP, "phone": browser.PHONE}
NOTE = "A task run finished"
SLOW = 60_000


def shot(page, name: str) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.evaluate("() => document.fonts.ready")
    page.wait_for_timeout(300)  # a sheet or a toast fades in
    page.screenshot(path=SHOTS / f"{name}.png")


@pytest.fixture
def env(tmp_path, real_tmux_bin, isolated):
    return make_home(isolated, "enabled = true\ntick_s = 5\nmax_running = 4")


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", ["desktop", "phone"])
def test_the_settings_and_the_note(env, tmp_path, size, theme):
    repo = repository(tmp_path)
    hostile = "<img src=x onerror=window.owned=1>"
    file = task_file(tmp_path, repo, "/slow 8", hostile, name="x")
    with (
        web.ServerProcess(env=env) as server,
        browser.browser_page("chromium", SIZES[size], theme) as page,
    ):
        watch = browser.watch_console(page)
        browser.paired_page(server, page)
        page.goto(server.url.rstrip("/") + "/app/settings#runner")
        part = page.locator('[data-owner="runner"]')
        expect(part).to_be_visible()
        expect(part.get_by_label("Start agents from task files")).to_be_disabled()
        expect(part.get_by_label("Starts in an hour, all runs together")).to_be_disabled()
        expect(part.get_by_label("Seconds between looks at the agents")).to_be_enabled()
        part.scroll_into_view_if_needed()
        shot(page, f"settings-{size}-{theme}")

        run_id = orberad_json(env, "runner", "run", str(file), "--detach")["run_id"]
        expect(page.get_by_text(NOTE)).to_be_visible(timeout=SLOW)
        shot(page, f"note-{size}-{theme}")
        assert "onerror" not in page.locator("body").inner_text()  # a note holds no text of a task
        ref = orberad_json(env, "runner", "status", run_id)["run"]["tasks"][1]["ref"]
        page.goto(f"{server.url.rstrip('/')}/app/agents/{ref}")
        expect(page.get_by_text("window.owned").first).to_be_visible(timeout=SLOW)  # as text
        assert page.evaluate("() => window.owned") is None
        browser.assert_clean(watch)
        assert "Traceback" not in server.stderr, server.stderr
