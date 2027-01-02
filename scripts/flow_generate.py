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
)

IP_BLOCK_RE = re.compile(
    r"(couldn['’]t generate|violat|policy|safety|guideline|unable to create|blocked|try a different prompt)",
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
        # Remove any leftover attachment chips inside the prompt composer
        chips = self.page.locator("button[aria-label*='Remove' i], button[aria-label*='Delete' i]")
        for i in range(min(chips.count(), 6)):
            try:
                btn = chips.nth(0)
                if btn.is_visible():
                    box = btn.bounding_box()
                    if box and box["y"] > 450:
                        btn.click()
                        time.sleep(0.25)
            except Exception:
                break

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
            cur_txt = (scope_btn.inner_text() or "").strip()
            if target_project_hint and target_project_hint.lower() in cur_txt.lower():
                return True
            scope_btn.click()
            time.sleep(0.5)
            # Only scan popup menu/listbox items (fast, <0.5s)
            opts = self.page.locator("[role='menuitem'], [role='option']")
            n = opts.count()
            for needle in [target_project_hint, "00-LIB", "All projects", "All"]:
                if not needle:
                    continue
                for i in range(n):
                    o = opts.nth(i)
                    try:
                        if not o.is_visible():
                            continue
                        otxt = (o.inner_text() or "").strip()
                        if needle.lower() in otxt.lower():
                            o.click()
                            time.sleep(0.6)
                            return True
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
                    # Retry once after switching scope (handles state_plates or fallback to All)
                    switched = self._switch_picker_project("All" if role != "state_plate" else library_project_hint)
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

    def wait_for_generation(self, before_srcs: set[str], timeout_s: float) -> tuple[str, str]:
        """Polls Flow grid for a newly rendered HTTPS image or an IP/UI error card."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                cur_srcs = get_grid_image_srcs(self.page)
                new_https = [s for s in (cur_srcs - before_srcs) if s.startswith(("http://", "https://"))]
                if new_https:
                    time.sleep(1.5)
                    return "downloaded", new_https[0]

                # Check for IP/policy block toast or card text
                alerts = self.page.locator("[role='alert'], [data-status='error'], .error")
                for i in range(alerts.count()):
                    txt = (alerts.nth(i).inner_text() or "").strip()
                    if txt and IP_BLOCK_RE.search(txt):
                        return "ip_blocked", txt[:180]
            except Exception:
                pass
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

    results_path = project_dir / "episodes" / ep_id / "_qa" / "generation_results.json"
    diag_dir = project_dir / "episodes" / ep_id / "_qa" / "_flow_diag"

    if dry_run or not targets:
        summary = {
            "schemaVersion": 1,
            "episode": ep_id,
            "dryRun": dry_run,
            "productionProjectUrl": prod_url,
            "selectedScenes": [int(t["scene"]) for t in targets],
            "downloaded": [],
            "ipBlocked": [],
            "escalated": [],
            "results": [],
        }
        results_path.parent.mkdir(parents=True, exist_ok=True)
        results_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return summary

    sync_playwright = ensure_playwright_installed()
    downloaded: list[int] = []
    ip_blocked: list[int] = []
    escalated: list[dict[str, Any]] = []
    per_scene: list[dict[str, Any]] = []

    with sync_playwright() as p:
        ctx = launch_context(p, profile_dir, headless=headless, channel=channel)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            driver = FlowPageDriver(page, ctx, diag_dir=diag_dir, pace_sec=pace_sec)
            page.goto(prod_url, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector("header, [role='banner']", timeout=25000)
            except Exception:
                pass
            time.sleep(2.5)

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
                    "selectedScenes": [int(t["scene"]) for t in targets],
                    "downloaded": [],
                    "ipBlocked": [],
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

                # Complex two-stage composites escalate cleanly unless handled explicitly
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
                    healthy, reason = driver.check_page_health()
                    if not healthy:
                        shot = driver.save_diagnostic(f"scene_{snum:02d}_blocked")
                        escalated.append({"scene": snum, "reason": reason, "screenshot": shot})
                        per_scene.append({"scene": snum, "status": "escalated", "reason": reason})
                        scene_done = True
                        break

                    driver.clear_existing_attachments()
                    cfg_doc = json.loads((project_dir / "story_config.json").read_text(encoding="utf-8-sig")) if (project_dir / "story_config.json").exists() else {}
                    lib_title = str((((cfg_doc.get("flowWorkspace") or {}).get("libraryProject") or {}).get("title")) or "00-LIB")
                    ok_att, att_msg = driver.attach_references(item.get("attachmentManifest") or [], library_project_hint=lib_title)
                    if not ok_att:
                        shot = driver.save_diagnostic(f"scene_{snum:02d}_attach_err")
                        escalated.append({"scene": snum, "reason": att_msg, "screenshot": shot})
                        per_scene.append({"scene": snum, "status": "escalated", "reason": att_msg})
                        scene_done = True
                        break

                    before_srcs = get_grid_image_srcs(page)
                    ok_sub, sub_msg = driver.submit_prompt(str(item.get("prompt") or ""))
                    if not ok_sub:
                        shot = driver.save_diagnostic(f"scene_{snum:02d}_submit_err")
                        escalated.append({"scene": snum, "reason": sub_msg, "screenshot": shot})
                        per_scene.append({"scene": snum, "status": "escalated", "reason": sub_msg})
                        scene_done = True
                        break

                    outcome, detail = driver.wait_for_generation(before_srcs, timeout_s=timeout_s)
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
                                notes=f"flow_generate.py {dl_msg}",
                            )
                            downloaded.append(snum)
                            per_scene.append({"scene": snum, "status": "downloaded", "outputPath": str(dest), "attempt": attempt_num})
                            scene_done = True
                            break
                        outcome, detail = "ui_error", dl_msg

                    # Log failed attempt (ip_blocked or ui_error)
                    append_attempt(
                        project_dir,
                        ep_id,
                        scene=snum,
                        attempt=attempt_num,
                        action="generate",
                        resolution=res,
                        attachments=att_names,
                        prompt_hash=prompt_hash,
                        outcome=outcome,
                        defect_codes=["IP_BLOCK"] if outcome == "ip_blocked" else ["UI_ERROR"],
                        trigger=trigger if retry_idx == 0 else "ip_retry",
                        notes=detail,
                    )
                    if outcome == "ip_blocked":
                        # Do not blindly loop IP blocks — record & escalate for routing decision
                        ip_blocked.append(snum)
                        shot = driver.save_diagnostic(f"scene_{snum:02d}_ip_block")
                        escalated.append({"scene": snum, "reason": f"IP_BLOCK: {detail}", "screenshot": shot})
                        per_scene.append({"scene": snum, "status": "ip_blocked", "reason": detail})
                        scene_done = True
                        break

                    time.sleep(pace_sec)

                if not scene_done:
                    shot = driver.save_diagnostic(f"scene_{snum:02d}_retries_exhausted")
                    escalated.append({"scene": snum, "reason": "RETRIES_EXHAUSTED", "screenshot": shot})
                    per_scene.append({"scene": snum, "status": "escalated", "reason": "RETRIES_EXHAUSTED"})

                time.sleep(pace_sec)
        finally:
            ctx.close()

    summary = {
        "schemaVersion": 1,
        "episode": ep_id,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dryRun": False,
        "productionProjectUrl": prod_url,
        "selectedScenes": [int(t["scene"]) for t in targets],
        "downloaded": downloaded,
        "ipBlocked": ip_blocked,
        "escalated": escalated,
        "results": per_scene,
    }
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Deterministic Playwright batch generator for Google Flow (0 LLM tokens)")
    parser.add_argument("project_dir", help="Project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep03")
    parser.add_argument("--scenes", default=None, help="Comma-separated scene numbers (e.g. 7,13,15)")
    parser.add_argument("--missing", action="store_true", help="Only generate scenes whose output image does not exist yet")
    parser.add_argument("--pilot", action="store_true", help="Generate 3 representative pilot scenes")
    parser.add_argument("--dry-run", action="store_true", help="Write plan to generation_results.json without launching Chrome")
    parser.add_argument("--headed", action="store_true", help="Show Chrome window instead of headless mode")
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR))
    parser.add_argument("--channel", default=None)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--pace-sec", type=float, default=2.5)
    parser.add_argument("--trigger", default="initial")
    args = parser.parse_args()

    res = run_batch(
        Path(args.project_dir).resolve(),
        args.episode,
        scenes_arg=args.scenes,
        missing_only=args.missing,
        pilot=args.pilot,
        dry_run=args.dry_run,
        headless=not args.headed,
        profile_dir=Path(args.profile_dir).expanduser().resolve(),
        channel=args.channel,
        max_retries=args.max_retries,
        timeout_s=args.timeout,
        pace_sec=args.pace_sec,
        trigger=args.trigger,
    )
    print(
        f"[FLOW-GEN] {args.episode}: selected={len(res['selectedScenes'])} "
        f"downloaded={len(res['downloaded'])} ip_blocked={len(res['ipBlocked'])} "
        f"escalated={len(res['escalated'])} dry_run={res['dryRun']}"
    )
    sys.exit(0 if not res.get("fatalError") else 2)


if __name__ == "__main__":
    main()
