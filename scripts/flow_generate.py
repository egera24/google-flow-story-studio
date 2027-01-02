"""
Google Flow Story Studio — Deterministic Playwright Batch Generator (`flow_generate.py`)

Executes manifest-driven Google Flow image generation (`episodes/<epXX>/_qa/generation_manifest.json`)
using the same local Chrome + persistent profile (`~/.google-flow-story-studio/chrome-profile`)
as `flow_upload.py` — at ZERO Antigravity LLM tokens on the happy path.

Safety & Fail-Closed Invariants:
  - Human-paced, single-tab reuse on `productionProjectUrl`.
  - Never bypasses login walls, CAPTCHAs, or anti-bot challenges (stops immediately with 1 screenshot).
  - Stashes any overwritten local file via `flow_trash.stash_image()` before replacing.
  - Logs EVERY attempt via `flow_telemetry.append_attempt()` before deleting pixel-less error cards.
  - Any scene hitting an unrecognized DOM state or missing attachment is recorded in `escalated_scenes`
    with a diagnostic screenshot so `MAIN` can fall back to the `browser` subagent ONLY for that scene.

Usage:
    # Generate all missing scenes for ep03 headlessly:
    python flow_generate.py "season_01" ep03 --missing

    # Generate a 3-shot pilot or specific scenes:
    python flow_generate.py "season_01" ep03 --pilot
    python flow_generate.py "season_01" ep03 --scenes 7,13,15

    # Dry-run plan check (no browser launched):
    python flow_generate.py "season_01" ep03 --missing --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _venv_bootstrap import ensure_plugin_venv  # noqa: E402

ensure_plugin_venv()

from flow_telemetry import append_attempt, load_generation_records  # noqa: E402
from flow_trash import stash_image  # noqa: E402
from flow_upload import (  # noqa: E402
    DEFAULT_PROFILE_DIR,
    ensure_playwright_installed,
    get_grid_image_srcs,
    is_signed_in_url,
    launch_context,
    resolve_project_url,
    trigger_upload_and_set_files,
    wait_for_uploads,
)

IP_BLOCK_RE = re.compile(
    r"(can['’]t generate|couldn['’]t generate|third-party content|content providers|violat|policy|safety|guideline|unable to create|blocked|try a different prompt)",
    re.IGNORECASE,
)
USAGE_LIMIT_RE = re.compile(
    r"(usage limit|quota|too many requests|try again later|upgrade for higher limits|rate limit)",
    re.IGNORECASE,
)
FAILED_CARD_HEADER_RE = re.compile(
    r"^\s*(?:warning\s+)?(failed|sikertelen|fehlgeschlagen|échec|error)\b",
    re.IGNORECASE,
)
CHALLENGE_RE = re.compile(
    r"(captcha|verify you are human|unusual traffic|robot|recaptcha|turnstile)",
    re.IGNORECASE,
)
GENERATE_BTN_RE = re.compile(
    r"(arrow_forward|send|generate|create|létrehoz|generál|erstellen|generar|créer)",
    re.IGNORECASE,
)
DOWNLOAD_RE = re.compile(
    r"(download|letölt|herunterladen|descargar|télécharger|scarica)",
    re.IGNORECASE,
)


def _normalize_project_label(text: str) -> str:
    """Strips trailing ellipsis/punctuation so truncated Flow project labels match cleanly."""
    cleaned = re.sub(r"(?:\u2026|\.{2,})\s*$", "", (text or "").strip())
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _project_label_matches(needle: str, candidate: str) -> bool:
    """Matches full or ellipsis-truncated project names without greedy substring false positives."""
    n = _normalize_project_label(needle)
    c = _normalize_project_label(candidate)
    if not n or not c:
        return False
    if n == c or n in c:
        return True
    # Handle UI-truncated candidates like "STORY | CRUMB-HOU…" matching "STORY | CRUMB-HOUSE | 00-LIB"
    if len(c) >= 6 and n.startswith(c):
        return True
    return False


def get_grid_image_srcs_ordered(page: Any) -> list[str]:
    """Returns visible grid image URLs in DOM order (topmost/newest card first, deduplicated)."""
    srcs = page.evaluate(
        """() => {
            const imgs = Array.from(document.querySelectorAll('img'));
            const out = [];
            const seen = new Set();
            for (const img of imgs) {
                const r = img.getBoundingClientRect();
                const src = img.src || '';
                if (r.width >= 48 && r.height >= 48 && src.length > 0 && !seen.has(src)) {
                    seen.add(src);
                    out.push(src);
                }
            }
            return out;
        }"""
    )
    return list(srcs or [])


def _snapshot_failed_cards(page: Any) -> list[str]:
    """Returns visible grid card text snippets whose header starts with 'Failed' (ignoring prompt text)."""
    try:
        cards = page.evaluate(
            """() => {
                const out = [];
                const seen = new Set();
                const els = document.querySelectorAll('div, article, section');
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.width < 180 || r.height < 80 || r.y > 720) continue;
                    const txt = (el.innerText || '').trim();
                    if (!txt || txt.length > 600) continue;
                    const firstLine = txt.split(/\\r?\\n/)[0].trim();
                    if (/^(?:warning\\s+)?(failed|sikertelen|fehlgeschlagen|échec|error)\\b/i.test(firstLine)) {
                        const key = txt.slice(0, 140);
                        if (!seen.has(key)) {
                            seen.add(key);
                            out.push(txt);
                        }
                    }
                }
                return out;
            }"""
        )
        return list(cards or [])
    except Exception:
        return []


def _classify_error_text(text: str) -> tuple[str, str]:
    """Classifies a Flow error card/alert into ('usage_limit'|'ip_blocked'|'ui_error', snippet)."""
    snippet = re.sub(r"\s+", " ", (text or "").strip())[:200]
    if USAGE_LIMIT_RE.search(snippet):
        return "usage_limit", snippet
    if IP_BLOCK_RE.search(snippet):
        return "ip_blocked", snippet
    return "ui_error", snippet


def _cleanup_profile_chrome(profile_dir: Path) -> None:
    """Terminates only orphaned Chrome processes bound to the exact Flow persistent profile_dir."""
    import os
    import subprocess

    prof_str = str(profile_dir.resolve())
    try:
        if os.name == "nt":
            ps = (
                f"$p = '{prof_str.replace(chr(39), chr(39)*2)}'; "
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" "
                "| Where-Object { $_.CommandLine -like ('*' + $p + '*') } "
                "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=10, check=False)
        else:
            subprocess.run(["pkill", "-f", f"--user-data-dir={prof_str}"], timeout=5, check=False)
    except Exception:
        pass


def _is_target_closed_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    msg = str(exc).lower()
    return "TargetClosedError" in name or "target page, context or browser has been closed" in msg


def load_generation_manifest(project_dir: Path, ep_id: str) -> dict[str, Any]:
    man_path = project_dir / "episodes" / ep_id / "_qa" / "generation_manifest.json"
    if not man_path.exists():
        raise FileNotFoundError(
            f"Missing {man_path}. Run compile_prompts.py first to emit generation_manifest.json."
        )
    return json.loads(man_path.read_text(encoding="utf-8-sig"))


def select_target_scenes(
    project_dir: Path,
    manifest: dict[str, Any],
    *,
    scenes_arg: str | None = None,
    missing_only: bool = False,
    pilot: bool = False,
) -> list[dict[str, Any]]:
    items = sorted(manifest.get("scenes") or [], key=lambda s: int(s.get("scene", 0)))
    if scenes_arg:
        wanted = {int(tok.strip()) for tok in scenes_arg.split(",") if tok.strip()}
        return [it for it in items if int(it["scene"]) in wanted]
    if missing_only:
        return [it for it in items if not (project_dir / it["outputPath"]).exists()]
    if pilot:
        if len(items) <= 3:
            return items
        # Pick 3 representative scenes: first, middle, and a late action beat
        picks = [items[0], items[len(items) // 2], items[max(1, len(items) - 2)]]
        seen: set[int] = set()
        out = []
        for p in picks:
            if int(p["scene"]) not in seen:
                seen.add(int(p["scene"]))
                out.append(p)
        return out
    return items


def next_attempt_number(project_dir: Path, ep_id: str, scene_num: int) -> int:
    max_a = 0
    for _, rec in load_generation_records(project_dir, ep_id):
        if int(rec.get("scene", -1)) == scene_num:
            max_a = max(max_a, int(rec.get("attempt", 0)))
    return max_a + 1


class FlowPageDriver:
    """Language-resilient Playwright driver for Google Flow Image-Only generation."""

    def __init__(self, page: Any, ctx: Any, diag_dir: Path, pace_sec: float = 2.0) -> None:
        self.page = page
        self.ctx = ctx
        self.diag_dir = diag_dir
        self.pace_sec = max(0.5, pace_sec)

    def save_diagnostic(self, name: str) -> str:
        self.diag_dir.mkdir(parents=True, exist_ok=True)
        out = self.diag_dir / f"{name}.png"
        try:
            self.page.screenshot(path=str(out), full_page=False)
        except Exception:
            pass
        return str(out)

    def check_page_health(self) -> tuple[bool, str]:
        if not is_signed_in_url(self.page.url):
            return False, f"AUTH_REQUIRED: redirected to {self.page.url}"
        try:
            body_text = (self.page.locator("body").inner_text(timeout=3000) or "")[:4000]
            if CHALLENGE_RE.search(body_text):
                return False, "CHALLENGE_BLOCKED: anti-bot or CAPTCHA challenge detected; stop and let user solve manually"
        except Exception:
            pass
        return True, "ok"

    def find_prompt_box(self) -> Any:
        selectors = [
            "textarea[placeholder]",
            "textarea",
            "[role='textbox'][contenteditable='true']",
            "[contenteditable='true']",
        ]
        for sel in selectors:
            loc = self.page.locator(sel)
            for i in range(loc.count()):
                el = loc.nth(i)
                try:
                    if el.is_visible() and el.is_editable():
                        box = el.bounding_box()
                        if box and box["width"] >= 160 and box["height"] >= 24:
                            return el
                except Exception:
                    continue
        return None

    def clear_existing_attachments(self) -> None:
        """Removes leftover attachment chips strictly inside the bottom prompt composer (never grid cards)."""
        pbox = None
        try:
            pb = self.find_prompt_box()
            if pb is not None:
                pbox = pb.bounding_box()
        except Exception:
            pbox = None
        min_y = max(680.0, (pbox["y"] - 80.0) if pbox else 680.0)
        chips = self.page.locator("button[aria-label*='Remove' i], button[aria-label*='Delete' i]")
        for _ in range(min(chips.count(), 6)):
            removed = False
            try:
                cnt = chips.count()
                for idx in range(cnt):
                    btn = chips.nth(idx)
                    if not btn.is_visible():
                        continue
                    box = btn.bounding_box()
                    if box and box["y"] >= min_y:
                        btn.click()
                        time.sleep(0.25)
                        removed = True
                        break
            except Exception:
                break
            if not removed:
                break

    def _find_settings_pill(self) -> Any:
        """Locates the bottom composer settings pill (e.g. 'Nano Banana 3 ... x1')."""
        btns = self.page.locator("button")
        for i in range(btns.count()):
            b = btns.nth(i)
            try:
                if not b.is_visible():
                    continue
                bb = b.bounding_box()
                if not bb or bb["y"] < 680:
                    continue
                txt = (b.inner_text() or "").strip()
                if re.search(r"(nano banana|imagen|veo|x[1-4])", txt, re.IGNORECASE):
                    return b
            except Exception:
                continue
        return None

    def ensure_flow_settings(
        self,
        desired_model: str = "Nano Banana 3",
        desired_outputs: str = "x1",
        desired_thinking: str | None = None,
    ) -> tuple[bool, str]:
        """Verifies Image-only, x1 outputs, and desired model on Flow's composer pill once per session."""
        pill = self._find_settings_pill()
        if pill is None:
            return False, "unknown"
        cur_pill = re.sub(r"\s+", " ", (pill.inner_text() or "").strip())
        already_model = desired_model.lower() in cur_pill.lower()
        already_out = desired_outputs.lower() in cur_pill.lower()
        if already_model and already_out and not desired_thinking:
            return True, desired_model

        pill_box = pill.bounding_box() or {"y": 800.0}
        pill_y = float(pill_box["y"])

        try:
            pill.click()
            time.sleep(0.5)
            # Ensure Image mode (not Video) if mode tabs are visible above the bottom pill
            img_tabs = self.page.locator("button:has-text('Image'), [role='tab']:has-text('Image')")
            for i in range(img_tabs.count()):
                t = img_tabs.nth(i)
                try:
                    if t.is_visible():
                        tb = t.bounding_box()
                        if tb and tb["y"] < pill_y - 20:
                            t.click()
                            time.sleep(0.25)
                            break
                except Exception:
                    continue

            # Ensure desired outputs (e.g. x1) strictly inside popover (above bottom pill)
            out_btns = self.page.locator(f"button:text-is('{desired_outputs}')")
            for i in range(out_btns.count()):
                ob = out_btns.nth(i)
                try:
                    if ob.is_visible():
                        obb = ob.bounding_box()
                        if obb and obb["y"] < pill_y - 20:
                            ob.click()
                            time.sleep(0.25)
                            break
                except Exception:
                    continue

            # Ensure desired thinking level if specified (e.g. Low / Medium / High)
            if desired_thinking:
                th_btns = self.page.locator(f"button:text-is('{desired_thinking}')")
                for i in range(th_btns.count()):
                    tb = th_btns.nth(i)
                    try:
                        if tb.is_visible():
                            tbb = tb.bounding_box()
                            if tbb and tbb["y"] < pill_y - 20:
                                tb.click()
                                time.sleep(0.25)
                                break
                    except Exception:
                        continue

            # Select desired model if not already active — ONLY click controls inside popover (y < pill_y - 20)
            if not already_model:
                def _find_popover_match(text_needle: str) -> Any:
                    locs = self.page.locator(
                        f"button:has-text('{text_needle}'), [role='option']:has-text('{text_needle}'), [role='menuitem']:has-text('{text_needle}')"
                    )
                    for idx in range(locs.count()):
                        el = locs.nth(idx)
                        try:
                            if not el.is_visible():
                                continue
                            eb = el.bounding_box()
                            if eb and eb["y"] < pill_y - 20:
                                return el
                        except Exception:
                            continue
                    return None

                opt = _find_popover_match(desired_model)
                if opt is None:
                    # Open the INNER model dropdown inside the popover (NOT the bottom pill!)
                    dd = _find_popover_match("Nano Banana")
                    if dd is not None:
                        dd.click()
                        time.sleep(0.45)
                        opt = _find_popover_match(desired_model)
                if opt is not None:
                    opt.click()
                    time.sleep(0.45)

            self.page.keyboard.press("Escape")
            time.sleep(0.35)
            after_pill = re.sub(r"\s+", " ", (pill.inner_text() or "").strip())
            return desired_model.lower() in after_pill.lower(), after_pill or cur_pill
        except Exception:
            try:
                self.page.keyboard.press("Escape")
            except Exception:
                pass
            return False, cur_pill

    def _find_picker_search_input(self) -> Any:
        for sel in (
            "input[placeholder*='Search assets' i]",
            "input[placeholder*='Search' i]",
            "input[type='search']",
            "[role='dialog'] input",
        ):
            loc = self.page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return loc.first
        return None

    def _switch_picker_project(self, target_project_hint: str) -> bool:
        """Switches the Flow asset-picker project dropdown (left of 'Search assets') to target project (e.g. 00-LIB)."""
        try:
            search_inp = self._find_picker_search_input()
            if search_inp is None:
                return False
            sbox = search_inp.bounding_box()
            if not sbox:
                return False
            btns = self.page.locator("button, [role='combobox']")
            scope_btn = None
            for i in range(btns.count()):
                b = btns.nth(i)
                try:
                    if not b.is_visible():
                        continue
                    bb = b.bounding_box()
                    if not bb:
                        continue
                    if abs(bb["y"] - sbox["y"]) < 30 and bb["x"] < sbox["x"] and (sbox["x"] - (bb["x"] + bb["width"])) < 80:
                        scope_btn = b
                        break
                except Exception:
                    continue
            if scope_btn is None:
                return False
            before_txt = (scope_btn.inner_text() or "").strip()
            if target_project_hint and _project_label_matches(target_project_hint, before_txt):
                return True
            scope_btn.click()
            time.sleep(0.5)
            # Scan active popup containers only (handles Radix poppers, listboxes, menus, and buttons)
            opts = self.page.locator(
                "[role='listbox'] [role='option'], [role='menu'] [role='menuitem'], "
                "[role='listbox'] button, [role='menu'] button, "
                "[data-radix-popper-content-wrapper] [role='menuitem'], "
                "[data-radix-popper-content-wrapper] [role='option'], "
                "[data-radix-popper-content-wrapper] button"
            )
            n = opts.count()
            # Build ordered non-greedy needles (never bare "All")
            needles: list[str] = []
            if target_project_hint:
                needles.append(target_project_hint)
                parts = [p.strip() for p in target_project_hint.split("|") if p.strip()]
                if len(parts) >= 2:
                    needles.append(parts[-1])  # e.g. "00-LIB"
                    needles.append(parts[1])   # e.g. "CRUMB-HOUSE"
            for fb in ("00-LIB", "All projects"):
                if fb not in needles:
                    needles.append(fb)

            for needle in needles:
                for i in range(n):
                    o = opts.nth(i)
                    try:
                        if not o.is_visible():
                            continue
                        otxt = (o.inner_text() or "").strip()
                        if _project_label_matches(needle, otxt):
                            o.click()
                            # Poll up to 2s to verify dropdown label actually changed
                            for _ in range(8):
                                time.sleep(0.25)
                                after_txt = (scope_btn.inner_text() or "").strip()
                                if after_txt != before_txt or _project_label_matches(needle, after_txt):
                                    return True
                            return False
                    except Exception:
                        continue
            self.page.keyboard.press("Escape")
        except Exception:
            pass
        return False

    def _click_first_picker_result(self, fname: str) -> bool:
        """Clicks 'Add to prompt' for the auto-selected search result in Google Flow's picker."""
        try:
            add_confirm = self.page.locator("button:has-text('Add to prompt')").first
            if add_confirm.count() > 0 and add_confirm.is_visible():
                add_confirm.click()
                time.sleep(0.8)
                return True
        except Exception:
            pass
        return False

    def _wait_picker_results(self, sbox: dict[str, float], timeout_s: float = 8.0) -> str:
        """Waits past Flow's search loading spinner until 'Add to prompt' appears or 'No assets found' appears."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                no_a = self.page.locator("text=/no assets found/i")
                if no_a.count() > 0 and no_a.first.is_visible():
                    return "empty"
                add_btn = self.page.locator("button:has-text('Add to prompt')")
                if add_btn.count() > 0 and add_btn.first.is_visible():
                    return "results"
            except Exception:
                pass
            time.sleep(0.3)
        return "timeout"

    def attach_references(
        self,
        attachment_manifest: list[dict[str, Any]],
        library_project_hint: str = "00-LIB",
    ) -> tuple[bool, str]:
        """Attaches each required flowName via Flow's composer '+' picker (auto-switching to 00-LIB if needed)."""
        if not attachment_manifest:
            return True, "no_refs"

        def _find_composer_add_btn() -> Any:
            btns = self.page.locator("button")
            for i in range(btns.count()):
                b = btns.nth(i)
                try:
                    if not b.is_visible():
                        continue
                    box = b.bounding_box()
                    if not box or box["y"] < 720:
                        continue
                    txt = (b.inner_text() or "").strip().lower()
                    aria = (b.get_attribute("aria-label") or "").lower()
                    if txt in ("add", "+") or "add" in aria or "attach" in aria or "ingredient" in aria:
                        return b
                except Exception:
                    continue
            return None

        if _find_composer_add_btn() is None:
            return False, "UI_NO_ATTACH_BTN: could not locate composer '+' attachment button"

        for ref in attachment_manifest:
            fname = str(ref.get("flowName") or "").strip()
            role = str(ref.get("role") or "").strip().lower()
            if not fname:
                continue
            try:
                search_inp = self._find_picker_search_input()
                if search_inp is None:
                    add_btn = _find_composer_add_btn()
                    if add_btn is None:
                        return False, f"UI_NO_ATTACH_BTN while attaching '{fname}'"
                    add_btn.click()
                    time.sleep(0.6)
                    search_inp = self._find_picker_search_input()

                if search_inp is None:
                    return False, f"UI_NO_SEARCH_INPUT while attaching '{fname}'"

                # Canonical anchors/plates live in 00-LIB; switch upfront before searching
                if role != "state_plate":
                    self._switch_picker_project(library_project_hint)
                    search_inp = self._find_picker_search_input() or search_inp

                sbox = search_inp.bounding_box() or {"x": 400.0, "y": 230.0, "width": 400.0, "height": 40.0}
                search_inp.fill("")
                search_inp.fill(fname)
                state = self._wait_picker_results(sbox, timeout_s=10.0)

                if state == "empty":
                    # Retry once after switching scope (handles state_plates or fallback to All projects)
                    switched = self._switch_picker_project("All projects" if role != "state_plate" else library_project_hint)
                    if switched:
                        search_inp = self._find_picker_search_input() or search_inp
                        search_inp.fill("")
                        search_inp.fill(fname)
                        state = self._wait_picker_results(sbox, timeout_s=10.0)

                if state != "results":
                    return False, f"REF_NOT_FOUND ({state}): could not find attachment '{fname}' in Flow picker"

                if not self._click_first_picker_result(fname):
                    return False, f"REF_CLICK_ERR: found results for '{fname}' but could not click asset card"
                time.sleep(0.5)
            except Exception as exc:
                return False, f"ATTACH_ERR ({fname}): {exc}"

        return True, "attached"

    def submit_prompt(self, prompt: str) -> tuple[bool, str]:
        box = self.find_prompt_box()
        if box is None:
            return False, "UI_NO_PROMPT_BOX: could not locate Flow prompt input"
        try:
            box.click()
            box.fill("")
            box.fill(prompt)
            time.sleep(0.4)
        except Exception as exc:
            return False, f"PROMPT_FILL_ERR: {exc}"

        # Click Generate/Submit button near composer (lower half)
        btns = self.page.locator("button:not([disabled])")
        for i in range(btns.count() - 1, -1, -1):
            b = btns.nth(i)
            try:
                if not b.is_visible():
                    continue
                bb = b.bounding_box()
                if not bb or bb["y"] < 400:
                    continue
                txt = (b.inner_text() or "").strip()
                aria = (b.get_attribute("aria-label") or "").strip()
                if GENERATE_BTN_RE.search(txt) or GENERATE_BTN_RE.search(aria):
                    b.click()
                    return True, "submitted"
            except Exception:
                continue

        # Fallback: press Enter inside composer
        try:
            box.press("Enter")
            return True, "submitted_enter"
        except Exception as exc:
            return False, f"SUBMIT_ERR: {exc}"

    def wait_for_generation(
        self,
        before_srcs: set[str],
        timeout_s: float,
        *,
        before_failed_count: int = 0,
    ) -> tuple[str, str]:
        """Polls Flow grid in DOM order for a newly rendered HTTPS image or a Failed/IP/usage-limit card."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                cur_ordered = get_grid_image_srcs_ordered(self.page)
                new_https = [
                    s for s in cur_ordered
                    if s not in before_srcs and s.startswith(("http://", "https://"))
                ]
                if new_https:
                    time.sleep(1.5)
                    return "downloaded", new_https[0]

                # Check for newly appeared in-grid 'Failed' cards (instant ~3s detection)
                cur_failed = _snapshot_failed_cards(self.page)
                if len(cur_failed) > before_failed_count:
                    return _classify_error_text(cur_failed[0])

                # Also check explicit alert/toast banners
                alerts = self.page.locator("[role='alert'], [data-status='error'], .error")
                for i in range(alerts.count()):
                    txt = (alerts.nth(i).inner_text() or "").strip()
                    if txt and (USAGE_LIMIT_RE.search(txt) or IP_BLOCK_RE.search(txt)):
                        return _classify_error_text(txt)
            except Exception as exc:
                if _is_target_closed_error(exc):
                    raise
        return "ui_error", f"TIMEOUT after {int(timeout_s)}s waiting for Flow image"

    def download_image(self, img_src: str, dest_path: Path, resolution: str) -> tuple[bool, str]:
        """Downloads rendered image via authenticated context request and normalizes to true JPEG when saving .jpg."""
        try:
            resp = self.ctx.request.get(img_src, timeout=45000)
            if not resp.ok:
                return False, f"HTTP {resp.status} fetching rendered image"
            data = resp.body()
            if len(data) < 8192:
                return False, f"Downloaded payload too small ({len(data)} bytes)"
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest_path.with_suffix(dest_path.suffix + ".tmp")
            if dest_path.suffix.lower() in (".jpg", ".jpeg"):
                from io import BytesIO
                from PIL import Image

                with Image.open(BytesIO(data)) as im:
                    im.convert("RGB").save(tmp, format="JPEG", quality=95, subsampling=0)
            else:
                tmp.write_bytes(data)
            tmp.replace(dest_path)
            return True, f"saved ({dest_path.stat().st_size:,} B, res={resolution})"
        except Exception as exc:
            return False, f"DOWNLOAD_ERR: {exc}"


def _open_flow_session(
    playwright_obj: Any,
    profile_dir: Path,
    prod_url: str,
    *,
    headless: bool,
    channel: str | None,
    diag_dir: Path,
    pace_sec: float,
    desired_model: str,
    desired_outputs: str = "x1",
    desired_thinking: str | None = None,
) -> tuple[Any, Any, FlowPageDriver, str]:
    """Launches Chrome persistent context, opens prod_url, and verifies session-start flowSettings."""
    ctx = launch_context(playwright_obj, profile_dir, headless=headless, channel=channel)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    driver = FlowPageDriver(page, ctx, diag_dir=diag_dir, pace_sec=pace_sec)
    page.goto(prod_url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector("header, [role='banner']", timeout=25000)
    except Exception:
        pass
    time.sleep(2.5)
    ok_settings, active_model = driver.ensure_flow_settings(
        desired_model=desired_model,
        desired_outputs=desired_outputs,
        desired_thinking=desired_thinking,
    )
    if not ok_settings:
        shot = driver.save_diagnostic("fatal_model_mismatch")
        ctx.close()
        raise RuntimeError(
            f"MODEL_MISMATCH: failed to lock Flow model to '{desired_model}' (active pill='{active_model}'). "
            f"Refusing to silently generate on wrong model. Diagnostic: {shot}"
        )
    return ctx, page, driver, active_model


def _stage_lossless_edit_png(source_path: Path, qa_dir: Path, scene_num: int) -> Path:
    """Stages any edit source as a unique timestamped lossless PNG so Flow picker never collides."""
    from PIL import Image

    qa_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    staged = qa_dir / f"_edit_s{scene_num:02d}_{ts}.png"
    with Image.open(source_path) as im:
        im.convert("RGB").save(staged, format="PNG")
    return staged


def run_batch(
    project_dir: Path,
    ep_id: str,
    *,
    scenes_arg: str | None = None,
    missing_only: bool = False,
    pilot: bool = False,
    dry_run: bool = False,
    headless: bool = True,
    profile_dir: Path = DEFAULT_PROFILE_DIR,
    channel: str | None = None,
    max_retries: int = 2,
    timeout_s: float = 120.0,
    pace_sec: float = 2.5,
    trigger: str = "initial",
    model_override: str | None = None,
    fallback_model: str | None = None,
) -> dict[str, Any]:
    manifest = load_generation_manifest(project_dir, ep_id)
    targets = select_target_scenes(
        project_dir,
        manifest,
        scenes_arg=scenes_arg,
        missing_only=missing_only,
        pilot=pilot,
    )
    prod_url = str(manifest.get("productionProjectUrl") or "").strip() or resolve_project_url(
        None, str(project_dir), "production"
    )
    cfg_doc = json.loads((project_dir / "story_config.json").read_text(encoding="utf-8-sig")) if (project_dir / "story_config.json").exists() else {}
    flow_cfg = manifest.get("flowSettings") or cfg_doc.get("flowSettings") or {}
    desired_model = str(model_override or flow_cfg.get("model") or "Nano Banana 3").strip()
    desired_outputs = f"x{int(flow_cfg.get('outputs') or 1)}"
    lib_title = str((((cfg_doc.get("flowWorkspace") or {}).get("libraryProject") or {}).get("title")) or "00-LIB")

    results_path = project_dir / "episodes" / ep_id / "_qa" / "generation_results.json"
    diag_dir = project_dir / "episodes" / ep_id / "_qa" / "_flow_diag"

    if dry_run or not targets:
        summary = {
            "schemaVersion": 1,
            "episode": ep_id,
            "dryRun": dry_run,
            "productionProjectUrl": prod_url,
            "desiredModel": desired_model,
            "fallbackModel": fallback_model,
            "selectedScenes": [int(t["scene"]) for t in targets],
            "downloaded": [],
            "ipBlocked": [],
            "usageLimited": [],
            "escalated": [],
            "results": [],
        }
        results_path.parent.mkdir(parents=True, exist_ok=True)
        results_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return summary

    sync_playwright = ensure_playwright_installed()
    downloaded: list[int] = []
    ip_blocked: list[int] = []
    usage_limited: list[int] = []
    escalated: list[dict[str, Any]] = []
    per_scene: list[dict[str, Any]] = []
    current_model = desired_model
    stepped_to_low = False
    restarts_used = 0
    max_restarts = 2

    with sync_playwright() as p:
        ctx, page, driver, active_model = _open_flow_session(
            p,
            profile_dir,
            prod_url,
            headless=headless,
            channel=channel,
            diag_dir=diag_dir,
            pace_sec=pace_sec,
            desired_model=current_model,
            desired_outputs=desired_outputs,
        )
        try:
            healthy, reason = driver.check_page_health()
            if not healthy:
                shot = driver.save_diagnostic("fatal_auth_or_challenge")
                for t in targets:
                    escalated.append({"scene": int(t["scene"]), "reason": reason, "screenshot": shot})
                summary = {
                    "schemaVersion": 1,
                    "episode": ep_id,
                    "dryRun": False,
                    "fatalError": reason,
                    "screenshot": shot,
                    "productionProjectUrl": prod_url,
                    "activeModel": active_model,
                    "selectedScenes": [int(t["scene"]) for t in targets],
                    "downloaded": [],
                    "ipBlocked": [],
                    "usageLimited": [],
                    "escalated": escalated,
                    "results": [],
                }
                results_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                return summary

            for item in targets:
                snum = int(item["scene"])
                route = str(item.get("route") or "single")
                res = str(item.get("resolution") or "1k").lower()
                dest = project_dir / item["outputPath"]
                if route == "wide_2k_crop":
                    dest = project_dir / "episodes" / ep_id / "_wide_2k_sources" / f"scene_{snum:02d}_wide2k.jpg"

                att_names = [str(a.get("flowName") or a.get("id") or "") for a in (item.get("attachmentManifest") or [])]
                prompt_hash = str(item.get("promptCompiledHash") or "")

                if route == "two_stage_composite":
                    escalated.append({
                        "scene": snum,
                        "reason": "ROUTE_TWO_STAGE: pre-routed two_stage_composite requires Stage A -> Stage B local edit",
                        "screenshot": None,
                    })
                    per_scene.append({"scene": snum, "status": "escalated", "reason": "ROUTE_TWO_STAGE"})
                    continue

                scene_done = False
                for retry_idx in range(max_retries + 1):
                    attempt_num = next_attempt_number(project_dir, ep_id, snum)
                    try:
                        healthy, reason = driver.check_page_health()
                        if not healthy:
                            shot = driver.save_diagnostic(f"scene_{snum:02d}_blocked")
                            escalated.append({"scene": snum, "reason": reason, "screenshot": shot})
                            per_scene.append({"scene": snum, "status": "escalated", "reason": reason})
                            scene_done = True
                            break

                        driver.clear_existing_attachments()
                        ok_att, att_msg = driver.attach_references(item.get("attachmentManifest") or [], library_project_hint=lib_title)
                        if not ok_att:
                            shot = driver.save_diagnostic(f"scene_{snum:02d}_attach_err")
                            escalated.append({"scene": snum, "reason": att_msg, "screenshot": shot})
                            per_scene.append({"scene": snum, "status": "escalated", "reason": att_msg})
                            scene_done = True
                            break

                        before_srcs = get_grid_image_srcs(page)
                        before_failed = len(_snapshot_failed_cards(page))
                        ok_sub, sub_msg = driver.submit_prompt(str(item.get("prompt") or ""))
                        if not ok_sub:
                            shot = driver.save_diagnostic(f"scene_{snum:02d}_submit_err")
                            escalated.append({"scene": snum, "reason": sub_msg, "screenshot": shot})
                            per_scene.append({"scene": snum, "status": "escalated", "reason": sub_msg})
                            scene_done = True
                            break

                        outcome, detail = driver.wait_for_generation(
                            before_srcs,
                            timeout_s=timeout_s,
                            before_failed_count=before_failed,
                        )
                    except Exception as exc:
                        if _is_target_closed_error(exc) and restarts_used < max_restarts:
                            restarts_used += 1
                            try:
                                ctx.close()
                            except Exception:
                                pass
                            _cleanup_profile_chrome(profile_dir)
                            time.sleep(1.5)
                            ctx, page, driver, active_model = _open_flow_session(
                                p,
                                profile_dir,
                                prod_url,
                                headless=headless,
                                channel=channel,
                                diag_dir=diag_dir,
                                pace_sec=pace_sec,
                                desired_model=current_model,
                                desired_outputs=desired_outputs,
                            )
                            continue
                        raise

                    if outcome == "downloaded":
                        archived_rel = ""
                        if dest.exists():
                            st = stash_image(
                                project_dir,
                                dest,
                                episode=ep_id,
                                scene=snum,
                                action="generate",
                                resolution=res,
                                attempt=attempt_num,
                                reason="overwrite",
                            )
                            archived_rel = str(st.get("archived_path") or "")
                        ok_dl, dl_msg = driver.download_image(detail, dest, res)
                        if ok_dl:
                            append_attempt(
                                project_dir,
                                ep_id,
                                scene=snum,
                                attempt=attempt_num,
                                action="generate",
                                resolution=res,
                                attachments=att_names,
                                prompt_hash=prompt_hash,
                                outcome="downloaded",
                                kept_as_best=(attempt_num == 1),
                                archived_path=archived_rel,
                                trigger=trigger if retry_idx == 0 else "ip_retry",
                                notes=f"flow_generate.py {dl_msg} (model={active_model})",
                            )
                            downloaded.append(snum)
                            per_scene.append({"scene": snum, "status": "downloaded", "outputPath": str(dest), "attempt": attempt_num, "model": active_model})
                            scene_done = True
                            break
                        outcome, detail = "ui_error", dl_msg

                    # Log failed attempt (ip_blocked, usage_limit, or ui_error)
                    logged_outcome = "ip_blocked" if outcome == "ip_blocked" else "ui_error"
                    defect_code = (
                        "IP_BLOCK" if outcome == "ip_blocked"
                        else ("USAGE_LIMIT" if outcome == "usage_limit" else "UI_ERROR")
                    )
                    append_attempt(
                        project_dir,
                        ep_id,
                        scene=snum,
                        attempt=attempt_num,
                        action="generate",
                        resolution=res,
                        attachments=att_names,
                        prompt_hash=prompt_hash,
                        outcome=logged_outcome,
                        defect_codes=[defect_code],
                        trigger=trigger if retry_idx == 0 else "ip_retry",
                        notes=f"{detail} (model={active_model})",
                    )
                    if outcome == "ip_blocked":
                        ip_blocked.append(snum)
                        shot = driver.save_diagnostic(f"scene_{snum:02d}_ip_block")
                        escalated.append({"scene": snum, "reason": f"IP_BLOCK: {detail}", "screenshot": shot})
                        per_scene.append({"scene": snum, "status": "ip_blocked", "reason": detail})
                        scene_done = True
                        break

                    if outcome == "usage_limit":
                        if fallback_model:
                            if not stepped_to_low and current_model.lower() == "nano banana 3":
                                stepped_to_low = True
                                _, active_model = driver.ensure_flow_settings(
                                    desired_model=current_model,
                                    desired_outputs=desired_outputs,
                                    desired_thinking="Low",
                                )
                                time.sleep(pace_sec)
                                continue
                            if current_model.lower() != fallback_model.lower():
                                current_model = fallback_model
                                _, active_model = driver.ensure_flow_settings(
                                    desired_model=current_model,
                                    desired_outputs=desired_outputs,
                                )
                                time.sleep(pace_sec)
                                continue
                        usage_limited.append(snum)
                        shot = driver.save_diagnostic(f"scene_{snum:02d}_usage_limit")
                        escalated.append({"scene": snum, "reason": f"USAGE_LIMIT: {detail}", "screenshot": shot})
                        per_scene.append({"scene": snum, "status": "usage_limit", "reason": detail})
                        scene_done = True
                        break

                    time.sleep(pace_sec)

                if not scene_done:
                    shot = driver.save_diagnostic(f"scene_{snum:02d}_retries_exhausted")
                    escalated.append({"scene": snum, "reason": "RETRIES_EXHAUSTED", "screenshot": shot})
                    per_scene.append({"scene": snum, "status": "escalated", "reason": "RETRIES_EXHAUSTED"})

                time.sleep(pace_sec)
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    summary = {
        "schemaVersion": 1,
        "episode": ep_id,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dryRun": False,
        "productionProjectUrl": prod_url,
        "activeModel": active_model,
        "selectedScenes": [int(t["scene"]) for t in targets],
        "downloaded": downloaded,
        "ipBlocked": ip_blocked,
        "usageLimited": usage_limited,
        "escalated": escalated,
        "results": per_scene,
    }
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary


def run_local_edit(
    project_dir: Path,
    ep_id: str,
    scene_num: int,
    source_path: Path,
    prompt_text: str,
    *,
    refs: list[str] | None = None,
    resolution: str = "1k",
    dry_run: bool = False,
    headless: bool = True,
    profile_dir: Path = DEFAULT_PROFILE_DIR,
    channel: str | None = None,
    max_retries: int = 1,
    timeout_s: float = 120.0,
    pace_sec: float = 2.5,
    trigger: str = "auto_qc",
    model_override: str | None = None,
    fallback_model: str | None = None,
) -> dict[str, Any]:
    """Runs a 0-LLM-token single-turn local edit in Google Flow using in-session upload (no profile lock)."""
    ep_dir = project_dir / "episodes" / ep_id
    qa_dir = ep_dir / "_qa"
    diag_dir = qa_dir / "_flow_diag"
    dest = ep_dir / "images" / f"scene_{scene_num:02d}.jpg"
    cfg_doc = json.loads((project_dir / "story_config.json").read_text(encoding="utf-8-sig")) if (project_dir / "story_config.json").exists() else {}
    flow_cfg = cfg_doc.get("flowSettings") or {}
    desired_model = str(model_override or flow_cfg.get("model") or "Nano Banana 3").strip()
    desired_outputs = f"x{int(flow_cfg.get('outputs') or 1)}"
    lib_title = str((((cfg_doc.get("flowWorkspace") or {}).get("libraryProject") or {}).get("title")) or "00-LIB")
    prod_title = str((((cfg_doc.get("flowWorkspace") or {}).get("productionProject") or {}).get("title")) or "")
    prod_url = resolve_project_url(None, str(project_dir), "production")

    # Enforce 1-edit chain cap warning via flow_telemetry
    prior_1k_edits = sum(
        1 for _, r in load_generation_records(project_dir, ep_id)
        if int(r.get("scene", -1)) == scene_num
        and r.get("action") == "flow_local_edit"
        and r.get("outcome") == "downloaded"
        and str(r.get("resolution", "1k")).lower() == "1k"
    )
    chain_warning = None
    if prior_1k_edits >= 1 and resolution.lower() == "1k" and source_path.resolve() == dest.resolve():
        chain_warning = (
            f"Scene {scene_num:02d} already has {prior_1k_edits} 1K flow_local_edit(s); "
            "branch from a clean root image in _trash/ or _qa/ to prevent VAE drift."
        )

    import hashlib

    staged_png = _stage_lossless_edit_png(source_path, qa_dir, scene_num)
    staged_stem = staged_png.stem
    ref_list = [r.strip() for r in (refs or []) if r.strip()]
    edit_prompt_hash = hashlib.sha256((prompt_text or "").encode("utf-8")).hexdigest()[:16]

    if dry_run:
        return {
            "schemaVersion": 1,
            "mode": "local_edit",
            "episode": ep_id,
            "scene": scene_num,
            "dryRun": True,
            "stagedPng": str(staged_png),
            "refs": ref_list,
            "desiredModel": desired_model,
            "fallbackModel": fallback_model,
            "chainWarning": chain_warning,
            "downloaded": [],
            "ipBlocked": [],
            "escalated": [],
            "selectedScenes": [scene_num],
        }

    sync_playwright = ensure_playwright_installed()
    current_model = desired_model
    stepped_to_low = False
    downloaded: list[int] = []
    ip_blocked: list[int] = []
    escalated: list[dict[str, Any]] = []

    with sync_playwright() as p:
        ctx, page, driver, active_model = _open_flow_session(
            p,
            profile_dir,
            prod_url,
            headless=headless,
            channel=channel,
            diag_dir=diag_dir,
            pace_sec=pace_sec,
            desired_model=current_model,
            desired_outputs=desired_outputs,
        )
        try:
            healthy, reason = driver.check_page_health()
            if not healthy:
                shot = driver.save_diagnostic(f"edit_s{scene_num:02d}_auth")
                return {
                    "schemaVersion": 1,
                    "mode": "local_edit",
                    "episode": ep_id,
                    "scene": scene_num,
                    "dryRun": False,
                    "fatalError": reason,
                    "screenshot": shot,
                    "selectedScenes": [scene_num],
                    "downloaded": [],
                    "ipBlocked": [],
                    "escalated": [{"scene": scene_num, "reason": reason, "screenshot": shot}],
                }

            # In-session lossless PNG upload on active page (avoids Chrome profile lock!)
            before_up = get_grid_image_srcs(page)
            upload_hits: list[str] = []
            trigger_upload_and_set_files(page, [str(staged_png)])
            up_res = wait_for_uploads(page, before_up, expected_new=1, timeout_s=45.0, upload_responses=upload_hits)
            if not up_res.get("completed"):
                shot = driver.save_diagnostic(f"edit_s{scene_num:02d}_upload_err")
                return {
                    "schemaVersion": 1,
                    "mode": "local_edit",
                    "episode": ep_id,
                    "scene": scene_num,
                    "dryRun": False,
                    "selectedScenes": [scene_num],
                    "downloaded": [],
                    "ipBlocked": [],
                    "escalated": [{"scene": scene_num, "reason": "UPLOAD_TIMEOUT", "screenshot": shot}],
                }

            # Build attachment manifest: staged PNG (from production project) + optional refs (from 00-LIB)
            att_manifest: list[dict[str, Any]] = [
                {"role": "state_plate", "id": staged_stem, "flowName": staged_stem},
                *[{"role": "character_identity", "id": r, "flowName": r} for r in ref_list],
            ]
            att_names = [staged_png.name, *ref_list]

            for retry_idx in range(max_retries + 1):
                attempt_num = next_attempt_number(project_dir, ep_id, scene_num)
                driver.clear_existing_attachments()
                # Attach uploaded PNG first (searching current production project / All projects)
                ok_att, att_msg = driver.attach_references(
                    att_manifest,
                    library_project_hint=lib_title,
                )
                if not ok_att and prod_title:
                    # Fallback: try switching explicitly to production project for uploaded PNG
                    ok_att, att_msg = driver.attach_references(att_manifest, library_project_hint=prod_title)
                if not ok_att:
                    shot = driver.save_diagnostic(f"edit_s{scene_num:02d}_attach_err")
                    escalated.append({"scene": scene_num, "reason": att_msg, "screenshot": shot})
                    break

                before_srcs = get_grid_image_srcs(page)
                before_failed = len(_snapshot_failed_cards(page))
                ok_sub, sub_msg = driver.submit_prompt(prompt_text)
                if not ok_sub:
                    shot = driver.save_diagnostic(f"edit_s{scene_num:02d}_submit_err")
                    escalated.append({"scene": scene_num, "reason": sub_msg, "screenshot": shot})
                    break

                outcome, detail = driver.wait_for_generation(
                    before_srcs,
                    timeout_s=timeout_s,
                    before_failed_count=before_failed,
                )
                if outcome == "downloaded":
                    archived_rel = ""
                    if dest.exists():
                        st = stash_image(
                            project_dir,
                            dest,
                            episode=ep_id,
                            scene=scene_num,
                            action="flow_local_edit",
                            resolution=resolution,
                            attempt=attempt_num,
                            reason="local_edit_overwrite",
                        )
                        archived_rel = str(st.get("archived_path") or "")
                    ok_dl, dl_msg = driver.download_image(detail, dest, resolution)
                    if ok_dl:
                        append_attempt(
                            project_dir,
                            ep_id,
                            scene=scene_num,
                            attempt=attempt_num,
                            action="flow_local_edit",
                            resolution=resolution,
                            attachments=att_names,
                            prompt_hash=edit_prompt_hash,
                            outcome="downloaded",
                            kept_as_best=True,
                            archived_path=archived_rel,
                            trigger=trigger,
                            notes=f"flow_generate.py --edit {dl_msg} (model={active_model})",
                        )
                        downloaded.append(scene_num)
                        break
                    outcome, detail = "ui_error", dl_msg

                logged_outcome = "ip_blocked" if outcome == "ip_blocked" else "ui_error"
                defect_code = (
                    "IP_BLOCK" if outcome == "ip_blocked"
                    else ("USAGE_LIMIT" if outcome == "usage_limit" else "UI_ERROR")
                )
                append_attempt(
                    project_dir,
                    ep_id,
                    scene=scene_num,
                    attempt=attempt_num,
                    action="flow_local_edit",
                    resolution=resolution,
                    attachments=att_names,
                    prompt_hash=edit_prompt_hash,
                    outcome=logged_outcome,
                    defect_codes=[defect_code],
                    trigger=trigger,
                    notes=f"{detail} (model={active_model})",
                )
                if outcome == "usage_limit" and fallback_model:
                    if not stepped_to_low and current_model.lower() == "nano banana 3":
                        stepped_to_low = True
                        _, active_model = driver.ensure_flow_settings(
                            desired_model=current_model,
                            desired_outputs=desired_outputs,
                            desired_thinking="Low",
                        )
                        time.sleep(pace_sec)
                        continue
                    if current_model.lower() != fallback_model.lower():
                        current_model = fallback_model
                        _, active_model = driver.ensure_flow_settings(
                            desired_model=current_model,
                            desired_outputs=desired_outputs,
                        )
                        time.sleep(pace_sec)
                        continue
                if outcome == "ip_blocked":
                    ip_blocked.append(scene_num)
                shot = driver.save_diagnostic(f"edit_s{scene_num:02d}_{outcome}")
                escalated.append({"scene": scene_num, "reason": f"{defect_code}: {detail}", "screenshot": shot})
                break
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    return {
        "schemaVersion": 1,
        "mode": "local_edit",
        "episode": ep_id,
        "scene": scene_num,
        "dryRun": False,
        "stagedPng": str(staged_png),
        "activeModel": active_model,
        "chainWarning": chain_warning,
        "selectedScenes": [scene_num],
        "downloaded": downloaded,
        "ipBlocked": ip_blocked,
        "escalated": escalated,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Deterministic Playwright batch generator & local editor for Google Flow (0 LLM tokens)")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep03")
    parser.add_argument("--scenes", default=None, help="Comma-separated scene numbers (e.g. 7,13,15)")
    parser.add_argument("--missing", action="store_true", help="Only generate scenes whose output image does not exist yet")
    parser.add_argument("--pilot", action="store_true", help="Generate 3 representative pilot scenes")
    parser.add_argument("--edit", type=int, default=None, help="Single-turn local edit mode for a scene number (0 LLM tokens)")
    parser.add_argument("--source", default=None, help="Source image path for --edit (defaults to episodes/<ep>/images/scene_<NN>.jpg)")
    parser.add_argument("--refs", default=None, help="Comma-separated Flow reference names for --edit (e.g. 'Steve_v2,PLATE_...')")
    parser.add_argument("--prompt", default=None, help="Edit instruction prompt for --edit")
    parser.add_argument("--resolution", choices=["1k", "2k"], default="1k", help="Target download resolution for --edit")
    parser.add_argument("--model", default=None, help="Override Flow model (defaults to story_config.json flowSettings.model)")
    parser.add_argument("--fallback-model", default=None, help="Opt-in fallback model ONLY on confirmed usage_limit (e.g. 'Nano Banana 2.1')")
    parser.add_argument("--dry-run", action="store_true", help="Write plan without launching Chrome")
    parser.add_argument("--headed", action="store_true", help="Show Chrome window instead of headless mode")
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR))
    parser.add_argument("--channel", default=None)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--pace-sec", type=float, default=2.5)
    parser.add_argument("--trigger", default="initial")
    args = parser.parse_args()

    proj = Path(args.project_dir).resolve()
    prof = Path(args.profile_dir).expanduser().resolve()

    if args.edit is not None:
        if not args.prompt:
            parser.error("--edit requires --prompt")
        src = Path(args.source).resolve() if args.source else (proj / "episodes" / args.episode / "images" / f"scene_{args.edit:02d}.jpg")
        refs_list = [r.strip() for r in (args.refs or "").split(",") if r.strip()]
        res = run_local_edit(
            proj,
            args.episode,
            args.edit,
            src,
            args.prompt,
            refs=refs_list,
            resolution=args.resolution,
            dry_run=args.dry_run,
            headless=not args.headed,
            profile_dir=prof,
            channel=args.channel,
            max_retries=min(args.max_retries, 1),
            timeout_s=args.timeout,
            pace_sec=args.pace_sec,
            trigger=args.trigger if args.trigger != "initial" else "auto_qc",
            model_override=args.model,
            fallback_model=args.fallback_model,
        )
        if res.get("chainWarning"):
            print(f"[FLOW-EDIT WARN] {res['chainWarning']}", file=sys.stderr)
    else:
        res = run_batch(
            proj,
            args.episode,
            scenes_arg=args.scenes,
            missing_only=args.missing,
            pilot=args.pilot,
            dry_run=args.dry_run,
            headless=not args.headed,
            profile_dir=prof,
            channel=args.channel,
            max_retries=args.max_retries,
            timeout_s=args.timeout,
            pace_sec=args.pace_sec,
            trigger=args.trigger,
            model_override=args.model,
            fallback_model=args.fallback_model,
        )
    print(
        f"[FLOW-GEN] {args.episode}: selected={len(res['selectedScenes'])} "
        f"downloaded={len(res['downloaded'])} ip_blocked={len(res['ipBlocked'])} "
        f"escalated={len(res['escalated'])} dry_run={res['dryRun']}"
    )
    sys.exit(0 if not res.get("fatalError") and not res.get("escalated") else 2)


if __name__ == "__main__":
    main()
