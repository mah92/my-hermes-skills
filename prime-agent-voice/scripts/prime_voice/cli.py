"""CLI: run the voice loop or test its individual stages."""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time

from . import __version__
from .config import ROOT
from .config import Config
from .engine import Hooks, VoiceEngine, setup_logging

log = logging.getLogger("prime_voice.cli")


def _read_wav(path: str, rate: int = 16000):
    import numpy as np
    import soundfile as sf

    samples, sr = sf.read(path, dtype="float32")
    if samples.ndim == 2:
        samples = samples[:, 0]
    if sr != rate:
        import scipy.signal

        samples = scipy.signal.resample(samples, int(len(samples) * rate / sr))
    return np.asarray(samples, dtype="float32")


def cmd_list_devices(_args, _cfg) -> int:
    from .audio import list_devices

    print(list_devices())
    return 0


def cmd_calibrate(args, cfg) -> int:
    from .audio import SourceSpec, probe

    spec = SourceSpec.parse(args.source or cfg["audio"]["source"])
    stats = probe(spec, seconds=args.seconds, rate=int(cfg["audio"]["sample_rate"]))
    print(json.dumps({"source": str(spec), **stats}, ensure_ascii=False, indent=2))
    return 0 if stats.get("ok") else 1


def cmd_test_asr(args, cfg) -> int:
    from .asr import AsrPipeline

    audio = _read_wav(args.wav)
    print(f"audio: {len(audio)/16000:.2f}s")
    t0 = time.time()
    pipe = AsrPipeline(cfg["asr"])
    print(f"models loaded in {time.time()-t0:.2f}s")
    t0 = time.time()
    text = pipe.finish(audio)
    print(f"final ({time.time()-t0:.2f}s): {text}")
    return 0 if text else 2


def cmd_test_agent(args, cfg) -> int:
    from .agent import PrimeAgent

    agent = PrimeAgent(cfg["agent"])
    print("command:", " ".join(agent.build_command("<prompt>")))
    t0 = time.time()
    answer = agent.ask(args.text)
    print(f"answer ({time.time()-t0:.1f}s):\n{answer}")
    return 0 if answer else 2


def cmd_test_tts(args, cfg) -> int:
    from .tts import ChatterboxTts, clean_for_speech

    tts = ChatterboxTts(cfg["tts"])
    print("spoken text:", clean_for_speech(args.text))
    played = tts.speak(args.text)
    print("played:", played)
    return 0 if played else 2


def cmd_run(args, cfg) -> int:
    hooks = Hooks(
        on_state=lambda name, info: print(f"[state] {name} {info if info else ''}".rstrip(), flush=True),
        on_partial=lambda text: print(f"[asr] {text}", flush=True),
        on_utterance=lambda text, info: print(f"\n[you] {text}", flush=True),
        on_answer=lambda text: print(f"\n[agent] {text}\n", flush=True),
        on_error=lambda message: print(f"[error] {message}", file=sys.stderr, flush=True),
    )
    try:
        engine = VoiceEngine(cfg, hooks=hooks, once=args.once)
    except Exception as exc:  # noqa: BLE001 - startup failures must be one clear line
        print(f"[fatal] {exc}", file=sys.stderr, flush=True)
        return 1

    def _shutdown(*_sig):
        print("\nstopping...", flush=True)
        engine.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    engine.run()
    return 0


def cmd_simulate(args, cfg) -> int:
    """End-to-end run with a wav file standing in for the microphone."""
    hooks = Hooks(
        on_state=lambda name, info: print(f"[state] {name} {info if info else ''}".rstrip(), flush=True),
        on_partial=lambda text: print(f"[asr] {text}", flush=True),
        on_utterance=lambda text, info: print(f"\n[you] {text}", flush=True),
        on_answer=lambda text: print(f"\n[agent] {text}\n", flush=True),
        on_error=lambda message: print(f"[error] {message}", file=sys.stderr, flush=True),
    )
    engine = VoiceEngine(cfg, hooks=hooks, once=True, wav=args.wav,
                         realtime=not args.fast, play=not args.no_play)
    engine.run()
    return 0


# ---------------------------------------------------------------- voice gallery
def _load_16k(path: str):
    """Read any audio file as float32 mono 16 kHz (ogg/wav/flac/mp3; no m4a/aac)."""
    import soundfile as sf
    import scipy.signal as sg
    if not os.path.isfile(os.path.expanduser(path)):
        raise SystemExit(f"[fatal] no such audio file: {path}")
    try:
        data, rate = sf.read(os.path.expanduser(path), dtype="float32")
    except Exception as exc:                                # noqa: BLE001
        raise SystemExit(f"[fatal] cannot read {path}: {exc} "
                         "(soundfile handles wav/ogg/flac/mp3, not m4a/aac)") from exc
    if getattr(data, "ndim", 1) > 1:
        data = data.mean(axis=1)
    if rate != 16000:
        data = sg.resample_poly(data, 16000, rate).astype("float32")
    return data


def _embedder(cfg):
    from .speaker import DEFAULT_MODEL, SpeakerEmbedder
    sp = cfg.raw.get("speaker") or {}
    model = sp.get("model") or str(ROOT / "models" / "speaker" / DEFAULT_MODEL)
    emb = SpeakerEmbedder(model)
    if not emb.available:
        raise SystemExit(f"[fatal] speaker model not found: {model}")
    return emb


def _quality(samples, rate: int = 16000) -> str | None:
    """Reject obviously unusable enrolment audio before it pollutes the gallery."""
    from .audio import dbfs
    import numpy as np
    seconds = len(samples) / float(rate)
    if seconds < 1.5:
        return f"too short ({seconds:.1f}s); read the whole sentence"
    arr = np.asarray(samples)
    level = dbfs(arr)
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    if peak >= 0.99:
        return f"clipping (peak {peak:.2f} of full scale); lower the input gain"
    if level < -45:
        return f"too quiet ({level:.1f} dBFS); move closer to the microphone"
    if level > -6:
        return f"too loud / clipping ({level:.1f} dBFS); step back a little"
    return None


def _gallery_path(cfg) -> str:
    return (cfg.raw.get("gallery") or {}).get("path") or str(ROOT / "gallery" / "speakers.json")


def cmd_gallery_add(args, cfg) -> int:
    from . import gallery as gallery_mod
    if not (args.name or "").strip():
        print("[fatal] empty speaker name")
        return 2
    samples = _load_16k(args.wav)
    bad = _quality(samples)
    if bad:
        print(f"[rejected] {bad}")
        return 2
    emb = _embedder(cfg)
    vec = emb.embed(samples, 16000)
    entry = gallery_mod.add_sample(_gallery_path(cfg), args.name, vec,
                                   model=os.path.basename(emb.model_path),
                                   audio=os.path.abspath(args.wav),
                                   duration_s=len(samples) / 16000)
    print(f"[added] {args.name}: {len(entry['samples'])} sample(s), "
          f"file {_gallery_path(cfg)}")
    return 0


def cmd_gallery_who(args, cfg) -> int:
    from . import gallery as gallery_mod
    samples = _load_16k(args.wav)
    vec = _embedder(cfg).embed(samples, 16000)
    data = gallery_mod.load(_gallery_path(cfg))
    if not data.get("speakers"):
        print("[empty] the gallery has no speakers yet")
        return 1
    best = gallery_mod.identify(data, vec, 0.0)          # top match, ignore the cut
    ranked = sorted(
        ((name, gallery_mod.cosine(vec, e.get("centroid") or []))
         for name, e in data["speakers"].items()), key=lambda x: -x[1])
    for name, score in ranked:
        mark = "  <-- best" if best and name == best["name"] else ""
        print(f"  {name:20} {score:.3f}{mark}")
    cut = float((cfg.raw.get("gallery") or {}).get("threshold", 0.55))
    verdict = best["name"] if best and best["score"] >= cut else "unknown"
    print(f"[result] {verdict} (cut {cut})")
    return 0


def cmd_gallery_list(args, cfg) -> int:
    from . import gallery as gallery_mod
    path = _gallery_path(cfg)
    data = gallery_mod.load(path)
    rows = gallery_mod.summary(data)
    print(f"[gallery] {path}")
    if not rows:
        print("  (empty)")
        return 0
    for r in rows:
        cons = "" if r["consistency"] is None else f"  consistency {r['consistency']:.2f}"
        print(f"  {r['name']:20} samples {r['samples']}  {r['seconds']:.1f}s{cons}")
    return 0


def cmd_gallery_remove(args, cfg) -> int:
    from . import gallery as gallery_mod
    ok = gallery_mod.remove(_gallery_path(cfg), args.name)
    print(("[removed] " if ok else "[not found] ") + args.name)
    return 0 if ok else 1


def _incoming_dir(cfg) -> str:
    """Scratch directory for enrolment takes: written, quality-checked, then deleted.

    Any take left behind by a killed enrolment is removed here, so a crash cannot leave
    audio on disk for longer than the next enrolment.
    """
    path = os.path.join(os.path.dirname(_gallery_path(cfg)), ".incoming")
    os.makedirs(path, mode=0o700, exist_ok=True)
    for name in os.listdir(path):
        try:
            os.remove(os.path.join(path, name))
        except OSError:
            pass
    return path


def _drop_incoming(path: str) -> None:
    """Remove the scratch directory entirely once enrolment is over."""
    for name in os.listdir(path) if os.path.isdir(path) else []:
        try:
            os.remove(os.path.join(path, name))
        except OSError:
            pass
    try:
        os.rmdir(path)
    except OSError:
        pass


def _enrol_take(path_gallery: str, name: str, samples, emb, source: str) -> bool:
    """Quality-check one take, embed it, store the vector, and delete the audio again."""
    from . import gallery as gallery_mod
    bad = _quality(samples)
    if bad:
        print(f"  rejected: {bad}")
        return False
    gallery_mod.add_sample(path_gallery, name, emb.embed(samples, 16000),
                           model=os.path.basename(emb.model_path),
                           audio=source, duration_s=len(samples) / 16000)
    print(f"  accepted ({len(samples) / 16000:.1f}s) — audio not kept")
    return True


def cmd_gallery_intro(args, cfg) -> int:
    """Read the enrolment instructions (and the sentence) out loud, once, then stop."""
    from . import gallery as gallery_mod
    from .tts import ChatterboxTts
    name = (args.name or "").strip() or "دوست من"
    sentence = gallery_mod.ENROL_TEXT.format(name=name)
    spoken = gallery_mod.ENROL_INTRO
    if getattr(args, "with_text", False):
        spoken += f" جمله این است: {sentence}"
    print(spoken)
    if not args.no_tts:
        ChatterboxTts(cfg["tts"]).speak(spoken)
    return 0


def cmd_gallery_enroll(args, cfg) -> int:
    """Interactive enrolment: speak the sentence `takes` times, get a named voice."""
    from . import gallery as gallery_mod
    from .audio import AudioSource, EnergyGate, SourceSpec, UtteranceSegmenter, dbfs
    from .tts import ChatterboxTts

    a = cfg["audio"]
    name = (args.name or "").strip()
    if not name:
        print("[fatal] empty speaker name")
        return 2
    sentence = gallery_mod.ENROL_TEXT.format(name=name)
    emb = _embedder(cfg)
    path = _gallery_path(cfg)

    # non-interactive path: enrol straight from files (no microphone needed)
    if getattr(args, "wav", None):
        got = 0
        for wav in args.wav:
            samples = _load_16k(wav)
            print(f"[{os.path.basename(wav)}]")
            if _enrol_take(path, name, samples, emb, "(supplied file, not copied)"):
                got += 1
        print(f"[done] {name}: {got} sample(s) -> {path}")
        return 0 if got else 1

    spec = SourceSpec.parse(args.source or a["source"])
    takes = max(1, args.takes)
    tts = ChatterboxTts(cfg["tts"])

    # the instructions are read out exactly once, before the first take
    intro = gallery_mod.ENROL_INTRO
    print(f"[instructions] {intro}")
    if not args.no_tts:
        try:
            tts.speak(intro)
        except Exception as exc:                            # noqa: BLE001
            print(f"  (tts skipped: {exc})")

    got = 0
    with AudioSource(spec, rate=int(a["sample_rate"]), frame_ms=int(a["frame_ms"])) as src:
        gate = EnergyGate(a)
        # same calibration as the engine: collect real frames, stop early on a dead source
        frames_needed = max(5, int(int(a["calibrate_ms"]) / int(a["frame_ms"])))
        levels = []
        for _ in range(frames_needed):
            frame = src.read_frame()
            if frame is None:
                break
            levels.append(dbfs(frame))
        gate.calibrate(levels)
        seg = UtteranceSegmenter(a, gate)
        while got < takes:
            print(f"[take {got + 1}/{takes}] read this: {sentence}")
            if not args.no_tts:
                try:
                    tts.speak(sentence)
                except Exception as exc:                    # noqa: BLE001
                    print(f"  (tts skipped: {exc})")
            print("  ... listening")
            event = None
            while event is None:
                frame = src.read_frame()
                if frame is None:
                    break
                event = seg.feed(frame, dbfs(frame))
            if not event:
                break
            # the take exists on disk only long enough to be checked and embedded
            take = os.path.join(_incoming_dir(cfg), f"take-{got + 1}-{os.getpid()}.wav")
            try:
                import soundfile as sf
                sf.write(take, event["audio"], int(a["sample_rate"]), subtype="PCM_16")
                samples = _load_16k(take)
                if _enrol_take(path, name, samples, emb, "(microphone recording, deleted)"):
                    got += 1
            finally:
                try:
                    os.remove(take)
                except OSError:
                    pass
                _drop_incoming(_incoming_dir(cfg))
    print(f"[done] {name}: {got} sample(s) -> {path}")
    if got:
        data = gallery_mod.load(path)
        print("[gallery]", ", ".join(r["name"] for r in gallery_mod.summary(data)))
    return 0 if got else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="prime-voice", description=__doc__)
    p.add_argument("--config", default=None, help="path to config.json")
    p.add_argument("--version", action="version", version=f"prime-voice {__version__}")
    sub = p.add_subparsers(dest="command")

    run = sub.add_parser("run", help="run the voice loop (default)")
    run.add_argument("--once", action="store_true", help="handle one utterance then exit")
    run.add_argument("--source", default=None, help="override audio.source, e.g. pulse:default")
    run.set_defaults(func=cmd_run)

    dev = sub.add_parser("devices", help="list capture devices")
    dev.set_defaults(func=cmd_list_devices)

    cal = sub.add_parser("calibrate", help="measure the noise floor of the microphone")
    cal.add_argument("--source", default=None)
    cal.add_argument("--seconds", type=float, default=3.0)
    cal.set_defaults(func=cmd_calibrate)

    asr = sub.add_parser("test-asr", help="transcribe a wav file")
    asr.add_argument("wav")
    asr.set_defaults(func=cmd_test_asr)

    ag = sub.add_parser("test-agent", help="ask Prime Agent directly")
    ag.add_argument("text")
    ag.set_defaults(func=cmd_test_agent)

    tt = sub.add_parser("test-tts", help="synthesize + play a sentence")
    tt.add_argument("text")
    tt.set_defaults(func=cmd_test_tts)

    sim = sub.add_parser("simulate", help="end-to-end run using a wav instead of the mic")
    sim.add_argument("wav")
    sim.add_argument("--fast", action="store_true", help="do not pace frames in realtime")
    sim.add_argument("--no-play", action="store_true",
                     help="do not play the answer through the speaker (testing)")
    sim.set_defaults(func=cmd_simulate)

    gal = sub.add_parser("gallery-list", help="list the enrolled voices")
    gal.set_defaults(func=cmd_gallery_list)

    ga = sub.add_parser("gallery-add", help="add a named voice from an audio file")
    ga.add_argument("name")
    ga.add_argument("wav")
    ga.set_defaults(func=cmd_gallery_add)

    gw = sub.add_parser("gallery-who", help="score an audio file against the gallery")
    gw.add_argument("wav")
    gw.set_defaults(func=cmd_gallery_who)

    gr = sub.add_parser("gallery-remove", help="forget a named voice")
    gr.add_argument("name")
    gr.set_defaults(func=cmd_gallery_remove)

    gi = sub.add_parser("gallery-intro", help="speak the enrolment instructions once")
    gi.add_argument("name", nargs="?", default="")
    gi.add_argument("--no-tts", action="store_true", help="print only, do not speak")
    gi.add_argument("--with-text", action="store_true",
                    help="also read the enrolment sentence out loud")
    gi.set_defaults(func=cmd_gallery_intro)

    ge = sub.add_parser("gallery-enroll", help="record a new voice from the microphone")
    ge.add_argument("name")
    ge.add_argument("--takes", type=int, default=3, help="how many recordings (default 3)")
    ge.add_argument("--source", default=None)
    ge.add_argument("--no-tts", action="store_true", help="print the sentence only")
    ge.add_argument("--wav", action="append", metavar="FILE",
                    help="enrol from audio files instead of the microphone (repeatable)")
    ge.set_defaults(func=cmd_gallery_enroll)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = Config.load(args.config)
    setup_logging(cfg)
    if getattr(args, "source", None):
        cfg.raw["audio"]["source"] = args.source
        cfg.raw["audio"]["sources"] = []
    func = getattr(args, "func", cmd_run)
    return func(args, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
