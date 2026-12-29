#!/usr/bin/env python3
"""Rate-matched MOS and CPU speed of the FAAC xHE-AAC encoder against exhale.

Each clip is encoded with one exhale preset; FAAC is then re-aimed (up to three
encodes) until its file is within 0.3% of the exhale size, so the comparison is
at equal file size and neither side gains MOS from extra bits. Both
streams are decoded with the same decoder and scored with the repo's scorer
(`phase2_mos.score_wav_pair`). Exhale's own results are cached per clip, preset
and decoder, since exhale takes about half a second per second of audio.

Usage (from repo root):
  python3 scripts/xhe_matched.py --faac PATH --exhale PATH --presets a,b,0,1,2,3
  python3 scripts/xhe_matched.py --faac PATH --exhale PATH --decoder apple --clips 12
  python3 scripts/xhe_matched.py --faac PATH --exhale PATH --speed
  python3 scripts/xhe_matched.py --faac PATH --exhale PATH --clips-dir data/external/audio_32k --rate 32000 --presets a,b

Exhale presets 0-9 are core-only xHE-AAC (16*N+48 kbps stereo); a-g add eSBR
(12*N+36 kbps). Decoders: `apple` (afconvert, macOS) or `fdk` (bin/fdkdec).
`-b` to faac is the total bitrate; FAAC picks eSBR below 48 kbps per channel.
"""
import argparse
import glob
import json
import os
import resource
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import soundfile as sf  # noqa: E402

from phase2_mos import score_wav_pair  # noqa: E402
from utils import get_fdkdec_path  # noqa: E402


def decode(decoder, fdkdec, src, dst):
    if os.path.exists(dst):
        os.remove(dst)
    if decoder == "apple":
        cmd = ["afconvert", src, "-d", "LEI16", "-f", "WAVE", dst]
    else:
        cmd = [fdkdec, src, dst]
    subprocess.run(cmd, capture_output=True)


def encode(cmd, out):
    if os.path.exists(out):
        os.remove(out)
    subprocess.run(cmd, capture_output=True)
    return os.path.exists(out)


def mos(ref, deg):
    value, _ = score_wav_pair(ref, deg, "audio")
    return value


def pick_clips(clips_dir, count, rate, channels):
    clips = []
    for path in sorted(glob.glob(os.path.join(clips_dir, "*.wav"))):
        info = sf.info(path)
        if info.samplerate == rate and info.channels == channels and 6 < info.duration < 20:
            clips.append((path, info.duration))
        if len(clips) == count:
            break
    return clips


def cpu_seconds(cmd, out, repeats=3):
    """Best-of-N user+system CPU time of the child, immune to machine load."""
    best = float("inf")
    for _ in range(repeats):
        if os.path.exists(out):
            os.remove(out)
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        subprocess.run(cmd, capture_output=True)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        best = min(best, (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime))
    return best


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--faac", required=True, help="faac built with -Dencoder-usac=true")
    ap.add_argument("--exhale", required=True, help="exhale encoder binary")
    ap.add_argument("--decoder", choices=("fdk", "apple"), default="fdk")
    ap.add_argument("--fdkdec", help="default: bin/fdkdec, built if missing or stale")
    ap.add_argument("--presets", default="a,b,0,1,2,3", help="comma-separated exhale presets")
    ap.add_argument("--clips", type=int, default=12, help="number of clips")
    ap.add_argument("--clips-dir", default=os.path.join(ROOT, "output", "ref_cache"))
    ap.add_argument("--rate", type=int, default=48000, help="sample rate of the clips to use")
    ap.add_argument("--channels", type=int, default=2, help="channel count of the clips to use")
    ap.add_argument("--cache", default=os.path.join(ROOT, "output", "xhe_matched_cache.json"))
    ap.add_argument("--workdir", default=os.path.join(ROOT, "output", "xhe_matched_work"),
                    help="scratch directory for encodes and decodes (not the system temp directory)")
    ap.add_argument("--speed", action="store_true", help="also report CPU-time speed on the first clip")
    args = ap.parse_args()

    if args.decoder == "fdk" and not args.fdkdec:
        args.fdkdec = get_fdkdec_path() or sys.exit("no fdkdec; run scripts/build_fdkdec.sh")

    clips = pick_clips(args.clips_dir, args.clips, args.rate, args.channels)
    if not clips:
        sys.exit(f"no {args.rate} Hz {args.channels}-channel clips of 6-20 s in {args.clips_dir}")
    cache = json.load(open(args.cache)) if os.path.exists(args.cache) else {}

    os.makedirs(args.workdir, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.workdir) as td:
        for preset in args.presets.split(","):
            rows = []
            for idx, (ref, dur) in enumerate(clips):
                # The 32 and 44.1 kHz corpora reuse file names, so the key carries rate and channels.
                key = f"{os.path.basename(ref)}|{args.rate}|{args.channels}|{preset}|{args.decoder}"
                if key not in cache:
                    ex_m4a, ex_wav = f"{td}/e{idx}_{preset}.m4a", f"{td}/e{idx}_{preset}.wav"
                    if not encode([args.exhale, preset, ref, ex_m4a], ex_m4a):
                        print(f"preset {preset}: exhale failed on {os.path.basename(ref)}")
                        continue
                    decode(args.decoder, args.fdkdec, ex_m4a, ex_wav)
                    cache[key] = [os.path.getsize(ex_m4a) * 8 / dur / 1000, mos(ref, ex_wav)]
                    os.makedirs(os.path.dirname(args.cache), exist_ok=True)
                    json.dump(cache, open(args.cache, "w"))
                ex_kbps, ex_mos = cache[key]
                # One name per decode: utils.ffmpeg_probe caches durations by path, so a reused name
                # would score every clip against the first clip's length.
                fa_m4a, fa_wav = f"{td}/f{idx}_{preset}.m4a", f"{td}/f{idx}_{preset}.wav"
                # FAAC's rate control lands a few percent off its target on short clips, which
                # would buy or give away MOS. Re-aim until the file is within 0.3% of the
                # exhale size (at most three encodes) and keep the closest one.
                target, best = ex_kbps, None
                for _ in range(3):
                    if not encode([args.faac, "--profile", "usac", "-b", str(max(16, int(round(target)))),
                                   "-o", fa_m4a, ref], fa_m4a):
                        break
                    got = os.path.getsize(fa_m4a) * 8 / dur / 1000
                    if best is None or abs(got / ex_kbps - 1) < abs(best[0] / ex_kbps - 1):
                        best = (got, open(fa_m4a, "rb").read())
                    if abs(got / ex_kbps - 1) <= 0.003:
                        break
                    target *= ex_kbps / got
                if best is None:
                    print(f"preset {preset}: faac failed on {os.path.basename(ref)}")
                    continue
                open(fa_m4a, "wb").write(best[1])
                decode(args.decoder, args.fdkdec, fa_m4a, fa_wav)
                fa_kbps = best[0]
                rows.append((ex_kbps, ex_mos, fa_kbps, mos(ref, fa_wav)))
            if not rows:
                continue
            n = len(rows)
            ex_k = sum(r[0] for r in rows) / n
            ex_m = sum(r[1] for r in rows) / n
            fa_k = sum(r[2] for r in rows) / n
            fa_m = sum(r[3] for r in rows) / n
            bits = 100 * (sum(r[2] for r in rows) / sum(r[0] for r in rows) - 1)
            wins = sum(1 for r in rows if r[3] > r[1])
            print(f"preset {preset}: exhale {ex_k:6.1f} kbps {ex_m:.3f} | faac {fa_k:6.1f} kbps {fa_m:.3f} "
                  f"| dMOS {fa_m - ex_m:+.3f} | bits {bits:+.1f}% | {wins}/{n} clips won, {args.decoder}")

        if args.speed:
            ref, dur = clips[0]
            out = f"{td}/s.m4a"
            ex = cpu_seconds([args.exhale, "a", ref, out], out)
            print(f"speed on {os.path.basename(ref)} ({dur:.1f} s): exhale a {dur / ex:.0f}x realtime")
            for kbps in (40, 96, 128):
                fa = cpu_seconds([args.faac, "--profile", "usac", "-b", str(kbps), "-o", out, ref], out)
                print(f"speed on {os.path.basename(ref)}: faac usac {kbps} kbps {dur / fa:.0f}x realtime ({ex / fa:.1f}x exhale)")


if __name__ == "__main__":
    main()
