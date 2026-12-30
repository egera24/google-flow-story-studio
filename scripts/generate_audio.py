"""
Google Flow Story Studio — Multi-Character Expressive Storytelling Narration Generator (0 Credits)

Unified 2-pass local GPU audio pipeline:
  - Pass 1 (Orpheus 3B via Vulkan llama-server + SNAC 24kHz):
      Synthesizes speakers using Orpheus preset voices (dan, zac, leo, leah, tara, jess, mia, zoe)
      with native inline emotion tags (<gasp>, <sigh>, <chuckle>, <laugh>, <groan>, <sniffle>, <cough>, <yawn>),
      then shuts down llama-server to release 100% of GPU VRAM.
  - Pass 2 (Chatterbox-Turbo via isolated Python 3.12 GPU worker — CUDA / AMD ROCm / MPS / CPU):
      Synthesizes speakers configured with "voiceCloneRef" (e.g. a 9-11s .wav anchor designed via
      scripts/design_voice.py) in ONE clean 24kHz stage with native inline paralinguistic tags
      (<gasp> -> [gasp], <chuckle> -> [chuckle], <sigh> -> [sigh], <laugh> -> [laugh], etc.),
      then shuts down cleanly to release 100% of GPU VRAM.

Usage:
    python generate_audio.py <project_dir> <ep01>
    python generate_audio.py <project_dir> <ep01> --force
    python generate_audio.py <project_dir> <ep01> --scenes 5,9,23
"""

from __future__ import annotations

from _venv_bootstrap import ensure_plugin_venv

ensure_plugin_venv()

import argparse
import json
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

from lint_prompts import lint_episode

TAPE_SPEED_MIN = 0.85
TAPE_SPEED_MAX = 1.08


def _read_wav_sample_rate(wav_path: Path) -> int:
    try:
        with wave.open(str(wav_path), "rb") as wf:
            return int(wf.getframerate())
    except wave.Error:
        import soundfile as sf

        return int(sf.info(str(wav_path)).samplerate)


def _resolve_clone_ref(prof: dict | None, project_dir: Path) -> Path | None:
    if not prof:
        return None
    ref_raw = str(prof.get("voiceCloneRef", "") or "").strip()
    if not ref_raw:
        return None
    ref_path = Path(ref_raw)
    if not ref_path.is_absolute():
        ref_path = (project_dir / ref_path).resolve()
    return ref_path


def wav_to_mp3(
    wav_path: Path,
    mp3_path: Path,
    prof: dict | None = None,
    allow_tape_speed: bool = True,
) -> None:
    af_filters: list[str] = []
    if prof:
        if prof.get("pitchSemitones") is not None and abs(float(prof.get("pitchSemitones") or 0.0)) > 1e-3:
            print(
                "  [AUDIO-GUARD] Ignoring deprecated pitchSemitones (rubberband causes robotic artifacts); "
                "use analog tapeSpeed (0.85..1.08) or a Chatterbox-Turbo voiceCloneRef instead."
            )
        if allow_tape_speed:
            raw_tape = prof.get("tapeSpeed", 1.0)
            tape_speed = float(1.0 if raw_tape is None else raw_tape)
            if not (TAPE_SPEED_MIN <= tape_speed <= TAPE_SPEED_MAX):
                raise ValueError(
                    f"tapeSpeed={tape_speed} is outside allowed range {TAPE_SPEED_MIN}..{TAPE_SPEED_MAX}"
                )
            if abs(tape_speed - 1.0) > 1e-3:
                input_sr = _read_wav_sample_rate(wav_path)
                target_sr = int(round(input_sr * tape_speed))
                af_filters.append(f"asetrate={target_sr},aresample=48000")
        bass_db = float(prof.get("bassGainDb", 0.0) or 0.0)
        if abs(bass_db) > 1e-3:
            af_filters.append(f"bass=g={bass_db:.2f}:f=180")
        treble_db = float(prof.get("trebleGainDb", 0.0) or 0.0)
        if abs(treble_db) > 1e-3:
            af_filters.append(f"treble=g={treble_db:.2f}:f=4500")

    tmp_mp3 = mp3_path.with_name(f".{mp3_path.stem}.tmp.mp3")
    cmd = ["ffmpeg", "-y", "-i", str(wav_path)]
    if af_filters:
        cmd += ["-af", ",".join(af_filters)]
    cmd += ["-f", "mp3", "-ar", "48000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "192k", str(tmp_mp3)]

    proc = subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        tmp_mp3.unlink(missing_ok=True)
        raise RuntimeError(f"FFmpeg WAV->MP3 failed: {proc.stderr[-500:]}")
    tmp_mp3.replace(mp3_path)


def generate_episode_audio(
    project_dir: Path,
    ep_id: str,
    force: bool = False,
    only_scenes: set[int] | None = None,
) -> None:
    import soundfile as sf
    from chatterbox_bridge import ChatterboxLocalSession
    from orpheus_engine import OrpheusLocalSession

    plugin_dir = Path(__file__).resolve().parent.parent
    cfg_path = project_dir / "story_config.json"
    ep_dir = project_dir / "episodes" / ep_id
    ep_json = ep_dir / "episode.json"
    audio_dir = ep_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
    audio_cfg = cfg.get("audio", {})
    cast = audio_cfg.get("orpheusCast", {})
    default_prof = cast.get("narrator", {"voice": "dan", "temperature": 0.55})

    if cfg_path.exists():
        errors, warnings = lint_episode(project_dir, ep_id)
        cast_errors = [e for e in errors if "[AUDIO-CAST]" in e]
        if cast_errors:
            print("\n[BLOCKING AUDIO-CAST ERRORS] Fix story_config.json before generating audio:")
            for e in cast_errors:
                print(f"  - {e}")
            sys.exit(2)
        tts_issues = [e for e in errors if "[TTS" in e] + [w for w in warnings if "[TTS" in w]
        if tts_issues:
            print("\n[TTS PRONUNCIATION WARNINGS] Review/fix before final export:")
            for w in tts_issues:
                print(f"  - {w}")
            print()

    data = json.loads(ep_json.read_text(encoding="utf-8-sig"))
    scenes = data.get("scenes", [])

    orpheus_jobs: list[tuple[int, str, dict, str, Path]] = []
    chatterbox_jobs: list[tuple[int, str, dict, str, Path, Path]] = []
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

        speaker = str(sc.get("speaker", "narrator")).strip().lower()
        prof = cast.get(speaker, default_prof)
        spoken = (sc.get("speechText") or sc.get("text", "")).strip()
        ref_path = _resolve_clone_ref(prof, project_dir)

        if ref_path is not None:
            if not ref_path.is_file():
                print(f"  [FAIL] {out_path.name} (voiceCloneRef missing: {ref_path})")
                failed.append(num)
                continue
            chatterbox_jobs.append((num, speaker, prof, spoken, ref_path, out_path))
        else:
            orpheus_jobs.append((num, speaker, prof, spoken, out_path))

    print(
        f"Generating narration for {ep_id}: "
        f"{len(orpheus_jobs)} Orpheus scene(s), {len(chatterbox_jobs)} Chatterbox-Turbo custom-voice scene(s)..."
    )

    with tempfile.TemporaryDirectory(prefix="story_audio_") as tmp_str:
        tmp = Path(tmp_str)

        # Pass 1: Orpheus 3B (Vulkan GPU) — only boots if >=1 default-Orpheus scene is queued
        if orpheus_jobs:
            need_vram_release = len(chatterbox_jobs) > 0
            with OrpheusLocalSession(plugin_dir / ".models", allow_reuse=not need_vram_release) as session:
                for num, speaker, prof, spoken, out_path in orpheus_jobs:
                    voice = prof.get("voice", default_prof.get("voice", "dan"))
                    temp = float(prof.get("temperature", 0.6))
                    try:
                        samples, sr = session.synthesize(spoken, voice=voice, temperature=temp)
                        wav_tmp = tmp / f"scene_{num:02d}_orpheus.wav"
                        sf.write(str(wav_tmp), samples, sr)
                        wav_to_mp3(wav_tmp, out_path, prof, allow_tape_speed=True)
                        extra = (
                            f", tapeSpeed={prof['tapeSpeed']}"
                            if prof.get("tapeSpeed") not in (None, 1, 1.0)
                            else ""
                        )
                        print(f"  [OK] {out_path.name} ({speaker} -> orpheus:{voice}, temp={temp}{extra})")
                        ok_count += 1
                    except Exception as exc:
                        print(f"  [FAIL] {out_path.name} ({type(exc).__name__}: {exc})")
                        failed.append(num)

        # Pass 2: Chatterbox-Turbo (ROCm/CUDA/MPS GPU) — loads ONCE after Orpheus frees 100% VRAM
        if chatterbox_jobs:
            with ChatterboxLocalSession(plugin_dir) as cb:
                for num, speaker, prof, spoken, ref_path, out_path in chatterbox_jobs:
                    try:
                        wav_tmp = tmp / f"scene_{num:02d}_chatterbox.wav"
                        info = cb.synthesize(spoken, ref_audio=ref_path, out_wav=wav_tmp)
                        wav_to_mp3(wav_tmp, out_path, prof, allow_tape_speed=False)
                        print(
                            f"  [OK] {out_path.name} ({speaker} -> chatterbox:{ref_path.name}, "
                            f"{info.get('duration_sec', '?')}s in {info.get('gen_sec', '?')}s)"
                        )
                        ok_count += 1
                    except Exception as exc:
                        print(f"  [FAIL] {out_path.name} ({type(exc).__name__}: {exc})")
                        failed.append(num)

    target_total = len(only_scenes) if only_scenes is not None else len(scenes)
    print(f"Finished: {ok_count}/{target_total} scenes ready. Failed: {failed}")
    if failed:
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate multi-character narration for a story episode")
    parser.add_argument("project_dir", help="Path to project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    parser.add_argument("--force", action="store_true", help="Regenerate all scenes even if mp3 exists")
    parser.add_argument("--scenes", default="", help="Comma-separated scene numbers to regenerate, e.g. 5,9,23")
    args = parser.parse_args()

    only = {int(x.strip()) for x in args.scenes.split(",") if x.strip()} if args.scenes else None
    generate_episode_audio(
        Path(args.project_dir).resolve(),
        args.episode,
        force=args.force,
        only_scenes=only,
    )


if __name__ == "__main__":
    main()
