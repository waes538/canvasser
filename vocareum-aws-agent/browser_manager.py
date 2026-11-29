from __future__ import annotations

import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from playwright.sync_api import (
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    expect,
    sync_playwright,
)

from config import AgentConfig
from narrator import Narrator

logger = logging.getLogger("vocareum_agent.browser")

class CanvasLoginRequired(RuntimeError):
    """Raised when Canvas needs a human SSO/MFA login and this run cannot prompt for one."""


def graded_lab_titles(results_file: Path) -> list[str]:
    """Lab titles that an earlier run submitted with a passing grade."""
    try:
        path = Path(results_file)
        if not path.exists():
            return []
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(loaded, list):
        return []
    titles: list[str] = []
    for entry in loaded:
        if not isinstance(entry, dict) or entry.get("status") != "submitted":
            continue
        submission = entry.get("submission") or {}
        if submission.get("passed") is not True and submission.get("already_submitted") is not True:
            continue
        label = str(entry.get("target") or entry.get("lab_name") or "").strip()
        if label:
            titles.append(label)
    return titles


def _stdin_is_interactive() -> bool:
    """True only when a human can actually answer a prompt (a real terminal is attached)."""
    return bool(sys.stdin) and getattr(sys.stdin, "isatty", lambda: False)()


SSO_URL_MARKERS = (
    "login",
    "saml",
    "sso",
    "idp",
    "microsoftonline",
    "okta",
    "accounts.google.com",
    "auth",
)


class BrowserManager:
    """Manages a persistent Chromium session for Canvas LMS, Vocareum, and AWS Console."""

    def __init__(self, config: AgentConfig, narrator: Optional[Narrator] = None) -> None:
        self.config = config
        self.narrator = narrator or Narrator(enabled=False)
        self._playwright: Optional[Playwright] = None
        self.context: Optional[BrowserContext] = None
        self.canvas_page: Optional[Page] = None
        self.vocareum_page: Optional[Page] = None
        self.aws_console_page: Optional[Page] = None

    def __enter__(self) -> "BrowserManager":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def _state_file(self) -> Path:
        return self.config.browser_session_dir.resolve() / "storage_state.json"

    def save_session_state(self) -> None:
        """Saves browser cookies so Canvas SSO sessions stay active across runs."""
        if self.context is None:
            return
        try:
            self.context.storage_state(path=str(self._state_file))
        except Exception as exc:
            logger.warning("Could not save session state: %s", exc)

    def _restore_session_state(self) -> None:
        """Restores previously saved Canvas session cookies into Chromium."""
        if self.context is None or not self._state_file.exists():
            return
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
            cookies = state.get("cookies", [])
            if cookies:
                self.context.add_cookies(cookies)
                logger.info("Restored %d saved session cookies.", len(cookies))
        except Exception as exc:
            logger.warning("Could not restore saved session state: %s", exc)

    def start(self) -> None:
        """Launches Chromium with a persistent user profile (safe to call twice)."""
        if self.context is not None:
            return
        self.config.ensure_directories()
        session_dir = self.config.browser_session_dir.resolve()
        logger.info("Launching Chromium at %s (headless=%s)", session_dir, self.config.headless)
        self._playwright = sync_playwright().start()
        self.context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(session_dir),
            headless=self.config.headless,
            accept_downloads=True,
            # Headful runs follow the real window, so the window can be moved or resized freely.
            # Headless keeps a fixed viewport, where there is no window to speak of.
            viewport=None if not self.config.headless else {"width": 1440, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        self.context.set_default_timeout(30000)
        self._restore_session_state()
        self.canvas_page = self.context.pages[0] if self.context.pages else self.context.new_page()

    def close(self) -> None:
        """Saves cookies and cleanly shuts down Chromium and Playwright."""
        if self.context is not None:
            self.save_session_state()
            try:
                self.context.close()
            except Exception as exc:
                logger.warning("Failed to close browser context cleanly: %s", exc)
            self.context = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception as exc:
                logger.warning("Failed to stop Playwright cleanly: %s", exc)
            self._playwright = None

    def close_lab_tabs(self) -> None:
        """Closes completed Vocareum and AWS Console tabs before starting the next lab."""
        for attr in ("aws_console_page", "vocareum_page"):
            pg = getattr(self, attr, None)
            if pg is not None and pg is not self.canvas_page and not pg.is_closed():
                try:
                    pg.close()
                except Exception:
                    pass
            setattr(self, attr, None)

        if self.context is not None:
            for page in list(self.context.pages):
                try:
                    url = (page.url or "").lower()
                    if page is not self.canvas_page and ("vocareum.com" in url or "console.aws.amazon.com" in url):
                        page.close()
                except Exception:
                    pass

    def capture_screenshot(self, page: Optional[Page], label: str) -> Optional[Path]:
        """Captures a full-page screenshot for debugging when an error occurs."""
        if page is None or page.is_closed():
            return None
        safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "screenshot"
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        path = self.config.screenshots_dir / f"{timestamp}_{safe_label}.png"
        try:
            page.screenshot(path=str(path), full_page=True)
            logger.info("Saved screenshot: %s", path)
            return path
        except Exception as exc:
            logger.warning("Could not save screenshot: %s", exc)
            return None

    def _is_login_or_sso_page(self, page: Page) -> bool:
        url = page.url.lower()
        if any(marker in url for marker in SSO_URL_MARKERS):
            return True
        return page.locator("input[type='password']").count() > 0

    def ensure_canvas_authenticated(self) -> Page:
        """Opens Canvas Modules and pauses for manual SSO/MFA only if not logged in."""
        assert self.canvas_page is not None
        page = self.canvas_page
        logger.info("Navigating to Canvas modules: %s", self.config.canvas_modules_url)
        page.goto(self.config.canvas_modules_url, wait_until="domcontentloaded")

        modules = page.locator("#context_modules, .context_module")
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if not self._is_login_or_sso_page(page) and modules.count() > 0:
                break
            page.wait_for_timeout(500)

        if self._is_login_or_sso_page(page) or modules.count() == 0:
            self._request_manual_login(page)

        expect(modules.first).to_be_visible(timeout=60000)
        self.save_session_state()
        return page

    def _request_manual_login(self, page: Page) -> None:
        """Pauses for manual SSO/MFA when a human is present, else fails with an actionable error."""
        if not _stdin_is_interactive():
            raise CanvasLoginRequired(
                "Canvas requires an interactive SSO/MFA login, but this run has no terminal to prompt in. "
                f"Log in once from a desktop session so the session is saved to {self._state_file}, "
                f"or place a valid storage_state.json in {self.config.browser_session_dir.resolve()} and re-run."
            )
        print("\nMANUAL LOGIN REQUIRED: Complete SSO/MFA in Chromium, then press ENTER here.")
        input("Press ENTER after login completes... ")
        if "instructure.com" not in page.url.lower():
            page.goto(self.config.canvas_modules_url, wait_until="domcontentloaded")

    def list_unsubmitted_labs(self, page: Page) -> list[dict]:
        """Scans Canvas Modules and returns ONLY unsubmitted labs (excludes checkmarks, 'Submitted', 1/1, and KC quizzes)."""
        return page.evaluate(
            """() => {
                const rows = Array.from(document.querySelectorAll('.context_module_item'));
                const results = [];
                rows.forEach((row, domIdx) => {
                    const link = row.querySelector('a.ig-title');
                    if (!link) return;
                    const title = (link.innerText || '').trim();
                    const href = link.href || '';
                    if (!title || /^kc\\s*-/i.test(title)) return;

                    const rowClass = (row.className || '').toLowerCase();
                    if (rowClass.includes('context_module_sub_header')) return;

                    const rowText = (row.innerText || '').replace(/\\s+/g, ' ').trim();
                    const aria = Array.from(row.querySelectorAll('[aria-label], [title], i'))
                        .map(el => (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '') + ' ' + (el.className || ''))
                        .join(' ')
                        .toLowerCase();

                    // Any full-marks fraction counts, not just the literal 1/1: a lab worth
                    // 2 points reads 2/2 and used to be offered again.
                    const frac = rowText.match(/(\\d+(?:\\.\\d+)?)\\s*\\/\\s*(\\d+(?:\\.\\d+)?)/);
                    const fullMarks = !!frac && parseFloat(frac[2]) > 0 && parseFloat(frac[1]) >= parseFloat(frac[2]);
                    const isSubmitted =
                        /\\bsubmitted\\b|\\bgraded\\b/i.test(rowText) ||
                        row.querySelector('.icon-check, .completed, .requirement-completed') !== null ||
                        /\\bcompleted\\b|\\bchecked\\b/.test(aria) ||
                        fullMarks;

                    if (isSubmitted) return;

                    const hasSubmit =
                        /\\bsubmit\\b/i.test(rowText) ||
                        row.querySelector('.icon-off, .uncompleted') !== null ||
                        /must\\s+submit|to\\s+do/.test(aria);
                    const isLab = /\\[(jaws|lx|lab|activity)\\]|\\b(lab|activity)\\b/i.test(title);

                    if (hasSubmit || isLab) {
                        results.push({ domIdx, title, href });
                    }
                });
                return results;
            }"""
        )

    def prompt_unsubmitted_labs(self) -> list[str]:
        """Displays ONLY unsubmitted labs and returns the user's chosen lab titles."""
        if not _stdin_is_interactive():
            raise CanvasLoginRequired(
                'No --labs selector was given, and this run has no terminal to ask for one. '
                'Re-run with --labs "<lab title or URL>".'
            )
        page = self.ensure_canvas_authenticated()
        unsubmitted = self.list_unsubmitted_labs(page)
        # Canvas only marks an item submitted when the LTI reports completion back, which it often
        # does not, so a finished lab can still be listed. Our own graded history is the reliable
        # half of that check.
        unsubmitted, already_graded = self._split_already_graded(unsubmitted, self._graded_lab_titles())
        for item in already_graded:
            print(f"  [already graded] {item['title']}")
        if not unsubmitted:
            if already_graded:
                print("\nNothing left to run: every listed lab was already graded by an earlier run.")
            else:
                print("\nAll Canvas labs appear to be completed (1/1 or checkmark)!")
            return []

        print("\nUnsubmitted Canvas Labs (completed 1/1 & checkmarked items excluded):")
        for idx, item in enumerate(unsubmitted, start=1):
            print(f"  [{idx}] {item['title']}")

        raw = input("\nEnter lab number(s) or title prefix(es) separated by commas: ").strip()
        if not raw:
            return []

        chosen: list[str] = []
        for token in [t.strip() for t in raw.split(",") if t.strip()]:
            if token.isdigit():
                i = int(token) - 1
                if 0 <= i < len(unsubmitted):
                    chosen.append(unsubmitted[i]["title"])
                else:
                    raise ValueError(f"Invalid selection number: {token}")
            else:
                chosen.append(token)
        return chosen

    def _graded_lab_titles(self) -> list[str]:
        """Lab titles that an earlier run submitted with a passing grade."""
        return graded_lab_titles(self.config.results_file)

    @staticmethod
    def _split_already_graded(items: list[dict], graded_titles: list[str]) -> tuple[list[dict], list[dict]]:
        """Splits picker rows into (still to do, already graded by an earlier run)."""
        graded = [title.strip().lower() for title in graded_titles if title and title.strip()]

        def is_done(item: dict) -> bool:
            title = str(item.get("title") or "").strip().lower()
            return bool(title) and any(g in title or title in g for g in graded)

        return [item for item in items if not is_done(item)], [item for item in items if is_done(item)]

    def _find_matching_open_vocareum_tab(self, lab_name: str) -> Optional[Page]:
        if self.context is None:
            return None
        needle = lab_name.strip().lower()
        for page in self.context.pages:
            try:
                if page.is_closed() or "vocareum.com" not in (page.url or "").lower():
                    continue
                if needle in (page.title() or "").lower() or any(needle in (f.url or "").lower() for f in page.frames):
                    return page
            except Exception:
                continue
        return None

    def navigate_to_lab(self, lab_url: Optional[str] = None, lab_name: Optional[str] = None) -> tuple[Page, str]:
        """Opens the requested lab on Canvas (or reuses an open Vocareum tab matching lab_name)."""
        assert self.context is not None
        page = self.canvas_page or self.context.new_page()

        if lab_url and "vocareum.com" in lab_url.lower():
            page.goto(lab_url, wait_until="domcontentloaded")
            self.vocareum_page = page
            return page, lab_name or lab_url

        if lab_name:
            existing_tab = self._find_matching_open_vocareum_tab(lab_name)
            if existing_tab is not None:
                existing_tab.bring_to_front()
                self.vocareum_page = existing_tab
                return existing_tab, (existing_tab.title() or lab_name).strip()

        self.ensure_canvas_authenticated()

        if lab_url:
            page.goto(lab_url, wait_until="domcontentloaded")
            return self._launch_vocareum_from_canvas(page), (page.title() or lab_url).strip()

        if not lab_name:
            raise ValueError("No lab name or URL specified.")

        matches = page.locator(".context_module_item a.ig-title").filter(
            has_text=re.compile(re.escape(lab_name), re.I)
        )
        if matches.count() == 0:
            raise RuntimeError(f"Could not find any Canvas module item matching '{lab_name}'.")

        target = matches.first
        resolved_title = (target.inner_text() or lab_name).strip()
        target.scroll_into_view_if_needed()
        target.click()
        page.wait_for_load_state("domcontentloaded")
        return self._launch_vocareum_from_canvas(page), resolved_title

    def _find_any_vocareum_tab(self) -> Optional[Page]:
        if self.context is None:
            return None
        for page in reversed(self.context.pages):
            if not page.is_closed() and "vocareum.com" in (page.url or "").lower():
                return page
        return None

    def _open_voc_locator(self, locator) -> Optional[Page]:
        assert self.context is not None
        try:
            with self.context.expect_page(timeout=25000) as info:
                locator.first.click()
            voc_page = info.value
        except PlaywrightTimeoutError:
            voc_page = self._find_any_vocareum_tab() or self.canvas_page

        assert voc_page is not None
        voc_page.wait_for_load_state("domcontentloaded")
        try:
            voc_page.wait_for_url(re.compile(r"vocareum\.com", re.I), timeout=25000)
        except PlaywrightTimeoutError:
            pass

        if "contentcontroller.com" in voc_page.url.lower():
            raise RuntimeError(f"Selected item opened a non-Vocareum slide deck ({voc_page.url}).")

        has_voc_frame = any("vocareum.com" in (f.url or "").lower() for f in voc_page.frames)
        if voc_page is self.canvas_page and "vocareum.com" not in voc_page.url.lower() and not has_voc_frame:
            return None

        self.vocareum_page = voc_page
        return voc_page

    def _launch_vocareum_from_canvas(self, canvas_page: Page) -> Page:
        """Clicks the Canvas LTI launch button and returns the opened Vocareum page."""
        reloaded = False
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if not reloaded:
                try:
                    msg = canvas_page.locator("text=/successfully loaded in a new browser window/i")
                    if msg.count() > 0 and msg.first.is_visible():
                        reloaded = True
                        canvas_page.reload(wait_until="domcontentloaded")
                        continue
                except Exception:
                    pass

            for frame in canvas_page.frames:
                if "vocareum.com" in (frame.url or "").lower():
                    self.vocareum_page = canvas_page
                    return canvas_page

                candidates = [
                    frame.get_by_role("button", name=re.compile(r"new\s+window", re.I)),
                    frame.get_by_role("link", name=re.compile(r"new\s+window", re.I)),
                    frame.locator("button:has-text('new window'), a:has-text('new window')"),
                    frame.locator(
                        "button[class*='tool_launch'], a[class*='tool_launch'], "
                        "form[id^='tool_form'] button, form[id^='tool_form'] input[type='submit']"
                    ),
                ]
                for loc in candidates:
                    try:
                        if loc.count() > 0 and loc.first.is_visible():
                            opened = self._open_voc_locator(loc)
                            if opened is not None:
                                return opened
                    except RuntimeError:
                        raise
                    except Exception:
                        continue

            canvas_page.wait_for_timeout(1000)

        self.capture_screenshot(canvas_page, "canvas_lti_launch_missing")
        raise RuntimeError(f"Could not find Canvas new-window button or Vocareum iframe on {canvas_page.url}.")