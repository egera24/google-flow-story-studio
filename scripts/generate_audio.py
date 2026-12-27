"""
Google Flow Story Studio — Consistent Neural Narration Generator (0 Credits)
Reads voice/rate/pitch from <project_dir>/story_config.json and generates per-scene
.mp3 narration files via edge-tts with built-in TTS pronunciation linting & polite retries.

Usage:
    python generate_audio.py <project_dir> <ep01>
    python generate_audio.py <project_dir> <ep01> --force
    python generate_audio.py <project_dir> <ep01> --scenes 5,9,18
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
import edge_tts

from lint_prompts import lint_episode


async def synth_scene(text: str, voice: str, rate: str, pitch: str, out_path: Path) -> bool:
    for attempt in range(1, 6):
        try:
            comm = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
            await asyncio.wait_for(comm.save(str(out_path)), timeout=20.0)
            if out_path.exists() and out_path.stat().st_size > 1000:
                return True
        except Exception as exc:
            wait_s = 2.0 * attempt
            print(f"    [RETRY {attempt}/5] {out_path.name} ({type(exc).__name__}), waiting {wait_s:.0f}s...")
            await asyncio.sleep(wait_s)
    return False


async def generate_episode_audio(
    project_dir: Path,
    ep_id: str,
    force: bool = False,
    only_scenes: set[int] | None = None,
) -> None:
    cfg_path = project_dir / "story_config.json"
    ep_dir = project_dir / "episodes" / ep_id
    ep_json = ep_dir / "episode.json"
    audio_dir = ep_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
    audio_cfg = cfg.get("audio", {})
    voice = audio_cfg.get("voice", "en-US-AndrewNeural")
    rate = audio_cfg.get("rate", "-3%")
    pitch = audio_cfg.get("pitch", "-2Hz")

    if cfg_path.exists():
        errors, _ = lint_episode(project_dir, ep_id)
        tts_errors = [e for e in errors if "[TTS]" in e]
        if tts_errors:
            print("\n[TTS PRONUNCIATION WARNINGS] Fix these before final export:")
            for w in tts_errors:
                print(f"  - {w}")
            print()

    data = json.loads(ep_json.read_text(encoding="utf-8-sig"))
    scenes = data.get("scenes", [])
    print(f"Generating narration ({voice}, rate={rate}, pitch={pitch}) for {ep_id} ({len(scenes)} scenes)...")

    ok_count = 0
    failed: list[int] = []
    for sc in scenes:
        num = int(sc["scene"])
        if only_scenes is not None and num not in only_scenes:
            continue
        out_path = audio_dir / f"scene_{num:02d}.mp3"
        if not force and only_scenes is None and out_path.exists() and out_path.stat().st_size > 1000:
            print(f"  [SKIP] {out_path.name}")
            ok_count += 1
            continue

        ok = await synth_scene(sc["text"].strip(), voice, rate, pitch, out_path)
        if ok:
            print(f"  [OK] {out_path.name}")
            ok_count += 1
        else:
            print(f"  [FAIL] {out_path.name}")
            failed.append(num)
        await asyncio.sleep(1.4)

    target_total = len(only_scenes) if only_scenes is not None else len(scenes)
    print(f"Finished: {ok_count}/{target_total} scenes ready. Failed: {failed}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate consistent edge-tts narration for a story episode")
    parser.add_argument("project_dir", help="Path to project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    parser.add_argument("--force", action="store_true", help="Regenerate all scenes even if mp3 exists")
    parser.add_argument("--scenes", default="", help="Comma-separated scene numbers to regenerate, e.g. 5,9,18")
    args = parser.parse_args()

    only = {int(x.strip()) for x in args.scenes.split(",") if x.strip()} if args.scenes else None
    asyncio.run(generate_episode_audio(Path(args.project_dir).resolve(), args.episode, force=args.force, only_scenes=only))


if __name__ == "__main__":
    main()
