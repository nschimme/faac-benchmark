"""
 * FAAC Benchmark Suite — Gapless Playback check
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.

 Does a gapless-aware decoder reproduce the source exactly?

 An MP4 carries the encoder delay and padding in an edit list (elst) and in an
 iTunSMPB tag. Without them a player cannot trim the priming samples, and every
 track starts late and ends long. This phase reads, per Phase 1 stream:

   tags         whether the file carries an elst and/or an iTunSMPB
   frame_error  decoded frames minus source frames, at the source rate
   lag          sample offset of the decode against the source's music (report only)

 with FAAD3, which trims by the iTunSMPB tag when both are present. The delay the gate
 judges is not the music's: it is measured once per encoder configuration on a synthetic
 probe (make_probe, probe_lag), because at low rates a decode keeps only some partials and
 the music's own periodicity make its lag unreliable. The elst is checked for presence but
 its value is not verified against a decode that trims by it alone (FFmpeg, Apple). Builds that predate the tags
 write neither and decode with whatever offset their muxer happened to produce,
 so the gate (compare_results.check_gapless) never asks an untagged stream to be
 exact: it asks a tagged one to be, and a stream that lost its tags to stay lost.
"""

import argparse
import json
import math
import os
import struct
import subprocess
import tempfile

import numpy as np
import scipy.signal
import soundfile as sf

from codec_bench.decoders import default_faad3_path
from phase2_mos import get_sample_info
from config import SCENARIOS
from utils import MAX_LAG_S, names_xhe, scenario_channels, scenario_rate, wav_conv

MAX_STREAMS = 100       # deterministic stride over the matrix; each costs one decode
SEARCH_S = 3            # seconds of audio the lag is measured on
PROBE_S = 12            # seconds of synthetic probe encoded once per configuration
PROBE_SEED = 20261202   # fixed so a probe is the same on every run
PROBE_REACH_S = 1.0     # lag search range on the probe
SELFTEST_SHIFT = 1337   # samples injected into a probe decode to prove the estimator can see a shift
SELFTEST_TOL = 8        # samples the injected shift may be misread by


def _boxes(buf, start, end):
    """(type, payload start, box end) of the ISO-BMFF boxes in buf[start:end]."""
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", buf[pos:pos + 8])
        header = 8
        if size == 1 and pos + 16 <= end:
            size, header = struct.unpack(">Q", buf[pos + 8:pos + 16])[0], 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind, pos + header, pos + size
        pos += size


def mp4_gapless_tags(path):
    """{"elst": bool, "itunsmpb": bool} for an MP4 file.

    The edit list is found by walking moov/trak/edts; iTunSMPB is a free-form
    iTunes tag, searched for inside moov only so media data cannot match it."""
    with open(path, "rb") as f:
        buf = f.read()
    tags = {"elst": False, "itunsmpb": False}
    for kind, start, end in _boxes(buf, 0, len(buf)):
        if kind != b"moov":
            continue
        tags["itunsmpb"] = b"iTunSMPB" in buf[start:end]
        for kind2, s2, e2 in _boxes(buf, start, end):
            if kind2 != b"trak":
                continue
            for kind3, s3, e3 in _boxes(buf, s2, e2):
                if kind3 == b"edts":
                    tags["elst"] |= any(k == b"elst" for k, _, _ in _boxes(buf, s3, e3))
    return tags


def phat_lag(ref, dec, rate):
    """Sample offset of dec against ref (positive: dec starts early) within the codec-delay window.

    A plain cross-correlation is dominated by whatever carries the most energy, and a
    low-rate decode keeps the bass and little else: its peak lands on a bass cycle and
    wanders by thousands of samples with the window. Whitening the spectrum first
    (phase transform) makes every bin vote for the delay alike, so the answer is the
    alignment itself and does not depend on which part of the clip is measured."""
    n = len(ref)
    size = 1 << (2 * n - 1).bit_length()
    spec = np.fft.rfft(ref, size) * np.conj(np.fft.rfft(dec, size))
    spec /= np.abs(spec) + 1e-12 * np.abs(spec).max()
    corr = np.fft.irfft(spec, size)
    reach = min(n - 1, int(MAX_LAG_S * rate))
    lags = np.concatenate([np.arange(reach + 1), np.arange(-reach, 0)])
    return int(lags[np.argmax(np.concatenate([corr[:reach + 1], corr[size - reach:]]))])


def make_probe(rate, channels, seconds=PROBE_S, seed=PROBE_SEED):
    """Seeded log-sweep bursts at irregular gaps, a different sequence per channel.

    Delay accounting belongs to the encoder configuration, not the music, and music
    is a poor probe of it: a low-rate decode keeps only some partials, and periodic
    material makes several lags look equally good. A burst is tonal (so it is coded
    as waveform, not as noise), starts and ends cleanly, and never repeats at a pitch
    period. The band stays below the SBR crossover of the lowest rates."""
    n = int(seconds * rate)
    out = np.zeros((n, channels), dtype=np.float64)
    top = min(6000.0, 0.3 * rate)
    for ch in range(channels):
        rng = np.random.default_rng(seed + ch)
        t = 0
        while t < n - rate // 2:
            length = int(rng.uniform(0.05, 0.10) * rate)
            f0, f1 = rng.uniform(250, 600), rng.uniform(0.5 * top, top)
            tt = np.arange(length) / rate
            dur = length / rate
            phase = 2 * np.pi * f0 * dur / np.log(f1 / f0) * ((f1 / f0) ** (tt / dur) - 1)
            end = min(n, t + length)
            out[t:end, ch] += 0.5 * np.sqrt(np.hanning(length))[:end - t] * np.sin(phase[:end - t])
            t += length + int(rng.uniform(0.1, 0.4) * rate)
    return out.astype(np.float32)


def probe_lag(ref, dec, rate):
    """Per-channel (lag, polarity) of dec against ref, searched within +-PROBE_REACH_S.

    The peak is taken by magnitude and its sign kept, so an inverted channel still
    reads its delay. Bins outside the probe band are not whitened, because they hold
    only what the decoder left empty or rounding noise."""
    n = min(len(ref), len(dec))
    size = 1 << (2 * n - 1).bit_length()
    f = np.fft.rfftfreq(size, 1 / rate)
    keep = (f >= 300) & (f <= min(6000.0, 0.3 * rate))
    reach = min(n - 1, int(PROBE_REACH_S * rate))
    lags = np.concatenate([np.arange(reach + 1), np.arange(-reach, 0)])
    # A silent decode whitens to 0/0 and would read as delay 0, i.e. sample-exact. Only a
    # decode silent in every channel fails here, because a 5.1 LFE keeps none of the probe
    # band; a single silent channel elsewhere is caught by the self-test in measure_config.
    if not np.any(np.abs(dec[:n]) > 1e-6):
        raise RuntimeError("decoded probe is silent")
    result = []
    for ch in range(ref.shape[1]):
        spec = np.fft.rfft(ref[:n, ch].astype(np.float64), size) * np.conj(np.fft.rfft(dec[:n, ch].astype(np.float64), size))
        spec = np.where(keep, spec, 0)
        spec /= np.abs(spec) + 1e-12 * np.abs(spec).max()
        corr = np.fft.irfft(spec, size)
        window = np.concatenate([corr[:reach + 1], corr[size - reach:]])
        k = int(np.argmax(np.abs(window)))
        result.append((int(lags[k]), 1 if window[k] >= 0 else -1))
    return result


def config_lag(per_channel):
    """The delay of a configuration: the median of its channels' lags.

    A delay moves every channel alike, while the low-rate core's phase error moves
    them independently (a 12 kbps stereo decode reads about -11 and +12 on a clean
    probe), and a 5.1 stream's LFE channel carries none of the probe band and reads
    noise. The median keeps the common part and ignores one odd channel."""
    return float(np.median([lag for lag, _ in per_channel]))


def profile_kind(path, faad):
    """"LC", "HE1", "HE2" or "XHE", as FAAD3 reports the stream's profile."""
    proc = subprocess.run([faad, "-i", path], capture_output=True, text=True, timeout=60)
    for line in (proc.stdout + proc.stderr).splitlines():
        if "Profile" in line:
            if "USAC" in line:
                return "XHE"
            if "v2" in line or "PS" in line:
                return "HE2"
            return "HE1" if ("HE" in line or "SBR" in line) else "LC"
    raise RuntimeError("FAAD3 did not report a profile")


def object_kind(object_type):
    """The profile_kind a matrix entry's object_type stands for, None when it did not record one.

    Legacy encoders print no banner, so their entries carry no object type and there is
    nothing to compare the probe's profile against."""
    if not object_type:
        return None
    text = str(object_type)
    if names_xhe(text):
        return "XHE"
    return "HE2" if "v2" in text else ("HE1" if text.startswith("HE") else "LC")


def measure_config(cmd, rate, channels, faad, expect_kind, encoder_bin=None):
    """Delay of one encoder configuration, measured on the synthetic probe.

    cmd is a matrix entry's faac command line; its input and output are replaced and
    its flags kept, so the probe is encoded exactly as the stream it stands for. The
    result carries a self-test: a shift injected into the decode must be read back,
    or the estimator cannot be trusted on this configuration and the check fails."""
    # The matrix stores the command with absolute paths cut to their file name, so the
    # binary under test is passed in rather than guessed from it.
    exe = os.path.abspath(encoder_bin or cmd[0])
    if not os.path.exists(exe):
        raise RuntimeError(f"encoder not found: {encoder_bin or cmd[0]}")
    flags = list(cmd[1:-1])
    if "-o" in flags:
        i = flags.index("-o")
        del flags[i:i + 2]
    probe = make_probe(rate, channels)
    with tempfile.TemporaryDirectory() as td:
        src, aac, dec_wav = (os.path.join(td, n) for n in ("probe.wav", "probe.m4a", "dec.wav"))
        sf.write(src, probe, rate, subtype="PCM_16")
        ref, _ = sf.read(src, dtype="float64", always_2d=True)   # what the encoder saw, after 16-bit rounding
        proc = subprocess.run([exe, *flags, "-o", aac, src], capture_output=True, text=True, timeout=300)
        if proc.returncode or not os.path.exists(aac):
            raise RuntimeError((proc.stderr or proc.stdout).strip()[-200:] or f"faac exit {proc.returncode}")
        tags = mp4_gapless_tags(aac)
        if not (tags["elst"] or tags["itunsmpb"]):
            # A build that predates the tags makes no gapless claim, so there is no delay to hold it to.
            return {"lag": None, "channel_lags": [], "polarity": [], "kind": None, **tags}
        kind = profile_kind(aac, faad)
        if expect_kind is not None and kind != expect_kind:
            raise RuntimeError(f"probe was coded as {kind} but the matrix stream is {expect_kind}")
        proc = subprocess.run([faad, "-q", "-o", dec_wav, aac], capture_output=True, text=True, timeout=120)
        if proc.returncode or not os.path.exists(dec_wav):
            raise RuntimeError((proc.stderr or proc.stdout).strip() or f"faad exit {proc.returncode}")
        dec, dec_rate = sf.read(dec_wav, dtype="float64", always_2d=True)
    # FAAD3 may emit a different rate than the source (it doubles low-rate LC on an
    # implicit-SBR guess); compare at the source rate.
    if dec_rate != rate:
        g = math.gcd(rate, dec_rate)
        dec = scipy.signal.resample_poly(dec, rate // g, dec_rate // g, axis=0)
    if dec.shape[1] != channels:
        raise RuntimeError(f"probe decoded with {dec.shape[1]} channels, not {channels}")
    per_channel = probe_lag(ref, dec, rate)
    lag = config_lag(per_channel)
    shifted = np.concatenate([np.zeros((SELFTEST_SHIFT, channels)), dec])[:len(dec)]
    seen = config_lag(probe_lag(ref, shifted, rate))
    if abs(seen - (lag - SELFTEST_SHIFT)) > SELFTEST_TOL:
        raise RuntimeError(f"self-test: a {SELFTEST_SHIFT}-sample shift read as {seen - lag:+.0f}")
    return {"lag": lag, "channel_lags": [l for l, _ in per_channel], "polarity": [p for _, p in per_channel], "kind": kind, **tags}


def config_key(entry):
    """(scenario, flags) a matrix entry was encoded with, without its file names."""
    cmd = list(entry["cmd"])
    flags = cmd[1:-1]
    if "-o" in flags:
        i = flags.index("-o")
        del flags[i:i + 2]
    return f"{entry.get('scenario')} | {' '.join(flags)}"


def measure(aac_path, ref_input, rate, channels, faad):
    """(frame_error, lag, decoded rate) of one stream against its source."""
    with tempfile.TemporaryDirectory() as td:
        ref_wav, dec_wav = os.path.join(td, "ref.wav"), os.path.join(td, "dec.wav")
        if not wav_conv(ref_input, ref_wav, rate, channels):
            raise RuntimeError("could not convert the source")
        proc = subprocess.run([faad, "-q", "-o", dec_wav, aac_path], capture_output=True, text=True, timeout=120)
        if proc.returncode or not os.path.exists(dec_wav):
            raise RuntimeError((proc.stderr or proc.stdout).strip() or f"faad exit {proc.returncode}")
        ref, ref_rate = sf.read(ref_wav, dtype="float32", always_2d=True)
        dec, dec_rate = sf.read(dec_wav, dtype="float32", always_2d=True)

    # FAAD3 may emit a different rate than the source (it doubles low-rate LC on
    # an implicit-SBR guess); compare at the source rate.
    if dec_rate != ref_rate:
        g = math.gcd(ref_rate, dec_rate)
        dec = scipy.signal.resample_poly(dec, ref_rate // g, dec_rate // g, axis=0).astype("float32")
    r, d = ref.mean(axis=1), dec.mean(axis=1)
    n = min(len(r), len(d), ref_rate * SEARCH_S)
    if n == 0:
        raise RuntimeError("empty decode")
    return len(dec) - len(ref), phat_lag(r[:n], d[:n], ref_rate), dec_rate


def measure_matrix(data, aac_dir, external_data_dir, results_path, faad, encoder_bin=None):
    all_keys = sorted(data.get("matrix", {}))
    keys = all_keys
    if len(keys) > MAX_STREAMS:
        keys = keys[::math.ceil(len(keys) / MAX_STREAMS)][:MAX_STREAMS]
    block = {"streams": 0, "cases": {}, "failed": [], "configs": {}}
    for key in keys:
        entry = data["matrix"][key]
        if not str(entry.get("aac", "")).endswith((".m4a", ".mp4")):
            continue
        info = get_sample_info(key, entry, aac_dir, external_data_dir, results_path)
        if not info or not info["aac_path"] or not os.path.exists(info["aac_path"]):
            continue
        cfg = info["cfg"]
        block["streams"] += 1
        case = {"file": entry.get("aac"), "scenario": entry.get("scenario"), "profile": entry.get("object_type"),
                "config": config_key(entry)}
        try:
            case.update(mp4_gapless_tags(info["aac_path"]))
            case["frame_error"], case["lag"], _ = measure(
                info["aac_path"], info["ref_input_path"], scenario_rate(cfg), info["v_channels"], faad)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            block["failed"].append({"file": entry.get("aac"), "error": str(exc)})
            continue
        block["cases"][key] = case
    # The delay is measured once per configuration over the whole matrix, so which
    # streams the stride happens to sample no longer decides what is checked.
    seen = {}
    for key in all_keys:
        entry = data["matrix"][key]
        if not str(entry.get("aac", "")).endswith((".m4a", ".mp4")) or not entry.get("cmd"):
            continue
        seen.setdefault(config_key(entry), entry)
    for ckey, entry in sorted(seen.items()):
        cfg = SCENARIOS.get(entry.get("scenario"))
        if not cfg:
            continue
        try:
            block["configs"][ckey] = measure_config(
                entry["cmd"], scenario_rate(cfg), scenario_channels(cfg), faad,
                object_kind(entry.get("object_type")), encoder_bin)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            block["failed"].append({"config": ckey, "error": str(exc)})
    return block


def faad_bin_args(scoring_decoder, scoring_decoder_bin):
    """Arguments that point the check at the run's own FAAD3.

    The check decodes with FAAD3 only. When the run scores with one, the same
    binary serves here; the default is a sibling FAAC build, which a CI runner
    does not have next to the benchmark action."""
    if scoring_decoder_bin and (scoring_decoder or "").lower() in ("faad", "faad2", "faad3"):
        return ["--faad-bin", scoring_decoder_bin]
    return []


def store_block(path, block, key="gapless"):
    with open(path) as f:
        data = json.load(f)
    data[key] = block
    tmp = str(path) + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def summary(block):
    if block is not None and "error" in block:
        return f"gapless: DID NOT RUN ({block['error']})"
    if not block or "skipped" in block:
        return "gapless: skipped (" + (block or {}).get("skipped", "no gapless block") + ")"
    cases = block["cases"].values()
    tagged = sum(1 for c in cases if c["elst"] or c["itunsmpb"])
    return f"gapless: {tagged} of {len(block['cases'])} streams carry gapless tags"


def main():
    parser = argparse.ArgumentParser(description="Gapless playback check")
    parser.add_argument("results_json", help="Result JSON to update in place")
    parser.add_argument("aac_dir", help="Phase 1 output directory")
    parser.add_argument("external_data_dir", help="Reference corpus directory")
    parser.add_argument("--faad-bin", help="FAAD3 binary (default: the sibling FAAC build)")
    parser.add_argument("--encoder-bin", help="faac binary the matrix was encoded with, used to encode the delay probes")
    parser.add_argument("--snapshot", help="Read the matrix from this copy of the result JSON (it may be rewritten while this runs)")
    parser.add_argument("--out", help="Write the block to this file instead of into the result JSON")
    args = parser.parse_args()
    with open(args.snapshot or args.results_json) as f:
        data = json.load(f)
    faad = args.faad_bin or default_faad3_path()
    block = measure_matrix(data, args.aac_dir, args.external_data_dir, args.results_json, faad, args.encoder_bin)
    if not block["cases"]:
        block = {"skipped": "no MP4 streams could be measured" + (f" ({block['failed'][0]['error']})" if block["failed"] else "")}
    if args.out:
        with open(args.out, "w") as f:
            json.dump(block, f, allow_nan=False)
    else:
        store_block(args.results_json, block)
    print(summary(block))


if __name__ == "__main__":
    main()
