"""
 * FAAC Benchmark Suite — One-sided sound check
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.

 Does a loud channel survive next to a quiet one, in every decoder?

 The corpus is music with sound on both sides, so it says nothing about a joint
 stereo fault that only a one-sided recording shows: FAAC 3.2 lost the right channel
 of such files in xHE-AAC and every MOS gate passed. This encodes a few seconds of
 synthetic sound per case and looks at levels, lengths and decoder errors. It
 computes no MOS, which keeps it to seconds.

 The gate (compare_results.check_onesided) fails what the baseline got right.
"""

import argparse
import itertools
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import soundfile as sf

from codec_bench.decoders import default_faad3_path

RATE = 48000
SECONDS = 3
# The fault sets in once the encoder has settled, after about a second.
SETTLE_S = 1.5
END_S = 0.2
WINDOW_S = 0.05
LOST_DB = -6.0
SHORT_S = 0.05

# Profile, kbps. xHE-AAC has the most ways to join a pair, and low and high rates
# take different ones.
CONFIGS = [("lc", 128), ("he-v1", 48), ("xhe-aac", 48), ("xhe-aac", 96), ("xhe-aac", 160)]

# Decoders whose failures are shown but never gated.
REPORT_ONLY = {"FFmpeg"}


def _tone(freq, level):
    return level * np.sin(2 * np.pi * freq * np.arange(RATE * SECONDS) / RATE)


def make_cases():
    """{name: (stereo int16 samples, index of the loud channel)}"""
    rng = np.random.default_rng(1)
    chord = sum(_tone(f, 3000) for f in (229, 458, 841, 2368))
    loud = {"tone": _tone(458, 12000), "high": _tone(5200, 20000), "chord": chord}
    quiet = {"silence": np.zeros(RATE * SECONDS),
             "dither": rng.integers(-1, 2, RATE * SECONDS),
             "tone": _tone(1900, 430)}
    cases = {}
    for (ln, lv), (qn, qv), side in itertools.product(loud.items(), quiet.items(), (0, 1)):
        x = np.empty((RATE * SECONDS, 2), dtype=np.int16)
        x[:, side], x[:, 1 - side] = lv, qv
        cases[f"{ln} {'LR'[side]}, {qn} {'RL'[side]}"] = (x, side)
    return cases


def judge(ref, dec, rate, side):
    """What is wrong with the loud channel of a decode, or None."""
    if rate != RATE or dec.ndim != 2 or dec.shape[1] != 2:
        return f"decoded to {dec.shape[1] if dec.ndim == 2 else 1} channel(s) at {rate} Hz"
    if len(dec) < len(ref) - SHORT_S * RATE:
        return f"{len(dec) / RATE:.2f} s of {len(ref) / RATE:.2f} s decoded"
    n = int(WINDOW_S * RATE)
    first, last = int(SETTLE_S * RATE), int((SECONDS - END_S) * RATE)

    def levels(x):
        w = x[first:last, side].astype(np.float64)
        w = w[:len(w) // n * n].reshape(-1, n)
        return 10 * np.log10((w ** 2).mean(axis=1) + 1e-3)

    worst = float((levels(dec) - levels(ref)).min())
    return f"{worst:.0f} dB" if worst < LOST_DB else None


def decoders(faad_bin, every):
    """{name: command for (input, output)}; `every` adds what else is installed."""
    from codec_bench.decoders import (AFConvertDecoder, FAADDecoder, FDKDecoder, FFmpegDecoder, IttiamAACDecoder)
    import shutil
    found = {"FAAD": FAADDecoder("FAAD", faad_bin)}
    if every:
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
        for name, cls, path in (("FDK", FDKDecoder, os.path.join(here, "fdkdec")),
                                ("Ittiam", IttiamAACDecoder, os.path.join(here, "xaacdec")),
                                ("Apple", AFConvertDecoder, shutil.which("afconvert")),
                                ("FFmpeg", FFmpegDecoder, shutil.which("ffmpeg"))):
            if path and os.path.exists(path):
                found[name] = cls(name, path)
    return found


def decode_problem(decoder, stream, out, ref, side):
    cmd = decoder.get_decode_cmd(stream, out)
    res = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60)
    if res.returncode or not os.path.exists(out):
        return f"decoder failed (exit {res.returncode})"
    dec, rate = sf.read(out, dtype="int16", always_2d=True)
    return judge(ref, dec, rate, side)


def run(encoder_bin, faad_bin=None, every=False, workers=4):
    """{"cases": {"xhe-aac 96k: tone R, silence L": {"FAAD": None or what is wrong}}, ...} or {"skipped": why}"""
    try:
        faad_bin = faad_bin or default_faad3_path()
    except RuntimeError as e:
        return {"skipped": str(e)}
    if not os.path.exists(faad_bin):
        return {"skipped": f"no faad at {faad_bin}"}
    dec = decoders(faad_bin, every)
    cases = make_cases()
    block = {"decoders": list(dec), "cases": {}, "unsupported": []}
    with tempfile.TemporaryDirectory() as td:
        for i, (x, _) in enumerate(cases.values()):
            sf.write(os.path.join(td, f"{i}.wav"), x, RATE, subtype="PCM_16")

        def encode(i, profile, kbps, tag=""):
            out = os.path.join(td, f"{i}-{profile}-{kbps}{tag}.m4a")
            res = subprocess.run([encoder_bin, "--object-type", profile, "-b", str(kbps), "-o", out,
                                  os.path.join(td, f"{i}.wav")], capture_output=True, text=True, errors="replace", timeout=60)
            return out if not res.returncode and os.path.exists(out) and os.path.getsize(out) else None

        def one(job):
            (i, (name, (ref, side))), (profile, kbps) = job
            stream = encode(i, profile, kbps)
            if stream is None:
                return f"{profile} {kbps}k: {name}", {d: "encoder failed" for d in dec}
            return f"{profile} {kbps}k: {name}", {
                d: decode_problem(inst, stream, f"{stream}.{d}.wav", ref, side) for d, inst in dec.items()}

        # A build can leave a profile out; one that has it must encode every case.
        configs = []
        for profile, kbps in CONFIGS:
            if encode(0, profile, kbps, "-try"):
                configs.append((profile, kbps))
            else:
                block["unsupported"].append(f"{profile} {kbps}k")
        if not configs:
            return {"skipped": "the encoder has none of the profiles"}
        with ThreadPoolExecutor(workers) as pool:
            block["cases"] = dict(pool.map(one, itertools.product(enumerate(cases.items()), configs)))
    return block


def problems(block):
    """{decoder: {case: what is wrong}}, decoders without one included."""
    return {d: {c: r[d] for c, r in sorted(block["cases"].items()) if r.get(d)} for d in block["decoders"]}


def render(block):
    total = len(block["cases"])
    lines = ["### One-sided sounds", "",
             f"A loud channel next to a quiet one: {total} files, by decoder.", "",
             "| Decoder | Files that play right | Examples of what does not |", "|---|---:|---|"]
    for d, bad in problems(block).items():
        note = "; ".join(f"{c} ({w})" for c, w in list(bad.items())[:3]) or "–"
        lines.append(f"| {d}{' (report only)' if d in REPORT_ONLY else ''} | {total - len(bad)} of {total} | {note} |")
    if block["unsupported"]:
        lines += ["", "Not in this build: " + ", ".join(block["unsupported"])]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="One-sided sound check")
    parser.add_argument("encoder_bin", help="faac binary")
    parser.add_argument("--faad-bin", help="faad binary (default: the one built next to FAAC)")
    parser.add_argument("--all-decoders", action="store_true",
                        help="Also decode with FDK, Ittiam, Apple and FFmpeg where they are installed")
    parser.add_argument("--json", help="Write the result here")
    args = parser.parse_args()
    block = run(args.encoder_bin, args.faad_bin, args.all_decoders)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(block, f, indent=1)
    if "skipped" in block:
        print(f"One-sided sounds: skipped ({block['skipped']})")
        return 0
    print(render(block))
    return 1 if any(bad for d, bad in problems(block).items() if d not in REPORT_ONLY) else 0


if __name__ == "__main__":
    sys.exit(main())
