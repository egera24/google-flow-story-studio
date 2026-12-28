"""
Google Flow Story Studio — Multi-Character Expressive Storytelling Narration Generator (0 Credits)
Supports:
  1. "kokoro" (DEFAULT) — 100% OFFLINE Kokoro-82M via kokoro-onnx (warm audiobook cadence,
     distinct character voices, voice blending, natural sentence/clause pauses, zero rate limits).
  2. "orpheus" (EXPRESSIVE GPU) — 100% OFFLINE Orpheus 3B via Vulkan llama-server + SNAC 24kHz
     with native inline emotion tags (<gasp>, <sigh>, <chuckle>, <laugh>, etc.).
  3. "edge_tts" (FALLBACK) — Cloud Microsoft neural voices upgraded with per-character casting.

Reads audio.engine and audio.cast / orpheusCast / edgeCast from <project_dir>/story_config.json
and maps each scene's "speaker" field ("narrator", "steve", "crumb", "clara", etc.) to its own voice!

Usage:
    python generate_audio.py <project_dir> <ep01>
    python generate_audio.py <project_dir> <ep01> --force
    python generate_audio.py <project_dir> <ep01> --scenes 5,9,18
    python generate_audio.py <project_dir> <ep01> --engine kokoro --force
"""

from __future__ import annotations

from _venv_bootstrap import ensure_plugin_venv

ensure_plugin_venv()

import argparse
import asyncio
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
import wave
from pathlib import Path

from lint_prompts import lint_episode

EMOTION_TAG_RE = re.compile(r"<(?:gasp|sigh|chuckle|laugh|groan|sniffle|cough|yawn)>\s*", re.IGNORECASE)


def _strip_emotion_tags(text: str) -> str:
    return EMOTION_TAG_RE.sub("", text).strip()

KOKORO_RELEASE_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
KOKORO_MODEL_FILE = "kokoro-v1.0.onnx"
KOKORO_VOICES_FILE = "voices-v1.0.bin"


def ensure_kokoro_models(models_dir: Path) -> tuple[Path, Path]:
    models_dir.mkdir(parents=True, exist_ok=True)
    model_path = models_dir / KOKORO_MODEL_FILE
    voices_path = models_dir / KOKORO_VOICES_FILE

    for fname, fpath in [(KOKORO_MODEL_FILE, model_path), (KOKORO_VOICES_FILE, voices_path)]:
        if fpath.exists() and fpath.stat().st_size > 1_000_000:
            continue
        url = f"{KOKORO_RELEASE_BASE}/{fname}"
        print(f"Downloading offline Kokoro-82M asset ({fname}) — one-time download...")
        tmp = fpath.with_suffix(fpath.suffix + ".part")
        urllib.request.urlretrieve(url, str(tmp))
        tmp.replace(fpath)
        print(f"  [OK] Saved {fpath} ({fpath.stat().st_size / (1024*1024):.1f} MB)")

    return model_path, voices_path


def resolve_kokoro_voice(kokoro_obj, voice_spec: str):
    """Supports either a single voice name ('bm_george') or weighted blend ('bm_george:0.7,am_adam:0.3')."""
    if "," not in voice_spec:
        return voice_spec.strip()
    blended = None
    total_w = 0.0
    for part in voice_spec.split(","):
        if ":" in part:
            name, w_str = part.split(":", 1)
            w = float(w_str.strip())
        else:
            name, w = part, 1.0
        style = kokoro_obj.get_voice_style(name.strip())
        blended = style * w if blended is None else blended + (style * w)
        total_w += w
    return blended / max(total_w, 1e-6)


TAPE_SPEED_MIN = 0.85
TAPE_SPEED_MAX = 1.08


def _read_wav_sample_rate(wav_path: Path) -> int:
    try:
        with wave.open(str(wav_path), "rb") as wf:
            return int(wf.getframerate())
    except wave.Error:
        import soundfile as sf
        return int(sf.info(str(wav_path)).samplerate)


def _apply_optional_voice_clone(
    wav_tmp: Path,
    prof: dict | None,
    project_dir: Path | None,
    tmp_dir: Path,
    scene_num: int,
) -> tuple[Path, str | None]:
    if not prof:
        return wav_tmp, None
    ref_raw = str(prof.get("voiceCloneRef", "") or "").strip()
    if not ref_raw:
        return wav_tmp, None

    ref_path = Path(ref_raw)
    if not ref_path.is_absolute():
        if project_dir is None:
            raise ValueError(f"Cannot resolve relative voiceCloneRef '{ref_raw}' without project_dir")
        ref_path = (project_dir / ref_path).resolve()

    steps = int(prof.get("voiceCloneSteps", 25) or 25)
    f0_cond = bool(prof.get("voiceCloneF0", False))

    from seedvc_bridge import convert_voice

    cloned_wav = tmp_dir / f"scene_{scene_num:02d}_seedvc.wav"
    convert_voice(wav_tmp, ref_path, cloned_wav, diffusion_steps=steps, f0_condition=f0_cond)
    return cloned_wav, f"seedvc:{ref_path.name}@{steps}"


def wav_to_mp3(
    wav_path: Path,
    mp3_path: Path,
    prof: dict | None = None,
    source_engine: str = "kokoro",
) -> None:
    _ = source_engine
    af_filters: list[str] = []
    if prof:
        if prof.get("pitchSemitones") is not None and abs(float(prof.get("pitchSemitones") or 0.0)) > 1e-3:
            print(
                "  [AUDIO-GUARD] Ignoring deprecated pitchSemitones (rubberband removed due to robotic artifacts); "
                "use analog tapeSpeed (0.85..1.08) or voiceCloneRef instead."
            )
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

    cmd = ["ffmpeg", "-y", "-i", str(wav_path)]
    if af_filters:
        cmd += ["-af", ",".join(af_filters)]
    cmd += ["-ar", "48000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_path)]

    proc = subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg WAV->MP3 failed: {proc.stderr[-500:]}")


def generate_orpheus(
    scenes: list[dict],
    audio_dir: Path,
    audio_cfg: dict,
    force: bool,
    only_scenes: set[int] | None,
    project_dir: Path | None = None,
) -> tuple[int, list[int]]:
    import soundfile as sf
    from orpheus_engine import OrpheusLocalSession

    plugin_dir = Path(__file__).resolve().parent.parent
    cast = audio_cfg.get("orpheusCast", {})
    kokoro_cast = audio_cfg.get("cast", {})
    default_prof = cast.get("narrator", {"voice": "dan", "temperature": 0.55})
    kokoro_obj = None

    ok_count = 0
    failed: list[int] = []
    with OrpheusLocalSession(plugin_dir / ".models") as session, tempfile.TemporaryDirectory(prefix="orpheus_tts_") as tmp_str:
        tmp = Path(tmp_str)
        for sc in scenes:
            num = int(sc["scene"])
            if only_scenes is not None and num not in only_scenes:
                continue
            out_path = audio_dir / f"scene_{num:02d}.mp3"
            if not force and only_scenes is None and out_path.exists() and out_path.stat().st_size > 1000:
                print(f"  [SKIP] {out_path.name}")
                ok_count += 1
                continue

            speaker = str(sc.get("speaker", "narrator")).lower()
            prof = cast.get(speaker, default_prof)
            char_engine = str(prof.get("engine", "orpheus")).lower()

            if char_engine == "kokoro":
                try:
                    if kokoro_obj is None:
                        from kokoro_onnx import Kokoro
                        model_path, voices_path = ensure_kokoro_models(plugin_dir / ".models" / "kokoro")
                        kokoro_obj = Kokoro(str(model_path), str(voices_path))
                    k_prof = {**kokoro_cast.get(speaker, {}), **prof}
                    voice_spec = k_prof.get("voice", "am_onyx")
                    speed = float(k_prof.get("speed", 0.90))
                    lang = k_prof.get("lang", "en-us")
                    s_pause = float(k_prof.get("sentence_pause", 0.34))
                    c_pause = float(k_prof.get("clause_pause", 0.14))
                    voice_val = resolve_kokoro_voice(kokoro_obj, voice_spec)
                    spoken = _strip_emotion_tags(sc.get("speechText") or sc.get("text", ""))
                    samples, sr = kokoro_obj.create(
                        spoken,
                        voice=voice_val,
                        speed=speed,
                        lang=lang,
                        sentence_pause=s_pause,
                        clause_pause=c_pause,
                    )
                    wav_tmp = tmp / f"scene_{num:02d}.wav"
                    sf.write(str(wav_tmp), samples, sr)
                    wav_final, clone_tag = _apply_optional_voice_clone(wav_tmp, k_prof, project_dir, tmp, num)
                    wav_to_mp3(wav_final, out_path, k_prof, source_engine="kokoro")
                    extra = f", {clone_tag}" if clone_tag else (f", tapeSpeed={k_prof['tapeSpeed']}" if k_prof.get("tapeSpeed") not in (None, 1, 1.0) else "")
                    print(f"  [OK] {out_path.name} ({speaker} -> kokoro:{voice_spec}, speed={speed}{extra})")
                    ok_count += 1
                except Exception as exc:
                    print(f"  [FAIL] {out_path.name} ({type(exc).__name__}: {exc})")
                    failed.append(num)
                continue

            voice = prof.get("voice", default_prof.get("voice", "dan"))
            temp = float(prof.get("temperature", 0.6))
            spoken = (sc.get("speechText") or sc.get("text", "")).strip()

            try:
                samples, sr = session.synthesize(spoken, voice=voice, temperature=temp)
                wav_tmp = tmp / f"scene_{num:02d}.wav"
                sf.write(str(wav_tmp), samples, sr)
                wav_final, clone_tag = _apply_optional_voice_clone(wav_tmp, prof, project_dir, tmp, num)
                wav_to_mp3(wav_final, out_path, prof, source_engine="orpheus")
                extra = f", {clone_tag}" if clone_tag else (f", tapeSpeed={prof['tapeSpeed']}" if prof.get("tapeSpeed") not in (None, 1, 1.0) else "")
                print(f"  [OK] {out_path.name} ({speaker} -> orpheus:{voice}, temp={temp}{extra})")
                ok_count += 1
            except Exception as exc:
                print(f"  [FAIL] {out_path.name} ({type(exc).__name__}: {exc})")
                failed.append(num)
    return ok_count, failed


def generate_kokoro(
    scenes: list[dict],
    audio_dir: Path,
    audio_cfg: dict,
    force: bool,
    only_scenes: set[int] | None,
    project_dir: Path | None = None,
) -> tuple[int, list[int]]:
    import soundfile as sf
    from kokoro_onnx import Kokoro

    plugin_dir = Path(__file__).resolve().parent.parent
    model_path, voices_path = ensure_kokoro_models(plugin_dir / ".models" / "kokoro")
    kokoro = Kokoro(str(model_path), str(voices_path))

    cast = audio_cfg.get("cast", {})
    default_profile = cast.get(
        "narrator",
        {
            "voice": audio_cfg.get("kokoroVoice", "bm_george"),
            "speed": float(audio_cfg.get("kokoroSpeed", 0.96)),
            "lang": audio_cfg.get("kokoroLang", "en-gb"),
            "sentence_pause": 0.36,
            "clause_pause": 0.14,
        },
    )

    ok_count = 0
    failed: list[int] = []
    with tempfile.TemporaryDirectory(prefix="kokoro_tts_") as tmp_str:
        tmp = Path(tmp_str)
        for sc in scenes:
            num = int(sc["scene"])
            if only_scenes is not None and num not in only_scenes:
                continue
            out_path = audio_dir / f"scene_{num:02d}.mp3"
            if not force and only_scenes is None and out_path.exists() and out_path.stat().st_size > 1000:
                print(f"  [SKIP] {out_path.name}")
                ok_count += 1
                continue

            speaker = str(sc.get("speaker", "narrator")).lower()
            prof = cast.get(speaker, default_profile)
            voice_spec = prof.get("voice", default_profile["voice"])
            speed = float(prof.get("speed", 1.0))
            lang = prof.get("lang", "en-us")
            s_pause = float(prof.get("sentence_pause", 0.30))
            c_pause = float(prof.get("clause_pause", 0.12))

            try:
                voice_val = resolve_kokoro_voice(kokoro, voice_spec)
                spoken = _strip_emotion_tags(sc.get("speechText") or sc.get("text", ""))
                samples, sr = kokoro.create(
                    spoken,
                    voice=voice_val,
                    speed=speed,
                    lang=lang,
                    sentence_pause=s_pause,
                    clause_pause=c_pause,
                )
                wav_tmp = tmp / f"scene_{num:02d}.wav"
                sf.write(str(wav_tmp), samples, sr)
                wav_final, clone_tag = _apply_optional_voice_clone(wav_tmp, prof, project_dir, tmp, num)
                wav_to_mp3(wav_final, out_path, prof, source_engine="kokoro")
                extra = f", {clone_tag}" if clone_tag else (f", tapeSpeed={prof['tapeSpeed']}" if prof.get("tapeSpeed") not in (None, 1, 1.0) else "")
                print(f"  [OK] {out_path.name} ({speaker} -> {voice_spec}, speed={speed}{extra})")
                ok_count += 1
            except Exception as exc:
                print(f"  [FAIL] {out_path.name} ({type(exc).__name__}: {exc})")
                failed.append(num)
    return ok_count, failed


async def synth_edge_scene(text: str, voice: str, rate: str, pitch: str, out_path: Path) -> bool:
    import edge_tts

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


async def generate_edge(
    scenes: list[dict],
    audio_dir: Path,
    audio_cfg: dict,
    force: bool,
    only_scenes: set[int] | None,
) -> tuple[int, list[int]]:
    edge_cast = audio_cfg.get("edgeCast", {})
    default_voice = audio_cfg.get("voice", "en-GB-RyanNeural")
    default_rate = audio_cfg.get("rate", "-3%")
    default_pitch = audio_cfg.get("pitch", "-2Hz")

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

        speaker = str(sc.get("speaker", "narrator")).lower()
        prof = edge_cast.get(speaker, {})
        voice = prof.get("voice", default_voice)
        rate = prof.get("rate", default_rate)
        pitch = prof.get("pitch", default_pitch)

        spoken = _strip_emotion_tags(sc.get("speechText") or sc.get("text", ""))
        ok = await synth_edge_scene(spoken, voice, rate, pitch, out_path)
        if ok:
            print(f"  [OK] {out_path.name} ({speaker} -> {voice})")
            ok_count += 1
        else:
            print(f"  [FAIL] {out_path.name}")
            failed.append(num)
        await asyncio.sleep(1.4)
    return ok_count, failed


def generate_episode_audio(
    project_dir: Path,
    ep_id: str,
    force: bool = False,
    only_scenes: set[int] | None = None,
    engine_override: str | None = None,
) -> None:
    cfg_path = project_dir / "story_config.json"
    ep_dir = project_dir / "episodes" / ep_id
    ep_json = ep_dir / "episode.json"
    audio_dir = ep_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
    audio_cfg = cfg.get("audio", {})
    engine = (engine_override or audio_cfg.get("engine", "kokoro")).lower()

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
    print(f"Generating multi-character narration [engine={engine}] for {ep_id} ({len(scenes)} scenes)...")

    if engine == "orpheus":
        ok_count, failed = generate_orpheus(scenes, audio_dir, audio_cfg, force, only_scenes, project_dir=project_dir)
    elif engine == "kokoro":
        ok_count, failed = generate_kokoro(scenes, audio_dir, audio_cfg, force, only_scenes, project_dir=project_dir)
    else:
        ok_count, failed = asyncio.run(generate_edge(scenes, audio_dir, audio_cfg, force, only_scenes))

    target_total = len(only_scenes) if only_scenes is not None else len(scenes)
    print(f"Finished: {ok_count}/{target_total} scenes ready. Failed: {failed}")
    if failed:
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate multi-character narration for a story episode")
    parser.add_argument("project_dir", help="Path to project directory containing story_config.json")
    parser.add_argument("episode", help="Episode ID, e.g. ep01")
    parser.add_argument("--force", action="store_true", help="Regenerate all scenes even if mp3 exists")
    parser.add_argument("--scenes", default="", help="Comma-separated scene numbers to regenerate, e.g. 5,9,18")
    parser.add_argument("--engine", choices=["orpheus", "kokoro", "edge_tts"], default=None, help="Override audio engine")
    args = parser.parse_args()

    only = {int(x.strip()) for x in args.scenes.split(",") if x.strip()} if args.scenes else None
    generate_episode_audio(
        Path(args.project_dir).resolve(),
        args.episode,
        force=args.force,
        only_scenes=only,
        engine_override=args.engine,
    )


if __name__ == "__main__":
    main()
