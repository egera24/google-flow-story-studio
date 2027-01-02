---
name: flow-episode-producer
description: End-to-end episode production runbook for Google Flow story projects: supports user-written, AI-written, or co-written scripts; compiles positive v6 prompts; runs zero-cost prompt & TTS linting; batch-generates images in Google Flow (selective 2K/1K, 0 video credits, Keep-Best + Single-Turn Edit); runs Delta Cross-Model QC subagents with compact briefs; and generates free narration audio before pausing for user acceptance.
---

# Flow Episode Producer — Core Pipeline (v6.1 Quota-Optimized)

Use this skill to produce any episode (`ep01`..`epNN`) in a `story_config.json` project.
> **Fast-Path DAG Runner (`produce_episode.py`):** Instead of running individual scripts turn-by-turn, run `"<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/produce_episode.py" "<project_dir>" epXX`. It executes all deterministic steps (`compile -> lint -> flow_generate -> qa_media -> delta-plan -> make_brief -> audio -> telemetry`) at **0 LLM tokens** and prints a tiny JSON handoff ONLY when an LLM judgment node (Gate 0, Visual QC, Gate 3A), generation escalation, or user acceptance pause is reached.
> **Session Hygiene (Anti-Context-Snowball):** Prefer **phase-split fresh sessions** (Phase 1: Script+Gate 0 -> Phase 2: Flow Gen -> Phase 3: QC+Rework -> Phase 4: Audio+Export) or `/compact` between phases. All state lives on disk. Batch user approvals so long sessions don't expire prompt cache (`>5 min` idle).
> **On-Demand Annexes** *(read only when needed)*: `references/writers_room.md` (Step 1 craft), `references/plates_and_3d.md` (new angle plates / 3D blockouts / scale ratios), `references/local_edit_and_ip.md` (VAE drift / ROI composite / IP-safe 2-stage).

At episode start, link the active session for telemetry (idempotent):
```powershell
python "<plugin_dir>/scripts/telemetry_report.py" link-session "<project_dir>" --artifact-dir "<Artifact Directory Path>" --episode epXX --phase produce
```

## Step 1 — Author `episode.json`, Compile `v6` Prompts & Emit Manifest
1. Author or ingest `episodes/epXX/episode.json` with structured `visualSpec` (`shotScale`, `cameraAngle`, `cameraZone`, optional `statePlateId`, `lightingMood`, `subjects[]`, `activeProps[]`, `atomicAction`, `surfaceContact`, `route`, `lockedSequence`). *(Read `references/writers_room.md` for AI/co-written scripts; `references/plates_and_3d.md` for complex staging.)*
2. Compile positive-only prompts, attachment manifests (`<=4` refs), IP pre-routing, and `_qa/generation_manifest.json`:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/compile_prompts.py" "<project_dir>" epXX
   ```

## Step 2 — Deterministic Lint + Compact Gate 0 (`story-critic`)
1. Run deterministic lint & build Gate 0 brief:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/lint_prompts.py" "<project_dir>" epXX
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/make_brief.py" "<project_dir>" epXX --gate script
   ```
2. Invoke `story-critic` using the first eligible cross-family model from `qualityControl.gateModelFallbacks.storyCritic` (default `Gemini Helium (Medium)` -> fallback `Gemini Hydrogen (High)` -> `Gemini Neon (Medium)`). Pass `episodes/epXX/_qa/_brief_gate0_epXX.json`. Stamp ledger on PASS:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX record script_critic --pass --details "Gate 0 PASS"
   ```

## Step 3 — Selective `2K`/`1K` Pilot-First Batch Generation (`flow_generate.py` Primary, `browser` Fallback Only)
- **Primary (0 LLM Tokens):** Run `scripts/flow_generate.py` (reuses `flow_upload.py`'s persistent Chrome profile, auto-stashes overwrites to `_trash/`, auto-logs every attempt to `generation_log.jsonl`):
  ```powershell
  "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/flow_generate.py" "<project_dir>" epXX --pilot
  "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/flow_generate.py" "<project_dir>" epXX --missing
  ```
- **Fallback (`browser` Subagent for Escalated Scenes ONLY):** If `generation_results.json` lists `escalated` scenes (e.g., `two_stage_composite`, IP blocks needing routing, or DOM selector changes), delegate **ONLY those escalated scenes** to a fresh ephemeral `browser` subagent (`Model: "flash"`), handing it `_qa/generation_manifest.json` + the escalated scene IDs (no full `story_config.json`).
- **Settings:** Image-only, `16:9`, `Nano Banana 3`, `×1`, max 2 retries. `2K` for `statePlates`, `wide_2k_crop` sources, and wide shots with small faces (`<60px`); `1K` for standard scenes. Crop `2K` via `scripts/crop_scene.py` (`<=1.5×`).
- **Keep-Best, `_trash/` & Telemetry:** Download Candidate 1 before any retry. Before deleting/overwriting any rendered image, stash via `scripts/flow_trash.py stash` (never inspect `_trash/`). Log every attempt via `scripts/flow_telemetry.py log-attempt` before deleting pixel-less error cards. *(See `references/local_edit_and_ip.md` for local edits, lossless PNG staging, ROI compositing, and Two-Stage IP-Safe Composite.)*
- **5-Folder Layout:** `images/`, `audio/`, `plates/`, `_wide_2k_sources/`, `_qa/`. Run `scripts/housekeep_episode.py <project_dir> epXX --mode organize` if needed. Never read raw scene JPGs in `MAIN`.

## Step 4 — Signal Pre-Check + Per-Scene Delta Cross-Model Dual-Gate QC
1. Run deterministic image pre-check (emits normalized v3 `_expected_facts_schema`, crops, scale sheet), compute per-scene delta plan, and build compact Gate 1 & Gate 2 briefs:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode images
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX delta-plan --write
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/make_brief.py" "<project_dir>" epXX --gate continuity --delta
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/make_brief.py" "<project_dir>" epXX --gate alignment --delta
   ```
2. Launch BOTH visual QC subagents in parallel on **ONLY the dirty scenes** listed in their briefs (first pass = all scenes; rework passes = changed scenes + `±1` neighbors, skipping Pass 0 if `anchorAuditCached: true`):
   - **Gate 1 (`continuity-inspector`):** Model from `gateModelFallbacks.continuity` (default `Gemini Helium (Medium)` -> `Gemini Hydrogen (High)` -> `Gemini Neon (Medium)`). Reads `_brief_gate1_epXX.json`, writes `episodes/epXX/_qa/visual_facts_delta.json`, returns `<=200`-token summary.
   - **Gate 2 (`story-alignment-reviewer`):** Model from `gateModelFallbacks.alignment` (default `Gemini Hydrogen (Medium)` -> `Gemini Helium (Low)` -> `flash`). Reads `_brief_gate2_epXX.json`, writes `episodes/epXX/_qa/alignment_facts_delta.json`, returns `<=200`-token summary.
3. Expand exception-only deltas -> merge cached scenes -> render `QC_REPORT.md` -> verify facts -> stamp ledger:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode expand-facts --gate1-id "<G1_ID>" --gate1-model "<G1_MODEL>" --gate2-id "<G2_ID>" --gate2-model "<G2_MODEL>"
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX record visual_qc --pass --details "Gates 1 & 2 PASS" --report episodes/epXX/QC_REPORT.md --qc-json episodes/epXX/visual_qc_result.json
   ```

## Step 5 — Narration Audio (Gate 3A), Telemetry Scorecard, `story_state.json` & Mandatory Pause
1. Audio gates bind to `spoken_script` hash (visual edits never invalidate passing audio):
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/generate_audio.py" "<project_dir>" epXX
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/qa_media.py" "<project_dir>" epXX --mode audio
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/make_brief.py" "<project_dir>" epXX --gate audio
   ```
   Invoke `media-qa-reviewer` (Mode A, model from `gateModelFallbacks.mediaQa`, default `Gemini Hydrogen (Medium)`) using `_brief_gate3a_epXX.json`, then record `audio_review --pass`.
2. Summarize telemetry, generate scorecard, and check export readiness:
   ```powershell
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/flow_telemetry.py" "<project_dir>" epXX summarize
   python "<plugin_dir>/scripts/telemetry_report.py" report "<project_dir>" --scope episode --episode epXX --write
   "<plugin_dir>/.venv/Scripts/python.exe" "<plugin_dir>/scripts/gate_ledger.py" "<project_dir>" epXX check --stage export
   ```
3. Update `story_state.json`, present `qa_metrics.json` & `TELEMETRY_SCORECARD.md`, and **STOP / PAUSE before `export_video.py`** for explicit user approval and audio mode choice (`gentle_music` or `narration_only`).
