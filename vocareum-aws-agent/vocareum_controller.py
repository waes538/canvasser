from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Optional

try:
    from playwright.sync_api import BrowserContext, Frame, Locator, Page, TimeoutError as PlaywrightTimeoutError
except ImportError:  # pragma: no cover
    # Define minimal placeholder classes for type checking when Playwright is not installed.
    BrowserContext = Frame = Locator = Page = object
    class PlaywrightTimeoutError(Exception):
        pass

from config import AgentConfig
from narrator import Narrator

try:
    from markdownify import markdownify as _html_to_md
except ImportError:
    _html_to_md = None

logger = logging.getLogger("vocareum_agent.vocareum")


@dataclass
class AWSCredentials:
    """Temporary IAM session credentials extracted from Vocareum Details."""

    access_key_id: str
    secret_access_key: str
    session_token: str = ""
    region: str = "us-east-1"

    def to_env(self) -> dict[str, str]:
        """Returns AWS credential environment variables for CLI/boto3 subprocesses."""
        env = {
            "AWS_ACCESS_KEY_ID": self.access_key_id,
            "AWS_SECRET_ACCESS_KEY": self.secret_access_key,
            "AWS_DEFAULT_REGION": self.region,
            "AWS_REGION": self.region,
        }
        if self.session_token:
            env["AWS_SESSION_TOKEN"] = self.session_token
        return env

    def to_env_dict(self) -> dict[str, str]:
        """Alias for to_env() expected by LabSolver.execute_plan()."""
        return self.to_env()


def html_to_clean_markdown(html: str) -> str:
    """Converts Vocareum HTML lab instructions into clean Markdown text, stripping scripts/styles."""
    if not html:
        return ""
    cleaned_html = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", html, flags=re.DOTALL | re.IGNORECASE)
    if _html_to_md is not None:
        return _html_to_md(cleaned_html, heading_style="ATX").strip()
    text = re.sub(r"<[^>]+>", " ", cleaned_html)
    return re.sub(r"\s+", " ", text).strip()


def parse_aws_credentials(text: str, default_region: str = "us-east-1") -> AWSCredentials:
    """Parses AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, and optional AWS_SESSION_TOKEN from text."""
    ak_match = re.search(r"(?:AWS_ACCESS_KEY_ID|aws_access_key_id)\s*=\s*[\"']?([A-Z0-9]{16,})[\"']?", text)
    sk_match = re.search(r"(?:AWS_SECRET_ACCESS_KEY|aws_secret_access_key)\s*=\s*[\"']?([A-Za-z0-9/+=]{30,})[\"']?", text)
    st_match = re.search(r"(?:AWS_SESSION_TOKEN|aws_session_token)\s*=\s*[\"']?([A-Za-z0-9/+=._-]+)[\"']?", text)
    reg_match = re.search(
        r"(?:AWS_DEFAULT_REGION|AWS_REGION|LabRegion|region)\s*(?:[:=]\s*|\s+)[\"']?([a-z]{2}-[a-z]+-\d)[\"']?",
        text,
        re.IGNORECASE,
    )

    if not ak_match or not sk_match:
        raise ValueError("Could not parse AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY from Vocareum text.")

    return AWSCredentials(
        access_key_id=ak_match.group(1).strip(),
        secret_access_key=sk_match.group(1).strip(),
        session_token=st_match.group(1).strip() if st_match else "",
        region=reg_match.group(1).strip() if reg_match else default_region,
    )


# Vocareum's Details popover reports 'Submission count: 1 / Total allowed: 20' once a lab has
# been submitted, even when no score fraction is on screen.
SUBMISSION_COUNT_PATTERN = re.compile(r"submission\s*count\s*[:=\-]?\s*(\d+)", re.I)

STATE_LINE_PATTERN = re.compile(
    r"submi|score|grade|attempt|total|complete|status|report|started|ready|points",
    re.I,
)


def parse_grade_output(text: str) -> Optional[dict]:
    """Parses score fractions like '1/1' or '100/100' and returns float scores with pass status."""
    match = re.search(r"\b(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\b", text or "")
    if not match:
        return None
    score = float(match.group(1))
    max_score = float(match.group(2))
    if max_score <= 0:
        return None
    passed = score >= max_score
    return {
        "score": score,
        "max_score": max_score,
        "passed": passed,
        "raw": match.group(0),
    }


class VocareumController:
    """Automates Vocareum lab lifecycle: start sandbox, extract guide/creds, open AWS Console, and submit."""

    html_to_markdown = staticmethod(html_to_clean_markdown)
    parse_credentials_text = staticmethod(parse_aws_credentials)
    parse_grade_text = staticmethod(parse_grade_output)

    def __init__(
        self,
        page: Page,
        context: Optional[BrowserContext],
        config: AgentConfig,
        narrator: Optional[Narrator] = None,
    ) -> None:
        self.page = page
        self.context = context
        self.config = config
        self.narrator = narrator or Narrator(enabled=False)

    def _all_pages(self) -> list[Page]:
        """Returns all open browser pages, prioritizing Vocareum tabs first."""
        pages: list[Page] = []
        if self.context is not None:
            for pg in reversed(self.context.pages):
                try:
                    if not pg.is_closed():
                        pages.append(pg)
                except Exception:
                    continue
        if not self.page.is_closed() and self.page not in pages:
            pages.append(self.page)

        voc_pages = [pg for pg in pages if "vocareum.com" in (pg.url or "").lower()]
        other_pages = [pg for pg in pages if pg not in voc_pages]
        return voc_pages + other_pages

    def _candidate_frames(self) -> list[Frame]:
        """Returns non-detached frames across all open tabs, prioritizing Vocareum frames."""
        voc_frames: list[Frame] = []
        other_frames: list[Frame] = []
        for pg in self._all_pages():
            for frame in pg.frames:
                try:
                    if frame.is_detached():
                        continue
                    url = (frame.url or "").lower()
                    if "vocareum" in url:
                        voc_frames.append(frame)
                    else:
                        other_frames.append(frame)
                except Exception:
                    continue
        return voc_frames + other_frames

    def inspect_dom(self) -> None:
        """Logs open tabs, frames, completion state lines, and visible controls for diagnostics."""
        frames = self._candidate_frames()
        logger.info("Inspecting %d frames across %d open tab(s)", len(frames), len(self._all_pages()))
        self._dump_canvas_module_rows()
        for idx, frame in enumerate(frames):
            # The lines that reveal whether the lab was already submitted, started, or graded.
            try:
                body = frame.locator("body").inner_text(timeout=2500)
                state = [
                    " ".join(line.split())[:150]
                    for line in body.splitlines()
                    if line.strip() and STATE_LINE_PATTERN.search(line)
                ][:25]
                logger.info("Frame [%d] state url=%s | lines=%s", idx, frame.url, state)
            except Exception as exc:
                logger.info("Frame [%d] state url=%s | error=%s", idx, frame.url, exc)
            try:
                controls = frame.locator(
                    "button, a, [role='button'], div.btn, input[type='button'], input[type='submit']"
                ).all_inner_texts()
                cleaned = [c.strip().replace("\n", " ") for c in controls if c.strip()]
                logger.info("Frame [%d] name=%s url=%s | controls=%s", idx, frame.name, frame.url, cleaned[:35])
            except Exception as exc:
                logger.info("Frame [%d] name=%s url=%s | error=%s", idx, frame.name, frame.url, exc)

    def _dump_canvas_module_rows(self) -> None:
        """Logs how Canvas marks each module item, which is what the lab picker filters on."""
        script = """() => Array.from(document.querySelectorAll('.context_module_item')).map(row => {
            const link = row.querySelector('a.ig-title');
            return {
                title: link ? (link.innerText || '').trim() : '',
                cls: row.className || '',
                text: (row.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 160),
                aria: Array.from(row.querySelectorAll('[aria-label], [title], i'))
                    .map(el => (el.getAttribute('aria-label') || '') + '|' + (el.className || ''))
                    .join(' ; ').slice(0, 300),
            };
        })"""
        for page in self._all_pages():
            if "instructure.com" not in (page.url or "").lower():
                continue
            try:
                rows = page.evaluate(script)
            except Exception as exc:
                logger.info("Canvas module dump failed on %s: %s", page.url, exc)
                continue
            for row in rows or []:
                if not row.get("title"):
                    continue
                logger.info(
                    "Canvas row | %s | cls=%s | text=%s | aria=%s",
                    row["title"], row["cls"], row["text"], row["aria"],
                )

    def is_lab_already_submitted(self) -> Optional[dict]:
        """Reads any submission count or passing grade Vocareum already records for this lab."""
        state = self._submission_state()
        if state is not None:
            return state
        # The counts sit behind the toolbar's Details control, not in the page body, so a lab
        # submitted in an earlier session looks untouched until that control is opened.
        try:
            opened = self._click_generic_details()
        except Exception as exc:
            logger.debug("Could not open Details to read the submission state: %s", exc)
            opened = False
        if not opened:
            return None
        try:
            self.page.wait_for_timeout(1000)
            state = self._submission_state()
        finally:
            for frame in self._candidate_frames():
                self._dismiss_any_modal(frame)
                break
        return state

    def _submission_state(self) -> Optional[dict]:
        """Scans the frames for a passing grade or a positive submission count."""
        for frame in self._candidate_frames():
            try:
                body_text = frame.locator("body").inner_text(timeout=2500)
                for line in body_text.splitlines():
                    if any(k in line.lower() for k in ("grade", "score", "submitted", "total")):
                        parsed = parse_grade_output(line)
                        if parsed and parsed["passed"]:
                            return parsed
                count_match = SUBMISSION_COUNT_PATTERN.search(body_text)
                if count_match and int(count_match.group(1)) > 0:
                    # Submitted at least once, but no passing fraction to read: still done.
                    logger.info(
                        "Vocareum reports %s submission(s) for this lab; treating it as submitted.",
                        count_match.group(1),
                    )
                    return {
                        "score": None,
                        "max_score": None,
                        "passed": None,
                        "already_submitted": True,
                        "raw": count_match.group(0),
                    }
            except Exception:
                continue
        return None

    @staticmethod
    def _is_control_enabled(locator: Locator) -> bool:
        """Checks both Playwright's enabled state and common CSS/ARIA disabled indicators."""
        try:
            if not locator.is_enabled():
                return False
            cls = (locator.get_attribute("class") or "").lower()
            aria_disabled = (locator.get_attribute("aria-disabled") or "").lower()
            if "disabled" in cls or aria_disabled == "true":
                return False
            return True
        except Exception:
            return False

    @staticmethod
    def _click_resilient(locator: Locator, page: Optional[Page] = None) -> None:
        """Clicks an element reliably using scroll, normal click, bounding-box mouse click, force, and DOM click."""
        try:
            locator.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        try:
            locator.click(timeout=5000)
            return
        except Exception:
            pass
        if page is not None:
            try:
                box = locator.bounding_box(timeout=2000)
                if box and box["width"] > 0 and box["height"] > 0:
                    page.mouse.click(box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)
                    return
            except Exception:
                pass
        try:
            locator.click(force=True, timeout=5000)
            return
        except Exception:
            locator.evaluate("(el) => el.click()")

    def _find_visible_control(self, frame: Frame, candidates: list[Locator]) -> Optional[Locator]:
        """Returns the first visible locator item among candidate accessibility/CSS locators."""
        for loc in candidates:
            try:
                count = loc.count()
                for idx in range(count):
                    item = loc.nth(idx)
                    if item.is_visible():
                        return item
            except Exception:
                continue
        return None

    def _shadow_dom_click_by_label(self, frame: Frame, label_regex: str) -> bool:
        """
        Traverses Shadow DOM roots inside a frame, locates a visible control matching label_regex,
        and clicks its bounding-box center via Playwright mouse.click(x, y).
        """
        try:
            coords = frame.evaluate(
                """(patternSrc) => {
                    const re = new RegExp(patternSrc, 'i');
                    const visited = new Set();
                    const matches = [];
                    const walk = (root) => {
                        if (!root || visited.has(root)) return;
                        visited.add(root);
                        const nodes = root.querySelectorAll('button, a, [role="button"], div.btn, input[type="button"], input[type="submit"], *');
                        for (const el of nodes) {
                            if (el.shadowRoot) walk(el.shadowRoot);
                            const tag = (el.tagName || '').toLowerCase();
                            const role = (el.getAttribute && el.getAttribute('role')) || '';
                            const isInteractive = tag === 'button' || tag === 'a' || tag === 'input' || role === 'button' || (el.classList && el.classList.contains('btn'));
                            if (!isInteractive) continue;
                            const style = window.getComputedStyle(el);
                            if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) continue;
                            const rect = el.getBoundingClientRect();
                            if (rect.width <= 0 || rect.height <= 0) continue;
                            const txt = (el.innerText || el.value || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                            if (re.test(txt)) {
                                matches.push({ x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 });
                            }
                        }
                    };
                    walk(document);
                    return matches.length ? matches[0] : null;
                }""",
                label_regex,
            )
            if not coords:
                return False
            offset_x, offset_y = 0.0, 0.0
            try:
                frame_el = frame.frame_element()
                fbox = frame_el.bounding_box()
                if fbox:
                    offset_x, offset_y = fbox["x"], fbox["y"]
            except Exception:
                pass
            frame.page.mouse.click(offset_x + float(coords["x"]), offset_y + float(coords["y"]))
            return True
        except Exception:
            return False

    def _find_start_lab_locator(self, frame: Frame) -> Optional[Locator]:
        """Finds a visible 'Start Lab' control using accessibility-tree, Vocareum ID, and CSS locators."""
        candidates = [
            frame.locator("#startawslab, #startlab, [id*='startawslab' i], [id*='startlab' i]"),
            frame.get_by_role("button", name=re.compile(r"^\s*start\s*lab\s*$", re.I)),
            frame.get_by_role("link", name=re.compile(r"^\s*start\s*lab\s*$", re.I)),
            frame.get_by_text(re.compile(r"^\s*Start\s+Lab\s*$", re.I)),
            frame.locator(
                "div.btn:has-text('Start Lab'), button:has-text('Start Lab'), "
                "a:has-text('Start Lab'), [role='button']:has-text('Start Lab')"
            ),
        ]
        return self._find_visible_control(frame, candidates)

    def _dismiss_aws_modal(self) -> None:
        """Closes any open Vocareum AWS status/credentials modal so toolbar controls are unobstructed."""
        for frame in self._candidate_frames():
            for sel in (
                "#modal-table-report-aws button.close",
                "#modal-table-report-aws .close",
                ".modal.in button.close",
            ):
                try:
                    loc = frame.locator(sel)
                    if loc.count() > 0 and loc.first.is_visible():
                        self._click_resilient(loc.first, page=frame.page)
                        frame.page.wait_for_timeout(300)
                        return
                except Exception:
                    continue

    @staticmethod
    def _sandbox_timer_seconds(text: str) -> Optional[int]:
        """Reads the Vocareum countdown. '00:00' means the sandbox is not up yet, not that it is."""
        match = re.search(r"\b(\d{1,3}):(\d{2})(?::(\d{2}))?\b", text or "")
        if not match:
            return None
        first, second, third = match.group(1), match.group(2), match.group(3)
        if third is None:
            return int(first) * 60 + int(second)
        return int(first) * 3600 + int(second) * 60 + int(third)

    def _is_aws_sandbox_ready(self) -> bool:
        """
        Returns True only when the Vocareum AWS sandbox is actively running and finished provisioning:
        - Start Lab spinner (#awsbtnspinbox) is NOT visible and modal progress is NOT 'in creation'.
        - A live countdown timer (e.g. '03:59:12' or '2:32') is visible and '--:--' is gone.
        """
        for frame in self._candidate_frames():
            if "vocareum.com" not in (frame.url or "").lower():
                continue
            try:
                spinner = frame.locator("#awsbtnspinbox")
                if spinner.count() > 0 and spinner.first.is_visible():
                    return False
                progress = frame.locator("#report_aws_progress_box")
                if progress.count() > 0 and progress.first.is_visible():
                    ptxt = (progress.first.inner_text() or "").lower()
                    if "in creation" in ptxt or "creating" in ptxt or "starting" in ptxt:
                        return False
            except Exception:
                pass

            try:
                body_text = frame.locator("body").inner_text(timeout=2000)
                lowered = body_text.lower()
                has_toolbar = "end lab" in lowered or "start lab" in lowered or "details" in lowered
                if not has_toolbar:
                    continue
                # The Start Lab modal states the provisioning state outright.
                if "lab status: ready" in lowered or "lab status:ready" in lowered:
                    return True
                if "--:--" in body_text:
                    continue
                if "in creation" in lowered or "creating" in lowered:
                    continue
                seconds = self._sandbox_timer_seconds(body_text)
                # Sandboxes routinely take minutes to provision; a 00:00 countdown means the
                # clock has not started, so the keys are not there yet.
                if seconds is not None and seconds > 0:
                    return True
            except Exception:
                continue
        return False

    def start_lab(self, timeout_seconds: Optional[int] = None) -> bool:
        """Finds and clicks 'Start Lab' across all tabs/frames/Shadow DOM and waits for the live timer."""
        wait_budget = timeout_seconds if timeout_seconds is not None else self.config.lab_start_timeout_sec
        self.narrator.say("Starting Vocareum AWS lab", "Locating Start Lab in the Vocareum toolbar.")
        clicked_start = False
        discover_deadline = time.monotonic() + 45.0

        while time.monotonic() < discover_deadline:
            if self._is_aws_sandbox_ready():
                logger.info("Vocareum AWS sandbox is already active.")
                self._dismiss_aws_modal()
                return True

            for frame in self._candidate_frames():
                start_btn = self._find_start_lab_locator(frame)
                if start_btn is not None:
                    self.page = frame.page
                    if self._is_control_enabled(start_btn):
                        logger.info("Clicking 'Start Lab' in frame %s", frame.url)
                        self._click_resilient(start_btn, page=frame.page)
                        clicked_start = True
                        break
                    logger.info("'Start Lab' is currently disabled (lab is booting or already running).")
                    clicked_start = True
                    break

                if "vocareum.com" in (frame.url or "").lower():
                    if self._shadow_dom_click_by_label(frame, r"^\s*Start\s+Lab\s*$"):
                        self.page = frame.page
                        logger.info("Clicked 'Start Lab' via Shadow DOM traversal in frame %s", frame.url)
                        clicked_start = True
                        break

            if clicked_start:
                break

            self.page.wait_for_timeout(1000)

        if not clicked_start and not self._is_aws_sandbox_ready():
            self.inspect_dom()
            raise RuntimeError("Could not locate 'Start Lab' button in Vocareum frames.")

        logger.info("Waiting up to %ds for Vocareum AWS sandbox to become ready...", wait_budget)
        ready_deadline = time.monotonic() + float(wait_budget)
        last_report = time.monotonic()
        while time.monotonic() < ready_deadline:
            if self._is_aws_sandbox_ready():
                logger.info("Vocareum AWS sandbox is ready.")
                self._dismiss_aws_modal()
                return True
            if time.monotonic() - last_report >= 30.0:
                logger.info("Still provisioning: %ds left before this attempt gives up.", int(ready_deadline - time.monotonic()))
                last_report = time.monotonic()
            self.page.wait_for_timeout(2000)

        raise TimeoutError(f"Vocareum AWS sandbox did not become ready within {wait_budget} seconds.")

    def extract_instructions(self) -> str:
        """Extracts lab instructions from Vocareum frames as Markdown, prioritizing readMeIframe."""
        selectors = [
            "#instructions",
            ".instructions",
            ".lab-instructions",
            ".markdown-body",
            "[class*='instruction']",
            "main",
            "body",
        ]
        frames = self._candidate_frames()
        readme_frames = [
            f for f in frames if "readme" in (f.name or "").lower() or "readme.html" in (f.url or "").lower()
        ]
        ordered_frames = readme_frames + [f for f in frames if f not in readme_frames]

        best_md = ""
        for frame in ordered_frames:
            is_readme = frame in readme_frames
            frame_selectors = ["body"] if is_readme else selectors
            for sel in frame_selectors:
                try:
                    loc = frame.locator(sel)
                    if loc.count() > 0:
                        html = loc.first.inner_html(timeout=3000)
                        md = html_to_clean_markdown(html)
                        if len(md) > len(best_md):
                            best_md = md
                except Exception:
                    continue
            if is_readme and len(best_md) > 300:
                break
        logger.info("Extracted %d characters of lab instructions.", len(best_md))
        return best_md

    def extract_aws_credentials(self) -> AWSCredentials:
        """Opens Details -> AWS -> Show in Vocareum and parses temporary AWS CLI credentials."""
        self.narrator.say("Extracting temporary AWS credentials", "Opening Vocareum Details to retrieve session keys.")

        # If the keys are already on screen - someone opened the panel by hand, or a previous
        # attempt left it open - use them instead of clicking around and closing the panel.
        existing = self._read_visible_credentials()
        if existing is not None:
            logger.info("Using AWS credentials already visible on the page (region=%s).", existing.region)
            return existing

        self._open_credentials_panel()
        if not self._click_aws_show():
            self._reveal_aws_keys()
        return self._collect_until_credentials()

    def _read_visible_credentials(self) -> Optional[AWSCredentials]:
        """Parses the key block if it is already rendered in any frame."""
        for frame in self._candidate_frames():
            try:
                text = self._credential_text_from_frame(frame)
            except Exception:
                continue
            if not any(marker in text for marker in self.CREDENTIAL_MARKERS):
                continue
            try:
                return parse_aws_credentials(text, default_region=self.config.aws_default_region)
            except Exception:
                continue
        return None

    def _reveal_aws_keys(self) -> None:
        """Older builds: a direct '#showawsbtn' in the Details table, or an 'AWS' dropdown item."""
        for frame in self._candidate_frames():
            show_btn = self._find_visible_control(
                frame,
                [
                    frame.locator("#showawsbtn"),
                    frame.locator("#reports .dropdown-menu [role='button']:has-text('Show'), #reports .dropdown-menu div:has-text('Show')"),
                ],
            )
            if show_btn is not None:
                self._click_resilient(show_btn, page=frame.page)
                frame.page.wait_for_timeout(1000)
                break

            aws_item = self._find_visible_control(
                frame,
                [
                    frame.locator(".dropdown-menu a:has-text('AWS'), .dropdown-menu button:has-text('AWS'), [role='menuitem']:has-text('AWS')"),
                ],
            )
            if aws_item is not None:
                self._click_resilient(aws_item, page=frame.page)
                frame.page.wait_for_timeout(1000)
                break

    def _collect_until_credentials(self) -> AWSCredentials:
        # Poll for the credentials block and click any secondary 'Show' button inside the modal.
        deadline = time.monotonic() + 25.0
        clicked_modal_show = False
        inspected: list[str] = []
        while time.monotonic() < deadline:
            for frame in self._candidate_frames():
                try:
                    text = self._credential_text_from_frame(frame)
                    if any(marker in text for marker in self.CREDENTIAL_MARKERS):
                        creds = parse_aws_credentials(text, default_region=self.config.aws_default_region)
                        logger.info("Extracted temporary AWS credentials (region=%s).", creds.region)
                        self._dismiss_aws_modal()
                        return creds

                    if not clicked_modal_show:
                        modal_show = self._find_visible_control(
                            frame,
                            [
                                frame.locator(
                                    "#modal-table-report-aws button:has-text('Show'), "
                                    "#modal-table-report-aws a:has-text('Show'), "
                                    "#modal-table-report-aws [role='button']:has-text('Show'), "
                                    ".modal.in button:has-text('Show'), .modal.in a:has-text('Show')"
                                ),
                            ],
                        )
                        if modal_show is not None:
                            self._click_resilient(modal_show, page=frame.page)
                            clicked_modal_show = True
                            frame.page.wait_for_timeout(600)

                    # Keys pending: the popover may need its AWS Show, and the Credentials
                    # modal that follows needs its own AWS CLI Show.
                    self._click_aws_show()

                    label = (frame.url or "?(detached)")[:110]
                    if label not in inspected:
                        inspected.append(label)
                except Exception:
                    continue

            self.page.wait_for_timeout(800)

        raw = self._credentials_from_raw_html()
        if raw is not None:
            # The keys were on the page but behind a control the click paths could not reach.
            logger.warning(
                "Read AWS credentials directly from the page HTML: the Details controls did not respond to clicks."
            )
            self._dismiss_aws_modal()
            return raw

        bundle = self._dump_credentials_debug()
        where = ", ".join(inspected[:4]) if inspected else "no inspectable frames"
        if bundle:
            where += f"; debug bundle: {bundle}"
        raise RuntimeError(
            "Could not locate AWS CLI credentials in Vocareum Details "
            f"(checked: {where}). Open Details > AWS in the Vocareum toolbar yourself to confirm the keys "
            "are on screen; if they only appear after a click this agent does not make, report the button label."
        )

    # Ordered by how specifically each label names the key panel. Vocareum moves this control
    # between builds and labs, so match the label rather than a position in the toolbar.
    CREDENTIAL_PANEL_LABELS = (
        r"aws\s*details",
        r"aws\s*(?:cli|credentials?|access\s*keys?)",
        r"credentials?",
    )

    def _open_credentials_panel(self) -> bool:
        """Clicks the control that reveals the AWS keys, wherever this lab puts it.

        The toolbar next to it carries a plain 'Details' (submission count, allowed submissions,
        due date) and Canvas pages have their own 'Details' button, so a loose match opens the
        wrong dialog and the keys never appear.
        """
        attempts = 0
        for frame in self._candidate_frames():
            for pattern in self.CREDENTIAL_PANEL_LABELS:
                regex = re.compile(pattern, re.I)
                try:
                    locators = [
                        frame.get_by_role("button", name=regex),
                        frame.get_by_role("link", name=regex),
                        frame.get_by_text(regex),
                    ]
                except Exception:
                    continue
                for locator in locators:
                    for control in self._visible_items(locator):
                        if attempts >= 6:
                            break
                        attempts += 1
                        self._click_resilient(control, page=frame.page)
                        frame.page.wait_for_timeout(1200)
                        if self._credentials_panel_visible(frame):
                            logger.info("Opened the AWS credentials panel via %r", pattern)
                            return True
                        # Something opened, but not the key panel (a submission 'Details' or a
                        # stray 'Details' on Canvas): close it and try the next control.
                        logger.info("The %r control opened something other than the key panel; trying another.", pattern)
                        self._dismiss_any_modal(frame)

            if "vocareum.com" in (frame.url or "").lower() and self._shadow_dom_click_by_label(frame, r"aws\s*details"):
                frame.page.wait_for_timeout(1200)
                if self._credentials_panel_visible(frame):
                    return True
                self._dismiss_any_modal(frame)

        logger.warning("No AWS credentials control matched; falling back to a generic 'Details' control.")
        if self._click_generic_details():
            return self._credentials_panel_visible(self.page)
        return False

    def _visible_items(self, locator) -> list:
        """Every visible element behind a locator, in document order."""
        items: list = []
        try:
            count = locator.count()
        except Exception:
            return items
        for index in range(count):
            try:
                item = locator.nth(index)
                if item.is_visible():
                    items.append(item)
            except Exception:
                continue
        return items

    def _credentials_panel_visible(self, frame) -> bool:
        """True when the AWS key drawer is open, or the keys are already on screen.

        The drawer names its own sections ('Cloud Access', 'AWS CLI'); the submission 'Details'
        panel shows submission counts and a due date instead, so it is rejected here.
        """
        try:
            text = self._credential_text_from_frame(frame).lower()
        except Exception:
            text = ""
        if any(marker.lower() in text for marker in self.CREDENTIAL_MARKERS):
            return True
        if "aws cli" in text or "cloud access" in text:
            return True
        # The Details popover exposes an AWS row rather than a named AWS panel.
        if self._has_aws_show(frame):
            return True
        try:
            modal = frame.locator("#modal-table-report-aws")
            if modal.count() > 0 and modal.first.is_visible():
                return True
        except Exception:
            pass
        return False

    def _dismiss_any_modal(self, frame) -> None:
        """Closes whatever dialog the wrong click opened, so the toolbar is reachable again."""
        try:
            frame.page.keyboard.press("Escape")
        except Exception:
            pass
        for selector in (".modal.in button.close", "#modal-table-report-aws button.close", ".bootbox .close"):
            try:
                for item in self._visible_items(frame.locator(selector)):
                    self._click_resilient(item, page=frame.page)
                    break
            except Exception:
                continue
        frame.page.wait_for_timeout(300)

    # Both Vocareum builds label the key row differently: the Details popover calls it 'AWS:',
    # the AWS Details drawer and the Credentials modal call it 'AWS CLI:'. The drawer also has a
    # 'Show' for the SSH key, which reveals nothing useful and must not be clicked.
    AWS_SHOW_SCRIPT = """() => {
        const nodes = Array.from(document.querySelectorAll('button, a, div.btn, [role=\"button\"], input[type=\"button\"]'));
        let best = null;
        for (const el of nodes) {
            const label = (el.innerText || el.value || '').trim();
            if (!/^show$/i.test(label)) continue;
            const rect = el.getBoundingClientRect();
            if (rect.width <= 0 || rect.height <= 0) continue;
            let node = el, depth = 0, score = -1;
            for (let i = 0; i < 5 && node; i++, node = node.parentElement, depth++) {
                const text = (node.innerText || '').toLowerCase();
                if (/\\baws\\b/.test(text) && !/ssh\\s*key/.test(text)) { score = depth; break; }
            }
            if (score >= 0 && (best === null || score < best.score)) {
                best = { score, x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
            }
        }
        return best ? { x: best.x, y: best.y } : null;
    }"""

    def _aws_show_coords(self, frame):
        """Coordinates of the AWS key row's Show button in this frame, or None."""
        try:
            return frame.evaluate(self.AWS_SHOW_SCRIPT)
        except Exception:
            return None

    def _has_aws_show(self, frame) -> bool:
        """True when this frame offers a control that reveals the AWS keys."""
        return self._aws_show_coords(frame) is not None

    def _click_aws_show(self) -> bool:
        """Clicks whichever Show button belongs to the AWS key row."""
        return self._click_aws_cli_show()

    def _click_aws_cli_show(self) -> bool:
        """Clicks the 'Show' button in the AWS CLI row of the AWS Details drawer.

        The same drawer has a second 'Show' for the SSH key, and clicking that one leaves the key
        block empty, which reads exactly like 'no credentials on the page'.
        """
        script = """() => {
            const nodes = Array.from(        document.querySelectorAll('button, a, div.btn, div.vocbtn2, [role="button"], input[type="button"], input[type="submit"]'));
            let best = null;
            for (const el of nodes) {
                const label = (el.innerText || el.value || '').trim();
                if (!/^show$/i.test(label)) continue;
                const rect = el.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0) continue;
                let node = el, depth = 0, score = -1;
                for (let i = 0; i < 5 && node; i++, node = node.parentElement, depth++) {
                    const text = (node.innerText || '').toLowerCase();
                    if (/\baws\b/.test(text) && !/ssh\s*key/.test(text)) { score = depth; break; }
                }
                if (score >= 0 && (best === null || score < best.score)) {
                    best = { score, x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
                }
            }
            return best ? { x: best.x, y: best.y } : null;
        }"""
        for frame in self._candidate_frames():
            try:
                coords = frame.evaluate(script)
            except Exception:
                continue
            if not coords:
                continue
            offset_x, offset_y = 0.0, 0.0
            try:
                fbox = frame.frame_element().bounding_box()
                if fbox:
                    offset_x, offset_y = fbox["x"], fbox["y"]
            except Exception:
                pass
            try:
                frame.page.mouse.click(offset_x + float(coords["x"]), offset_y + float(coords["y"]))
            except Exception:
                continue
            logger.info("Clicked the 'Show' button in the AWS CLI row")
            frame.page.wait_for_timeout(1200)
            return True
        return False

    def _click_generic_details(self) -> bool:
        """Last-resort fallback for builds that only expose a plain 'Details' control."""
        for frame in self._candidate_frames():
            detail_btn = self._find_visible_control(
                frame,
                [
                    frame.locator("#reportsdropdown"),
                    frame.locator(
                        "div.btn:has-text('Details'), button:has-text('Details'), a:has-text('Details'), "
                        "div.vocbtn2:has-text('Details'), [class*='vocbtn']:has-text('Details'), "
                        "[id*='awsdetails' i]"
                    ),
                    frame.get_by_role("button", name=re.compile(r"^\s*details\b", re.I)),
                ],
            )
            if detail_btn is not None:
                self._click_resilient(detail_btn, page=frame.page)
                frame.page.wait_for_timeout(800)
                return True
            if "vocareum.com" in (frame.url or "").lower() and self._shadow_dom_click_by_label(frame, r"^\s*Details\b"):
                frame.page.wait_for_timeout(800)
                return True
        return False

    CREDENTIAL_MARKERS = ("AWS_ACCESS_KEY_ID", "aws_access_key_id")

    # Inventory of every control that could reveal keys, with the row text that names it.
    AWS_DEBUG_SCRIPT = """() => Array.from(
        document.querySelectorAll('button, a, div.btn, div.vocbtn2, [role="button"], input[type="button"], input[type="submit"]')
    ).map(el => ({
        tag: el.tagName.toLowerCase(),
        text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 60),
        id: el.id || '',
        cls: el.className ? String(el.className).slice(0, 80) : '',
        row: ((el.closest('tr, li, div') || {}).innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 120),
        visible: el.getBoundingClientRect().width > 0,
    })).filter(item => /aws|show|details|credential/i.test(item.text + ' ' + item.row))"""

    def _dump_credentials_debug(self) -> Optional[str]:
        """Writes frame HTML and a control inventory so a failed run can be diagnosed offline."""
        try:
            out_dir = self.config.logs_dir / f"debug_credentials_{int(time.time())}"
            out_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.warning("Could not create the credential debug directory: %s", exc)
            return None

        for index, frame in enumerate(self._candidate_frames()[:6]):
            try:
                html = frame.content() or ""
                (out_dir / f"frame_{index}.html").write_text(html[:400000], encoding="utf-8")
            except Exception:
                pass
            try:
                controls = frame.evaluate(self.AWS_DEBUG_SCRIPT)
                (out_dir / "controls.jsonl").open("a", encoding="utf-8").write(
                    json.dumps({"frame": index, "url": getattr(frame, "url", ""), "controls": controls}) + "\n"
                )
            except Exception:
                continue
        logger.info("Wrote a credential debug bundle to %s", out_dir)
        return str(out_dir)

    def _credentials_from_raw_html(self) -> Optional[AWSCredentials]:
        """Last resort: find the keys in the rendered HTML, even if no control opened them.

        A Vocareum build that renders Details as a plain div can hide its contents from every
        click path while still shipping them to the browser.
        """
        for frame in self._candidate_frames():
            try:
                html = frame.content()
            except Exception:
                continue
            if not html or not any(marker in html for marker in self.CREDENTIAL_MARKERS):
                continue
            text = re.sub(r"<[^>]+>", " ", html)
            text = text.replace("&quot;", '"').replace("&#x27;", "'").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            try:
                return parse_aws_credentials(text, default_region=self.config.aws_default_region)
            except Exception:
                continue
        return None

    def _credential_text_from_frame(self, frame: Frame) -> str:
        """Collects the credential block from wherever Vocareum renders it.

        Some builds put the keys in #report_aws_msg_box text, others in a <pre> or a <textarea>.
        inner_text() returns nothing for a textarea or input, which made a perfectly visible
        credentials panel look empty.
        """
        chunks: list[str] = []
        for selector in ("#report_aws_msg_box", "#aws-credentials", "#modal-table-report-aws", "pre", "code", "textarea"):
            try:
                loc = frame.locator(selector)
                for index in range(min(loc.count(), 6)):
                    item = loc.nth(index)
                    if not item.is_visible():
                        continue
                    text = item.input_value() if selector == "textarea" else item.inner_text()
                    if text:
                        chunks.append(text)
            except Exception:
                continue
        try:
            chunks.append(frame.locator("body").inner_text(timeout=2000))
        except Exception:
            pass
        return "\n".join(chunks)

    def _clear_aws_cookies(self) -> None:
        """Expires cookies for AWS domains, leaving Canvas's session alone.

        Vocareum federates into a different AWS account per lab. A console session left in the
        profile makes AWS answer the next lab with 'You must first log out before logging into a
        different AWS account', which reads as a broken lab rather than a stale sign-in.
        """
        if self.context is None:
            return
        try:
            cookies = self.context.cookies()
        except Exception as exc:
            logger.debug("Could not read cookies before opening the console: %s", exc)
            return
        stale = [
            {
                "name": cookie["name"],
                "value": "",
                "domain": cookie["domain"],
                "path": cookie.get("path", "/"),
                "expires": 0,
                "secure": cookie.get("secure", True),
                "httpOnly": cookie.get("httpOnly", False),
            }
            for cookie in cookies
            if "aws.amazon.com" in cookie.get("domain", "") or "amazonaws.com" in cookie.get("domain", "")
        ]
        if not stale:
            return
        try:
            self.context.add_cookies(stale)
        except Exception:
            # Some cookies carry attributes (SameSite=None without Secure) that the API rejects;
            # retry with just the fields needed to expire them.
            stripped = [{k: v for k, v in c.items() if k in ("name", "value", "domain", "path", "expires")} for c in stale]
            try:
                self.context.add_cookies(stripped)
            except Exception as exc:
                logger.debug("Could not expire stale AWS cookies: %s", exc)
                return
        logger.info("Expired %d stale AWS cookie(s) so this lab's account can sign in.", len(stale))

    @staticmethod
    def aws_account_switch_blocked(page: Page) -> bool:
        """True when AWS refused to sign in because another account is still signed in."""
        try:
            text = page.locator("body").inner_text(timeout=4000).lower()
        except Exception:
            return False
        return "must first log out" in text or "log out before logging into a different" in text

    def _follow_aws_logout_link(self, page: Page) -> None:
        for selector in ("a:has-text('here')", "a[href*='logout']", "a:has-text('Log out')"):
            try:
                link = page.locator(selector)
                if link.count() > 0 and link.first.is_visible():
                    self._click_resilient(link.first, page=page)
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=15000)
                    except Exception:
                        pass
                    return
            except Exception:
                continue

    def open_aws_console(self) -> Optional[Page]:
        """Clicks the Vocareum AWS toolbar button to open the federated AWS Console tab."""
        if self.context is None:
            return None
        self._dismiss_aws_modal()
        self._clear_aws_cookies()
        console_page = self._click_aws_console_button()
        if console_page is not None and self.aws_account_switch_blocked(console_page):
            # The previous lab's console session is still live; drop it and try the button again.
            logger.info("AWS refused the account switch; signing out of the previous console first.")
            try:
                self._follow_aws_logout_link(console_page)
                self._clear_aws_cookies()
                console_page.close()
            except Exception as exc:
                logger.debug("Could not clear the previous AWS session: %s", exc)
            console_page = self._click_aws_console_button()
            if console_page is not None and self.aws_account_switch_blocked(console_page):
                logger.warning(
                    "AWS still reports another account signed in; continuing with CLI execution "
                    "(open the console tab and sign out manually if a task needs it)."
                )
        return console_page

    def _click_aws_console_button(self) -> Optional[Page]:
        """Clicks the toolbar's AWS button and returns the console tab it opens."""
        if self.context is None:
            return None
        for frame in self._candidate_frames():
            loc = frame.locator(
                "div.vocbtn2:text-is('AWS'), [role='button']:text-is('AWS'), "
                "button:text-is('AWS'), #aws-btn, a:text-is('AWS')"
            )
            for idx in range(loc.count()):
                try:
                    btn = loc.nth(idx)
                    if not btn.is_visible():
                        continue
                    if (btn.get_attribute("id") or "") == "showawsbtn":
                        continue
                    if (btn.inner_text() or "").strip().upper() != "AWS":
                        continue
                    with self.context.expect_page(timeout=20000) as info:
                        self._click_resilient(btn, page=frame.page)
                    console_page = info.value
                    console_page.wait_for_load_state("domcontentloaded")
                    logger.info("Opened AWS Console tab: %s", console_page.url)
                    return console_page
                except PlaywrightTimeoutError:
                    continue
                except Exception:
                    continue
        logger.warning("Could not open AWS Console tab automatically; continuing with CLI execution.")
        return None

    # Vocareum's sandbox is slow: after Submit the toolbar stays busy for a few seconds and
    # clicks during that window are silently dropped. Pause instead of racing it.
    SETTLE_SEC = 4.0

    def wait_for_ui_to_settle(self, seconds: Optional[float] = None) -> None:
        """Pauses so the Vocareum UI can finish what it is doing before the next click."""
        pause = self.SETTLE_SEC if seconds is None else seconds
        try:
            self.page.wait_for_timeout(int(pause * 1000))
            logger.info("Waited %.1fs for the Vocareum UI to settle.", pause)
        except Exception as exc:
            logger.debug("Could not pause for the UI to settle: %s", exc)

    END_LAB_PATTERN = re.compile(r"^\s*End Lab\s*$", re.I)

    def end_lab(self) -> bool:
        """Ends the running Vocareum lab session.

        Submitting a lab does not stop its sandbox: Start Lab stays on the toolbar and the
        module keeps offering the lab, so the session is only released by clicking End Lab.
        """
        for frame in self._candidate_frames():
            try:
                button = self._find_visible_control(
                    frame,
                    [
                        frame.locator("#end-lab, #btn-endlab"),
                        frame.locator(
                            "div.vocbtn2:has-text('End Lab'), button:has-text('End Lab'), a:has-text('End Lab')"
                        ),
                        frame.get_by_role("button", name=self.END_LAB_PATTERN),
                    ],
                )
            except Exception:
                button = None
            clicked = False
            if button is not None:
                self._click_resilient(button, page=getattr(frame, "page", None))
                clicked = True
            elif "vocareum.com" in (frame.url or "").lower() and self._shadow_dom_click_by_label(
                frame, r"^\s*End Lab\s*$"
            ):
                clicked = True
            if not clicked:
                continue
            # Let the toolbar finish re-enabling itself before asking it to end the session.
            self.wait_for_ui_to_settle(1.5)
            self.narrator.say("Ending the lab session", "A submitted lab keeps its sandbox until it is ended.")
            self.page.wait_for_timeout(1200)
            self._confirm_end_lab()
            logger.info("Ended the Vocareum lab session.")
            return True
        logger.info("No 'End Lab' control was visible; leaving the session as it was.")
        return False

    def _confirm_end_lab(self) -> None:
        """Accepts the confirmation dialog that End Lab raises, if one appears."""
        for frame in self._candidate_frames():
            try:
                confirm = self._find_visible_control(
                    frame,
                    [
                        frame.locator(".bootbox button:has-text('Yes'), .bootbox a:has-text('Yes')"),
                        frame.locator(".modal.in button:has-text('Yes'), .modal.in a:has-text('Yes')"),
                        frame.locator(".bootbox button:has-text('End Lab'), .modal.in button:has-text('End Lab')"),
                        frame.locator(".bootbox button:has-text('OK'), .modal.in button:has-text('OK')"),
                    ],
                )
            except Exception:
                continue
            if confirm is not None:
                self._click_resilient(confirm, page=getattr(frame, "page", None))
                return

    def submit_lab(self, confirm_submit: bool = False) -> dict:
        """Clicks Submit in Vocareum, confirms any dialog, and polls for the resulting grade."""
        if confirm_submit:
            # A run with no terminal would die on EOFError here, after the lab work is already done.
            from browser_manager import _stdin_is_interactive

            if not _stdin_is_interactive():
                logger.warning(
                    "--confirm-submit was requested but this run has no terminal to ask in; submitting without asking."
                )
            else:
                ans = input("\nReady to submit lab in Vocareum. Proceed? [y/N]: ").strip().lower()
                if ans not in ("y", "yes"):
                    return {"submitted": False, "passed": False}

        self._dismiss_aws_modal()
        self.narrator.say("Submitting lab for grading", "Clicking Submit in Vocareum to run the rubric checks.")

        submitted = False
        for frame in self._candidate_frames():
            submit_btn = self._find_visible_control(
                frame,
                [
                    frame.locator("#btn-submitasn, #submit-btn"),
                    frame.get_by_role("button", name=re.compile(r"^\s*Submit\s*$", re.I)),
                    frame.locator(
                        "div.vocbtn2:has-text('Submit'), button:has-text('Submit'), "
                        "a:has-text('Submit'), input[type='submit'][value*='Submit' i]"
                    ),
                ],
            )
            if submit_btn is not None:
                self._click_resilient(submit_btn, page=frame.page)
                submitted = True
                break
            if "vocareum.com" in (frame.url or "").lower() and self._shadow_dom_click_by_label(frame, r"^\s*Submit\s*$"):
                submitted = True
                break

        if not submitted:
            raise RuntimeError("Could not locate 'Submit' button in Vocareum frames.")

        self.page.wait_for_timeout(1500)
        for frame in self._candidate_frames():
            confirm_btn = self._find_visible_control(
                frame,
                [
                    frame.locator(".bootbox button:has-text('Yes'), .bootbox a:has-text('Yes')"),
                    frame.locator(".modal.in button:has-text('Yes'), .modal.in a:has-text('Yes')"),
                    frame.locator(".modal.in button:has-text('Confirm'), .modal.in a:has-text('Confirm')"),
                    frame.locator(".modal.in button:has-text('Submit'), .modal.in a:has-text('Submit')"),
                    frame.get_by_role("button", name=re.compile(r"^\s*(Yes|Confirm)\s*$", re.I)),
                ],
            )
            if confirm_btn is not None:
                self._click_resilient(confirm_btn, page=frame.page)
                break

        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            grade = self.is_lab_already_submitted()
            if grade:
                return {"submitted": True, **grade}
            for frame in self._candidate_frames():
                try:
                    for sel in ("#SubmissionReportStatus", "#SubmissionReportProgress"):
                        el = frame.locator(sel)
                        if el.count() > 0 and el.first.is_visible():
                            parsed = parse_grade_output(el.first.inner_text(timeout=1000))
                            if parsed:
                                return {"submitted": True, **parsed}
                except Exception:
                    continue
            self.page.wait_for_timeout(2000)

        return {"submitted": True, "passed": False, "raw": "submitted_pending_grade"}
