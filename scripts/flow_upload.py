"""
Google Flow Story Studio — Portable Headless Image Uploader (`flow_upload.py`)

Uploads local images (3D blockouts, character/prop anchors, custom references)
directly into a Google Flow project (`00-LIB` or `S<NN>`) using the machine's
installed Google Chrome + a dedicated persistent profile (`~/.google-flow-story-studio/chrome-profile`).

Why this exists:
    Built-in sandboxed agent browsers block file uploads on `flow.google.com`.
    This script runs locally with Playwright + Chrome, completely headless after
    a single one-time `--login` per machine (zero approval popups, zero OS file
    dialogs, 100% portable across machines).

Usage:
    # One-time setup on a new machine (opens visible Chrome to sign in once):
    python flow_upload.py --login

    # Upload one or more images headlessly to a Flow project URL:
    python flow_upload.py https://flow.google.com/project/<id> img1.png img2.png

    # Or resolve the Flow URL automatically from a story project's story_config.json:
    python flow_upload.py --project-dir "season_01" --target library img1.png
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Re-exec inside the plugin's bundled .venv if available
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _venv_bootstrap import ensure_plugin_venv  # noqa: E402

ensure_plugin_venv()


DEFAULT_FLOW_HOME = "https://flow.google.com/"
DEFAULT_PROFILE_DIR = Path(
    os.environ.get(
        "FLOW_STUDIO_CHROME_PROFILE",
        str(Path.home() / ".google-flow-story-studio" / "chrome-profile"),
    )
)

# Language-independent regex for upload menu items (EN, HU, DE, ES, FR, IT, PT, JA, KO, ZH)
UPLOAD_MENU_RE = re.compile(
    r"(upload|feltölt|hochladen|subir|téléverser|importer|carica|carregar|アップロード|업로드|上传|上傳)",
    re.IGNORECASE,
)


def ensure_playwright_installed() -> Any:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore

        return sync_playwright
    except ImportError:
        print("[FLOW-UPLOAD] Installing 'playwright' into current Python environment...", file=sys.stderr)
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "playwright"])
        from playwright.sync_api import sync_playwright  # type: ignore

        return sync_playwright


def resolve_project_url(url: str | None, project_dir: str | None, target: str) -> str:
    if url:
        return url.strip()
    if not project_dir:
        raise ValueError("Provide either a Flow project URL or --project-dir.")
    cfg_path = Path(project_dir).resolve() / "story_config.json"
    if not cfg_path.exists():
        raise FileNotFoundError(f"story_config.json not found at: {cfg_path}")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    ws = cfg.get("flowWorkspace") or {}
    key = "libraryProject" if target == "library" else "productionProject"
    proj = ws.get(key) or {}
    resolved = str(proj.get("url") or "").strip()
    if not resolved and target == "library":
        resolved = str(cfg.get("flowProjectUrl") or "").strip()
    if not resolved:
        raise ValueError(f"No Flow URL found for target='{target}' in {cfg_path}")
    return resolved


def launch_context(playwright: Any, profile_dir: Path, headless: bool, channel: str | None) -> Any:
    profile_dir.mkdir(parents=True, exist_ok=True)
    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "viewport": {"width": 1440, "height": 900},
        "ignore_default_args": ["--enable-automation"],
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
        ],
    }

    channels_to_try = [channel] if channel else ["chrome", "msedge", None]
    last_err: Exception | None = None
    profile_locked = False
    for ch in channels_to_try:
        try:
            kwargs = dict(launch_kwargs)
            if ch:
                kwargs["channel"] = ch
            return playwright.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:
            err_s = str(exc)
            if (
                "Target page, context or browser has been closed" in err_s
                or "ProcessSingleton" in err_s
                or "profile is already in use" in err_s.lower()
            ):
                profile_locked = True
            last_err = exc
            continue
    if profile_locked:
        raise RuntimeError(
            f"Chrome persistent profile '{profile_dir}' is currently in use by another running Chrome window. "
            "Close the Chrome window using that profile and retry (or pass a different --profile-dir)."
        )
    raise RuntimeError(
        f"Failed to launch Chrome/Edge/Chromium persistent context: {last_err}"
    )


def is_signed_in_url(current_url: str) -> bool:
    u = current_url.lower()
    if "accounts.google.com" in u or "servicelogin" in u:
        return False
    return "flow.google.com" in u or "labs.google" in u


def cmd_login(profile_dir: Path, url: str, channel: str | None) -> int:
    sync_playwright = ensure_playwright_installed()
    print(f"[FLOW-UPLOAD] Profile directory: {profile_dir}")
    print(f"[FLOW-UPLOAD] Opening Chrome to {url} ...")
    print("[FLOW-UPLOAD] Sign in to your Google account in the browser window, wait until Google Flow loads, then close the window.")

    with sync_playwright() as p:
        ctx = launch_context(p, profile_dir, headless=False, channel=channel)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)

        announced = False
        closed = False

        def on_close() -> None:
            nonlocal closed
            closed = True

        ctx.on("close", lambda _c: on_close())
        page.on("close", lambda _p: on_close())

        try:
            while not closed and len(ctx.pages) > 0:
                if not announced:
                    try:
                        cur = page.url
                        if is_signed_in_url(cur):
                            if page.locator("header, [role='banner']").count() > 0:
                                print(
                                    "[FLOW-UPLOAD] Signed in to Google Flow! You can close the Chrome window now.",
                                    flush=True,
                                )
                                announced = True
                    except Exception:
                        pass
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    print("[FLOW-UPLOAD] Login profile saved.", flush=True)
    return 0


def get_grid_image_srcs(page: Any) -> set[str]:
    srcs = page.evaluate(
        """() => {
            const imgs = Array.from(document.querySelectorAll('img'));
            return imgs
                .filter(img => {
                    const r = img.getBoundingClientRect();
                    return r.width >= 48 && r.height >= 48 && (img.src || '').length > 0;
                })
                .map(img => img.src);
        }"""
    )
    return set(srcs or [])


def find_add_media_button(page: Any) -> Any:
    """Language-independent locator for the top banner '+' Add Media menu button in Google Flow."""
    # 1. Exact match: visible button with Material icon text 'add' AND aria-haspopup="menu"
    #    (unique across all UI languages; distinguishes from 'more_vert' menus and sidebar 'add' buttons)
    all_btns = page.locator("button[aria-haspopup='menu']")
    for i in range(all_btns.count()):
        btn = all_btns.nth(i)
        try:
            if not btn.is_visible():
                continue
            txt = (btn.inner_text() or "").strip().lower()
            if txt == "add" or "add" in txt.split():
                return btn
        except Exception:
            continue

    # 2. Fallback: any visible button in header/banner with Material icon text 'add' (y < 80)
    banner_btns = page.locator("header button, [role='banner'] button")
    for i in range(banner_btns.count()):
        btn = banner_btns.nth(i)
        try:
            if not btn.is_visible():
                continue
            txt = (btn.inner_text() or "").strip().lower()
            if txt == "add" or "add" in txt.split():
                return btn
        except Exception:
            continue

    return None


def find_upload_menuitem(page: Any) -> Any:
    """Language-independent locator for the Upload menuitem inside the '+' menu."""
    items = page.locator("[role='menuitem']")
    items.first.wait_for(state="visible", timeout=10000)
    n = items.count()
    for i in range(n):
        item = items.nth(i)
        try:
            txt = (item.inner_text() or "").strip()
            if UPLOAD_MENU_RE.search(txt):
                return item
        except Exception:
            continue
    # Fallback: in Google Flow's '+' menu, item 0 is always Upload
    return items.first


def trigger_upload_and_set_files(page: Any, file_paths: list[str]) -> str:
    """Opens Google Flow's Upload action and attaches files via filechooser or injected <input type='file'>."""
    add_btn = find_add_media_button(page)
    if add_btn is None:
        raise RuntimeError(
            "Could not locate Google Flow's top '+' Add Media button. "
            "Run with --headed --screenshot debug.png to inspect the page."
        )

    add_btn.click()
    upload_item = find_upload_menuitem(page)

    # Primary path: intercept native file chooser (suppresses OS dialog)
    try:
        with page.expect_file_chooser(timeout=8000) as fc_info:
            upload_item.click()
        fc_info.value.set_files(file_paths)
        return "file_chooser"
    except Exception:
        # Fallback: Google Flow dynamically appends <input type="file"> under <body>
        file_inputs = page.locator("input[type='file']")
        file_inputs.first.wait_for(state="attached", timeout=8000)
        file_inputs.last.set_input_files(file_paths)
        return "input_set_files"


def wait_for_uploads(
    page: Any,
    before_srcs: set[str],
    expected_new: int,
    upload_responses: list[dict[str, Any]],
    timeout_s: float,
) -> dict[str, Any]:
    """Detects newly appeared uploaded image URLs (works even on virtualized grids)."""
    deadline = time.time() + timeout_s
    seen_new_https: set[str] = set()
    seen_new_any: set[str] = set()

    while time.time() < deadline:
        try:
            cur_srcs = get_grid_image_srcs(page)
            diff = cur_srcs - before_srcs
            seen_new_any |= diff
            seen_new_https |= {s for s in diff if s.startswith("http://") or s.startswith("https://")}
        except Exception:
            pass

        if len(seen_new_https) >= expected_new:
            # Short settle wait for backend indexing
            time.sleep(2.0)
            return {
                "before_images": len(before_srcs),
                "new_images_detected": len(seen_new_https),
                "upload_http_hits": len(upload_responses),
                "completed": True,
            }
        time.sleep(0.6)

    detected = max(len(seen_new_https), len(seen_new_any))
    ok_http_hits = [
        r for r in upload_responses
        if isinstance(r, dict) and 200 <= int(r.get("status", 0) or 0) < 300
    ]
    return {
        "before_images": len(before_srcs),
        "new_images_detected": detected,
        "upload_http_hits": len(ok_http_hits),
        "completed": detected >= expected_new or len(ok_http_hits) >= expected_new,
    }


def cmd_check_auth(profile_dir: Path, url: str, headless: bool, channel: str | None) -> int:
    sync_playwright = ensure_playwright_installed()
    with sync_playwright() as p:
        ctx = launch_context(p, profile_dir, headless=headless, channel=channel)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            time.sleep(4.0)
            cur = page.url
            if not is_signed_in_url(cur):
                print(f"[FLOW-UPLOAD-AUTH] NOT signed in (redirected to {cur}). Run: python flow_upload.py --login", file=sys.stderr)
                return 2
            print(f"[FLOW-UPLOAD-AUTH] OK (signed in at {cur})")
            return 0
        finally:
            ctx.close()


def cmd_upload(
    profile_dir: Path,
    project_url: str,
    files: list[Path],
    headless: bool,
    channel: str | None,
    timeout_s: float,
    screenshot_path: Path | None,
    as_json: bool,
) -> int:
    sync_playwright = ensure_playwright_installed()
    resolved_files: list[str] = []
    for f in files:
        rf = f.resolve()
        if not rf.exists() or not rf.is_file():
            raise FileNotFoundError(f"Upload file not found: {rf}")
        resolved_files.append(str(rf))

    upload_responses: list[dict[str, Any]] = []

    with sync_playwright() as p:
        ctx = launch_context(p, profile_dir, headless=headless, channel=channel)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def on_response(resp: Any) -> None:
                try:
                    req = resp.request
                    if req.method in ("POST", "PUT") and any(
                        tok in resp.url.lower() for tok in ("upload", "media", "asset", "image", "storage")
                    ):
                        upload_responses.append({"status": resp.status, "url": resp.url[:140]})
                except Exception:
                    pass

            page.on("response", on_response)

            page.goto(project_url, wait_until="domcontentloaded", timeout=60000)
            # Wait for Flow SPA hydration
            try:
                page.wait_for_selector("header, [role='banner']", timeout=25000)
            except Exception:
                pass
            time.sleep(2.5)

            if not is_signed_in_url(page.url):
                msg = (
                    f"Not signed in to Google Flow (redirected to {page.url}). "
                    "Run once to sign in: python flow_upload.py --login"
                )
                if as_json:
                    print(json.dumps({"ok": False, "error": "AUTH_REQUIRED", "message": msg}))
                else:
                    print(f"[FLOW-UPLOAD-ERR] {msg}", file=sys.stderr)
                return 2

            before_srcs = get_grid_image_srcs(page)
            method = trigger_upload_and_set_files(page, resolved_files)
            wait_res = wait_for_uploads(page, before_srcs, len(resolved_files), upload_responses, timeout_s=timeout_s)

            if screenshot_path:
                screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(screenshot_path), full_page=False)

            result = {
                "ok": bool(wait_res["completed"]),
                "project_url": page.url,
                "method": method,
                "headless": headless,
                "files": resolved_files,
                **wait_res,
            }
            if screenshot_path:
                result["screenshot"] = str(screenshot_path.resolve())

            if as_json:
                print(json.dumps(result, indent=2))
            else:
                tag = "FLOW-UPLOAD-OK" if result["ok"] else "FLOW-UPLOAD-WARN"
                print(
                    f"[{tag}] uploaded={len(resolved_files)} method={method} "
                    f"new_grid_images={wait_res['new_images_detected']} "
                    f"http_uploads={wait_res['upload_http_hits']}"
                )
            return 0 if result["ok"] else 1
        finally:
            ctx.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Portable headless Google Flow image uploader using local Chrome + persistent profile."
    )
    parser.add_argument("args", nargs="*", help="[project_url] <file1> [file2 ...] (omit project_url if using --project-dir)")
    parser.add_argument("--login", action="store_true", help="Open visible Chrome once to sign into Google Flow.")
    parser.add_argument("--check-auth", action="store_true", help="Verify saved profile is signed into Google Flow.")
    parser.add_argument("--project-dir", help="Story project directory containing story_config.json.")
    parser.add_argument("--target", choices=["library", "production"], default="library", help="Which Flow project from story_config.json to target (default: library / 00-LIB).")
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR), help="Persistent Chrome profile directory.")
    parser.add_argument("--channel", default=None, help="Playwright browser channel (default: auto chrome -> msedge -> chromium).")
    parser.add_argument("--headed", action="store_true", help="Run with a visible Chrome window instead of headless.")
    parser.add_argument("--timeout", type=float, default=45.0, help="Seconds to wait for upload thumbnails to appear (default: 45).")
    parser.add_argument("--screenshot", help="Optional path to save a post-upload verification screenshot.")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    parsed = parser.parse_args()

    profile_dir = Path(parsed.profile_dir).expanduser().resolve()

    if parsed.login:
        url = parsed.args[0] if parsed.args else (
            resolve_project_url(None, parsed.project_dir, parsed.target) if parsed.project_dir else DEFAULT_FLOW_HOME
        )
        raise SystemExit(cmd_login(profile_dir, url, parsed.channel))

    if parsed.check_auth:
        url = parsed.args[0] if parsed.args else (
            resolve_project_url(None, parsed.project_dir, parsed.target) if parsed.project_dir else DEFAULT_FLOW_HOME
        )
        raise SystemExit(cmd_check_auth(profile_dir, url, headless=not parsed.headed, channel=parsed.channel))

    # Parse positional args: either [url, file1, ...] or [file1, ...] with --project-dir
    pos = list(parsed.args)
    url: str | None = None
    if pos and pos[0].startswith(("http://", "https://")):
        url = pos.pop(0)
    project_url = resolve_project_url(url, parsed.project_dir, parsed.target)
    if not pos:
        parser.error("Provide at least one image file to upload.")

    files = [Path(p) for p in pos]
    shot = Path(parsed.screenshot) if parsed.screenshot else None
    rc = cmd_upload(
        profile_dir=profile_dir,
        project_url=project_url,
        files=files,
        headless=not parsed.headed,
        channel=parsed.channel,
        timeout_s=parsed.timeout,
        screenshot_path=shot,
        as_json=parsed.json,
    )
    raise SystemExit(rc)


if __name__ == "__main__":
    main()
