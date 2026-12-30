"""
Google Flow Story Studio — Token Efficiency, Retry & Quality Scorecard Engine (v6)

Combines:
  1. Antigravity `transcript.jsonl` exact per-turn token logs (uncached input, cache read,
     output, model, idle gaps, USER_INPUT turns, and recursive subagent tree).
  2. Sidecar `<project_dir>/telemetry/sessions.jsonl` conversation-to-scope links.
  3. `episodes/<epXX>/generation_log.jsonl` (Flow retries, IP blocks, UI errors, HITL triggers,
     escaped defects, two-stage composites).
  4. `episodes/<epXX>/gate_history.jsonl` + `gate_status.json` (gate first-pass rate and
     bounded post-generation rework windows).

Rolls up cleanly across `episode` -> `season` -> `story` scopes and flags calibrated bottlenecks.

Usage:
    python telemetry_report.py link-session <project_dir> --artifact-dir <path> --episode ep01 --phase produce
    python telemetry_report.py discover-sessions <project_dir> [--since YYYY-MM-DD]
    python telemetry_report.py report <target_dir> --scope episode --episode ep01 [--write]
    python telemetry_report.py report <project_dir> --scope season [--write]
    python telemetry_report.py report <story_dir> --scope story [--write]
    python telemetry_report.py bottlenecks <target_dir> --scope season
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import quote

# Import sibling flow_telemetry helpers cleanly
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import flow_telemetry  # noqa: E402

VALID_PHASES = (
    "init",
    "script",
    "images",
    "qc",
    "audio",
    "export",
    "rework",
    "produce",
    "other",
)

POST_GEN_GATES = frozenset({"images_precheck", "visual_qc", "audio_qa", "audio_review", "video_qa"})
KNOWN_SUBAGENT_ROLES = {
    "browser": "browser",
    "story-critic": "story-critic",
    "continuity-inspector": "continuity-inspector",
    "story-alignment-reviewer": "story-alignment-reviewer",
    "media-qa-reviewer": "media-qa-reviewer",
}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
CONVID_JSON_RE = re.compile(
    r'"conversationId"\s*:\s*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"',
    re.IGNORECASE,
)
EP_RE = re.compile(r"\b(ep\d{2})\b", re.IGNORECASE)
SKIP_DIR_NAMES = frozenset({"_trash", ".venv", ".git", "node_modules", ".models", "__pycache__"})


def default_brain_dir() -> Path:
    env = os.environ.get("ANTIGRAVITY_BRAIN_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / ".gemini" / "antigravity" / "brain"


def default_pricing_path() -> Path:
    return _SCRIPTS_DIR.parent / "templates" / "model_pricing.json"


def sessions_path(project_dir: Path) -> Path:
    return project_dir / "telemetry" / "sessions.jsonl"


def _load_json_optional(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _parse_iso_ts(ts: str | None) -> float | None:
    if not ts:
        return None
    s = str(ts).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _unwrap_arg(val):
    """Unwrap JSON-stringified tool_call argument values (e.g. '\"browser\"' -> 'browser')."""
    if not isinstance(val, str):
        return val
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] in "[{" and s[-1] in "]}")):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return val
    return val


def _extract_first_system_prompt(transcript_file: Path) -> str:
    if not transcript_file.exists():
        return ""
    try:
        with transcript_file.open("r", encoding="utf-8-sig", errors="replace") as f:
            for _ in range(5):
                line = f.readline()
                if not line:
                    break
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("type") in ("SYSTEM_MESSAGE", "USER_INPUT") and rec.get("content"):
                    return str(rec["content"])
    except OSError:
        return ""
    return ""


def _classify_role(type_name: str | None, is_root: bool) -> str:
    if is_root:
        return "main"
    tn = (type_name or "").strip().lower()
    if tn in KNOWN_SUBAGENT_ROLES:
        return KNOWN_SUBAGENT_ROLES[tn]
    return "other_subagent"


def parse_transcript_tree(
    brain_dir: Path,
    root_conversation_id: str,
    *,
    role_override: str | None = None,
    visited: set[str] | None = None,
) -> dict:
    """
    Parse a conversation's transcript.jsonl and recursively traverse all spawned
    invoke_subagent children (with cycle protection and deduplication).
    """
    if visited is None:
        visited = set()

    cid = root_conversation_id.strip().lower()
    if cid in visited:
        return {
            "conversationId": cid,
            "duplicateSkip": True,
            "nodes": [],
            "missingSubagentTranscripts": [],
        }
    visited.add(cid)

    tf = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not tf.exists():
        return {
            "conversationId": cid,
            "missing": True,
            "nodes": [],
            "missingSubagentTranscripts": [cid],
        }

    is_root = role_override is None
    role = role_override or "main"

    turns: list[dict] = []
    user_inputs = 0
    prev_ts: float | None = None
    first_ts: float | None = None
    last_ts: float | None = None
    cache_miss_spikes = 0
    first_prompt = ""

    # Track pending invoke_subagent calls from the latest PLANNER_RESPONSE
    pending_calls: list[dict] = []
    spawned_children: list[tuple[str, dict]] = []  # (child_cid, call_meta)
    seen_child_ids: set[str] = set()

    def _flush_pending(child_ids_batch: list[str]) -> None:
        nonlocal pending_calls
        if not child_ids_batch:
            return
        unmatched_calls = list(pending_calls)
        unmatched_ids: list[str] = []

        # Pass 1: Match by child transcript line-0 Prompt substring (robust for parallel spawns)
        for ch_id in child_ids_batch:
            ch_tf = brain_dir / ch_id / ".system_generated" / "logs" / "transcript.jsonl"
            ch_prompt = _extract_first_system_prompt(ch_tf)
            matched_idx = None
            if ch_prompt and unmatched_calls:
                norm_ch = " ".join(ch_prompt.split())
                for idx, call in enumerate(unmatched_calls):
                    call_prompt = " ".join(str(call.get("prompt") or "").split())
                    probe = call_prompt[:120]
                    if probe and probe in norm_ch:
                        matched_idx = idx
                        break
            if matched_idx is not None:
                call = unmatched_calls.pop(matched_idx)
                spawned_children.append((ch_id, call))
            else:
                unmatched_ids.append(ch_id)

        # Pass 2: Positional fallback for any remaining IDs
        for ch_id in unmatched_ids:
            call = unmatched_calls.pop(0) if unmatched_calls else {"typeName": "", "roleLabel": "", "model": "", "prompt": ""}
            spawned_children.append((ch_id, call))

    batch_child_ids: list[str] = []

    for raw_line in tf.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue

        rtype = rec.get("type")
        ts = _parse_iso_ts(rec.get("created_at"))
        if ts is not None:
            if first_ts is None:
                first_ts = ts
            last_ts = ts

        if not first_prompt and rtype in ("SYSTEM_MESSAGE", "USER_INPUT") and rec.get("content"):
            first_prompt = str(rec["content"])

        if rtype == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
            user_inputs += 1
            if batch_child_ids:
                _flush_pending(batch_child_ids)
                batch_child_ids = []
            pending_calls = []

        if rtype == "PLANNER_RESPONSE" and "input_tokens" in rec:
            if batch_child_ids:
                _flush_pending(batch_child_ids)
                batch_child_ids = []
            pending_calls = []

            in_tok = int(rec.get("input_tokens") or 0)
            cache_tok = int(rec.get("cache_read_tokens") or 0)
            out_tok = int(rec.get("output_tokens") or 0)
            prompt_tot = in_tok + cache_tok
            hit_rate = (cache_tok / prompt_tot) if prompt_tot > 0 else 0.0
            idle_gap = (ts - prev_ts) if (ts is not None and prev_ts is not None) else 0.0
            if idle_gap > 300.0 and hit_rate < 0.5 and prompt_tot > 0:
                cache_miss_spikes += 1
            if ts is not None:
                prev_ts = ts

            turns.append({
                "step": rec.get("step_index"),
                "ts": ts,
                "created_at": rec.get("created_at"),
                "model": str(rec.get("model") or "unknown"),
                "input_uncached": in_tok,
                "cache_read": cache_tok,
                "output": out_tok,
                "prompt_total": prompt_tot,
                "idle_gap_s": round(idle_gap, 1),
            })

            for tc in rec.get("tool_calls") or []:
                if tc.get("name") == "invoke_subagent":
                    raw_args = tc.get("args") or {}
                    pending_calls.append({
                        "typeName": str(_unwrap_arg(raw_args.get("TypeName")) or ""),
                        "roleLabel": str(_unwrap_arg(raw_args.get("Role")) or ""),
                        "model": str(_unwrap_arg(raw_args.get("Model")) or ""),
                        "prompt": str(_unwrap_arg(raw_args.get("Prompt")) or ""),
                    })

        elif rtype == "GENERIC":
            content = str(rec.get("content") or "")
            if "Created the following subagent" in content:
                for m in CONVID_JSON_RE.findall(content):
                    ch_id = m.lower()
                    if ch_id != cid and ch_id not in seen_child_ids:
                        seen_child_ids.add(ch_id)
                        batch_child_ids.append(ch_id)

    if batch_child_ids:
        _flush_pending(batch_child_ids)

    in_sum = sum(t["input_uncached"] for t in turns)
    cache_sum = sum(t["cache_read"] for t in turns)
    out_sum = sum(t["output"] for t in turns)
    prompt_sum = in_sum + cache_sum

    node = {
        "conversationId": cid,
        "role": role,
        "isRoot": is_root,
        "turnsCount": len(turns),
        "userInputs": user_inputs,
        "userTurnsFollowup": max(0, user_inputs - 1) if is_root else 0,
        "inputUncached": in_sum,
        "cacheRead": cache_sum,
        "output": out_sum,
        "promptTotal": prompt_sum,
        "cacheHitRate": round((cache_sum / prompt_sum), 4) if prompt_sum > 0 else 0.0,
        "cacheMissSpikes": cache_miss_spikes,
        "firstTs": first_ts,
        "lastTs": last_ts,
        "firstPromptSnippet": first_prompt[:400],
        "mentionedEpisodes": sorted({m.lower() for m in EP_RE.findall(first_prompt[:2000])}),
        "turns": turns,
    }

    nodes = [node]
    missing_children: list[str] = []

    for ch_id, call_meta in spawned_children:
        ch_role = _classify_role(call_meta.get("typeName"), is_root=False)
        sub_res = parse_transcript_tree(brain_dir, ch_id, role_override=ch_role, visited=visited)
        nodes.extend(sub_res.get("nodes", []))
        missing_children.extend(sub_res.get("missingSubagentTranscripts", []))

    return {
        "conversationId": cid,
        "nodes": nodes,
        "missingSubagentTranscripts": missing_children,
    }


def load_pricing(pricing_path: Path | None) -> dict[str, dict]:
    if not pricing_path or not pricing_path.exists():
        return {}
    data = _load_json_optional(pricing_path)
    if not isinstance(data, dict):
        return {}
    table = data.get("per_million_tokens")
    return table if isinstance(table, dict) else {}


def estimate_cost_usd(
    model_id: str,
    input_uncached: int,
    cache_read: int,
    output: int,
    pricing_table: dict[str, dict],
) -> tuple[float | None, bool]:
    if not pricing_table:
        return None, False
    mid = model_id.strip().lower()
    rates = pricing_table.get(mid)
    if rates is None:
        # Longest prefix match
        matches = [
            (len(k), v)
            for k, v in pricing_table.items()
            if mid.startswith(k.lower())
        ]
        if matches:
            matches.sort(key=lambda x: x[0], reverse=True)
            rates = matches[0][1]
    if not isinstance(rates, dict):
        return None, False
    usd = (
        (input_uncached / 1_000_000.0) * float(rates.get("input_uncached", 0.0))
        + (cache_read / 1_000_000.0) * float(rates.get("cache_read", 0.0))
        + (output / 1_000_000.0) * float(rates.get("output", 0.0))
    )
    return round(usd, 6), True


def load_session_links(project_dir: Path) -> list[dict]:
    sp = sessions_path(project_dir)
    if not sp.exists():
        return []
    out: list[dict] = []
    for raw in sp.read_text(encoding="utf-8-sig").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
            if isinstance(rec, dict) and rec.get("conversationId"):
                rec["conversationId"] = str(rec["conversationId"]).strip().lower()
                out.append(rec)
        except json.JSONDecodeError:
            continue
    return out


def link_session(
    project_dir: Path,
    *,
    conversation_id: str,
    episode: str,
    phase: str,
    share_ratio: float | None = None,
    notes: str = "",
) -> tuple[Path, bool]:
    cid = conversation_id.strip().lower()
    if not UUID_RE.fullmatch(cid):
        raise ValueError(f"Invalid conversation UUID: {conversation_id}")
    if phase not in VALID_PHASES:
        raise ValueError(f"Invalid phase '{phase}'. Must be one of {VALID_PHASES}")

    existing = load_session_links(project_dir)
    for rec in existing:
        if (
            rec.get("conversationId") == cid
            and str(rec.get("episode", "")).lower() == episode.lower()
            and str(rec.get("phase", "")).lower() == phase.lower()
        ):
            return sessions_path(project_dir), False

    cfg = _load_json_optional(project_dir / "story_config.json") or {}
    entry: dict = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "conversationId": cid,
        "story": str(cfg.get("projectTitle") or project_dir.parent.name),
        "season": project_dir.name,
        "episode": episode,
        "phase": phase,
    }
    if share_ratio is not None:
        entry["shareRatio"] = round(float(share_ratio), 4)
    if notes:
        entry["notes"] = notes

    sp = sessions_path(project_dir)
    flow_telemetry._append_jsonl_safe(sp, entry)
    return sp, True


def discover_sessions(
    project_dir: Path,
    brain_dir: Path,
    *,
    since: str | None = None,
) -> list[dict]:
    """
    Read-only candidate discovery: scans brain/*/transcript.jsonl for Windows/POSIX/URL
    path variants of project_dir (plus projectTitle) and returns root sessions only.
    """
    cfg = _load_json_optional(project_dir / "story_config.json") or {}
    title = str(cfg.get("projectTitle") or "").strip()

    p_posix = project_dir.resolve().as_posix()
    p_win = str(project_dir.resolve())
    p_win_escaped = p_win.replace("\\", "\\\\")
    p_url = quote(p_posix, safe="/:")
    p_name = project_dir.name
    parent_name = project_dir.parent.name

    needles = {
        p_posix.lower(),
        p_win.lower(),
        p_win_escaped.lower(),
        p_url.lower(),
        f"{parent_name}/{p_name}".lower(),
        f"{parent_name}\\{p_name}".lower(),
        f"{parent_name}\\\\{p_name}".lower(),
    }
    if title and len(title) >= 5:
        needles.add(title.lower())

    since_ts = _parse_iso_ts(f"{since}T00:00:00+00:00") if since else None
    linked_ids = {r["conversationId"] for r in load_session_links(project_dir)}

    candidates: list[dict] = []
    if not brain_dir.exists():
        return candidates

    for entry in sorted(brain_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if not entry.is_dir() or not UUID_RE.fullmatch(entry.name):
            continue
        tf = entry / ".system_generated" / "logs" / "transcript.jsonl"
        if not tf.exists():
            continue
        if since_ts is not None and tf.stat().st_mtime < since_ts:
            continue

        try:
            text = tf.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue

        # Skip child subagent transcripts (they start with SYSTEM_MESSAGE, 0 USER_INPUT)
        if '"type":"USER_INPUT"' not in text and '"type": "USER_INPUT"' not in text:
            continue

        low = text.lower()
        if not any(n in low for n in needles):
            continue

        matched_eps = sorted({m.lower() for m in EP_RE.findall(text)})
        turns = 0
        user_turns = 0
        in_tok = cache_tok = out_tok = 0
        first_created = ""
        for raw in text.splitlines():
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not first_created and rec.get("created_at"):
                first_created = str(rec["created_at"])
            if rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
                user_turns += 1
            if rec.get("type") == "PLANNER_RESPONSE" and "input_tokens" in rec:
                turns += 1
                in_tok += int(rec.get("input_tokens") or 0)
                cache_tok += int(rec.get("cache_read_tokens") or 0)
                out_tok += int(rec.get("output_tokens") or 0)

        candidates.append({
            "conversationId": entry.name.lower(),
            "createdAt": first_created,
            "alreadyLinked": entry.name.lower() in linked_ids,
            "turns": turns,
            "userInputs": user_turns,
            "inputUncached": in_tok,
            "cacheRead": cache_tok,
            "output": out_tok,
            "matchedEpisodes": matched_eps,
        })

    return candidates


def load_gate_history(project_dir: Path, ep_id: str) -> list[dict]:
    hp = project_dir / "episodes" / ep_id / "gate_history.jsonl"
    if not hp.exists():
        return []
    out: list[dict] = []
    for raw in hp.read_text(encoding="utf-8-sig").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
            if isinstance(rec, dict):
                out.append(rec)
        except json.JSONDecodeError:
            continue
    return out


def compute_gate_metrics_and_rework_windows(project_dir: Path, ep_id: str) -> tuple[dict, list[tuple[float, float]]]:
    history = load_gate_history(project_dir, ep_id)
    by_gate: dict[str, list[dict]] = {}
    for rec in history:
        g = str(rec.get("gate") or "")
        if g:
            by_gate.setdefault(g, []).append(rec)

    gate_first_pass: dict[str, dict] = {}
    rework_windows: list[tuple[float, float]] = []

    for g, recs in sorted(by_gate.items()):
        recs_sorted = sorted(recs, key=lambda r: str(r.get("timestamp", "")))
        first_passed = bool(recs_sorted[0].get("passed"))
        fails = sum(1 for r in recs_sorted if not r.get("passed"))
        passes = sum(1 for r in recs_sorted if r.get("passed"))
        gate_first_pass[g] = {
            "firstRunPassed": first_passed,
            "totalRuns": len(recs_sorted),
            "fails": fails,
            "passes": passes,
        }
        # Bounded rework windows strictly for post-generation gates: [fail_ts, next_same_gate_pass_ts]
        if g in POST_GEN_GATES:
            open_fail_ts: float | None = None
            for r in recs_sorted:
                rts = _parse_iso_ts(r.get("timestamp"))
                if rts is None:
                    continue
                if not r.get("passed"):
                    if open_fail_ts is None:
                        open_fail_ts = rts
                else:
                    if open_fail_ts is not None:
                        rework_windows.append((open_fail_ts, rts))
                        open_fail_ts = None
            if open_fail_ts is not None:
                rework_windows.append((open_fail_ts, float("inf")))

    return gate_first_pass, rework_windows


def _in_any_window(ts: float | None, windows: list[tuple[float, float]]) -> bool:
    if ts is None or not windows:
        return False
    return any(start <= ts <= end for start, end in windows)


def aggregate_nodes(
    nodes: list[dict],
    *,
    pricing_table: dict[str, dict],
    rework_windows: list[tuple[float, float]] | None = None,
    rework_session_ids: set[str] | None = None,
    scale_by_cid: dict[str, float] | None = None,
) -> dict:
    """Aggregate token/cost/cache/rework stats across a deduplicated list of transcript nodes."""
    rework_windows = rework_windows or []
    rework_session_ids = rework_session_ids or set()
    scale_by_cid = scale_by_cid or {}

    totals = {
        "turns": 0,
        "inputUncached": 0,
        "cacheRead": 0,
        "output": 0,
        "promptTotal": 0,
        "cacheHitRate": 0.0,
        "cacheMissSpikes": 0,
        "userInputs": 0,
        "userTurnsFollowup": 0,
        "estimatedCostUsd": 0.0,
        "unpricedModels": [],
        "reworkUncachedInput": 0,
        "reworkOutput": 0,
        "reworkTokenRatioUncached": 0.0,
        "reworkTokenRatioOutput": 0.0,
    }
    by_role: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    unpriced: set[str] = set()

    for node in nodes:
        cid = node["conversationId"]
        scale = float(scale_by_cid.get(cid, 1.0))
        role = node["role"]
        rb = by_role.setdefault(
            role,
            {
                "sessions": 0,
                "turns": 0,
                "inputUncached": 0,
                "cacheRead": 0,
                "output": 0,
                "promptTotal": 0,
                "cacheHitRate": 0.0,
                "cacheMissSpikes": 0,
            },
        )
        rb["sessions"] += 1
        rb["cacheMissSpikes"] += int(node.get("cacheMissSpikes", 0))
        totals["cacheMissSpikes"] += int(node.get("cacheMissSpikes", 0))
        totals["userInputs"] += int(node.get("userInputs", 0))
        totals["userTurnsFollowup"] += int(node.get("userTurnsFollowup", 0))

        is_rework_session = cid in rework_session_ids

        for t in node.get("turns") or []:
            in_u = int(round(t["input_uncached"] * scale))
            ca_r = int(round(t["cache_read"] * scale))
            out_t = int(round(t["output"] * scale))
            p_tot = in_u + ca_r
            model = str(t.get("model") or "unknown")

            totals["turns"] += 1
            totals["inputUncached"] += in_u
            totals["cacheRead"] += ca_r
            totals["output"] += out_t
            totals["promptTotal"] += p_tot

            rb["turns"] += 1
            rb["inputUncached"] += in_u
            rb["cacheRead"] += ca_r
            rb["output"] += out_t
            rb["promptTotal"] += p_tot

            mb = by_model.setdefault(
                model,
                {
                    "turns": 0,
                    "inputUncached": 0,
                    "cacheRead": 0,
                    "output": 0,
                    "estimatedCostUsd": 0.0,
                },
            )
            mb["turns"] += 1
            mb["inputUncached"] += in_u
            mb["cacheRead"] += ca_r
            mb["output"] += out_t

            cost, priced = estimate_cost_usd(model, in_u, ca_r, out_t, pricing_table)
            if priced and cost is not None:
                totals["estimatedCostUsd"] += cost
                mb["estimatedCostUsd"] += cost
            else:
                unpriced.add(model)

            if is_rework_session or _in_any_window(t.get("ts"), rework_windows):
                totals["reworkUncachedInput"] += in_u
                totals["reworkOutput"] += out_t

    if totals["promptTotal"] > 0:
        totals["cacheHitRate"] = round(totals["cacheRead"] / totals["promptTotal"], 4)
    totals["estimatedCostUsd"] = round(totals["estimatedCostUsd"], 4)
    totals["unpricedModels"] = sorted(unpriced)

    if totals["inputUncached"] > 0:
        totals["reworkTokenRatioUncached"] = round(
            totals["reworkUncachedInput"] / totals["inputUncached"], 4
        )
    if totals["output"] > 0:
        totals["reworkTokenRatioOutput"] = round(totals["reworkOutput"] / totals["output"], 4)

    for rb in by_role.values():
        if rb["promptTotal"] > 0:
            rb["cacheHitRate"] = round(rb["cacheRead"] / rb["promptTotal"], 4)
        rb["shareOfUncachedInput"] = (
            round(rb["inputUncached"] / totals["inputUncached"], 4)
            if totals["inputUncached"] > 0
            else 0.0
        )

    for mb in by_model.values():
        mb["estimatedCostUsd"] = round(mb["estimatedCostUsd"], 4)

    return {
        "totals": totals,
        "byRole": by_role,
        "byModel": by_model,
    }


def detect_bottlenecks(
    *,
    token_stats: dict,
    gen_summary: dict | None,
    scope_label: str,
) -> list[dict]:
    """Deterministic, calibrated bottleneck detector."""
    findings: list[dict] = []
    totals = token_stats.get("totals") or {}
    by_role = token_stats.get("byRole") or {}

    # 1. Browser Token Sink (paired with absolute intensity per downloaded attempt)
    browser = by_role.get("browser")
    if browser and browser.get("shareOfUncachedInput", 0.0) > 0.40:
        dl = int((gen_summary or {}).get("outcomesBreakdown", {}).get("downloaded", 0))
        per_dl = round(browser["inputUncached"] / dl) if dl > 0 else None
        extra = f" (~{per_dl:,} uncached tokens per downloaded attempt)" if per_dl else ""
        findings.append({
            "severity": "HIGH",
            "code": "BROWSER_TOKEN_SINK",
            "scope": scope_label,
            "summary": (
                f"Browser workers consumed {browser['shareOfUncachedInput']:.1%} of uncached input "
                f"({browser['inputUncached']:,} tokens across {browser['turns']} turns){extra}."
            ),
            "remediation": "Reduce Flow UI retry loops, shrink batch worker turn counts, or eliminate IP-block retries upstream.",
        })

    # 2. Cache TTL Decay (only when turns >= 5 to avoid penalizing fresh short QC subagents)
    if totals.get("turns", 0) >= 5 and totals.get("cacheHitRate", 1.0) < 0.82:
        findings.append({
            "severity": "MEDIUM",
            "code": "LOW_CACHE_HIT_RATE",
            "scope": scope_label,
            "summary": (
                f"Overall cache hit rate is {totals['cacheHitRate']:.1%} across {totals['turns']} turns "
                f"(threshold >= 82% for sessions with >= 5 turns)."
            ),
            "remediation": "Keep active batches uninterrupted (<5 min idle gaps) and avoid mutating early prompt context.",
        })
    if totals.get("cacheMissSpikes", 0) >= 3:
        findings.append({
            "severity": "MEDIUM",
            "code": "CACHE_TTL_SPIKES",
            "scope": scope_label,
            "summary": f"Detected {totals['cacheMissSpikes']} cache-miss spikes (>5 min idle gap with <50% cache hit).",
            "remediation": "Batch approvals and avoid leaving long-context sessions idle between turns.",
        })

    # 3. Generation & Retry Bottlenecks
    if gen_summary and gen_summary.get("totalAttempts", 0) > 0:
        ip_rate = float(gen_summary.get("ipBlockRate", 0.0))
        ui_rate = float(gen_summary.get("uiErrorRate", 0.0))
        if ip_rate > 0.20:
            top_atts = ", ".join(
                f"{x['attachment']} ({x['count']})"
                for x in (gen_summary.get("topBlockedAttachments") or [])[:4]
            )
            findings.append({
                "severity": "HIGH",
                "code": "IP_BLOCK_WASTE",
                "scope": scope_label,
                "summary": (
                    f"IP blocks wasted {gen_summary['ipBlockCount']}/{gen_summary['totalAttempts']} "
                    f"attempts ({ip_rate:.1%}). Top attachments: {top_atts or 'none'}."
                ),
                "remediation": "Pre-route risky scenes to wide_2k_crop or Two-Stage IP-Safe Composite (stage_a -> stage_b).",
            })
        if ui_rate > 0.10:
            findings.append({
                "severity": "MEDIUM",
                "code": "UI_ERROR_WASTE",
                "scope": scope_label,
                "summary": (
                    f"Flow UI errors wasted {gen_summary['uiErrorCount']}/{gen_summary['totalAttempts']} "
                    f"attempts ({ui_rate:.1%})."
                ),
                "remediation": "Reduce concurrent Flow cards per browser worker and refresh stuck tabs earlier.",
            })

        cov = float(gen_summary.get("loggedSceneCoverage", 1.0))
        elig_n = len(gen_summary.get("fprEligibleScenes") or [])
        fpr_res = float(gen_summary.get("firstPassRateResolved", 0.0))
        if cov < 1.0 and gen_summary.get("episodeSceneCount", 0) > 0:
            unlogged = gen_summary.get("unloggedScenes") or []
            if unlogged:
                preview = ", ".join(str(s) for s in unlogged[:8])
                suffix = f" (+{len(unlogged) - 8} more)" if len(unlogged) > 8 else ""
                missing_txt = f" Missing: [{preview}{suffix}]."
            else:
                missing_txt = ""
            findings.append({
                "severity": "LOW",
                "code": "INCOMPLETE_GENERATION_LOG",
                "scope": scope_label,
                "summary": (
                    f"Only {gen_summary['totalScenesLogged']}/{gen_summary['episodeSceneCount']} scenes "
                    f"({cov:.1%}) are logged in generation_log.jsonl.{missing_txt}"
                ),
                "remediation": "Log every initial attempt via flow_telemetry.py log-attempt before QC.",
            })
        if elig_n >= 5 and cov >= 0.80 and fpr_res < 0.50:
            top_def = ", ".join(
                f"{d['code']}={d['count']}" for d in (gen_summary.get("defectPareto") or [])[:3]
            )
            findings.append({
                "severity": "HIGH",
                "code": "LOW_FIRST_PASS_RATE",
                "scope": scope_label,
                "summary": (
                    f"Resolved First-Pass Rate is {fpr_res:.1%} across {elig_n} eligible scenes "
                    f"(top defects: {top_def or 'unlabeled'})."
                ),
                "remediation": "Tighten plateGeometryContract, scaleRuler ratios, and pre-flight lint rules for top defects.",
            })
        if gen_summary.get("escapedDefectCount", 0) > 0:
            findings.append({
                "severity": "HIGH",
                "code": "QC_BLIND_SPOT",
                "scope": scope_label,
                "summary": (
                    f"{gen_summary['escapedDefectCount']} escaped defect(s) caught by human after QC passed "
                    f"(scenes {gen_summary.get('escapedDefectScenes', [])})."
                ),
                "remediation": "Add targeted invariants or ROI crops to Gate 1/2 so automated QC catches this class next episode.",
            })

    return findings


def build_episode_report(
    project_dir: Path,
    ep_id: str,
    *,
    brain_dir: Path,
    pricing_table: dict[str, dict],
) -> dict:
    gen_summary = flow_telemetry.summarize_episode(project_dir, ep_id, write=False)
    gate_first_pass, rework_windows = compute_gate_metrics_and_rework_windows(project_dir, ep_id)
    all_links = load_session_links(project_dir)

    # Identify which conversation IDs are linked to this episode and whether they are shared across episodes
    ep_links = [r for r in all_links if str(r.get("episode", "")).lower() == ep_id.lower()]
    episodes_per_cid: dict[str, set[str]] = {}
    for r in all_links:
        ep_val = str(r.get("episode", "")).lower()
        if ep_val.startswith("ep"):
            episodes_per_cid.setdefault(r["conversationId"], set()).add(ep_val)

    direct_nodes: list[dict] = []
    shared_main_nodes: list[dict] = []
    missing_subagents: list[str] = []
    rework_cids: set[str] = set()
    scale_by_cid: dict[str, float] = {}
    seen_root_cids: set[str] = set()

    for link in ep_links:
        cid = link["conversationId"]
        if link.get("phase") == "rework":
            rework_cids.add(cid)
        if link.get("shareRatio") is not None:
            scale_by_cid[cid] = float(link["shareRatio"])
        if cid in seen_root_cids:
            continue
        seen_root_cids.add(cid)

        tree = parse_transcript_tree(brain_dir, cid)
        missing_subagents.extend(tree.get("missingSubagentTranscripts", []))
        is_shared = len(episodes_per_cid.get(cid, set())) > 1

        for node in tree.get("nodes", []):
            if is_shared and node["isRoot"] and cid not in scale_by_cid:
                shared_main_nodes.append(node)
            elif is_shared and not node["isRoot"]:
                # Attribute child subagents directly when their prompt targets this episode (or is episode-agnostic)
                mentioned = node.get("mentionedEpisodes") or []
                if not mentioned or ep_id.lower() in mentioned:
                    direct_nodes.append(node)
            else:
                direct_nodes.append(node)

    token_stats = aggregate_nodes(
        direct_nodes,
        pricing_table=pricing_table,
        rework_windows=rework_windows,
        rework_session_ids=rework_cids,
        scale_by_cid=scale_by_cid,
    )
    shared_stats = (
        aggregate_nodes(shared_main_nodes, pricing_table=pricing_table)
        if shared_main_nodes
        else None
    )

    scene_count = int(gen_summary.get("episodeSceneCount") or 0)
    totals = token_stats["totals"]
    per_scene = (
        {
            "uncachedInputPerScene": round(totals["inputUncached"] / scene_count),
            "outputPerScene": round(totals["output"] / scene_count),
            "estimatedCostUsdPerScene": round(totals["estimatedCostUsd"] / scene_count, 4),
        }
        if scene_count > 0
        else None
    )

    bottlenecks = detect_bottlenecks(
        token_stats=token_stats,
        gen_summary=gen_summary,
        scope_label=f"{project_dir.name}/{ep_id}",
    )

    return {
        "schemaVersion": 1,
        "scope": "episode",
        "project": project_dir.name,
        "episode": ep_id,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "linkedSessions": sorted(seen_root_cids),
        "missingSubagentTranscripts": sorted(set(missing_subagents)),
        "tokens": token_stats,
        "sharedMainSessions": shared_stats,
        "perSceneEfficiency": per_scene,
        "generation": gen_summary,
        "gates": gate_first_pass,
        "bottlenecks": bottlenecks,
    }


def _discover_episode_ids(project_dir: Path) -> list[str]:
    eps_dir = project_dir / "episodes"
    if not eps_dir.exists():
        return []
    return sorted(
        d.name
        for d in eps_dir.iterdir()
        if d.is_dir() and EP_RE.fullmatch(d.name) and (d / "episode.json").exists()
    )


def build_season_report(
    project_dir: Path,
    *,
    brain_dir: Path,
    pricing_table: dict[str, dict],
) -> dict:
    cfg = _load_json_optional(project_dir / "story_config.json") or {}
    ep_ids = _discover_episode_ids(project_dir)
    all_links = load_session_links(project_dir)

    # Deduplicate across all linked sessions in the season (including init / shared sessions)
    visited_global: set[str] = set()
    all_nodes: list[dict] = []
    missing_subagents: list[str] = []
    rework_cids: set[str] = set()
    all_rework_windows: list[tuple[float, float]] = []

    for link in all_links:
        if link.get("phase") == "rework":
            rework_cids.add(link["conversationId"])

    for ep_id in ep_ids:
        _, windows = compute_gate_metrics_and_rework_windows(project_dir, ep_id)
        all_rework_windows.extend(windows)

    unique_root_cids = sorted({r["conversationId"] for r in all_links})
    for cid in unique_root_cids:
        tree = parse_transcript_tree(brain_dir, cid, visited=visited_global)
        all_nodes.extend(tree.get("nodes", []))
        missing_subagents.extend(tree.get("missingSubagentTranscripts", []))

    token_stats = aggregate_nodes(
        all_nodes,
        pricing_table=pricing_table,
        rework_windows=all_rework_windows,
        rework_session_ids=rework_cids,
    )

    # Roll up generation metrics across episodes that have logged attempts
    ep_reports: list[dict] = []
    total_attempts = 0
    total_ip_blocks = 0
    total_ui_errors = 0
    total_escaped = 0
    total_human_rev = 0
    total_creative = 0
    total_scenes_all = 0
    total_scenes_logged = 0
    total_fpr_elig = 0
    total_fpr_strict = 0
    total_fpr_resolved = 0
    defect_counter: Counter[str] = Counter()
    blocked_att_counter: Counter[str] = Counter()
    outcome_counter: Counter[str] = Counter()

    for ep_id in ep_ids:
        ep_rep = build_episode_report(project_dir, ep_id, brain_dir=brain_dir, pricing_table=pricing_table)
        ep_reports.append(ep_rep)
        gs = ep_rep["generation"]
        if gs["totalAttempts"] > 0:
            total_attempts += gs["totalAttempts"]
            total_ip_blocks += gs["ipBlockCount"]
            total_ui_errors += gs["uiErrorCount"]
            total_escaped += gs["escapedDefectCount"]
            total_human_rev += gs["humanReviewCount"]
            total_creative += gs["creativeChangeCount"]
            total_scenes_all += gs["episodeSceneCount"]
            total_scenes_logged += gs["totalScenesLogged"]
            total_fpr_elig += len(gs["fprEligibleScenes"])
            total_fpr_strict += gs["firstPassCount"]
            total_fpr_resolved += gs["firstPassResolvedCount"]
            for d in gs["defectPareto"]:
                defect_counter[d["code"]] += d["count"]
            for a in gs["topBlockedAttachments"]:
                blocked_att_counter[a["attachment"]] += a["count"]
            for k, v in gs["outcomesBreakdown"].items():
                outcome_counter[k] += v

    season_gen = {
        "episodesWithTelemetry": sum(1 for r in ep_reports if r["generation"]["totalAttempts"] > 0),
        "totalEpisodes": len(ep_ids),
        "episodeSceneCount": total_scenes_all,
        "totalScenesLogged": total_scenes_logged,
        "loggedSceneCoverage": round(total_scenes_logged / total_scenes_all, 4) if total_scenes_all else 0.0,
        "totalAttempts": total_attempts,
        "fprEligibleScenes": list(range(total_fpr_elig)),
        "firstPassCount": total_fpr_strict,
        "firstPassRate": round(total_fpr_strict / total_fpr_elig, 4) if total_fpr_elig else 0.0,
        "firstPassResolvedCount": total_fpr_resolved,
        "firstPassRateResolved": round(total_fpr_resolved / total_fpr_elig, 4) if total_fpr_elig else 0.0,
        "ipBlockCount": total_ip_blocks,
        "ipBlockRate": round(total_ip_blocks / total_attempts, 4) if total_attempts else 0.0,
        "uiErrorCount": total_ui_errors,
        "uiErrorRate": round(total_ui_errors / total_attempts, 4) if total_attempts else 0.0,
        "escapedDefectCount": total_escaped,
        "humanReviewCount": total_human_rev,
        "creativeChangeCount": total_creative,
        "outcomesBreakdown": dict(outcome_counter),
        "topBlockedAttachments": [
            {"attachment": a, "count": c} for a, c in blocked_att_counter.most_common(10)
        ],
        "defectPareto": [{"code": c, "count": n} for c, n in defect_counter.most_common(10)],
    }

    bottlenecks = detect_bottlenecks(
        token_stats=token_stats,
        gen_summary=season_gen,
        scope_label=project_dir.name,
    )

    return {
        "schemaVersion": 1,
        "scope": "season",
        "story": str(cfg.get("projectTitle") or project_dir.parent.name),
        "season": project_dir.name,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "linkedSessions": unique_root_cids,
        "missingSubagentTranscripts": sorted(set(missing_subagents)),
        "tokens": token_stats,
        "generation": season_gen,
        "episodes": [
            {
                "episode": r["episode"],
                "totalAttempts": r["generation"]["totalAttempts"],
                "loggedSceneCoverage": r["generation"]["loggedSceneCoverage"],
                "firstPassRate": r["generation"]["firstPassRate"],
                "firstPassRateResolved": r["generation"]["firstPassRateResolved"],
                "ipBlockRate": r["generation"]["ipBlockRate"],
                "escapedDefectCount": r["generation"]["escapedDefectCount"],
                "inputUncached": r["tokens"]["totals"]["inputUncached"],
                "cacheRead": r["tokens"]["totals"]["cacheRead"],
                "output": r["tokens"]["totals"]["output"],
                "estimatedCostUsd": r["tokens"]["totals"]["estimatedCostUsd"],
            }
            for r in ep_reports
            if r["generation"]["totalAttempts"] > 0 or r["linkedSessions"]
        ],
        "bottlenecks": bottlenecks,
    }


def discover_season_dirs(story_dir: Path) -> list[Path]:
    """Support both single-season scaffold_project roots and multi-season story directories."""
    if (story_dir / "story_config.json").exists():
        return [story_dir]
    seasons: list[Path] = []
    if story_dir.exists():
        for child in sorted(story_dir.iterdir()):
            if child.is_dir() and child.name not in SKIP_DIR_NAMES and (child / "story_config.json").exists():
                seasons.append(child)
    return seasons


def build_story_report(
    story_dir: Path,
    *,
    brain_dir: Path,
    pricing_table: dict[str, dict],
) -> dict:
    season_dirs = discover_season_dirs(story_dir)
    visited_global: set[str] = set()
    all_nodes: list[dict] = []
    missing_subagents: list[str] = []
    rework_cids: set[str] = set()
    all_rework_windows: list[tuple[float, float]] = []
    unique_root_cids: set[str] = set()

    season_reports: list[dict] = []
    for sdir in season_dirs:
        srep = build_season_report(sdir, brain_dir=brain_dir, pricing_table=pricing_table)
        season_reports.append(srep)
        for link in load_session_links(sdir):
            unique_root_cids.add(link["conversationId"])
            if link.get("phase") == "rework":
                rework_cids.add(link["conversationId"])
        for ep_id in _discover_episode_ids(sdir):
            _, wins = compute_gate_metrics_and_rework_windows(sdir, ep_id)
            all_rework_windows.extend(wins)

    for cid in sorted(unique_root_cids):
        tree = parse_transcript_tree(brain_dir, cid, visited=visited_global)
        all_nodes.extend(tree.get("nodes", []))
        missing_subagents.extend(tree.get("missingSubagentTranscripts", []))

    token_stats = aggregate_nodes(
        all_nodes,
        pricing_table=pricing_table,
        rework_windows=all_rework_windows,
        rework_session_ids=rework_cids,
    )

    total_attempts = sum(s["generation"]["totalAttempts"] for s in season_reports)
    total_ip = sum(s["generation"]["ipBlockCount"] for s in season_reports)
    total_ui = sum(s["generation"]["uiErrorCount"] for s in season_reports)
    total_escaped = sum(s["generation"]["escapedDefectCount"] for s in season_reports)

    story_gen = {
        "seasonsCount": len(season_dirs),
        "totalAttempts": total_attempts,
        "ipBlockCount": total_ip,
        "ipBlockRate": round(total_ip / total_attempts, 4) if total_attempts else 0.0,
        "uiErrorCount": total_ui,
        "uiErrorRate": round(total_ui / total_attempts, 4) if total_attempts else 0.0,
        "escapedDefectCount": total_escaped,
        "topBlockedAttachments": [],
        "defectPareto": [],
        "outcomesBreakdown": {},
        "fprEligibleScenes": [],
        "loggedSceneCoverage": 1.0,
        "episodeSceneCount": 0,
    }
    bottlenecks = detect_bottlenecks(
        token_stats=token_stats,
        gen_summary=story_gen,
        scope_label=story_dir.name,
    )

    return {
        "schemaVersion": 1,
        "scope": "story",
        "story": season_reports[0]["story"] if season_reports else story_dir.name,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "linkedSessions": sorted(unique_root_cids),
        "missingSubagentTranscripts": sorted(set(missing_subagents)),
        "tokens": token_stats,
        "generation": story_gen,
        "seasons": [
            {
                "season": s["season"],
                "totalAttempts": s["generation"]["totalAttempts"],
                "ipBlockRate": s["generation"]["ipBlockRate"],
                "inputUncached": s["tokens"]["totals"]["inputUncached"],
                "cacheRead": s["tokens"]["totals"]["cacheRead"],
                "output": s["tokens"]["totals"]["output"],
                "estimatedCostUsd": s["tokens"]["totals"]["estimatedCostUsd"],
            }
            for s in season_reports
        ],
        "bottlenecks": bottlenecks,
    }


def render_markdown(report: dict) -> str:
    scope = report["scope"]
    title = (
        f"{report['project']} / {report['episode']}"
        if scope == "episode"
        else (f"{report['story']} / {report['season']}" if scope == "season" else report["story"])
    )
    t = report["tokens"]["totals"]
    g = report["generation"]

    lines = [
        f"# Telemetry Scorecard — {title} ({scope})",
        f"_Generated: {report['generatedAt']} | Linked sessions: {len(report['linkedSessions'])}_",
        "",
        "## 1. Token & Cost Efficiency",
        "| Metric | Value |",
        "|---|---:|",
        f"| LLM Turns | {t['turns']:,} |",
        f"| Uncached Input Tokens | {t['inputUncached']:,} |",
        f"| Cache Read Tokens | {t['cacheRead']:,} |",
        f"| Output Tokens | {t['output']:,} |",
        f"| Cache Hit Rate | {t['cacheHitRate']:.1%} |",
        f"| Cache Miss Spikes (>5m gap, <50% hit) | {t['cacheMissSpikes']} |",
        f"| Rework Token Ratio (Uncached / Output) | {t['reworkTokenRatioUncached']:.1%} / {t['reworkTokenRatioOutput']:.1%} |",
        f"| Follow-up User Turns (context) | {t['userTurnsFollowup']} |",
        f"| Estimated Cost (USD, local table) | ${t['estimatedCostUsd']:.2f} |",
        "",
    ]

    if report["tokens"]["byRole"]:
        lines += [
            "### Breakdown by Role",
            "| Role | Sessions | Turns | Uncached Input | Share | Cache Read | Output | Cache Hit % |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for role, rb in sorted(
            report["tokens"]["byRole"].items(),
            key=lambda kv: kv[1]["inputUncached"],
            reverse=True,
        ):
            lines.append(
                f"| {role} | {rb['sessions']} | {rb['turns']} | {rb['inputUncached']:,} | "
                f"{rb['shareOfUncachedInput']:.1%} | {rb['cacheRead']:,} | {rb['output']:,} | {rb['cacheHitRate']:.1%} |"
            )
        lines.append("")

    if report.get("sharedMainSessions"):
        sm = report["sharedMainSessions"]["totals"]
        lines.append(
            f"> **Shared-Session Notice:** Multi-episode `main` sessions ({sm['inputUncached']:,} uncached input, "
            f"{sm['output']:,} output) are reported separately so they are not double-counted across episodes."
        )
        lines.append("")

    lines += [
        "## 2. Image Generation & Quality",
        "| Metric | Value |",
        "|---|---:|",
        f"| Total Logged Attempts | {g.get('totalAttempts', 0)} |",
        f"| Logged Scene Coverage | {g.get('loggedSceneCoverage', 0.0):.1%} |",
        f"| First-Pass Rate (Strict / Resolved) | {g.get('firstPassRate', 0.0):.1%} / {g.get('firstPassRateResolved', 0.0):.1%} |",
        f"| IP Block Waste | {g.get('ipBlockCount', 0)} ({g.get('ipBlockRate', 0.0):.1%}) |",
        f"| UI Error Waste | {g.get('uiErrorCount', 0)} ({g.get('uiErrorRate', 0.0):.1%}) |",
        f"| Escaped Defects (Post-QC Human Fixes) | {g.get('escapedDefectCount', 0)} |",
        "",
    ]

    if report["bottlenecks"]:
        lines.append("## 3. Top Bottlenecks & Actions")
        for b in report["bottlenecks"]:
            lines.append(f"- **[{b['severity']}] `{b['code']}`**: {b['summary']}")
            lines.append(f"  - *Action:* {b['remediation']}")
        lines.append("")
    else:
        lines.append("## 3. Top Bottlenecks & Actions\n- No active bottlenecks triggered.\n")

    return "\n".join(lines)


def _write_report_files(target_dir: Path, report: dict) -> tuple[Path, Path]:
    scope = report["scope"]
    if scope == "episode":
        ep_dir = target_dir / "episodes" / report["episode"]
        json_p = ep_dir / "telemetry_scorecard.json"
        md_p = ep_dir / "TELEMETRY_SCORECARD.md"
    elif scope == "season":
        tel_dir = target_dir / "telemetry"
        tel_dir.mkdir(parents=True, exist_ok=True)
        json_p = tel_dir / "season_scorecard.json"
        md_p = tel_dir / "SEASON_SCORECARD.md"
    else:
        json_p = target_dir / "story_scorecard.json"
        md_p = target_dir / "STORY_SCORECARD.md"

    json_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_j = json_p.with_suffix(".json.tmp")
    tmp_j.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_j.replace(json_p)

    md_p.write_text(render_markdown(report), encoding="utf-8")
    return json_p, md_p


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Unified Token Efficiency, Retry & Quality Telemetry for Google Flow Story Studio"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_link = sub.add_parser("link-session", help="Link an Antigravity conversation UUID to a project/episode/phase")
    p_link.add_argument("project_dir", help="Season/project directory containing story_config.json")
    grp = p_link.add_mutually_exclusive_group(required=True)
    grp.add_argument("--conversation-id", help="Antigravity conversation UUID")
    grp.add_argument("--artifact-dir", help="Artifact Directory Path (UUID extracted from folder basename)")
    p_link.add_argument("--episode", required=True, help="Episode ID (ep01..epNN), 'init', or 'season'")
    p_link.add_argument("--phase", choices=list(VALID_PHASES), default="produce")
    p_link.add_argument("--share-ratio", type=float, default=None, help="Optional 0..1 allocation for shared sessions")
    p_link.add_argument("--notes", default="")

    p_disc = sub.add_parser("discover-sessions", help="Read-only scan of Antigravity transcripts touching this project")
    p_disc.add_argument("project_dir", help="Season/project directory")
    p_disc.add_argument("--brain-dir", default=str(default_brain_dir()))
    p_disc.add_argument("--since", default=None, help="Optional YYYY-MM-DD cutoff")

    for cmd_name in ("report", "bottlenecks"):
        p_rep = sub.add_parser(cmd_name, help=f"Compute {cmd_name} at episode, season, or story scope")
        p_rep.add_argument("target_dir", help="Project dir (episode/season) or parent story dir (story)")
        p_rep.add_argument("--scope", choices=["episode", "season", "story"], required=True)
        p_rep.add_argument("--episode", default=None, help="Required when --scope episode")
        p_rep.add_argument("--brain-dir", default=str(default_brain_dir()))
        p_rep.add_argument("--pricing", default=str(default_pricing_path()))
        if cmd_name == "report":
            p_rep.add_argument("--write", action="store_true", help="Write JSON & Markdown scorecard files")

    args = parser.parse_args()

    if args.cmd == "link-session":
        project_dir = Path(args.project_dir).resolve()
        cid = args.conversation_id or Path(args.artifact_dir).name
        sp, added = link_session(
            project_dir,
            conversation_id=cid,
            episode=args.episode,
            phase=args.phase,
            share_ratio=args.share_ratio,
            notes=args.notes,
        )
        verb = "Linked" if added else "Already linked"
        print(f"[TELEMETRY] {verb} {cid} -> {project_dir.name}/{args.episode} ({args.phase}) in {sp}")
        sys.exit(0)

    if args.cmd == "discover-sessions":
        project_dir = Path(args.project_dir).resolve()
        cands = discover_sessions(project_dir, Path(args.brain_dir).expanduser().resolve(), since=args.since)
        print(f"=== Candidate Sessions for {project_dir.name} ({len(cands)} found) ===")
        for c in cands:
            status = "LINKED" if c["alreadyLinked"] else "unlinked"
            eps = ",".join(c["matchedEpisodes"]) or "-"
            print(
                f"  {c['conversationId']} [{status}] {c['createdAt']} | turns={c['turns']} "
                f"user={c['userInputs']} in={c['inputUncached']:,} cache={c['cacheRead']:,} "
                f"out={c['output']:,} eps=[{eps}]"
            )
        sys.exit(0)

    target_dir = Path(args.target_dir).resolve()
    brain_dir = Path(args.brain_dir).expanduser().resolve()
    pricing = load_pricing(Path(args.pricing).expanduser().resolve() if args.pricing else None)

    if args.scope == "episode":
        if not args.episode:
            parser.error("--episode is required when --scope episode")
        report = build_episode_report(target_dir, args.episode, brain_dir=brain_dir, pricing_table=pricing)
    elif args.scope == "season":
        report = build_season_report(target_dir, brain_dir=brain_dir, pricing_table=pricing)
    else:
        report = build_story_report(target_dir, brain_dir=brain_dir, pricing_table=pricing)

    if args.cmd == "bottlenecks":
        print(f"=== Bottlenecks ({args.scope}): {target_dir.name} ===")
        if not report["bottlenecks"]:
            print("  No bottlenecks triggered.")
        for b in report["bottlenecks"]:
            print(f"  [{b['severity']}] {b['code']}: {b['summary']}")
            print(f"      -> {b['remediation']}")
        sys.exit(0)

    print(render_markdown(report))
    if getattr(args, "write", False):
        jp, mp = _write_report_files(target_dir, report)
        print(f"[TELEMETRY] Wrote {jp} and {mp}")


if __name__ == "__main__":
    main()
