"""CLI: run the voice loop or test its individual stages."""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import time

from . import __version__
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
