"""
 * FAAC Benchmark Suite — Phase 3: Stereo Image Fidelity
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.
 *
 * This library is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.

 * You should have received a copy of the GNU General Public License
 * along with this program.  If not, write to the Free Software
 * Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA  02111-1307  USA

 ----------------------------------------------------------------------------

 Why this phase exists
 ---------------------
 ViSQOL "audio" mode (Phase 2) is effectively monaural: decoding the same AAC
 to stereo vs. mono yields a near-identical MOS. It scores per-frame spectral
 fidelity and is blind to the *stereo image*. This biases the benchmark toward
 stereo collapse — forced Intensity Stereo (--joint 2) discards the L/R
 relationship to bank bits for spectral fidelity that ViSQOL rewards, so it can
 out-score Mixed Mode (--joint 3) on Phase 2 while being perceptually worse for
 stereo material.

 This phase measures the property Phase 2 cannot: how faithfully the inter-
 channel relationship is reconstructed. It computes a windowed inter-channel
 coherence error (lower = truer stereo image) between the reference and the
 decoded output, after removing the codec delay by cross-correlation alignment.

 It is a regression *guard*, not a perceptual ground truth — the gold standard
 for stereo coding remains a subjective MUSHRA/ABX listening test. Use this to
 ensure stereo changes do not silently degrade the image, and to detect when a
 change trades real stereo fidelity (higher is better) for a higher (monaural) MOS.

 This phase also computes attack-centroid-shift and reference-selected
 pre-echo measurements (see transient.py), transient-fidelity diagnostics
 unrelated to the stereo image but folded in here rather than given their
 own phase: all metrics need the same
 reference/decoded audio decoded once, and a fourth full decode pass over
 the matrix (after phase1 encode and phase2 MOS) would be pure added cost
 for no benefit. mono-mixed from the same decoded stereo WAVs this phase
 already produces, so it costs no extra decode.
"""

import math
import os
import sys
import json
import argparse
import subprocess
import tempfile
import wave
import concurrent.futures
import hashlib

import numpy as np
import soundfile as sf
from scipy.signal import coherence, csd, fftconvolve, resample_poly, welch

from config import SCENARIOS
from utils import (get_aac_path, wav_conv, wav_conv_backend, get_cached_ref_wav, scenario_channels, corpus_dir,
                   WorkerPool, start_orphan_watchdog, loudest_window_start)
from transient import (PRE_ECHO_METRIC_VERSION, POST_ONSET_METRIC_VERSION, attack_centroid_deltas,
                       has_current_post_onset, has_current_pre_echo, pre_echo_metrics)
from codec_bench.decoders import get_decoder_instance, resolve_scoring_decoder

# 48 kHz, 50 ms analysis frames.
FRAME = 2400


def decode_audio_info(path, tmpdir, tag, rate=48000, channels=2, decoder=None):
    """Decode/transcode any audio file to 48 kHz 16-bit wav with specified channels.

    Returns (wav path or None, name of what actually decoded it): 'ffmpeg', 'faad2' (wav_conv's
    fallback for AAC) or the requested tool. A requested decoder that fails is reported as
    '<tool>->ffmpeg' or '<tool>->faad2', so a score never silently comes from a decoder other
    than the one asked for."""
    out = os.path.join(tmpdir, f"{tag}.wav")
    if not decoder or decoder.tool_id == "ffmpeg_aac" or tag == "ref":
        backend = wav_conv_backend(path, out, rate=rate, channels=channels)
        if not backend:
            return None, None
        if decoder and tag != "ref" and backend != "ffmpeg":
            return out, f"{decoder.tool_id}->{backend}"
        return out, backend

    requires_adts = getattr(decoder, "requires_adts", False)
    bitstream_input = path
    if requires_adts and path.lower().endswith((".m4a", ".mp4")):
        temp_adts = os.path.join(tmpdir, f"{tag}_demux.aac")
        cmd_demux = ["ffmpeg", "-y", "-i", path, "-c:a", "copy", temp_adts]
        try:
            res_demux = subprocess.run(cmd_demux, capture_output=True, text=True)
            if res_demux.returncode == 0 and os.path.exists(temp_adts):
                bitstream_input = temp_adts
        except Exception:
            pass

    raw_dec_wav = os.path.join(tmpdir, f"{tag}_raw_dec.wav")
    cmd_dec = decoder.get_decode_cmd(bitstream_input, raw_dec_wav)
    try:
        res_dec = subprocess.run(cmd_dec, capture_output=True, text=True, env=decoder.get_run_env() or None)
        if res_dec.returncode == 0 and os.path.exists(raw_dec_wav):
            if wav_conv(raw_dec_wav, out, rate=rate, channels=channels):
                return out, decoder.tool_id
    except Exception:
        pass

    backend = wav_conv_backend(path, out, rate=rate, channels=channels)
    if backend:
        return out, f"{decoder.tool_id}->{backend}"
    return None, None


def decode_audio(path, tmpdir, tag, rate=48000, channels=2, decoder=None):
    return decode_audio_info(path, tmpdir, tag, rate, channels, decoder)[0]


class UnsupportedWavFormat(ValueError):
    """The WAV is not 16-bit integer PCM, which is all this reader understands."""


def read_audio_channels(path):
    """Samples as float64 on the int16 scale, shape (frames, channels). A missing or empty file
    gives an empty array. Any other sample format raises: the stdlib reader would otherwise
    return nothing for float WAVs and nonsense for 24-bit ones, and a score computed from that
    looks like a real number."""
    try:
        with wave.open(path, "rb") as w:
            ch = w.getnchannels()
            width = w.getsampwidth()
            raw = w.readframes(w.getnframes())
    except wave.Error as e:
        raise UnsupportedWavFormat(f"{path}: {e}") from e
    except Exception:
        return np.array([]).reshape(0, 1)
    if width != 2:
        raise UnsupportedWavFormat(f"{path}: {8 * width}-bit samples, only 16-bit PCM is supported")
    if not raw:
        return np.array([]).reshape(0, 1)
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float64)
    return a.reshape(-1, ch) if ch >= 1 else a.reshape(-1, 1)


def wav_sample_rate(path):
    with wave.open(path, "rb") as w:
        return w.getframerate()


def read_stereo(path):
    a = read_audio_channels(path)
    if a.shape[1] >= 2:
        return a[:, 0], a[:, 1]
    if a.shape[1] == 1:
        return a[:, 0], a[:, 0]
    return np.array([]), np.array([])


def estimate_delay(ref, deg, win=50000, maxlag=4096):
    """Samples that `deg` lags `ref`, via cross-correlation of the left channel.
    Negative if it starts early, as when a decoder trims too much."""
    s = loudest_window_start(ref[:max(0, len(deg) - maxlag)], win)
    before = min(s, maxlag)
    r = ref[s:s + win]
    d = deg[s - before:s + win + maxlag]
    if len(d) < len(r):
        return 0
    r = r - r.mean()
    d = d - d.mean()
    corr = fftconvolve(d, r[::-1], mode="valid")
    return int(np.argmax(corr)) - before


def coherence_vectorized(L, R, frame_size):
    """Compute coherence for each frame of size `frame_size`."""
    num_frames = L.shape[0] // frame_size
    if num_frames == 0:
        return np.array([])

    L_f = L[:num_frames * frame_size].reshape(-1, frame_size)
    R_f = R[:num_frames * frame_size].reshape(-1, frame_size)

    # Sums across the frame dimension (axis=1)
    sum_L2 = np.sum(L_f * L_f, axis=1)
    sum_R2 = np.sum(R_f * R_f, axis=1)
    sum_LR = np.sum(L_f * R_f, axis=1)

    den = np.sqrt(sum_L2 * sum_R2) + 1e-9
    return sum_LR / den


def aligned_pair(ref_path, deg_path):
    """Reference and decode as sample arrays on the reference's rate, with the codec delay
    removed and both cut to the shorter length. None if either is empty, the reference has
    one channel, or all its channels are identical (no image to measure)."""
    r_data = read_audio_channels(ref_path)
    d_data = read_audio_channels(deg_path)

    if len(r_data) == 0 or len(d_data) == 0:
        return None

    # Frames are compared by index, so a decode at another rate goes onto the reference's grid.
    r_rate, d_rate = wav_sample_rate(ref_path), wav_sample_rate(deg_path)
    if r_rate != d_rate:
        g = math.gcd(r_rate, d_rate)
        d_data = resample_poly(d_data, r_rate // g, d_rate // g, axis=0)

    ch = r_data.shape[1]
    if ch < 2:
        return None

    # Mono reference (all channels identical): nothing to measure.
    if all(np.array_equal(r_data[:, 0], r_data[:, i]) for i in range(1, ch)):
        return None

    lag = estimate_delay(r_data[:, 0], d_data[:, 0])
    if lag > 0:
        d_data = d_data[lag:, :]
    elif lag < 0:
        r_data = r_data[-lag:, :]

    m = min(len(r_data), len(d_data))
    if m == 0:
        return None
    return r_data[:m, :], d_data[:m, :], r_rate


def coherence_error(ref_path, deg_path):
    """Mean per-frame |coherence(ref) - coherence(deg)| across channel pairs, time-aligned.
    Note: Lower error is better. Reporting layers invert this to Fidelity (1.0 - error).

    Returns None if the reference is mono (no inter-channel image to measure)."""
    aligned = aligned_pair(ref_path, deg_path)
    if aligned is None:
        return None
    r_data, d_data, _ = aligned
    ch = r_data.shape[1]

    # Determine channel pairs (e.g. Front L/R and Surround Ls/Rs for 5.1 surround)
    if ch >= 6:
        pairs = [(0, 1), (4, 5)]
    else:
        pairs = [(0, 1)]

    pair_errs = []
    for c1, c2 in pairs:
        if c1 < ch and c2 < ch:
            rL, rR = r_data[:, c1], r_data[:, c2]
            dL, dR = d_data[:, c1], d_data[:, c2]

            ref_coh = coherence_vectorized(rL, rR, FRAME)
            deg_coh = coherence_vectorized(dL, dR, FRAME)

            if ref_coh.size > 0 and deg_coh.size > 0:
                errs = np.abs(ref_coh - deg_coh)
            else:
                def simple_coherence(L, R):
                    den = np.sqrt(np.sum(L * L) * np.sum(R * R)) + 1e-9
                    return np.sum(L * R) / den
                errs = np.array([abs(simple_coherence(rL, rR) - simple_coherence(dL, dR))])

            if errs.size > 0:
                pair_errs.append(float(np.mean(errs)))

    return float(np.mean(pair_errs)) if pair_errs else None


# The frame coherence above is a broadband, time-domain figure, so the low band decides it and it
# cannot see where in the spectrum an image is lost. Noise substitution acts above 5 kHz and
# intensity stereo or mid/side switching can act anywhere, so the whole range gets its own
# score per band, in the units the ISO parametric-stereo tool quantises inter-channel coherence in.
ICC_BANDS = ((200, 500), (500, 1000), (1000, 2000), (2000, 3500), (3500, 5000),
             (5000, 8000), (8000, 12000), (12000, 16000), (16000, 20000))
ICC_WINDOW_S = 1.0
# A band whose source energy is this far under the window's total is not measurable noise-free;
# only the source decides, so a decode that empties a band still scores.
ICC_SOURCE_FLOOR_DB = 40.0
ICC_SCHEMA = 3
# ISO/IEC 14496-3 PS ICC quantiser levels (libfaac/ps_huff_tables.c, ps_icc_invq), index 0..7.
# The grid is finest near +1, where listeners resolve coherence best, so one step is a
# perceptually more even unit than a raw correlation difference.
PS_ICC_GRID = np.array([1.0, 0.937, 0.84118, 0.60092, 0.36764, 0.0, -0.589, -1.0])
_ICC_EPS = 1e-12
# Above this, listeners follow the envelopes at the two ears, not the fine-structure phase, and a
# band-summed real ICC would score an inter-channel delay (a few tens of microseconds is enough to
# take a band from 0.98 per-bin coherence to 0.77 summed) as a loss of image. From here up the
# score is the coherence magnitude per bin, energy-weighted across the band, which a delay does
# not change; below it the signed real ICC the PS tool codes is kept.
ICC_MAGNITUDE_FROM_HZ = 2000


def icc_to_steps(icc):
    """Fractional index of a real ICC on the PS grid (0 = fully coherent, 7 = anti-phase)."""
    return np.interp(-np.asarray(icc, dtype=float), -PS_ICC_GRID, np.arange(len(PS_ICC_GRID)))


def _icc_window_stats(x, rate, bands, win):
    """Per 1 s window and band: (left energy, right energy, real cross-spectrum, energy-weighted
    per-bin coherence magnitude), plus the window's total energy. None when the clip is shorter
    than one window."""
    n = len(x) // win
    if n == 0:
        return None
    seg = x[:n * win]
    left, right = seg[:, 0].reshape(n, win), seg[:, 1].reshape(n, win)
    f, pxx = welch(left, fs=rate, nperseg=1024, axis=-1)
    _, pyy = welch(right, fs=rate, nperseg=1024, axis=-1)
    _, pxy = csd(left, right, fs=rate, nperseg=1024, axis=-1)
    total = pxx.sum(axis=1) + pyy.sum(axis=1)
    gamma = np.abs(pxy) / (np.sqrt(pxx * pyy) + 1e-30)
    weight = pxx + pyy
    stats = []
    for lo, hi in bands:
        if hi > rate / 2:
            stats.append(None)  # not fully under Nyquist: no score, so a rate never scores half a band
            continue
        m = (f >= lo) & (f < hi)
        stats.append((pxx[:, m].sum(axis=1), pyy[:, m].sum(axis=1), pxy.real[:, m].sum(axis=1),
                      (gamma * weight)[:, m].sum(axis=1) / (weight[:, m].sum(axis=1) + 1e-30)))
    return total, stats


def band_icc_error(ref_path, deg_path, bands=ICC_BANDS):
    """Per band, the mean over one-second windows of |ICC(ref) - ICC(deg)|. Below
    ICC_MAGNITUDE_FROM_HZ, ICC is the real inter-channel coherence the PS tool codes (summed
    cross-spectrum over the geometric mean of the channel energies, sign kept); from there up it
    is the per-bin coherence magnitude, energy-weighted across the band, which an inter-channel
    delay does not change. Returns {"ps": {band: steps}, "raw": {band: |dICC|},
    "level_db": {band: decoded energy relative to the source's}}; lower error is closer to the
    source. A band with no measurable window scores None.

    Below 2 kHz sign matters: magnitude-squared coherence cannot tell a narrowed image from a
    widened one, and an out-of-phase side channel looks coherent to it. Above it neither sign nor
    fine-structure timing is audible, and a metric that scored them would read intensity stereo's
    removal of a few tens of microseconds of inter-channel delay as a loss of image.

    Windows are chosen by the reference alone. A decode that is undefined where the source is not
    scores the worst error the source level allows (the far end of the grid), so a decoder cannot
    escape the metric by emptying a band. Returns None if the reference has no image to measure
    (see aligned_pair). The ICC is taken inside each signal, so the delay estimate only has to
    make the windows cover the same material."""
    aligned = aligned_pair(ref_path, deg_path)
    if aligned is None:
        return None
    r_data, d_data, rate = aligned
    win = int(ICC_WINDOW_S * rate)
    ref, deg = (_icc_window_stats(r_data, rate, bands, win), _icc_window_stats(d_data, rate, bands, win))
    if ref is None or deg is None:
        return None
    floor = 10 ** (-ICC_SOURCE_FLOOR_DB / 10)
    ps, raw, level = {}, {}, {}
    for i, (lo, hi) in enumerate(bands):
        name = f"{lo}-{hi}"
        ps[name] = raw[name] = level[name] = None
        if ref[1][i] is None:
            continue
        ea, eb, ec, ga = ref[1][i]
        da, db, dc, gd = deg[1][i]
        keep = (ea > _ICC_EPS) & (eb > _ICC_EPS) & (ea + eb >= ref[0] * floor)
        if not keep.any():
            continue
        defined = (da > _ICC_EPS) & (db > _ICC_EPS)
        if lo >= ICC_MAGNITUDE_FROM_HZ:
            r_icc, d_icc = ga, gd
            worst_raw = np.maximum(r_icc, 1.0 - r_icc)
            far_end = float(icc_to_steps(0.0))  # magnitudes run 0..1, so 0 is the far end
        else:
            r_icc = np.clip(ec / (np.sqrt(ea * eb) + _ICC_EPS), -1.0, 1.0)
            d_icc = np.clip(dc / (np.sqrt(da * db) + _ICC_EPS), -1.0, 1.0)
            worst_raw = np.maximum(1.0 + r_icc, 1.0 - r_icc)
            far_end = float(len(PS_ICC_GRID) - 1)
        r_step = icc_to_steps(r_icc)
        raw_err = np.where(defined, np.abs(r_icc - d_icc), worst_raw)
        ps_err = np.where(defined, np.abs(r_step - icc_to_steps(d_icc)), np.maximum(r_step, far_end - r_step))
        ps[name] = float(ps_err[keep].mean())
        raw[name] = float(raw_err[keep].mean())
        # How much of the source's energy in this band the decode still carries. A lowpass or a
        # bandwidth change empties a band without touching the image, and the comparison leaves
        # such bands out rather than reading them as image damage.
        level[name] = float(10 * np.log10((da[keep] + db[keep]).sum() / (ea[keep] + eb[keep]).sum() + 1e-30))
    return {"ps": ps, "raw": raw, "level_db": level}


def _is_ffmpeg_backend(name):
    return name == "ffmpeg" or str(name).endswith("->ffmpeg")


def icc_scores(ref_wav, deg_wav, deg_decoder, aac_path, tmpdir, channels, ffmpeg=True):
    """The stereo-axis record for one clip: the scoring decoder's band errors and FFmpeg's, so a
    change that only a spec-following decoder realises is not credited on its own. The codec
    family (LC or HE) is not stored here: the results matrix already carries the stream's object
    type, which is what groups the ladders. Without ffmpeg only the scoring decoder counts: FFmpeg
    drops xHE-AAC frames that other decoders play, or has no decoder for it."""
    primary = band_icc_error(ref_wav, deg_wav)
    if primary is None:
        return None
    decoders = {deg_decoder: primary}
    if _is_ffmpeg_backend(deg_decoder):
        decoders["ffmpeg"] = primary
    elif ffmpeg:
        ff_wav, ff_name = decode_audio_info(aac_path, tmpdir, "deg_ff", channels=channels, decoder=None)
        ff = band_icc_error(ref_wav, ff_wav) if ff_wav else None
        if ff is not None:
            decoders[ff_name] = ff
    return {"version": ICC_SCHEMA, "decoders": decoders}


def bands_pending(entry):
    """True if a row's stereo-axis record is missing, from an older schema, or holds a non-finite
    score. None means unscorable (a mono reference) and is final."""
    if "ic_icc" not in entry:
        return True
    rec = entry["ic_icc"]
    if rec is None:
        return False
    if rec.get("version") != ICC_SCHEMA or not rec.get("decoders"):
        return True
    for res in rec["decoders"].values():
        for kind in ("ps", "raw", "level_db"):
            vals = res.get(kind, {})
            if any(f"{lo}-{hi}" not in vals for lo, hi in ICC_BANDS):
                return True
            if any(v is not None and not math.isfinite(v) for v in vals.values()):
                return True
    return False


def reference_key(entry, external_data_dir):
    """Identity of a row's reference WAV: (filename, channels, corpus directory).

    Every clip exists under the same name in several corpora (48k, 44.1k, 32k),
    each with different content, so the file name alone does not identify a
    reference; a map keyed without the directory lets whichever corpus
    finishes decoding last supply the reference for all of them."""
    cfg = SCENARIOS.get(entry.get("scenario"), {})
    return (entry.get("filename"), scenario_channels(cfg), corpus_dir(cfg, external_data_dir))


def compute_single(key, aac_path, ref_wav_path, external_data_dir, ref_path=None,
                    ref_cache_dir=None, want_ic=True, want_transient=True, channels=2, decoder=None,
                    want_pre_echo=True, want_bands=True, ffmpeg_bands=True):
    with tempfile.TemporaryDirectory() as td:
        if ref_wav_path and os.path.exists(ref_wav_path):
            ref_wav = ref_wav_path
        elif ref_cache_dir and ref_path and os.path.exists(ref_path):
            ref_wav = get_cached_ref_wav(ref_cache_dir, ref_path, 48000, channels)
        else:
            if not ref_path or not os.path.exists(ref_path):
                missing = ({"pre_echo_metric_version": PRE_ECHO_METRIC_VERSION,
                            "post_onset_metric_version": POST_ONSET_METRIC_VERSION,
                            "pre_echo_error": "reference WAV unavailable"} if want_pre_echo else None)
                return key, None, None, missing, None
            ref_wav = decode_audio(ref_path, td, "ref", channels=channels)

        deg_wav, deg_decoder = decode_audio_info(aac_path, td, "deg", channels=channels, decoder=decoder)
        if not ref_wav or not deg_wav:
            missing = ({"pre_echo_metric_version": PRE_ECHO_METRIC_VERSION,
                        "post_onset_metric_version": POST_ONSET_METRIC_VERSION,
                        "pre_echo_error": "reference or decoded WAV unavailable"} if want_pre_echo else None)
            return key, None, None, missing, None

        ic = None
        bands = None
        if want_ic:
            try:
                ic = coherence_error(ref_wav, deg_wav)
            except Exception as e:
                print(f"  coherence error for {key}: {e}")
        if want_bands:
            try:
                bands = {"ic_icc": icc_scores(ref_wav, deg_wav, deg_decoder, aac_path, td, channels, ffmpeg_bands)}
            except Exception as e:
                print(f"  band coherence error for {key}: {e}")

        centroid_ms = None
        if want_transient:
            try:
                r_data = read_audio_channels(ref_wav)
                d_data = read_audio_channels(deg_wav)
                ref_mono = r_data.mean(axis=1) if len(r_data) > 0 else np.array([])
                dec_mono = d_data.mean(axis=1) if len(d_data) > 0 else np.array([])
                centroid_ms = attack_centroid_deltas(ref_mono, dec_mono, 48000)
            except Exception as e:
                print(f"  attack-centroid-shift error for {key}: {e}")

        pre_echo = None
        if want_pre_echo:
            try:
                r_data, r_sr = sf.read(ref_wav, dtype="float32", always_2d=True)
                d_data, d_sr = sf.read(deg_wav, dtype="float32", always_2d=True)
                if r_sr != d_sr:
                    raise ValueError(f"reference/decode sample-rate mismatch: {r_sr} vs {d_sr}")
                if r_data.shape[1] != d_data.shape[1]:
                    raise ValueError(f"reference/decode channel mismatch: {r_data.shape[1]} vs {d_data.shape[1]}")
                pre_echo = pre_echo_metrics(r_data, d_data, r_sr)
                if not has_current_post_onset(pre_echo):
                    raise ValueError("pre_echo_metrics returned an incomplete or stale result")
            except Exception as e:
                pre_echo = {"pre_echo_metric_version": PRE_ECHO_METRIC_VERSION,
                            "post_onset_metric_version": POST_ONSET_METRIC_VERSION,
                            "pre_echo_error": str(e)}

        return key, ic, centroid_ms, pre_echo, bands


def main():
    parser = argparse.ArgumentParser(
        description="Stereo image fidelity (inter-channel coherence) and "
                     "transient fidelity (attack-centroid and pre-echo metrics) — Phase 3")
    parser.add_argument("results_json", help="Path to results JSON file")
    parser.add_argument("aac_dir", help="Path to directory containing AAC files")
    parser.add_argument("external_data_dir", help="Path to external data directory")
    parser.add_argument("--skip-stereo", action="store_true",
                        help="Skip inter-channel coherence (stereo image) scoring")
    parser.add_argument("--skip-transient", action="store_true",
                        help="Skip attack-centroid-shift and pre-echo transient measurements")
    parser.add_argument("--decoder", default="auto", help="Decoder type: auto (provided FAAD3 if given, else the merged FAAD3 build), ffmpeg, faad, fdkdec, helix, afconvert")
    parser.add_argument("--decoder-bin", help="Path to decoder binary")
    parser.add_argument("--decoder-lib", help="Path to decoder shared library override")
    args = parser.parse_args()

    decoder_inst = resolve_scoring_decoder(args.decoder, args.decoder_bin, args.decoder_lib)[0]

    want_ic = not args.skip_stereo
    want_transient = not args.skip_transient
    if not want_ic and not want_transient:
        print("Both --skip-stereo and --skip-transient given; nothing to do.")
        return

    with open(args.results_json) as f:
        data = json.load(f)
    matrix = data.get("matrix", {})

    try:
        aac_files = [f for f in os.listdir(args.aac_dir) if f.endswith((".m4a", ".mp4", ".aac", ".opus", ".mp3"))]
    except FileNotFoundError:
        aac_files = []

    # Only stereo scenarios, and only entries missing a metric this
    # invocation was asked to compute.
    def is_pending(v):
        # Stereo image fidelity is undefined for mono content. Key off the
        # corpus channel count, not the metric mode -- 24k_mono_* is mono
        # content scored in audio mode.
        if scenario_channels(SCENARIOS.get(v.get("scenario"), {})) < 2:
            return False
        if want_ic and (v.get("ic_err") is None or bands_pending(v)):
            return True
        if want_transient and (v.get("attack_centroid_ms") is None or not has_current_post_onset(v)):
            return True
        return False

    pending = {k: v for k, v in matrix.items() if is_pending(v)}
    if not pending:
        print("No pending stereo/transient computations.")
        return

    # Identify unique (filename, channels, corpus_dir) tuples for reference caching
    unique_ref_tuples = sorted(list(set(
        reference_key(v, args.external_data_dir)
        for v in pending.values()
        if v.get("filename")
    )))

    num_cpus = os.cpu_count() or 1
    print(f"Computing stereo/transient fidelity for {len(pending)} samples "
          f"({num_cpus} cores)...")

    # Pre-resolve AAC paths in the main process so workers don't touch the filesystem.
    resolved = {}
    for k, v in pending.items():
        p = get_aac_path(k, args.aac_dir, args.results_json, aac_files=aac_files, entry=v)
        if p:
            resolved[k] = (v, p)

    if not resolved:
        print("No resolvable AAC paths for pending samples.")
        return

    ic_results = {}
    band_results = {}
    centroid_results = {}
    pre_echo_results = {}
    with tempfile.TemporaryDirectory() as ref_cache_dir:
        ref_wav_map = {}
        if len(unique_ref_tuples) < len(resolved):
            print(f"Pre-decoding {len(unique_ref_tuples)} unique reference files (parallel)...")
            with concurrent.futures.ThreadPoolExecutor() as pool:
                ref_futs = {}
                for filename, chans, c_dir in unique_ref_tuples:
                    ref_path = os.path.join(c_dir, filename)
                    if os.path.exists(ref_path):
                        ref_futs[pool.submit(get_cached_ref_wav, ref_cache_dir, ref_path, 48000, chans)] = (filename, chans, c_dir)
                for fut in concurrent.futures.as_completed(ref_futs):
                    key_tuple = ref_futs[fut]
                    wav_path = fut.result()
                    if wav_path:
                        ref_wav_map[key_tuple] = wav_path

        with WorkerPool(max_workers=num_cpus, initializer=start_orphan_watchdog) as executor:
            futures = {
                executor.submit(
                    compute_single, k, aac_path,
                    ref_wav_map.get(reference_key(entry, args.external_data_dir)),
                    args.external_data_dir,
                    os.path.join(corpus_dir(SCENARIOS.get(entry.get("scenario"), {}), args.external_data_dir), entry.get("filename", "")),
                    ref_cache_dir,
                    want_ic and entry.get("ic_err") is None,
                    want_transient and entry.get("attack_centroid_ms") is None,
                    scenario_channels(SCENARIOS.get(entry.get("scenario"), {})),
                    decoder_inst,
                    want_transient and not has_current_post_onset(entry),
                    want_ic and bands_pending(entry),
                    SCENARIOS.get(entry.get("scenario"), {}).get("object_type") != "xhe-aac",
                ): k
                for k, (entry, aac_path) in resolved.items()
            }
            total = len(futures)
            for i, fut in enumerate(concurrent.futures.as_completed(futures)):
                key, ic, centroid_ms, pre_echo, bands = fut.result()
                if ic is not None:
                    ic_results[key] = ic
                if bands is not None:
                    band_results[key] = bands
                if centroid_ms is not None:
                    centroid_results[key] = centroid_ms
                if pre_echo is not None and not (
                        has_current_pre_echo(matrix[key]) and "pre_echo_error" in pre_echo):
                    pre_echo_results[key] = pre_echo
                ic_str = f"{ic:.4f}" if ic is not None else "N/A"
                n_onsets = len(centroid_ms) if centroid_ms is not None else "N/A"
                pre_n = len(pre_echo.get("pre_echo_db", [])) if isinstance(pre_echo, dict) else "N/A"
                print(f"  ({i+1}/{total}) {key}: ic_err={ic_str}  centroid_onsets={n_onsets}  pre_echo_events={pre_n}")

    for key, ic in ic_results.items():
        if key in matrix:
            matrix[key]["ic_err"] = ic
    for key, bands in band_results.items():
        if key in matrix:
            matrix[key].update(bands)
    for key, centroid_ms in centroid_results.items():
        if key in matrix:
            matrix[key]["attack_centroid_ms"] = centroid_ms
    for key, pre_echo in pre_echo_results.items():
        if key in matrix:
            if has_current_pre_echo(matrix[key]) and "pre_echo_error" in pre_echo:
                continue
            for field in ("pre_echo_db", "pre_echo_coverage", "pre_echo_metric_version",
                          "pre_echo_lag_samples", "pre_echo_error",
                          "post_onset_residual_db", "post_onset_metric_version"):
                matrix[key].pop(field, None)
            matrix[key].update(pre_echo)

    # Replace the file only once the new content is fully written, so an interrupted run
    # cannot leave truncated results behind.
    tmp = args.results_json + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, args.results_json)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    print("Phase 3 (stereo image / transient fidelity) complete.")


if __name__ == "__main__":
    main()
