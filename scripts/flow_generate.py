"""
Google Flow Story Studio — Deterministic Playwright Batch Generator (`flow_generate.py`)

Executes manifest-driven Google Flow image generation (`episodes/<epXX>/_qa/generation_manifest.json`)
using the same local Chrome + persistent profile (`~/.google-flow-story-studio/chrome-profile`)
as `flow_upload.py` — at ZERO Antigravity LLM tokens on the happy path.

Safety & Fail-Closed Invariants:
  - Human-paced, single-tab reuse on `productionProjectUrl`.
  - Never bypasses login walls, CAPTCHAs, or anti-bot challenges (stops immediately with 1 screenshot).
  - Stashes any overwritten local file via `flow_trash.stash_image()` before replacing.
  - Logs EVERY attempt via `flow_telemetry.append_attempt()`, using normalized error-card fingerprint
    set-diffing so stale failed cards never trigger false positives or risky DOM deletions.
  - Automatically retries once at 0 LLM tokens with word-boundary `ipSafeAliases` sanitization on
    confirmed IP blocks before escalating to the `browser` subagent.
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
    r"^(?:[\W_]*|warning|warning_amber|error|error_outline|report|report_problem|info)?\s*(failed|sikertelen|fehlgeschlagen|échec|error)\b",
    re.IGNORECASE,
)
CHALLENGE_RE = re.compile(
    r"(captcha|verify you are human|unusual traffic|robot|recaptcha|turnstile)",
    re.IGNORECASE,
)
GENERATE_BTN_RE = re.compile(
    r"(arrow_forward|send|generate|létrehoz|generál|erstellen|generar|créer)",
    re.IGNORECASE,
)
DOWNLOAD_RE = re.compile(
    r"(download|letölt|herunterladen|descargar|télécharger|scarica)",
    re.IGNORECASE,
)
ADD_TO_PROMPT_RE = re.compile(
    r"(add to prompt|hozzáadás|zum prompt|añadir|ajouter|aggiungi)",
    re.IGNORECASE,
)
NO_ASSETS_RE = re.compile(
    r"(no assets found|no results|nincs találat|keine assets|sin resultados|aucun)",
    re.IGNORECASE,
)
MODEL_FAMILY_RE = re.compile(
    r"(nano banana|imagen|veo)",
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


def _card_fingerprint(text: str) -> str:
    """Stable normalized fingerprint for a failed card so set-diffing ignores stale grid cards."""
    norm = re.sub(r"\s+", " ", (text or "").strip()).lower()
    return norm[:240]


def _snapshot_failed_cards(page: Any, max_y: float | None = None) -> list[tuple[str, str]]:
    """Returns leaf-most visible grid error cards as [(fingerprint, text)], ignoring icon-only lines."""
    try:
        cards = page.evaluate(
            """(maxY) => {
                const iconOnly = /^(?:[\\W_]+|warning|warning_amber|error|error_outline|report|report_problem|info|refresh|undo|delete|delete_outline|close)$/i;
                const failHdr = /^(?:failed|sikertelen|fehlgeschlagen|échec|error)\\b/i;
                const ipOrQuota = /(can['’]t generate|couldn['’]t generate|third-party content|content providers|usage limit|quota|too many requests|rate limit|try a different prompt|violat|policy|guideline)/i;
                const els = Array.from(document.querySelectorAll('div, article, section'));
                const matched = [];
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.width < 180 || r.height < 60) continue;
                    if (maxY && r.y >= maxY) continue;
                    const txt = (el.innerText || '').trim();
                    if (!txt || txt.length > 2000) continue;
                    const lines = txt.split(/\\r?\\n/).map(s => s.trim()).filter(s => s && !iconOnly.test(s));
                    if (!lines.length) continue;
                    const head = lines.slice(0, 3).join(' ');
                    if (failHdr.test(lines[0]) || (lines.length > 1 && failHdr.test(lines[1])) || ipOrQuota.test(head)) {
                        matched.push({ el, txt });
                    }
                }
                // Keep leaf-most matching containers only (drop outer wrappers containing a matched child)
                const leaves = matched.filter(m => !matched.some(o => o.el !== m.el && m.el.contains(o.el)));
                const out = [];
                const seen = new Set();
                for (const item of leaves) {
                    const key = item.txt.replace(/\\s+/g, ' ').trim().toLowerCase().slice(0, 240);
                    if (!seen.has(key)) {
                        seen.add(key);
                        out.push([key, item.txt]);
                    }
                }
                return out;
            }""",
            max_y,
        )
        return [(str(fp), str(txt)) for fp, txt in (cards or [])]
    except Exception:
        return []


def _sanitize_prompt_for_ip(prompt: str, aliases: dict[str, str]) -> tuple[str, list[str]]:
    """Applies word-boundary IP-safe replacements to scene prose ONLY (longer phrases first)."""
    if not prompt or not aliases:
        return prompt, []
    out = prompt
    applied: list[str] = []
    # Sort longest keys first so 'gingerbread man' replaces before 'gingerbread'
    for src_term in sorted(aliases.keys(), key=lambda k: len(k), reverse=True):
        dst_term = str(aliases[src_term] or "").strip()
        src_clean = str(src_term or "").strip()
        if not src_clean or not dst_term:
            continue
        pat = re.compile(rf"\b{re.escape(src_clean)}\b", re.IGNORECASE)
        new_out, count = pat.subn(dst_term, out)
        if count > 0:
            out = new_out
            applied.append(f"{src_clean}->{dst_term}({count})")
    return out, applied


def _has_prior_download(project_dir: Path, ep_id: str, scene_num: int) -> bool:
    for _, rec in load_generation_records(project_dir, ep_id):
        if int(rec.get("scene", -1)) == scene_num and rec.get("outcome") == "downloaded":
            return True
    return False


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
            esc = re.escape(prof_str).replace("'", "''")
            ps = (
                f"$rx = '--user-data-dir=\"?{esc}(\"|\\s|$)'; "
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" "
                "| Where-Object { $_.CommandLine -match $rx } "
                "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=10, check=False)
        else:
            subprocess.run(["pkill", "-f", f"--user-data-dir={prof_str}($|[[:space:]])"], timeout=5, check=False)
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

    def _composer_top_y(self) -> float:
        """Returns the Y coordinate of the prompt composer top edge (fallback 680 on 1440x900)."""
        try:
            pb = self.find_prompt_box()
            if pb is not None:
                pbox = pb.bounding_box()
                if pbox:
                    return float(pbox["y"])
        except Exception:
            pass
        return 740.0

    def _count_composer_chips(self) -> int:
        """Counts currently visible attachment remove chips inside the bottom prompt composer."""
        min_y = max(500.0, self._composer_top_y() - 90.0)
        count = 0
        try:
            chips = self.page.locator("button[aria-label*='Remove' i], button[aria-label*='Delete' i]")
            for idx in range(chips.count()):
                btn = chips.nth(idx)
                try:
                    if not btn.is_visible():
                        continue
                    box = btn.bounding_box()
                    if box and box["y"] >= min_y:
                        count += 1
                except Exception:
                    continue
        except Exception:
            pass
        return count

    def clear_existing_attachments(self) -> None:
        """Removes leftover attachment chips strictly inside the bottom prompt composer (never grid cards)."""
        min_y = max(500.0, self._composer_top_y() - 90.0)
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
        min_y = max(500.0, self._composer_top_y() - 60.0)
        btns = self.page.locator("button")
        for i in range(btns.count()):
            b = btns.nth(i)
            try:
                if not b.is_visible():
                    continue
                bb = b.bounding_box()
                if not bb or bb["y"] < min_y:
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
        desired_aspect_ratio: str | None = "16:9",
    ) -> tuple[bool, str]:
        """Verifies Image-only, aspectRatio, x1 outputs, optional thinking, and desired model on Flow's composer pill."""
        pill = self._find_settings_pill()
        if pill is None:
            return False, "unknown"
        cur_pill = re.sub(r"\s+", " ", (pill.inner_text() or "").strip())
        already_model = desired_model.lower() in cur_pill.lower()
        already_out = desired_outputs.lower() in cur_pill.lower()

        pill_box = pill.bounding_box() or {"y": 800.0}
        pill_y = float(pill_box["y"])
        # Popover sits strictly above the bottom pill and below the top header (y > 160)
        pop_min_y = max(160.0, pill_y - 540.0)
        pop_max_y = pill_y - 16.0

        def _in_popover(bb: dict[str, float] | None) -> bool:
            return bool(bb and pop_min_y <= bb["y"] < pop_max_y)

        try:
            pill.click()
            time.sleep(0.55)
            # Ensure Image mode (not Video) strictly inside popover (never the top header 'Images' filter!)
            img_tabs = self.page.locator("button:text-is('Image'), [role='tab']:text-is('Image')")
            for i in range(img_tabs.count()):
                t = img_tabs.nth(i)
                try:
                    if t.is_visible() and _in_popover(t.bounding_box()):
                        t.click()
                        time.sleep(0.25)
                        break
                except Exception:
                    continue

            # Ensure desired aspect ratio (e.g. 16:9 / Landscape) strictly inside popover
            if desired_aspect_ratio:
                ratio_candidates = [desired_aspect_ratio]
                if desired_aspect_ratio == "16:9":
                    ratio_candidates.append("Landscape")
                elif desired_aspect_ratio == "9:16":
                    ratio_candidates.append("Portrait")
                for rc in ratio_candidates:
                    r_btns = self.page.locator(f"button:has-text('{rc}'), [role='tab']:has-text('{rc}')")
                    clicked_ratio = False
                    for i in range(r_btns.count()):
                        rb = r_btns.nth(i)
                        try:
                            if rb.is_visible() and _in_popover(rb.bounding_box()):
                                rb.click()
                                time.sleep(0.25)
                                clicked_ratio = True
                                break
                        except Exception:
                            continue
                    if clicked_ratio:
                        break

            # Ensure desired outputs (e.g. x1) strictly inside popover
            out_btns = self.page.locator(f"button:text-is('{desired_outputs}')")
            for i in range(out_btns.count()):
                ob = out_btns.nth(i)
                try:
                    if ob.is_visible() and _in_popover(ob.bounding_box()):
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
                        if tb.is_visible() and _in_popover(tb.bounding_box()):
                            tb.click()
                            time.sleep(0.25)
                            break
                    except Exception:
                        continue

            # Select desired model if not already active — model-agnostic popover dropdown
            if not already_model:
                def _find_popover_match(text_needle: str) -> Any:
                    locs = self.page.locator(
                        f"button:has-text('{text_needle}'), [role='option']:has-text('{text_needle}'), [role='menuitem']:has-text('{text_needle}')"
                    )
                    for idx in range(locs.count()):
                        el = locs.nth(idx)
                        try:
                            if el.is_visible() and _in_popover(el.bounding_box()):
                                return el
                        except Exception:
                            continue
                    return None

                def _find_inner_model_dropdown() -> Any:
                    for sel in ("[role='combobox']", "button[aria-haspopup='listbox']", "button[aria-haspopup='menu']", "button"):
                        locs = self.page.locator(sel)
                        for idx in range(locs.count()):
                            el = locs.nth(idx)
                            try:
                                if not (el.is_visible() and _in_popover(el.bounding_box())):
                                    continue
                                txt = (el.inner_text() or "").strip()
                                if sel != "button" or MODEL_FAMILY_RE.search(txt):
                                    return el
                            except Exception:
                                continue
                    return None

                opt = _find_popover_match(desired_model)
                if opt is None:
                    dd = _find_inner_model_dropdown()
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
            ok_model = desired_model.lower() in after_pill.lower()
            ok_out = desired_outputs.lower() in after_pill.lower()
            return (ok_model and ok_out), after_pill or cur_pill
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
        """Clicks localized 'Add to prompt' for the auto-selected search result in Google Flow's picker."""
        try:
            btns = self.page.locator("button")
            for i in range(btns.count()):
                b = btns.nth(i)
                try:
                    if not b.is_visible():
                        continue
                    txt = (b.inner_text() or "").strip()
                    if ADD_TO_PROMPT_RE.search(txt):
                        b.click()
                        time.sleep(0.8)
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _wait_picker_results(self, sbox: dict[str, float], timeout_s: float = 8.0) -> str:
        """Waits past Flow's search debounce/spinner until 'Add to prompt' or 'No assets found' appears."""
        # Brief debounce so a stale 'Add to prompt' button from the previous query finishes clearing
        time.sleep(0.45)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                body_txt = (self.page.locator("[role='dialog']").first.inner_text(timeout=500) if self.page.locator("[role='dialog']").count() > 0 else "") or ""
                if body_txt and NO_ASSETS_RE.search(body_txt):
                    return "empty"
                btns = self.page.locator("button")
                for i in range(btns.count()):
                    b = btns.nth(i)
                    try:
                        if b.is_visible() and ADD_TO_PROMPT_RE.search((b.inner_text() or "").strip()):
                            return "results"
                    except Exception:
                        continue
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

        min_y = max(500.0, self._composer_top_y() - 40.0)

        def _find_composer_add_btn() -> Any:
            btns = self.page.locator("button")
            for i in range(btns.count()):
                b = btns.nth(i)
                try:
                    if not b.is_visible():
                        continue
                    box = b.bounding_box()
                    if not box or box["y"] < min_y:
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
            chips_before = self._count_composer_chips()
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
                # Verify chip count incremented (best-effort; only fail if chips are detectable and didn't grow)
                if chips_before > 0 and self._count_composer_chips() <= chips_before:
                    time.sleep(0.5)
                    if self._count_composer_chips() <= chips_before:
                        return False, f"REF_VERIFY_ERR: clicked add for '{fname}' but composer attachment count did not increase"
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
        before_failed_fps: set[str] | None = None,
    ) -> tuple[str, str]:
        """Polls Flow grid in DOM order for a newly rendered HTTPS image or a newly appeared Failed/IP/usage-limit card."""
        seen_failed = set(before_failed_fps or ())
        composer_y = self._composer_top_y()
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

                # Check for newly appeared in-grid Failed/IP/usage-limit cards via fingerprint set-diff
                cur_failed = _snapshot_failed_cards(self.page, max_y=composer_y)
                for fp, txt in cur_failed:
                    if fp not in seen_failed:
                        return _classify_error_text(txt)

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

    def _try_download_2k_via_ui(self, img_src: str, dest_path: Path) -> tuple[bool, int, int]:
        """Attempts Flow's Download -> 2K menu on the matching grid card when direct fetch is <1800px wide."""
        try:
            # Hover the target image card to reveal its Download button
            imgs = self.page.locator("img")
            target_img = None
            for i in range(imgs.count()):
                el = imgs.nth(i)
                try:
                    if (el.get_attribute("src") or "") == img_src and el.is_visible():
                        target_img = el
                        break
                except Exception:
                    continue
            if target_img is None:
                return False, 0, 0
            target_img.hover()
            time.sleep(0.45)
            box = target_img.bounding_box()
            if not box:
                return False, 0, 0
            # Locate Download icon/button overlapping the card's bounding box
            btns = self.page.locator("button")
            dl_btn = None
            for i in range(btns.count()):
                b = btns.nth(i)
                try:
                    if not b.is_visible():
                        continue
                    bb = b.bounding_box()
                    if not bb:
                        continue
                    if not (box["x"] - 10 <= bb["x"] <= box["x"] + box["width"] + 10 and box["y"] - 10 <= bb["y"] <= box["y"] + box["height"] + 10):
                        continue
                    txt = (b.inner_text() or "").strip()
                    aria = (b.get_attribute("aria-label") or "").strip()
                    if DOWNLOAD_RE.search(txt) or DOWNLOAD_RE.search(aria):
                        dl_btn = b
                        break
                except Exception:
                    continue
            if dl_btn is None:
                return False, 0, 0
            dl_btn.click()
            time.sleep(0.45)
            opt_2k = self.page.locator("[role='menuitem']:has-text('2K'), button:has-text('2K')").first
            if opt_2k.count() == 0 or not opt_2k.is_visible():
                self.page.keyboard.press("Escape")
                return False, 0, 0
            with self.page.expect_download(timeout=45000) as dl_info:
                opt_2k.click()
            dl = dl_info.value
            tmp_raw = dest_path.with_suffix(".dl2k.tmp")
            dl.save_as(str(tmp_raw))
            from PIL import Image
            with Image.open(tmp_raw) as im:
                w, h = im.size
                if dest_path.suffix.lower() in (".jpg", ".jpeg"):
                    im.convert("RGB").save(dest_path, format="JPEG", quality=95, subsampling=0)
                else:
                    im.save(dest_path)
            tmp_raw.unlink(missing_ok=True)
            return True, w, h
        except Exception:
            try:
                self.page.keyboard.press("Escape")
            except Exception:
                pass
            return False, 0, 0

    def download_image(self, img_src: str, dest_path: Path, resolution: str) -> tuple[bool, str]:
        """Downloads rendered image via authenticated request, verifies actual WxH via Pillow, and guards 2K requests."""
        try:
            from io import BytesIO
            from PIL import Image

            resp = self.ctx.request.get(img_src, timeout=45000)
            if not resp.ok:
                return False, f"HTTP {resp.status} fetching rendered image"
            data = resp.body()
            if len(data) < 8192:
                return False, f"Downloaded payload too small ({len(data)} bytes)"
            dest_path.parent.mkdir(parents=True, exist_ok=True)

            with Image.open(BytesIO(data)) as im:
                w, h = im.size
                if resolution.lower() == "2k" and w < 1800:
                    ok_2k, w2, h2 = self._try_download_2k_via_ui(img_src, dest_path)
                    if ok_2k and w2 >= 1800:
                        return True, f"saved ({dest_path.stat().st_size:,} B, {w2}x{h2}, res=2k)"
                    return False, f"2K_RESOLUTION_UNAVAILABLE: direct grid image is {w}x{h} (<1800px) and 2K UI menu download unavailable"

                tmp = dest_path.with_suffix(dest_path.suffix + ".tmp")
                if dest_path.suffix.lower() in (".jpg", ".jpeg"):
                    im.convert("RGB").save(tmp, format="JPEG", quality=95, subsampling=0)
                else:
                    tmp.write_bytes(data)
                tmp.replace(dest_path)
            return True, f"saved ({dest_path.stat().st_size:,} B, {w}x{h}, res={resolution})"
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
    desired_aspect_ratio: str | None = "16:9",
) -> tuple[Any, Any, FlowPageDriver, str]:
    """Launches Chrome persistent context, opens prod_url, and verifies session-start flowSettings."""
    ctx = launch_context(playwright_obj, profile_dir, headless=headless, channel=channel)
    try:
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
            desired_aspect_ratio=desired_aspect_ratio,
        )
        if not ok_settings:
            shot = driver.save_diagnostic("fatal_model_mismatch")
            raise RuntimeError(
                f"MODEL_MISMATCH: failed to lock Flow settings to model='{desired_model}', outputs='{desired_outputs}' "
                f"(active pill='{active_model}'). Refusing to silently generate on wrong settings. Diagnostic: {shot}"
            )
        return ctx, page, driver, active_model
    except Exception:
        try:
            ctx.close()
        except Exception:
            pass
        raise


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
    cfg_flow = cfg_doc.get("flowSettings") or {}
    desired_model = str(model_override or flow_cfg.get("model") or "Nano Banana 3").strip()
    desired_outputs = f"x{int(flow_cfg.get('outputs') or 1)}"
    desired_aspect_ratio = str(flow_cfg.get("aspectRatio") or cfg_flow.get("aspectRatio") or "16:9").strip()
    desired_thinking = str(flow_cfg.get("thinking") or cfg_flow.get("thinking") or "").strip() or None
    effective_fallback = fallback_model or str(flow_cfg.get("fallbackModel") or cfg_flow.get("fallbackModel") or "").strip() or None
    ip_safe_aliases = dict(cfg_flow.get("ipSafeAliases") or flow_cfg.get("ipSafeAliases") or {})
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
            "desiredAspectRatio": desired_aspect_ratio,
            "fallbackModel": effective_fallback,
            "ipSafeAliasesCount": len(ip_safe_aliases),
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

    import hashlib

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
            desired_thinking=desired_thinking,
            desired_aspect_ratio=desired_aspect_ratio,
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
                cur_prompt = str(item.get("prompt") or "")
                cur_prompt_hash = prompt_hash
                ip_sanitized_once = False
                applied_aliases: list[str] = []
                retry_idx = 0
                stepdown_budget = 2

                while retry_idx <= max_retries:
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
                        before_failed_fps = {fp for fp, _ in _snapshot_failed_cards(page, max_y=driver._composer_top_y())}
                        ok_sub, sub_msg = driver.submit_prompt(cur_prompt)
                        if not ok_sub:
                            shot = driver.save_diagnostic(f"scene_{snum:02d}_submit_err")
                            escalated.append({"scene": snum, "reason": sub_msg, "screenshot": shot})
                            per_scene.append({"scene": snum, "status": "escalated", "reason": sub_msg})
                            scene_done = True
                            break

                        outcome, detail = driver.wait_for_generation(
                            before_srcs,
                            timeout_s=timeout_s,
                            before_failed_fps=before_failed_fps,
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
                                desired_thinking="Low" if stepped_to_low else desired_thinking,
                                desired_aspect_ratio=desired_aspect_ratio,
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
                            alias_note = f" [ip_sanitized: {', '.join(applied_aliases)}]" if applied_aliases else ""
                            append_attempt(
                                project_dir,
                                ep_id,
                                scene=snum,
                                attempt=attempt_num,
                                action="generate",
                                resolution=res,
                                attachments=att_names,
                                prompt_hash=cur_prompt_hash,
                                outcome="downloaded",
                                kept_as_best=(not _has_prior_download(project_dir, ep_id, snum)),
                                archived_path=archived_rel,
                                trigger=trigger if retry_idx == 0 else "ip_retry",
                                notes=f"flow_generate.py {dl_msg} (model={active_model}){alias_note}",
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
                        prompt_hash=cur_prompt_hash,
                        outcome=logged_outcome,
                        defect_codes=[defect_code],
                        trigger=trigger if retry_idx == 0 else "ip_retry",
                        notes=f"{detail} (model={active_model})",
                    )
                    if outcome == "ip_blocked":
                        if not ip_sanitized_once and ip_safe_aliases:
                            sanitized_p, applied = _sanitize_prompt_for_ip(cur_prompt, ip_safe_aliases)
                            if applied and sanitized_p != cur_prompt:
                                ip_sanitized_once = True
                                cur_prompt = sanitized_p
                                cur_prompt_hash = hashlib.sha256(cur_prompt.encode("utf-8")).hexdigest()[:16]
                                applied_aliases = applied
                                retry_idx += 1
                                time.sleep(pace_sec)
                                continue
                        ip_blocked.append(snum)
                        shot = driver.save_diagnostic(f"scene_{snum:02d}_ip_block")
                        escalated.append({"scene": snum, "reason": f"IP_BLOCK: {detail}", "screenshot": shot})
                        per_scene.append({"scene": snum, "status": "ip_blocked", "reason": detail})
                        scene_done = True
                        break

                    if outcome == "usage_limit":
                        if stepdown_budget > 0:
                            stepdown_budget -= 1
                            time.sleep(min(30.0, pace_sec * 6.0))
                            if not stepped_to_low:
                                stepped_to_low = True
                                ok_st, new_pill = driver.ensure_flow_settings(
                                    desired_model=current_model,
                                    desired_outputs=desired_outputs,
                                    desired_thinking="Low",
                                    desired_aspect_ratio=desired_aspect_ratio,
                                )
                                if ok_st:
                                    active_model = new_pill
                                    continue
                            if effective_fallback and current_model.lower() != effective_fallback.lower():
                                ok_st, new_pill = driver.ensure_flow_settings(
                                    desired_model=effective_fallback,
                                    desired_outputs=desired_outputs,
                                    desired_aspect_ratio=desired_aspect_ratio,
                                )
                                if ok_st:
                                    current_model = effective_fallback
                                    active_model = new_pill
                                    continue
                        usage_limited.append(snum)
                        shot = driver.save_diagnostic(f"scene_{snum:02d}_usage_limit")
                        escalated.append({"scene": snum, "reason": f"USAGE_LIMIT: {detail}", "screenshot": shot})
                        per_scene.append({"scene": snum, "status": "usage_limit", "reason": detail})
                        scene_done = True
                        break

                    retry_idx += 1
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
    desired_aspect_ratio = str(flow_cfg.get("aspectRatio") or "16:9").strip()
    desired_thinking = str(flow_cfg.get("thinking") or "").strip() or None
    effective_fallback = fallback_model or str(flow_cfg.get("fallbackModel") or "").strip() or None
    ip_safe_aliases = dict(flow_cfg.get("ipSafeAliases") or {})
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
            desired_thinking=desired_thinking,
            desired_aspect_ratio=desired_aspect_ratio,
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

            cur_prompt = prompt_text
            cur_prompt_hash = edit_prompt_hash
            ip_sanitized_once = False
            applied_aliases: list[str] = []
            retry_idx = 0
            stepdown_budget = 2

            while retry_idx <= max_retries:
                attempt_num = next_attempt_number(project_dir, ep_id, scene_num)
                driver.clear_existing_attachments()
                # Attach uploaded PNG first (searching current production project / All projects)
                ok_att, att_msg = driver.attach_references(
                    att_manifest,
                    library_project_hint=lib_title,
                )
                if not ok_att and prod_title:
                    # Clear partial chips before fallback attach with production project scope
                    driver.clear_existing_attachments()
                    ok_att, att_msg = driver.attach_references(att_manifest, library_project_hint=prod_title)
                if not ok_att:
                    shot = driver.save_diagnostic(f"edit_s{scene_num:02d}_attach_err")
                    escalated.append({"scene": scene_num, "reason": att_msg, "screenshot": shot})
                    break

                before_srcs = get_grid_image_srcs(page)
                before_failed_fps = {fp for fp, _ in _snapshot_failed_cards(page, max_y=driver._composer_top_y())}
                ok_sub, sub_msg = driver.submit_prompt(cur_prompt)
                if not ok_sub:
                    shot = driver.save_diagnostic(f"edit_s{scene_num:02d}_submit_err")
                    escalated.append({"scene": scene_num, "reason": sub_msg, "screenshot": shot})
                    break

                outcome, detail = driver.wait_for_generation(
                    before_srcs,
                    timeout_s=timeout_s,
                    before_failed_fps=before_failed_fps,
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
                        alias_note = f" [ip_sanitized: {', '.join(applied_aliases)}]" if applied_aliases else ""
                        append_attempt(
                            project_dir,
                            ep_id,
                            scene=scene_num,
                            attempt=attempt_num,
                            action="flow_local_edit",
                            resolution=resolution,
                            attachments=att_names,
                            prompt_hash=cur_prompt_hash,
                            outcome="downloaded",
                            kept_as_best=True,
                            archived_path=archived_rel,
                            trigger=trigger if retry_idx == 0 else "ip_retry",
                            notes=f"flow_generate.py --edit {dl_msg} (model={active_model}){alias_note}",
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
                    prompt_hash=cur_prompt_hash,
                    outcome=logged_outcome,
                    defect_codes=[defect_code],
                    trigger=trigger if retry_idx == 0 else "ip_retry",
                    notes=f"{detail} (model={active_model})",
                )
                if outcome == "ip_blocked" and not ip_sanitized_once and ip_safe_aliases:
                    sanitized_p, applied = _sanitize_prompt_for_ip(cur_prompt, ip_safe_aliases)
                    if applied and sanitized_p != cur_prompt:
                        ip_sanitized_once = True
                        cur_prompt = sanitized_p
                        cur_prompt_hash = hashlib.sha256(cur_prompt.encode("utf-8")).hexdigest()[:16]
                        applied_aliases = applied
                        retry_idx += 1
                        time.sleep(pace_sec)
                        continue
                if outcome == "usage_limit" and stepdown_budget > 0:
                    stepdown_budget -= 1
                    time.sleep(min(30.0, pace_sec * 6.0))
                    if not stepped_to_low:
                        stepped_to_low = True
                        ok_st, new_pill = driver.ensure_flow_settings(
                            desired_model=current_model,
                            desired_outputs=desired_outputs,
                            desired_thinking="Low",
                            desired_aspect_ratio=desired_aspect_ratio,
                        )
                        if ok_st:
                            active_model = new_pill
                            continue
                    if effective_fallback and current_model.lower() != effective_fallback.lower():
                        ok_st, new_pill = driver.ensure_flow_settings(
                            desired_model=effective_fallback,
                            desired_outputs=desired_outputs,
                            desired_aspect_ratio=desired_aspect_ratio,
                        )
                        if ok_st:
                            current_model = effective_fallback
                            active_model = new_pill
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
