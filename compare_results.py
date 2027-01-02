"""
 * FAAC Benchmark Suite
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
"""

import json
import math
import sys
import os
import argparse
import re
from collections import defaultdict
from config import SCENARIOS
from utils import (get_scenario_sort_key, names_xhe, object_type_arg, scenario_family, scenario_families,
                   family_label, format_scenario_rate)


# Set from main()'s --strict-decode. When False (default), a candidate that
# failed decode validation is counted and reported but does NOT fail the run,
# so the long-reliable LC benchmark can't be red-walled by a benign ffmpeg
# stderr quirk before the strict check is proven clean on the LC corpus.
STRICT_DECODE = False


# Fewer events let one attack dominate a clip mean.
TRANSIENT_MIN_EVENTS = 3
# Scores are deterministic, so this thresholds size, not noise: 1 dB is
# about 26% energy, below the 1.9-2.9 dB eig/fatboy NPER regression from
# FAAC 2.2 to later 3.0 HEAD. Pre-echo is the target metric; residual is
# a cost, flagged only when pre-echo did not buy it (at least 1 dB better).
# Flags invite review and never gate merges.
TRANSIENT_FLAG_DB = 1.0
# The mean change over the clips from which the summary shows it. Changes that are
# not about attacks moved it by up to 0.03 dB in CI, and ones that are by 0.3 to
# 0.8 dB. A small shift of nearly every clip never reaches the flag above.
TRANSIENT_MEAN_DB = 0.1


# Footprint gate. Section sums are deterministic for a fixed source and
# toolchain, so the only question is how large a legitimate commit-to-commit
# step is. Replaying 30 commits put routine work at or below +1556 bytes and
# notable work at or above +3416, so 2048 sits in an empty band. It does not
# separate wanted from unwanted growth -- four feature commits are larger than
# the regression that motivated this -- so growth is acknowledged, not
# thresholded away. See docs/footprint-gate.md.
FOOTPRINT_FAIL_BYTES = 2048
FOOTPRINT_FAIL_FRAC = 0.005
FOOTPRINT_WARN_BYTES = 512

# Bytes of growth the author has explicitly accepted (--footprint-allow).
FOOTPRINT_ALLOW = 0

# BD-rate thresholds, in percent of bitrate needed for equal quality.
# Positive is worse. Anchored on measurements, not taste: a run scored against
# itself is exactly 0.000%, and nschimme/faac#454 -- rejected on this metric --
# measured +0.816% (HE) and +0.705% (LC), so a fail at +0.50% catches it on
# either segment while leaving room for fit noise on a genuinely neutral change.
BD_RATE_WARN_PCT = 0.25
BD_RATE_FAIL_PCT = 0.50

# Gate names allowed to fail the run (--gates). None means all of them. A
# footprint-only job measures no MOS, and a run that cannot measure a gate must
# not fail on it -- but the gate still appears in the report, as a skip.
ENABLED_GATES = None


def _suite_rate_control(name):
    m = re.match(r"(.+)_(abr|vbr|cbr)(?:_|$)", name)
    return (m.group(1), m.group(2)) if m else (None, None)


def _cmd_matches_rate_control(cmd, rate_control):
    has_b = "-b" in cmd
    has_q = "-q" in cmd
    has_cbr = "--cbr" in cmd
    if rate_control == "vbr":
        return has_q and not has_b
    if rate_control == "abr":
        return has_b and not has_q and not has_cbr
    return has_b and has_cbr


def _legacy_faac(results):
    return str(results.get("encoder_version", "")).startswith("1.")


def harness_sanity_errors(suites):
    """Return result-layout errors that would otherwise make a green report meaningless."""
    errors = []
    candidate_runs = {}
    for name, pair in suites.items():
        arch, expected_rate = _suite_rate_control(name)
        if not expected_rate:
            continue
        for side, results in zip(("base", "cand"), pair):
            actual_rate = results.get("rate_control")
            if actual_rate != expected_rate:
                errors.append(
                    f"{name} {side} rate_control is {actual_rate!r}, expected {expected_rate!r}")
            matrix = results.get("matrix") or {}
            for key, clip in matrix.items():
                cmd = clip.get("cmd")
                if not isinstance(cmd, list) or not _cmd_matches_rate_control(cmd, expected_rate):
                    errors.append(f"{name} {side} {key} argv disagrees with {expected_rate}")
                    break
                fixed = (SCENARIOS.get(clip.get("scenario")) or {}).get("object_type")
                if fixed:
                    if object_type_arg(cmd) != fixed:
                        errors.append(f"{name} {side} {key} scenario argv lacks --object-type {fixed}")
                        break
                elif any(arg == "--object-type" or arg.startswith("--object-type=")
                         for arg in cmd):
                    errors.append(f"{name} {side} {key} scenario argv sets --object-type")
                    break
            if (not _legacy_faac(results) and
                    any(c.get("scenario") == "48k_stereo_32k" for c in matrix.values()) and
                    not any(str(c.get("object_type", "")).startswith("HE-AAC")
                            for c in matrix.values())):
                errors.append(f"{name} {side} 48k_stereo_32k has no HE-AAC result")
            if side == "cand" and arch:
                candidate_runs[(arch, expected_rate)] = matrix

    for arch in sorted({a for a, _ in candidate_runs}):
        modes = sorted(m for a, m in candidate_runs if a == arch)
        for i, first in enumerate(modes):
            for second in modes[i + 1:]:
                a = candidate_runs[(arch, first)]
                b = candidate_runs[(arch, second)]
                shared = set(a) & set(b)
                if shared:
                    same = sum(a[k].get("md5") == b[k].get("md5")
                               for k in shared if a[k].get("md5") and b[k].get("md5"))
                    if same / len(shared) > 0.90:
                        errors.append(
                            f"{arch} {first}/{second} have identical md5 for "
                            f"{same}/{len(shared)} shared clips")
    return errors


def bootstrap_mean_ci(values, n=2000, seed=0):
    """Percentile bootstrap CI for a mean, and a sign count.

    The block-switch retune (+0.0215) and the START/STOP tightening (+0.0124)
    were both below the per-scenario MDE and were trusted because nearly every
    clip moved the same way. That evidence has to be visible in the report, not
    reconstructed by hand afterwards.
    """
    import random

    vals = [v for v in values if v is not None]
    if len(vals) < 3:
        return None
    rng = random.Random(seed)
    n_v = len(vals)
    draws = sorted(sum(rng.choice(vals) for _ in range(n_v)) / n_v
                   for _ in range(n))
    wins = sum(1 for v in vals if v > 0.005)
    losses = sum(1 for v in vals if v < -0.005)
    return {
        "mean": sum(vals) / n_v,
        "lo": draws[int(0.025 * n)],
        "hi": draws[min(int(0.975 * n), n - 1)],
        "n": n_v,
        "wins": wins,
        "losses": losses,
    }


def add_gate(suite_results, name, status, detail):
    """Record one gate decision. "fail" is the only thing that fails the run.

    Every axis of the goal -- quality, footprint, throughput -- reports through
    here, so the verdict is a list of named decisions rather than a single
    boolean set from several places. "skip" exists because a gate that cannot
    be evaluated (no data, mismatched toolchain) must be visible in the report:
    a silently skipped gate reads exactly like a passing one, which is how a
    +13.9% library regression survived nine commits.
    """
    if ENABLED_GATES is not None and name not in ENABLED_GATES:
        if status in ("fail", "warn"):
            status = "skip"
            detail = f"not selected by --gates; would have been: {detail}"
    suite_results["gates"].append(
        {"name": name, "status": status, "detail": detail})
    if status == "fail":
        suite_results["has_regression"] = True


def check_bd_rate(suite_results, base, cand):
    """Gate the rate-quality curve rather than MOS at a fixed target bitrate.

    The MOS gate compares two builds at the same requested `-b`, where the
    bitrate actually delivered is free to differ -- so a build that overshoots
    is credited with quality it bought rather than earned, and a rate-control
    fix that removes the overshoot is charged for it. Master overshoots ~4.6%,
    which is enough to decide a close call on its own. BD-rate holds quality
    fixed instead and asks for the bitrate, so accuracy work can be judged.

    Reported for every run; select it with --gates for rate-control work, where
    it is the verdict and raw MOS is context.
    """
    try:
        sys.path.insert(
            0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))
        import bd_rate as bdr
    except Exception as e:
        add_gate(suite_results, "bd_rate", "skip", f"unavailable: {e}")
        return

    try:
        analysis = bdr.analyze(base.get("matrix", {}), cand.get("matrix", {}))
    except Exception as e:
        add_gate(suite_results, "bd_rate", "skip", f"failed: {e}")
        return

    scored = [seg for seg in analysis["segments"] if seg.get("stats")]
    suite_results["bd_rate_segments"] = scored
    suite_results["bd_rate_notes"] = analysis["notes"]
    # The mean cannot show a loss too large to be averaged in, so it warns here.
    lost = [clip for seg in analysis["segments"] for clip, bd in seg["implausible"] if bd > 0]
    lost_detail = f"{len(lost)} clip(s) worse by over {bdr.IMPLAUSIBLE_PCT:.0f}% left out of the mean"
    if not scored and lost:
        add_gate(suite_results, "bd_rate", "warn", lost_detail)
        return
    if not scored:
        add_gate(suite_results, "bd_rate", "skip",
                 "no ladder with enough rungs at one object type")
        return

    parts = []
    for seg in scored:
        ot = seg["object_type"] or "pooled"
        parts.append(f"{seg['corpus']}/{ot} {seg['stats']['mean']:+.3f}%")
    if lost:
        parts.append(lost_detail)
    detail = ", ".join(parts)

    worst = max(seg["stats"]["mean"] for seg in scored)
    if worst > BD_RATE_FAIL_PCT:
        add_gate(suite_results, "bd_rate", "fail", detail)
    elif worst > BD_RATE_WARN_PCT or lost:
        add_gate(suite_results, "bd_rate", "warn", detail)
    else:
        add_gate(suite_results, "bd_rate", "pass", detail)


def check_stereo_axis(suite_results, base, cand):
    """Report how far each build's decoded left/right image is from the source's, as its own axis.

    MOS is monaural, so it cannot see a stereo image change in either direction; folding the two
    into one score would hide the trade. This compares builds across a rate ladder in PS-ICC
    steps (see scripts/stereo_axis.py), on every decoder both builds carry a score for, so a
    change only a spec-following decoder realises is not credited on its own.

    A decision gate. The noise floor (MDE_STEPS) decides what is worth showing: a build that moves an
    LC ladder's image by more than it gets one row, and warns when the image is farther on either
    decoder. A change that moves the image and the rate in opposite directions, either way, is a trade
    for the reader to decide. A hard fail (FAIL_STEPS) exists in the code but is not set: the whole gap
    between FAAC and Apple is under twice the floor, and accepted quantizer changes move this axis by
    about that much, so no line above detection would fail anything a real regression produces and
    not block normal work. VBR only ever warns until its own noise floor has been measured, and an HE
    ladder is never gated.
    """
    try:
        sys.path.insert(
            0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))
        import stereo_axis as sa
        analysis = sa.analyze(base.get("matrix", {}), cand.get("matrix", {}))
    except Exception as e:
        add_gate(suite_results, "stereo", "skip", f"failed: {e}")
        return

    suite_results["stereo_axis"] = analysis
    if not any("ic_icc" in rec for rec in base.get("matrix", {}).values()):
        add_gate(suite_results, "stereo", "skip", "the baseline results carry no stereo scores")
        return
    lc = [lad for lad in analysis["ladders"] if lad["lc"]]
    if not lc:
        add_gate(suite_results, "stereo", "skip", "no LC ladder with enough rungs and stereo scores")
        return

    mde = sa.MDE_STEPS
    improved, regressed, parts = [], [], []
    failing, traded_back = [], []
    bd_mean = {(seg["corpus"], seg["object_type"]): seg["stats"]["mean"]
               for seg in suite_results.get("bd_rate_segments", []) if seg.get("stats")}
    for lad in lc:
        cells = []
        for decoder, res in sorted(lad["decoders"].items()):
            if res["aggregate"] is None:
                continue
            agg = res["aggregate"]
            word = "closer" if agg > mde else "farther" if agg < -mde else "unchanged"
            if word == "closer":
                improved.append(decoder)
            elif word == "farther":
                regressed.append(decoder)
            cells.append((decoder, word, agg, res["lead"]))
        if cells:
            aggs = {d: a for d, _, a, _ in cells}
            if {d for d, w, _, _ in cells if w == "farther"}:
                bd = bd_mean.get((lad["corpus"], lad["object_type"]))
                if bd is not None and bd <= -BD_RATE_WARN_PCT:
                    traded_back.append(lad["corpus"])
                elif sa.FAIL_STEPS is not None and all(aggs.get(d, 0) < -sa.FAIL_STEPS for d in ("faad3", "ffmpeg")):
                    failing.append(lad["corpus"])
            by_word = {}
            for decoder, word, agg, lead in cells:
                where = f" ({sa.band_label(lead)})" if word != "unchanged" else ""
                by_word.setdefault(word, []).append(f"{decoder} {agg + 0.0:+.3f}{where}")
            order = ("closer", "unchanged", "farther")
            parts.append((lad["corpus"].removeprefix("audio_"),
                          ", ".join(f"{word} on {' / '.join(items)}"
                                    for word, items in sorted(by_word.items(), key=lambda kv: order.index(kv[0])))))
    if not parts:
        add_gate(suite_results, "stereo", "skip", "no LC ladder has a band that both builds delivered")
        return

    # A second ladder (44.1 and 48 kHz) needs its name or the row cannot be read.
    text = "; ".join(t if len(parts) == 1 else f"{name}: {t}" for name, t in parts)
    bd_gate = next((g["status"] for g in suite_results["gates"] if g["name"] == "bd_rate"), None)
    if regressed:
        enforced = suite_results.get("rate_control_mode", "abr") in ("abr", "cbr")
        if failing and enforced:
            status, detail = "fail", f"farther from the source: {text}"
        elif traded_back and not failing:
            status, detail = "warn", f"a trade, needs a decision: image {text}, but bd_rate improved"
        else:
            status, detail = "warn", f"farther from the source: {text}"
    elif improved and bd_gate in ("warn", "fail"):
        status, detail = "warn", f"a trade, needs a decision: {text}, but bd_rate is {bd_gate}"
    else:
        status, detail = "pass", text
    add_gate(suite_results, "stereo", status, detail)
    if status == "warn":
        suite_results["stereo_row"] = f"{detail} ⚠️"
    elif improved:
        suite_results["stereo_row"] = f"{text} 🎧"


def check_footprint(suite_results, base, cand):
    """Gate .text + .rodata + .data of the release shared library.

    Whole-file size moves with symbol tables, build IDs and section padding for
    reasons unrelated to code, which is why lib_size stayed display-only. The
    section sum does not move for those reasons, so it can carry a gate.
    Including .data along with .text and .rodata reflects total Flash/ROM code
    footprint in embedded targets, ensuring constant table relocations between
    .data and .rodata evaluate as net-zero Flash change.
    """
    b_sec = base.get("lib_sections") or {}
    c_sec = cand.get("lib_sections") or {}
    if not b_sec or not c_sec:
        add_gate(suite_results, "footprint", "skip",
                 "no section sizes in results (pre-dates the metric?)")
        return

    b_fp = get_toolchain_fp_key(base)
    c_fp = get_toolchain_fp_key(cand)
    if b_fp != c_fp:
        add_gate(suite_results, "footprint", "skip",
                 f"toolchain differs: base {b_fp or 'unknown'} vs cand {c_fp or 'unknown'}")
        return

    if bool(base.get("xhe")) != bool(cand.get("xhe")):
        add_gate(suite_results, "footprint", "skip",
                 "only one of the builds has xHE-AAC; compare builds without it")
        return

    # The gated number is the sum over all four libraries of one faac build.
    # Comparing that sum against a libfaac-only measurement is meaningless, so
    # a side that lacks the multi-library data skips the gate visibly.
    b_full = bool(base.get("footprint_scope") == "faac-build"
                  or base.get("lib_footprint_breakdown"))
    c_full = bool(cand.get("footprint_scope") == "faac-build"
                  or cand.get("lib_footprint_breakdown"))
    if b_full != c_full:
        # The two lib_size numbers measure different sets of libraries, so any
        # cross-scope percentage is meaningless; suppress it from the summary.
        suite_results["footprint_scope_mismatch"] = True
        add_gate(suite_results, "footprint", "skip",
                 "footprint scope mismatch: base measures "
                 f"{'the full faac build' if b_full else 'libfaac only'}, "
                 f"candidate measures {'the full faac build' if c_full else 'libfaac only'}")
        return

    b_code = b_sec.get("text", 0) + b_sec.get("rodata", 0) + b_sec.get("data", 0)
    c_code = c_sec.get("text", 0) + c_sec.get("rodata", 0) + c_sec.get("data", 0)
    if b_code <= 0:
        add_gate(suite_results, "footprint", "skip", "baseline code size is zero")
        return

    delta = c_code - b_code
    frac = delta / b_code
    suite_results["footprint_delta"] = delta
    suite_results["footprint_frac"] = frac * 100

    # Per-library attribution of the summed delta, for reporting.
    b_libs = base.get("lib_footprint_breakdown") or {}
    c_libs = cand.get("lib_footprint_breakdown") or {}
    if b_libs and c_libs:
        rom = lambda lib: sum((c_libs.get(lib) or {}).get(k, 0)
                              for k in ("text", "rodata", "data")) - sum(
                                 (b_libs.get(lib) or {}).get(k, 0)
                                 for k in ("text", "rodata", "data"))
        suite_results["footprint_lib_delta"] = {lib: rom(lib)
                                                for lib in sorted(set(b_libs) | set(c_libs))}
    detail = (f".text+.rodata+.data {b_code} -> {c_code} "
              f"({delta:+d} bytes, {frac * 100:+.2f}%)")

    if delta > FOOTPRINT_FAIL_BYTES and frac > FOOTPRINT_FAIL_FRAC:
        if delta <= FOOTPRINT_ALLOW:
            add_gate(suite_results, "footprint", "warn",
                     f"{detail}; accepted via --footprint-allow {FOOTPRINT_ALLOW}")
        else:
            add_gate(suite_results, "footprint", "fail",
                     f"{detail}; if intended, re-run with "
                     f"--footprint-allow {delta}")
    elif delta > FOOTPRINT_WARN_BYTES:
        add_gate(suite_results, "footprint", "warn", detail)
    else:
        add_gate(suite_results, "footprint", "pass", detail)

    # Ungated attribution: turn "the library grew" into "frame.c.o grew".
    b_obj = base.get("object_text") or {}
    c_obj = cand.get("object_text") or {}
    movers = sorted(
        ((c_obj.get(k, 0) - b_obj.get(k, 0), k)
         for k in set(b_obj) | set(c_obj)),
        key=lambda kv: -abs(kv[0]))
    suite_results["object_movers"] = [m for m in movers if m[0]][:8]


# Throughput gate. Requiring the whole confidence interval past the line, not
# just the point estimate, is what stops a noisy runner failing a clean PR.
TP_FAIL_RATIO = 1.05
TP_WARN_RATIO = 1.02

# Loss of a changed decode that fails the decoder gate, in MOS and in stereo error.
DECODER_LOSS = 0.05
TP_BOOTSTRAP_N = 2000


def _bootstrap_tp_ratio(base_s, cand_s, rng):
    """95% CI for candidate/baseline encode time, pooled over signals.

    Resamples within each signal to carry timing noise, takes the minimum --
    the same estimator phase1 reports, since interference is one-sided -- and
    averages log-ratios across signals so no single slow signal dominates.
    """
    import math

    signals = [k for k in cand_s if k in base_s
               and base_s[k] and cand_s[k]]
    if not signals:
        return None

    draws = []
    for _ in range(TP_BOOTSTRAP_N):
        logs = []
        for k in signals:
            b = base_s[k]
            c = cand_s[k]
            bm = min(rng.choice(b) for _ in b)
            cm = min(rng.choice(c) for _ in c)
            if bm > 0 and cm > 0:
                logs.append(math.log(cm / bm))
        if logs:
            draws.append(math.exp(sum(logs) / len(logs)))

    if not draws:
        return None
    draws.sort()
    lo = draws[int(0.025 * len(draws))]
    hi = draws[min(int(0.975 * len(draws)), len(draws) - 1)]
    point = draws[len(draws) // 2]
    return point, lo, hi, len(signals)


def check_throughput(suite_results, base, cand):
    """Gate encode time on the lower bound of the cand/base ratio."""
    import random

    base_s = base.get("throughput_samples") or {}
    cand_s = cand.get("throughput_samples") or {}
    if not base_s or not cand_s:
        add_gate(suite_results, "throughput", "skip",
                 "no per-run timing samples (pre-dates the metric?)")
        return

    # Same machine, same boot, or the comparison is between two hosts rather
    # than two builds. A cached baseline carries the timings of whatever runner
    # produced it, which is why this is checked rather than assumed.
    b_host = get_fp_key(base, "host_fp")
    c_host = get_fp_key(cand, "host_fp")
    if b_host != c_host:
        add_gate(suite_results, "throughput", "skip",
                 "baseline timings came from a different machine or boot "
                 "(stale cache?); re-run the baseline with --throughput-only "
                 "on this host to gate")
        return

    res = _bootstrap_tp_ratio(base_s, cand_s, random.Random(0))
    if res is None:
        add_gate(suite_results, "throughput", "skip",
                 "no signal measured on both sides")
        return

    tp_metric = cand.get("throughput_metric") or base.get("throughput_metric") or "timing"
    metric_label = "instruction count" if tp_metric == "cachegrind" else "encode time"

    point, lo, hi, n = res
    detail = (f"{metric_label} x{point:.3f} (95% CI {lo:.3f}-{hi:.3f}) "
              f"over {n} signal(s)")
    suite_results["tp_ratio"] = point
    suite_results["tp_counted"] = tp_metric == "cachegrind"

    # The CI must clear the line entirely, so an ambiguous result warns rather
    # than fails.
    if lo > TP_FAIL_RATIO:
        add_gate(suite_results, "throughput", "fail", detail)
    elif lo > TP_WARN_RATIO:
        add_gate(suite_results, "throughput", "warn", detail)
    else:
        add_gate(suite_results, "throughput", "pass", detail)


# Haze gate (phase4_haze.py). The clips are a loud bass playing alone, the same
# bass under quiet treble (a known answer: no haze to remove) and kicks over
# silence. Everything is read from the decoded audio and judged against the
# baseline run, never against an absolute level, so a change that lowers the
# haze passes and one that raises it fails.
HAZE_FAIL_DB = 3.0              # decoded 1.2-8 kHz power above the baseline's
PRE_ONSET_MEAN_DB = 1.3         # mean rise of the error before the kicks
PRE_ONSET_MAX_DB = 6.0          # rise at any single kick


def _haze_regressions(role, b, c):
    """What got worse between two cases of one role, as short phrases."""
    if role == "attack":
        rises = [cv - bv for bv, cv in zip(b["pre_db"], c["pre_db"])]
        out = []
        if sum(rises) / len(rises) > PRE_ONSET_MEAN_DB:
            out.append("attacks smeared (mean)")
        if max(rises) > PRE_ONSET_MAX_DB:
            out.append("attacks smeared (one kick)")
        return out
    return ["more haze"] if c["haze_db"] - b["haze_db"] > HAZE_FAIL_DB else []


def _haze_measure(role, m):
    """The measurement a role is judged on, or None if the case lacks it."""
    if role == "attack":
        pre = m.get("pre_db")
        return pre if pre and all(v is not None for v in pre) else None
    return m.get("haze_db")


def check_haze(suite_results, base, cand):
    """Gate the bass-haze metrics against the baseline run.

    "bass": the haze must not grow by more than HAZE_FAIL_DB. "control" (the
    same bass under quiet treble) is judged the same way; it is a known answer
    that reads about 0 dB. "attack" (kicks over silence): the error in the
    20 ms before each kick must not rise by more than PRE_ONSET_MEAN_DB on
    average or PRE_ONSET_MAX_DB at any kick, so a rule that lets bass go long
    does not smear real attacks. That catches an all-long regression, not a
    mild one. The share of short windows is not gated: it moves with
    block-switching changes that leave the audio no worse.

    A case the baseline measured but the candidate did not (a crashed encode, a
    missing block) fails: a gate that quietly drops the cases it cannot read
    passes exactly when something broke. Only a baseline without the metric
    (for example a cached result) skips.
    """
    b_cases = (base.get("haze") or {}).get("cases") or {}
    c_cases = (cand.get("haze") or {}).get("cases") or {}
    if not b_cases:
        add_gate(suite_results, "haze", "skip",
                 "no haze cases in the baseline (produced without the metric?)")
        return

    parts, worse = [], []
    for name in sorted(b_cases):
        b, c = b_cases[name], c_cases.get(name)
        role = (c or {}).get("role") or b.get("role") or "bass"
        b_val = _haze_measure(role, b)
        if b_val is None:
            continue                        # the baseline could not measure it either
        c_val = _haze_measure(role, c) if c else None
        if c_val is None:
            worse.append(f"{name} (candidate produced no measurement)")
            continue
        if role == "attack":
            rises = [cv - bv for bv, cv in zip(b_val, c_val)]
            parts.append(f"{name} pre-onset error {sum(rises) / len(rises):+.1f} dB mean, "
                         f"{max(rises):+.1f} dB worst kick")
        else:
            parts.append(f"{name} haze {b_val:+.1f}->{c_val:+.1f} dB")
        bad = _haze_regressions(role, {**b, "haze_db": b.get("haze_db"), "pre_db": b.get("pre_db")}, c)
        if bad:
            worse.append(f"{name} ({', '.join(bad)})")
    if not parts and not worse:
        add_gate(suite_results, "haze", "skip", "haze cases carry no measurements")
        return
    detail = "; ".join(parts)
    if worse:
        add_gate(suite_results, "haze", "fail", f"{detail}; regressed: {', '.join(worse)}")
    else:
        add_gate(suite_results, "haze", "pass", detail)

# Gapless gate (gapless.py). A stream that carries an elst or an
# iTunSMPB tag claims sample-accurate playback, so a gapless-aware decode of it
# must match the source in length and alignment. Builds that predate the tags
# write neither and land wherever their muxer put them, so an untagged stream is
# never asked to be exact; a stream that loses its tags is the regression.
GAPLESS_FRAME_TOL = 4           # decoded minus source frames, at the source rate
GAPLESS_LAG_TOL = 8             # samples of offset against the source


def _gapless_tagged(case):
    return bool(case and (case.get("elst") or case.get("itunsmpb")))


def check_transients(suite_results):
    """Report a shift of pre-echo or of the error after attacks over the clips as a whole.

    Like the stereo image, this is an axis MOS hardly sees. It never fails a run: farther from
    the source is a trade for the reader to decide.
    """
    changed = [p for p in suite_results.get("transients", {}).get("pairs", []) if p["dnper"] or p["dres"]]
    # The rates of one clip are not independent, so each clip counts once.
    clips = defaultdict(list)
    for p in changed:
        clips[p["clip"]].append(p)
    if len(clips) < 3:
        add_gate(suite_results, "transient", "skip", "fewer than 3 clips with attacks changed")
        return

    better, worse, parts = False, False, []
    for field, label in (("dnper", "pre-echo"), ("dres", "error after attacks")):
        ci = bootstrap_mean_ci([sum(p[field] for p in ps) / len(ps) for ps in clips.values()])
        if abs(ci["mean"]) < TRANSIENT_MEAN_DB or ci["lo"] <= 0 <= ci["hi"]:
            parts.append(f"{label} unchanged")
            continue
        better |= ci["mean"] < 0
        worse |= ci["mean"] > 0
        parts.append(f"{label} {ci['mean']:+.2f} dB [{ci['lo']:+.2f}, {ci['hi']:+.2f}]")
    names = sorted({p["scenario"] for p in changed}, key=get_scenario_sort_key)
    where = ", ".join(names) if len(names) <= 3 else f"{len(names)} scenarios"
    text = f"{', '.join(parts)} ({len(clips)} clips, {where})"
    if worse:
        text = f"{'a trade' if better else 'worse'}, needs a decision: {text}"
    add_gate(suite_results, "transient", "warn" if worse else "pass", text)
    if worse or better:
        suite_results["transient_row"] = f"{text} {'⚠️' if worse else '🥁'}"


# Gates that earn a report line only when something is wrong. The decision stays
# in the gates list of the results either way.
QUIET_GATES = {"gapless", "stereo", "onesided", "transient"}


def gate_is_reported(gate):
    """Whether the report prints this gate: always, except quiet gates that passed or skipped."""
    return gate["name"] not in QUIET_GATES or gate["status"] in ("fail", "warn")


def check_gapless(suite_results, base, cand):
    """Gate gapless playback of the candidate's streams against the baseline's."""
    block = cand.get("gapless")
    if block is not None and "error" in block:
        add_gate(suite_results, "gapless", "fail", f"gapless check did not run: {block['error']}")
        return
    if not block or "skipped" in block:
        add_gate(suite_results, "gapless", "skip",
                 (block or {}).get("skipped", "no gapless block in the candidate (check not run)"))
        return
    base_cases = (base.get("gapless") or {}).get("cases") or {}
    configs = block.get("configs") or {}
    probe_failed = [f for f in block.get("failed", []) if "config" in f]
    if probe_failed:
        # Only a probe that encoded with tags, or could not be encoded at all, lands here;
        # a build that writes no tags makes no claim and is never failed for lacking them.
        add_gate(suite_results, "gapless", "fail", "delay probe failed for " + "; ".join(
            f"{f['config']}: {f['error']}" for f in probe_failed[:3]))
        return
    inexact, lost, tagged = [], [], 0
    for key, case in sorted(block["cases"].items()):
        if _gapless_tagged(case):
            tagged += 1
            # A stream's own lag is report-only (music does not carry it reliably at low
            # rates); the delay is its configuration's, judged below. Results written
            # before the probe have no configs and are judged on the stream's lag as before.
            lag_off = not configs and abs(case["lag"]) > GAPLESS_LAG_TOL
            if abs(case["frame_error"]) > GAPLESS_FRAME_TOL or lag_off:
                inexact.append(f"{key} ({case['frame_error']:+d} frames" + ("" if configs else f", lag {case['lag']:+d}") + ")")
        elif _gapless_tagged(base_cases.get(key)):
            lost.append(key)
    # Every configuration in the matrix is judged, sampled streams or not.
    tagged_configs = {c: v for c, v in configs.items() if _gapless_tagged(v)}
    off = [f"{c} (lag {v['lag']:+.0f})" for c, v in sorted(tagged_configs.items()) if abs(v["lag"]) > GAPLESS_LAG_TOL]
    total = len(block["cases"])
    if not tagged and not lost and not tagged_configs:
        add_gate(suite_results, "gapless", "skip",
                 f"no gapless metadata in the candidate's {total} streams, and none to lose")
        return
    base_tagged = sum(1 for c in base_cases.values() if _gapless_tagged(c))
    detail = f"{tagged} of {total} streams tagged ({base_tagged} in the baseline)"
    problems = []
    if inexact:
        problems.append(f"{len(inexact)} tagged stream(s) not sample-exact: " + ", ".join(inexact[:5]))
    if off:
        problems.append(f"{len(off)} tagged configuration(s) not sample-exact: " + ", ".join(off[:5]))
    if lost:
        problems.append(f"{len(lost)} stream(s) lost the baseline's gapless tags: " + ", ".join(lost[:5]))
    add_gate(suite_results, "gapless", "fail" if problems else "pass",
             detail + ("; " + "; ".join(problems) if problems else ", all exact"))


def check_onesided(suite_results, base, cand):
    """Fail when a loud channel next to a quiet one breaks where the baseline got it right."""
    block = cand.get("onesided") or {"skipped": "no one-sided block in the candidate (check not run)"}
    base_block = base.get("onesided") or {}
    if "error" in block:
        add_gate(suite_results, "onesided", "fail", f"one-sided check did not run: {block['error']}")
        return
    if "skipped" in block:
        ran = "cases" in base_block
        add_gate(suite_results, "onesided", "fail" if ran else "skip",
                 block["skipped"] + (", but the baseline ran the check" if ran else ""))
        return
    # Only here: a run without the check, such as footprint alone, may lack its packages.
    from onesided import REPORT_ONLY, problems
    before = problems(base_block) if "cases" in base_block else {}
    bad = {(d, c): w for d, cs in problems(block).items() if d not in REPORT_ONLY for c, w in cs.items()}
    new = {k: w for k, w in bad.items() if k[0] in before and k[1] in base_block["cases"] and k[1] not in before[k[0]]}
    lost = sorted(set(base_block.get("cases", {})) - set(block["cases"]))
    total = len(block["cases"])
    detail = f"{total - len({c for _, c in bad})} of {total} one-sided files play right"
    fixed = {(d, c) for d, cs in before.items() if d in block["decoders"] and d not in REPORT_ONLY for c in cs} - set(bad)
    if fixed:
        detail += f", {len({c for _, c in fixed})} fixed"
    show = lambda items: ", ".join(f"{c} in {d} ({w})" for (d, c), w in sorted(items.items())[:3])
    if new or lost:
        if new:
            detail += f"; {len(new)} broken: {show(new)}"
        if lost:
            detail += f"; {len(lost)} no longer encoded: {', '.join(lost[:3])}"
        add_gate(suite_results, "onesided", "fail", detail)
    elif bad:
        add_gate(suite_results, "onesided", "warn", f"{detail}; not new: {show(bad)}")
    else:
        add_gate(suite_results, "onesided", "pass", detail)


def decoder_lost_quality(case):
    """Whether a changed stream lost audio, MOS or stereo image."""
    if case.get("format_change") or case.get("base_frames") != case.get("cand_frames"):
        return True
    return (case.get("mos_base", 0) - case.get("mos_cand", 0) > DECODER_LOSS or
            case.get("stereo_error_cand", 0) - case.get("stereo_error_base", 0) > DECODER_LOSS)


def check_decoder(suite_results, base, cand):
    """Fail when the candidate faad decodes worse than the baseline. Output that
    changed without a loss warns, as MOS does not hear every fault."""
    from phase5_decoder_diff import MAX_SCORED
    block = cand.get("decoder_diff")
    if block is not None and "error" in block:
        add_gate(suite_results, "decoder", "fail", f"decoder diff did not run: {block['error']}")
        return
    if block is not None and "skipped" in block:
        add_gate(suite_results, "decoder", "skip", block["skipped"])
        return
    if not block:
        baseline = base.get("decoder_diff")
        if baseline is not None and "skipped" not in baseline:
            add_gate(suite_results, "decoder", "fail", "candidate produced no decoder diff")
        else:
            add_gate(suite_results, "decoder", "skip", "no candidate decoder_diff block; baseline faad unavailable or phase not run")
        return
    base_failed = {x["file"] for x in block["failed"] if x["side"] == "base"}
    regressions = {x["file"] for x in block["failed"]
                   if x["side"] == "cand" and x["file"] not in base_failed}
    changed = block["changed"]
    scored = [x for x in changed if "mos_base" in x and "mos_cand" in x]
    regressions.update(x["file"] for x in changed if decoder_lost_quality(x))
    if len(scored) < min(len(changed), MAX_SCORED):
        regressions.update(x["file"] for x in changed if x not in scored)
    detail = f"{block['unchanged']} of {block['streams']} streams identical"
    if changed:
        detail += f", {len(changed)} changed, {len(scored)} of them scored"
    if regressions:
        detail += "; worse or not comparable: " + ", ".join(sorted(regressions)[:3])
        if len(regressions) > 3:
            detail += f" and {len(regressions) - 3} more"
    add_gate(suite_results, "decoder", "fail" if regressions else "warn" if changed else "pass", detail)
    suite_results["decoder_diff"] = block


def get_fp_key(results, field):
    """Stable string identity from a fingerprint dict in a results file."""
    fp = results.get(field) or {}
    if not fp:
        return ""
    return "|".join(f"{k}={fp[k]}" for k in sorted(fp))


def get_toolchain_fp_key(results):
    """Stable string identity of the toolchain that produced a results file."""
    return get_fp_key(results, "toolchain_fp")


def analyze_pair(base_file, cand_file):
    try:
        with open(base_file, "r") as f:
            base = json.load(f)
    except Exception as e:
        sys.stderr.write(
            f"  Warning: Could not load baseline file {base_file}: {e}\n")
        base = {}

    try:
        with open(cand_file, "r") as f:
            cand = json.load(f)
    except Exception as e:
        sys.stderr.write(
            f"  Error: Could not load candidate file {cand_file}: {e}\n")
        return None

    base_m = base.get("matrix", {})
    cand_m = cand.get("matrix", {})

    transients = transient_comparison(base_m, cand_m)
    rc_mode = next((o.get("rate_control_mode") for o in cand_m.values() if o.get("rate_control_mode")), "abr")
    suite_results = {
        "transients": transients,
        "gates": [],
        "bd_rate_segments": [],
        "bd_rate_notes": [],
        "has_regression": False,
        "decode_error_count": 0,
        "missing_data": False,
        "mos_delta_sum": 0,
        "mos_count": 0,
        "missing_mos_count": 0,
        "mos_deltas": [],
        "clip_wins": 0,
        "clip_losses": 0,
        "ic_delta_sum": 0,
        "ic_count": 0,
        "worst_ic_regression": (0, "N/A"),
        "stereo_axis": None,
        "stereo_row": None,
        "transient_row": None,
        "tp_reduction": 0,
        "lib_size_chg": 0,
        "lib_text_chg": 0,
        "lib_rodata_chg": 0,
        "bitrate_chg_sum": 0,
        "bitrate_count": 0,
        "bitrate_acc_sum": 0,
        "bitrate_acc_count": 0,
        "bitrate_bias_sum": 0,
        "vbr_bitrate_chg_sum": 0,
        "vbr_bitrate_chg_count": 0,
        "vbr_anomalies": [],
        "regressions": [],
        "reg_critical": [],
        "reg_significant": [],
        "reg_minor": [],
        "new_wins": [],
        "significant_wins": [],
        "opportunities": [],
        "bit_exact_count": 0,
        "comparable_cases": 0,
        "total_cases": 0,
        "all_cases": [],
        "worst_mos_drop": (0, "N/A"),
        "worst_bitrate_err": (0, "N/A"),
        "scenario_stats": defaultdict(
            lambda: {
                "tp_sum_cand": 0,
                "tp_sum_base": 0,
                "mos_delta_sum": 0,
                "mos_count": 0,
                "ic_delta_sum": 0,
                "ic_count": 0,
                "transient_nper_delta_sum": 0,
                "transient_count": 0,
                "transient_wins": 0,
                "transient_losses": 0,
                "bitrate_acc_sum": 0,
                "bitrate_acc_count": 0,
                "vbr_bitrate_chg_sum": 0,
                "vbr_bitrate_chg_count": 0,
                "mos_deltas": [],
                "cand_mos": [],
                "cand_bitrate": [],
                "count": 0}),
        "base_tp": base.get("throughput", {}),
        "cand_tp": cand.get("throughput", {}),
        "base_sha": base.get("sha"),
        "cand_sha": cand.get("sha"),
        "rate_control_mode": rc_mode,
        "mos_backend": next((o.get("mos_backend") or o.get("mos_provider") for o in cand_m.values() if o.get("mos_backend") or o.get("mos_provider")), "zimtohrli")
    }

    # Aggregate scenario-level transient stats from paired clips
    if transients.get("pairs"):
        for p in transients["pairs"]:
            sc = p.get("scenario", "")
            if sc:
                suite_results["scenario_stats"][sc]["transient_nper_delta_sum"] += p["dnper"]
                suite_results["scenario_stats"][sc]["transient_count"] += 1
                if p["dnper"] <= -TRANSIENT_FLAG_DB and p["dres"] < TRANSIENT_FLAG_DB:
                    suite_results["scenario_stats"][sc]["transient_wins"] += 1
                elif p["dnper"] >= TRANSIENT_FLAG_DB or (p["dres"] >= TRANSIENT_FLAG_DB and p["dnper"] > -TRANSIENT_FLAG_DB):
                    suite_results["scenario_stats"][sc]["transient_losses"] += 1

    if cand_m:
        suite_results["total_cases"] = len(cand_m)
        # A scenario the baseline's encoder cannot run says nothing about consistency.
        base_scenarios = {b.get("scenario") for b in base_m.values()}
        suite_results["comparable_cases"] = sum(
            1 for o in cand_m.values() if not is_xhe_scenario(o.get("scenario"))
            or o.get("scenario") in base_scenarios)
        # Sort by dataset/bitrate, then filename. Precompute keys for performance.
        decorated = []
        for k, o in cand_m.items():
            scen_key = get_scenario_sort_key(o.get("scenario", ""))
            filename = o.get("filename", k)
            decorated.append(((scen_key, filename), k))

        decorated.sort()
        for _, k in decorated:
            o = cand_m[k]
            b = base_m.get(k, {})

            filename = o.get("filename", k)
            scenario = o.get("scenario", "")
            display_name = f"{scenario}: {filename}"

            o_mos = o.get("mos")
            b_mos = b.get("mos")
            thresh = o.get("thresh", 1.0)

            o_size = o.get("size")
            b_size = b.get("size")

            o_bitrate = o.get("bitrate")
            o_target = o.get("bitrate_target")

            # xHE-AAC has a section of its own. Its regressions count like any
            # other, but the averages are AUTO's, comparable with older runs.
            auto = not is_xhe_scenario(scenario)
            if o_mos is not None:
                suite_results["scenario_stats"][scenario]["cand_mos"].append(o_mos)
            if o_bitrate:
                suite_results["scenario_stats"][scenario]["cand_bitrate"].append(o_bitrate)

            acc = None
            bitrate_err = None
            b_bitrate = b.get("bitrate")

            if rc_mode == "vbr":
                # In VBR mode, bitrate naturally varies per clip complexity.
                # Measure bitrate change relative to baseline for the same -q setting.
                if o_bitrate is not None and b_bitrate is not None and b_bitrate > 0:
                    vbr_chg = (o_bitrate - b_bitrate) / b_bitrate * 100
                    suite_results["vbr_bitrate_chg_sum"] += vbr_chg
                    suite_results["vbr_bitrate_chg_count"] += 1
                    suite_results["scenario_stats"][scenario]["vbr_bitrate_chg_sum"] += vbr_chg
                    suite_results["scenario_stats"][scenario]["vbr_bitrate_chg_count"] += 1

                    # Bug detection / anomaly flag: clip bitrate drifting >= 15% from baseline
                    if abs(vbr_chg) >= 15.0:
                        suite_results["vbr_anomalies"].append((display_name, vbr_chg))
            else:
                # ABR mode: target-bitrate accuracy and bias relative to cfg["bitrate"]
                if o_bitrate is not None and o_target is not None and o_target > 0:
                    bitrate_err = (o_bitrate - o_target) / o_target * 100
                    acc = (1.0 - abs(o_bitrate - o_target) / o_target) * 100
                    if auto:
                        suite_results["bitrate_acc_sum"] += acc
                        suite_results["bitrate_acc_count"] += 1
                        suite_results["bitrate_bias_sum"] += bitrate_err
                    suite_results["scenario_stats"][scenario]["bitrate_acc_sum"] += acc
                    suite_results["scenario_stats"][scenario]["bitrate_acc_count"] += 1

                    if abs(bitrate_err) > abs(suite_results["worst_bitrate_err"][0]):
                        suite_results["worst_bitrate_err"] = (bitrate_err, display_name)

            o_time = o.get("time")
            b_time = b.get("time")
            speed_delta = None

            if o_time is not None and b_time is not None and b_time > 0:
                suite_results["scenario_stats"][scenario]["tp_sum_cand"] += o_time
                suite_results["scenario_stats"][scenario]["tp_sum_base"] += b_time
                suite_results["scenario_stats"][scenario]["count"] += 1
                speed_delta = (1 - o_time / b_time) * 100


            # Stereo image fidelity (Phase 3). ic_err = inter-channel coherence
            # error, lower = truer stereo image. Sign matches MOS: a positive
            # delta means the candidate improved fidelity (reduced the error).
            o_ic = o.get("ic_err")
            b_ic = b.get("ic_err")
            if o_ic is not None and b_ic is not None:
                ic_delta = b_ic - o_ic
                if auto:
                    suite_results["ic_delta_sum"] += ic_delta
                    suite_results["ic_count"] += 1
                suite_results["scenario_stats"][scenario]["ic_delta_sum"] += ic_delta
                suite_results["scenario_stats"][scenario]["ic_count"] += 1
                if ic_delta < suite_results["worst_ic_regression"][0]:
                    suite_results["worst_ic_regression"] = (ic_delta, display_name)

            o_md5 = o.get("md5", "")
            b_md5 = b.get("md5", "")

            if o_md5 and b_md5 and o_md5 == b_md5:
                suite_results["bit_exact_count"] += 1

            size_chg = "N/A"
            if o_size is not None and b_size is not None and b_size > 0:
                size_chg_val = (o_size - b_size) / b_size * 100
                size_chg = f"{size_chg_val:+.2f}%"
                suite_results["bitrate_chg_sum"] += size_chg_val
                suite_results["bitrate_count"] += 1
            elif o_size is None:
                suite_results["missing_data"] = True

            status = "✅"
            delta = 0
            bit_exact = "MATCH" if o_md5 and b_md5 and o_md5 == b_md5 else "❌"

            if o_mos is not None:
                if b_mos is not None:
                    delta = o_mos - b_mos
                    suite_results["mos_deltas"].append(delta)
                    if auto:
                        suite_results["mos_delta_sum"] += delta
                        suite_results["mos_count"] += 1
                        if delta > 0.005:
                            suite_results["clip_wins"] += 1
                        elif delta < -0.005:
                            suite_results["clip_losses"] += 1
                    suite_results["scenario_stats"][scenario]["mos_delta_sum"] += delta
                    # Retained so a scenario mean can carry a CI and a sign
                    # count. A mean of +0.02 built from 49 consistent small
                    # wins and one built from 3 large ones against 46 losses
                    # print identically without this.
                    suite_results["scenario_stats"][scenario]["mos_deltas"].append(delta)
                    suite_results["scenario_stats"][scenario]["mos_count"] += 1

                    if delta < suite_results["worst_mos_drop"][0]:
                        suite_results["worst_mos_drop"] = (delta, display_name)

                if o_mos < (thresh - 0.5):
                    status = "🤮"  # Awful
                elif o_mos < thresh:
                    status = "📉"  # Bad/Poor

                if b_mos is not None:
                    if b_mos >= thresh and o_mos < thresh:
                        status = "💀" # Critical Regression
                        suite_results["has_regression"] = True
                    elif delta < -0.1:
                        status = "❌"  # Significant Regression
                        suite_results["has_regression"] = True
                    elif delta < -0.05:
                        status = "⚠️"  # Minor Regression
                    elif delta > 0.1:
                        status = "🌟"  # Significant Win

                # Check for New Win (Baseline failed, Candidate passed)
                if b_mos is not None and b_mos < thresh and o_mos >= thresh:
                    suite_results["new_wins"].append({
                        "display_name": display_name,
                        "mos": o_mos,
                        "b_mos": b_mos,
                        "delta": delta
                    })

            if o_mos is None:
                status = "❌"  # Missing MOS is a failure
                suite_results["missing_mos_count"] += 1
                if ENABLED_GATES is None or "mos" in ENABLED_GATES:
                    suite_results["has_regression"] = True
                suite_results["missing_data"] = True
                delta = -10.0  # Force to top of regressions

            # Decode validation (phase1). A candidate that fails to decode is a
            # broken bitstream regardless of MOS. Always count it; only hard-fail
            # the run when --strict-decode is set (see STRICT_DECODE note above).
            if o.get("decode_error"):
                suite_results["decode_error_count"] += 1
                if STRICT_DECODE:
                    status = "💀"
                    suite_results["has_regression"] = True
                    delta = min(delta, -9.0)  # sort near the top of regressions

            mos_str = f"{o_mos:.2f}" if o_mos is not None else "N/A"
            b_mos_str = f"{b_mos:.2f}" if b_mos is not None else "N/A"
            delta_mos = f"{(o_mos - b_mos):+.2f}" if (
                o_mos is not None and b_mos is not None) else "N/A"
            target_str = f"{o_target}k" if o_target else "N/A"
            actual_str = f"{o_bitrate:.1f}k" if o_bitrate else "N/A"
            acc_str = f"{acc:.1f}%" if acc is not None else "N/A"
            speed_str = f"{speed_delta:+.1f}%" if speed_delta is not None else "N/A"

            case_data = {
                "display_name": display_name,
                "status": status,
                "mos": o_mos,
                "b_mos": b_mos,
                "delta": delta,
                "size_chg": size_chg,
                "line": f"| {display_name} | {status} | {mos_str} ({b_mos_str}) | {delta_mos} | {target_str} | {actual_str} | {acc_str} | {speed_str} | {bit_exact} |"
            }

            suite_results["all_cases"].append(case_data)
            if status == "💀":
                suite_results["reg_critical"].append(case_data)
                suite_results["regressions"].append(case_data)
            elif status == "❌":
                suite_results["reg_significant"].append(case_data)
                suite_results["regressions"].append(case_data)
            elif status == "⚠️":
                suite_results["reg_minor"].append(case_data)
                suite_results["regressions"].append(case_data)
            elif status == "🌟":
                suite_results["significant_wins"].append(case_data)
            elif status in ["🤮", "📉"]:
                suite_results["opportunities"].append(case_data)
    else:
        suite_results["missing_data"] = True

    # Sorts
    suite_results["reg_critical"].sort(key=lambda x: x["delta"])
    suite_results["reg_significant"].sort(key=lambda x: x["delta"])
    suite_results["reg_minor"].sort(key=lambda x: x["delta"])
    suite_results["regressions"].sort(key=lambda x: x["delta"])
    suite_results["new_wins"].sort(key=lambda x: x["delta"], reverse=True)
    suite_results["significant_wins"].sort(
        key=lambda x: x["delta"], reverse=True)
    suite_results["opportunities"].sort(
        key=lambda x: x["mos"] if x["mos"] is not None else 6.0)

    # Record the per-clip MOS verdict as a named gate too, so the gate list is
    # the whole story and not just the axes added later.
    n_crit = len(suite_results["reg_critical"])
    n_sig = len(suite_results["reg_significant"])
    n_min = len(suite_results["reg_minor"])
    if n_crit or n_sig:
        add_gate(suite_results, "mos", "fail",
                 f"{n_crit} critical, {n_sig} past -0.10, {n_min} past -0.05")
    elif n_min:
        add_gate(suite_results, "mos", "warn", f"{n_min} clip(s) past -0.05")
    elif suite_results["mos_deltas"]:
        add_gate(suite_results, "mos", "pass",
                 f"no clip past -0.05 over {len(suite_results['mos_deltas'])} clips")
    else:
        add_gate(suite_results, "mos", "skip", "no MOS data in results")

    # Throughput
    base_tp = base.get("throughput", {})
    cand_tp = cand.get("throughput", {})
    # Signals of both sides only, without xHE-AAC, which is reported apart, and
    # without "overall", which would count twice
    shared_tp = [k for k in base_tp if k in cand_tp and k != "overall" and not k.endswith("_xhe")]
    total_base_t = sum(base_tp[k] for k in shared_tp)
    total_cand_t = sum(cand_tp[k] for k in shared_tp)
    if total_cand_t > 0 and total_base_t > 0:
        suite_results["tp_reduction"] = (1 - total_cand_t / total_base_t) * 100
    else:
        # If overall throughput is missing, try to aggregate from scenarios
        cand_t_sum = sum(s["tp_sum_cand"]
                         for s in suite_results["scenario_stats"].values())
        base_t_sum = sum(s["tp_sum_base"]
                         for s in suite_results["scenario_stats"].values())
        if cand_t_sum > 0 and base_t_sum > 0:
            suite_results["tp_reduction"] = (1 - cand_t_sum / base_t_sum) * 100
        else:
            suite_results["missing_data"] = True

    # Binary Size
    base_lib = base.get("lib_size", 0)
    cand_lib = cand.get("lib_size", 0)
    if cand_lib > 0 and base_lib > 0:
        suite_results["lib_size_chg"] = ((cand_lib / base_lib) - 1) * 100
    else:
        suite_results["missing_data"] = True

    # Granular Section Sizes (.text, .rodata)
    base_text = base.get("lib_text_size", 0)
    cand_text = cand.get("lib_text_size", 0)
    if cand_text > 0 and base_text > 0:
        suite_results["lib_text_chg"] = ((cand_text / base_text) - 1) * 100
    else:
        suite_results["lib_text_chg"] = 0.0

    base_rodata = base.get("lib_rodata_size", 0)
    cand_rodata = cand.get("lib_rodata_size", 0)
    if cand_rodata > 0 and base_rodata > 0:
        suite_results["lib_rodata_chg"] = ((cand_rodata / base_rodata) - 1) * 100
    else:
        suite_results["lib_rodata_chg"] = 0.0

    check_footprint(suite_results, base, cand)
    check_throughput(suite_results, base, cand)
    check_bd_rate(suite_results, base, cand)
    check_stereo_axis(suite_results, base, cand)
    check_transients(suite_results)
    check_haze(suite_results, base, cand)
    check_decoder(suite_results, base, cand)
    check_gapless(suite_results, base, cand)
    check_onesided(suite_results, base, cand)

    return suite_results


def transient_comparison(base_m, cand_m):
    """Collect paired clip means without changing quality gates or ranking."""
    from transient import has_current_post_onset

    pairs = []
    total = 0
    # Root benchmark matrices record successful validation as decode_error=None;
    # codec comparison rows also carry decode_valid, which must not be false.
    for key, cand in cand_m.items():
        base = base_m.get(key, {})
        if (not base or any(row.get("decode_error") or row.get("decode_valid") is False
                            for row in (base, cand))
                or any(base.get(field) != cand.get(field)
                       for field in ("scenario", "filename"))):
            continue
        if not all(row.get("pre_echo_coverage", {}).get("scored", 0) > 0
                   for row in (base, cand)):
            continue
        total += 1
        if not all(has_current_post_onset(row)
                   and row["pre_echo_coverage"]["scored"] >= TRANSIENT_MIN_EVENTS
                   for row in (base, cand)):
            continue
        residuals = [[v for v in row["post_onset_residual_db"] if v is not None]
                     for row in (base, cand)]
        # A clip with no complete residual window cannot support both deltas.
        if not all(residuals):
            continue
        nper = [sum(max(0, v) for v in row["pre_echo_db"]) / len(row["pre_echo_db"])
                for row in (base, cand)]
        res = [sum(values) / len(values) for values in residuals]
        pairs.append({"clip": cand.get("filename", key), "scenario": cand.get("scenario", ""),
                      "events": min(row["pre_echo_coverage"]["scored"] for row in (base, cand)),
                      "base_nper": nper[0], "cand_nper": nper[1],
                      "base_res": res[0], "cand_res": res[1],
                      "dnper": nper[1] - nper[0], "dres": res[1] - res[0]})
    return {"total": total, "pairs": pairs}


def render_transient_block(metrics):
    block = metrics.get("transients", {})
    pairs = block.get("pairs", [])
    if not pairs:
        return []
    # Pre-echo is the target metric; residual is a cost. A residual rise is
    # only a problem when pre-echo did not buy it (at least 1 dB better).
    regressed = sorted((p for p in pairs
                        if p["dnper"] >= TRANSIENT_FLAG_DB
                        or (p["dres"] >= TRANSIENT_FLAG_DB
                            and p["dnper"] > -TRANSIENT_FLAG_DB)),
                       key=lambda p: max(p["dnper"], p["dres"]), reverse=True)
    traded = sum(p["dres"] >= TRANSIENT_FLAG_DB
                 and p["dnper"] <= -TRANSIENT_FLAG_DB for p in pairs)
    improved = sum(p["dnper"] <= -TRANSIENT_FLAG_DB
                   and p["dres"] < TRANSIENT_FLAG_DB for p in pairs)

    base_nper = sum(p["base_nper"] for p in pairs) / len(pairs)
    cand_nper = sum(p["cand_nper"] for p in pairs) / len(pairs)
    base_res = sum(p["base_res"] for p in pairs) / len(pairs)
    cand_res = sum(p["cand_res"] for p in pairs) / len(pairs)

    verdict = f"{len(regressed)} clip(s) regressed" if regressed else "no transient regression flagged"

    lines = [
        "",
        "#### ⚡ Transient & Pre-Echo Performance",
        f"_Covered pairs: {len(pairs)} of {block['total']} pairs with events (NPER / post-onset HF residual in dB, lower is better)._\n",
        "| Metric | Baseline | Candidate | Delta | Summary / Verdict |",
        "| :--- | :---: | :---: | :---: | :--- |",
        f"| **Pre-Echo (NPER)** | {base_nper:.1f} dB | {cand_nper:.1f} dB | {cand_nper - base_nper:+.1f} dB | {improved} improved, {len(regressed)} regressed |",
        f"| **Post-Onset Residual** | {base_res:.1f} dB | {cand_res:.1f} dB | {cand_res - base_res:+.1f} dB | {traded} traded for NPER |",
        f"| **Outcome Breakdown** | — | — | — | Improved / Traded / Regressed: {improved} / {traded} / {len(regressed)} — **{verdict}** |"
    ]

    if regressed:
        lines.extend([
            "",
            "##### Regressed Transient Clips",
            "| Regressed Clip | Scenario | ΔNPER | ΔRes | Scored Events |",
            "| :--- | :--- | :---: | :---: | :---: |"
        ])
        for p in regressed[:3]:
            lines.append(f"| `{p['clip']}` | `{p['scenario']}` | {p['dnper']:+.1f} dB | {p['dres']:+.1f} dB | {p['events']} |")

    return lines


def aggregate_suite_metrics(items):
    """Pool the per-suite dicts from analyze_pair() into one set of averages.

    Called once over every suite for the pass/fail headline, and again per
    rate-control mode for the Summary table -- ABR and VBR runs must never be
    averaged together into a single "Bitrate Accuracy" number, since ABR's
    target-bitrate semantics and VBR's allocation semantics aren't the same
    quantity.
    """
    total_mos_delta = total_mos_count = total_missing_mos = total_decode_errors = 0
    total_clip_wins = total_clip_losses = 0
    total_ic_delta = total_ic_count = 0
    worst_ic_regression = (0, "N/A")
    stereo_rows, transient_rows = [], []
    total_tp_reduction = total_lib_chg = total_lib_text_chg = total_lib_rodata_chg = 0
    n_lib_suites = 0
    total_bitrate_chg = total_bitrate_count = 0
    total_bitrate_acc_sum = total_bitrate_acc_count = total_bitrate_bias_sum = 0
    total_vbr_bitrate_chg_sum = total_vbr_bitrate_chg_count = 0
    total_vbr_anomalies = []
    total_regressions = total_reg_critical = total_reg_significant = total_reg_minor = 0
    total_new_wins = total_significant_wins = 0
    total_bit_exact = total_cases_all = total_comparable = 0
    worst_mos_drop = (0, "N/A")
    worst_bitrate_err = (0, "N/A")
    scenario_tp_deltas = []
    transients = {"total": 0, "pairs": []}
    n_suites = 0

    for name, data in items:
        n_suites += 1
        block = data.get("transients", {})
        transients["total"] += block.get("total", 0)
        transients["pairs"].extend(block.get("pairs", []))
        total_mos_delta += data["mos_delta_sum"]
        total_mos_count += data["mos_count"]
        total_clip_wins += data.get("clip_wins", 0)
        total_clip_losses += data.get("clip_losses", 0)
        total_missing_mos += data["missing_mos_count"]
        total_decode_errors += data["decode_error_count"]
        total_ic_delta += data["ic_delta_sum"]
        total_ic_count += data["ic_count"]
        if data["worst_ic_regression"][0] < worst_ic_regression[0]:
            worst_ic_regression = data["worst_ic_regression"]
        if data.get("stereo_row") and data["stereo_row"] not in stereo_rows:
            stereo_rows.append(data["stereo_row"])
        if data.get("transient_row") and data["transient_row"] not in transient_rows:
            transient_rows.append(data["transient_row"])
        total_tp_reduction += data["tp_reduction"]
        # A scope-mismatched suite compares different sets of libraries; its
        # lib_size_chg is meaningless and must not pollute the average.
        if not data.get("footprint_scope_mismatch"):
            total_lib_chg += data["lib_size_chg"]
            n_lib_suites += 1
        total_lib_text_chg += data.get("lib_text_chg", 0)
        total_lib_rodata_chg += data.get("lib_rodata_chg", 0)
        total_bitrate_chg += data["bitrate_chg_sum"]
        total_bitrate_count += data["bitrate_count"]
        total_bitrate_acc_sum += data["bitrate_acc_sum"]
        total_bitrate_acc_count += data["bitrate_acc_count"]
        total_bitrate_bias_sum += data["bitrate_bias_sum"]
        total_vbr_bitrate_chg_sum += data.get("vbr_bitrate_chg_sum", 0)
        total_vbr_bitrate_chg_count += data.get("vbr_bitrate_chg_count", 0)
        total_vbr_anomalies.extend(data.get("vbr_anomalies", []))

        total_regressions += len(data["regressions"])
        total_reg_critical += len(data["reg_critical"])
        total_reg_significant += len(data["reg_significant"])
        total_reg_minor += len(data["reg_minor"])

        total_new_wins += len(data["new_wins"])
        total_significant_wins += len(data["significant_wins"])
        total_bit_exact += data["bit_exact_count"]
        total_cases_all += data["total_cases"]
        total_comparable += data["comparable_cases"]

        if data["worst_mos_drop"][0] < worst_mos_drop[0]:
            worst_mos_drop = data["worst_mos_drop"]
        if abs(data["worst_bitrate_err"][0]) > abs(worst_bitrate_err[0]):
            worst_bitrate_err = data["worst_bitrate_err"]

        for sc_name, sc_data in data["scenario_stats"].items():
            # Timings of a scenario are noise where instructions were counted.
            if sc_data["tp_sum_base"] > 0 and not data.get("tp_counted"):
                delta = (1 - sc_data["tp_sum_cand"] /
                         sc_data["tp_sum_base"]) * 100
                scenario_tp_deltas.append((f"{name} / {sc_name}", delta))

    avg_mos_delta_str = f"{(total_mos_delta / total_mos_count):+.3f}" if total_mos_count > 0 else "N/A"
    avg_tp_reduction = total_tp_reduction / n_suites if n_suites else 0
    avg_lib_chg = total_lib_chg / n_lib_suites if n_lib_suites else 0
    avg_lib_text_chg = total_lib_text_chg / n_suites if n_suites else 0
    avg_lib_rodata_chg = total_lib_rodata_chg / n_suites if n_suites else 0
    avg_bitrate_chg = total_bitrate_chg / total_bitrate_count if total_bitrate_count > 0 else 0
    avg_bitrate_acc = total_bitrate_acc_sum / total_bitrate_acc_count if total_bitrate_acc_count > 0 else 0
    avg_bitrate_bias = total_bitrate_bias_sum / total_bitrate_acc_count if total_bitrate_acc_count > 0 else 0
    avg_vbr_bitrate_chg = total_vbr_bitrate_chg_sum / total_vbr_bitrate_chg_count if total_vbr_bitrate_chg_count > 0 else 0
    bit_exact_percent = (total_bit_exact / total_comparable * 100) if total_comparable > 0 else 0

    worst_tp_scen, worst_tp_delta = (None, 0)
    if scenario_tp_deltas:
        worst_tp_scen, worst_tp_delta = min(scenario_tp_deltas, key=lambda x: x[1])

    return {
        "transients": transients,
        "avg_mos_delta_str": avg_mos_delta_str,
        "total_mos_delta": total_mos_delta, "total_mos_count": total_mos_count,
        "total_clip_wins": total_clip_wins, "total_clip_losses": total_clip_losses,
        "total_missing_mos": total_missing_mos,
        "total_decode_errors": total_decode_errors,
        "total_ic_delta": total_ic_delta, "total_ic_count": total_ic_count,
        "worst_ic_regression": worst_ic_regression,
        "stereo_rows": stereo_rows,
        "transient_rows": transient_rows,
        "avg_tp_reduction": avg_tp_reduction,
        "avg_lib_chg": avg_lib_chg, "avg_lib_text_chg": avg_lib_text_chg,
        "avg_lib_rodata_chg": avg_lib_rodata_chg,
        "lib_scope_na": n_suites > 0 and n_lib_suites == 0,
        "avg_bitrate_chg": avg_bitrate_chg,
        "avg_bitrate_acc": avg_bitrate_acc, "avg_bitrate_bias": avg_bitrate_bias,
        "total_bitrate_acc_count": total_bitrate_acc_count,
        "avg_vbr_bitrate_chg": avg_vbr_bitrate_chg,
        "total_vbr_bitrate_chg_count": total_vbr_bitrate_chg_count,
        "vbr_anomalies": total_vbr_anomalies,
        "bit_exact_percent": bit_exact_percent,
        "new_cases": total_cases_all - total_comparable,
        "total_regressions": total_regressions, "total_reg_critical": total_reg_critical,
        "total_reg_significant": total_reg_significant, "total_reg_minor": total_reg_minor,
        "total_new_wins": total_new_wins, "total_significant_wins": total_significant_wins,
        "worst_mos_drop": worst_mos_drop, "worst_bitrate_err": worst_bitrate_err,
        "worst_tp_scen": worst_tp_scen, "worst_tp_delta": worst_tp_delta,
        "tp_details_source": items,
    }


def is_xhe_scenario(name):
    return (SCENARIOS.get(name) or {}).get("object_type") == "xhe-aac"


def render_xhe_section(suites, mos_label):
    """The xHE-AAC scenarios on their own; empty when the run has none. Without
    a baseline that can encode xHE-AAC there is still the score to show."""
    lines = []
    for mode in sorted({d.get("rate_control_mode", "abr") for d in suites}):
        of_mode = [d for d in suites if d.get("rate_control_mode", "abr") == mode]
        rows = defaultdict(lambda: defaultdict(list))
        for data in of_mode:
            for name, st in data["scenario_stats"].items():
                if is_xhe_scenario(name):
                    for k in ("cand_mos", "cand_bitrate", "mos_deltas"):
                        rows[name][k] += st[k]
        if not rows:
            continue
        lines.append(f"\n#### xHE-AAC ({mode.upper()})")
        if not any(r["mos_deltas"] for r in rows.values()):
            lines.append("_The baseline has no xHE-AAC scores, so there is nothing to compare with yet._\n")
        lines.append(f"| Scenario | Clips | {mos_label} | {mos_label} Δ | 95% Conf. Interval | Bitrate |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        mean = lambda v: sum(v) / len(v)
        def row(label, clips, r, rate):
            ci = bootstrap_mean_ci(r["mos_deltas"]) if r["mos_deltas"] else None
            ci_str = f"[{ci['lo']:+.3f}, {ci['hi']:+.3f}]" if ci else "N/A"
            lines.append(f"| {label} | {clips} | {f'{mean(r["cand_mos"]):.3f}' if r['cand_mos'] else 'N/A'} | "
                         f"{f'{mean(r["mos_deltas"]):+.3f}' if r['mos_deltas'] else 'N/A'} | {ci_str} | {rate} |")
        for name in sorted(rows, key=get_scenario_sort_key):
            r = rows[name]
            row(name, len(r["cand_mos"]), r, f"{mean(r['cand_bitrate']):.1f}k" if r["cand_bitrate"] else "N/A")
        total = {k: [v for r in rows.values() for v in r[k]] for k in ("cand_mos", "mos_deltas")}
        row("**All**", len(total["cand_mos"]), total, "")
        extra = []
        bd = [seg["stats"]["mean"] for d in of_mode for seg in d.get("bd_rate_segments", [])
              if seg.get("stats") and names_xhe(seg.get("object_type"))]
        if bd:
            extra.append(f"BD-rate {mean(bd):+.2f}% (lower is better)")
        speed = [(1 - d["cand_tp"][k] / t) * 100 for d in of_mode for k, t in d["base_tp"].items()
                 if k.endswith("_xhe") and t > 0 and k in d["cand_tp"]]
        if speed:
            extra.append(f"speed {mean(speed):+.1f}%")
        if extra:
            lines.append("\n" + ", ".join(extra))
    return lines


def render_summary_table(metrics, mos_label, rc_mode, include_transients=True):
    """Render the '| Metric | Value |' rows for one metrics dict.

    Shared by the single-mode summary and by each per-mode (ABR/VBR)
    subsection, so the two paths can never drift apart in formatting.
    """
    lines = ["| Metric | Value |", "| :--- | :--- |"]

    if metrics["total_regressions"] == 0:
        lines.append("| **Regressions** | 0 ✅ |")
    else:
        reg_parts = []
        if metrics["total_reg_critical"]:
            reg_parts.append(f"{metrics['total_reg_critical']} 💀")
        if metrics["total_reg_significant"]:
            reg_parts.append(f"{metrics['total_reg_significant']} ❌")
        if metrics["total_reg_minor"]:
            reg_parts.append(f"{metrics['total_reg_minor']} ⚠️")
        lines.append(f"| **Regressions** | {', '.join(reg_parts)} |")

    if metrics["worst_mos_drop"][0] < -0.01:
        lines.append(f"| **Worst {mos_label} Drop** | {metrics['worst_mos_drop'][0]:.2f} ({metrics['worst_mos_drop'][1]}) |")

    if abs(metrics["worst_bitrate_err"][0]) > 1.0 and rc_mode != "VBR":
        err_icon = "📈" if metrics["worst_bitrate_err"][0] > 0 else "📉"
        lines.append(f"| **Max Bitrate Err** | {metrics['worst_bitrate_err'][0]:+.1f}% ({metrics['worst_bitrate_err'][1]}) {err_icon} |")

    if metrics["total_new_wins"] > 0:
        lines.append(f"| **New Wins** | {metrics['total_new_wins']} 🆕 |")

    if metrics["total_significant_wins"] > 0:
        lines.append(f"| **Significant Wins** | {metrics['total_significant_wins']} 🌟 |")

    consist_status = f"{metrics['bit_exact_percent']:.1f}%"
    if metrics["bit_exact_percent"] == 100.0:
        consist_status += " (MD5 Match)"
    lines.append(f"| **Consistency** | {consist_status} |")
    if metrics.get("new_cases"):
        lines.append(f"| **New Cases** | {metrics['new_cases']} the baseline's encoder cannot run, not compared |")

    # High-SNR Throughput Summary
    tp_details_lc = []
    tp_details_he = []
    items = metrics["tp_details_source"]
    if items:
        _, first_data = items[0]
        base_tp = first_data.get("base_tp", {})
        cand_tp = first_data.get("cand_tp", {})
        for signal in sorted(cand_tp.keys()):
            if signal == "overall":
                continue
            if signal in base_tp and base_tp[signal] > 0:
                delta = (1 - cand_tp[signal] / base_tp[signal]) * 100
                if signal.endswith("_lc"):
                    tp_details_lc.append(delta)
                elif signal.endswith("_he"):
                    tp_details_he.append(delta)

    if abs(metrics["avg_tp_reduction"]) > 0.1 or tp_details_lc or tp_details_he:
        tp_icon = "🚀" if metrics["avg_tp_reduction"] > 1.0 else "📉" if metrics["avg_tp_reduction"] < -1.0 else ""
        tp_sub = []
        if tp_details_lc:
            avg_lc = sum(tp_details_lc) / len(tp_details_lc)
            tp_sub.append(f"LC: {avg_lc:+.1f}%")
        if tp_details_he:
            avg_he = sum(tp_details_he) / len(tp_details_he)
            tp_sub.append(f"HE: {avg_he:+.1f}%")
        sub_str = f" ({', '.join(tp_sub)})" if tp_sub else ""
        lines.append(f"| **Throughput Δ** | {metrics['avg_tp_reduction']:+.1f}% {tp_icon}{sub_str} |")

    if metrics["worst_tp_delta"] < -1.0:
        lines.append(f"| **Worst-case TP Δ** | {metrics['worst_tp_delta']:.1f}% ({metrics['worst_tp_scen']}) ⚠️ |")

    if metrics.get("lib_scope_na"):
        lines.append("| **Library Size** | n/a (scope mismatch) |")
    elif abs(metrics["avg_lib_chg"]) > 0.001:
        size_icon = "📉" if metrics["avg_lib_chg"] < -0.1 else "📈" if metrics["avg_lib_chg"] > 0.1 else ""
        lines.append(f"| **Library Size** | {metrics['avg_lib_chg']:+.2f}% {size_icon} |")

    if abs(metrics["avg_bitrate_chg"]) > 0.1:
        bitrate_icon = "📉" if metrics["avg_bitrate_chg"] < -1.0 else "📈" if metrics["avg_bitrate_chg"] > 1.0 else ""
        lines.append(f"| **Bitrate Δ** | {metrics['avg_bitrate_chg']:+.2f}% {bitrate_icon} |")

    if rc_mode == "VBR":
        if metrics.get("total_vbr_bitrate_chg_count", 0) > 0 and abs(metrics["avg_vbr_bitrate_chg"]) > 0.1:
            vbr_delta = metrics["avg_vbr_bitrate_chg"]
            vbr_icon = "📈" if vbr_delta > 1.0 else "📉" if vbr_delta < -1.0 else "🎯"
            lines.append(f"| **VBR Bitrate Δ (vs Base)** | {vbr_delta:+.2f}% {vbr_icon} |")

        anomalies = metrics.get("vbr_anomalies", [])
        if anomalies:
            anom_str = f"{len(anomalies)} clip(s) drifted ≥15% vs Base"
            lines.append(f"| **VBR Bitrate Anomalies** | ⚠️ {anom_str} |")
    else:
        # ABR mode: fixed target accuracy and bias
        if metrics["total_bitrate_acc_count"] > 0:
            acc_icon = "🎯" if metrics["avg_bitrate_acc"] > 95 else "⚠️" if metrics["avg_bitrate_acc"] < 80 else ""
            lines.append(f"| **Bitrate Accuracy** | {metrics['avg_bitrate_acc']:.1f}% {acc_icon} |")

            if abs(metrics["avg_bitrate_bias"]) > 0.5:
                bias_icon = "📈" if metrics["avg_bitrate_bias"] > 2.0 else "📉" if metrics["avg_bitrate_bias"] < -2.0 else "🎯"
                bias_desc = "Overshooting" if metrics["avg_bitrate_bias"] > 0.5 else "Undershooting"
                lines.append(f"| **Bitrate Bias** | {metrics['avg_bitrate_bias']:+.1f}% ({bias_desc}) {bias_icon} |")

    mos_count = metrics["total_mos_count"]
    total_wins = metrics.get("total_clip_wins", 0)
    total_losses = metrics.get("total_clip_losses", 0)
    if mos_count > 0:
        avg_delta = metrics["total_mos_delta"] / mos_count
        if total_wins > 0 or total_losses > 0 or abs(avg_delta) > 0.001:
            if total_wins > 0 and total_losses > 0:
                if abs(avg_delta) <= 0.005:
                    icon = "⚠️"
                    clip_str = f" Quality Churn ({total_wins} clip{'s' if total_wins != 1 else ''} improved, {total_losses} degraded)"
                elif avg_delta > 0.005:
                    icon = "🚀"
                    clip_str = f" ({total_wins} clip{'s' if total_wins != 1 else ''} improved, {total_losses} degraded)"
                else:
                    icon = "📉"
                    clip_str = f" ({total_wins} clip{'s' if total_wins != 1 else ''} improved, {total_losses} degraded)"
            elif total_wins > 0:
                icon = "🚀"
                clip_str = f" ({total_wins} clip{'s' if total_wins != 1 else ''} improved)"
            elif total_losses > 0:
                icon = "📉"
                clip_str = f" ({total_losses} clip{'s' if total_losses != 1 else ''} degraded)"
            else:
                icon = "🚀" if avg_delta > 0.001 else "📉" if avg_delta < -0.001 else ""
                clip_str = ""

            val_str = f"{avg_delta:+.3f} {icon}{clip_str}".strip()
            lines.append(f"| **Avg {mos_label} Δ** | {val_str} |")

    if metrics["total_ic_count"] > 0:
        avg_ic_delta = metrics["total_ic_delta"] / metrics["total_ic_count"]
        if abs(avg_ic_delta) > 0.0005:
            ic_icon = "🎧" if avg_ic_delta > 0.002 else "📉" if avg_ic_delta < -0.002 else ""
            lines.append(f"| **Stereo Fidelity Δ** | {avg_ic_delta:+.4f} {ic_icon} |")
        if metrics["worst_ic_regression"][0] < -0.005:
            lines.append(f"| **Worst Stereo Drop** | {metrics['worst_ic_regression'][0]:+.4f} ({metrics['worst_ic_regression'][1]}) |")
    # One row, and only when the image moved by more than the measurement can fake or a trade needs
    # a decision; the per-band, per-rung figures stay in the collapsed details.
    if metrics.get("stereo_rows"):
        lines.append(f"| **Stereo image** | {' / '.join(metrics['stereo_rows'])} |")

    if metrics.get("transient_rows"):
        lines.append(f"| **Attacks** | {' / '.join(metrics['transient_rows'])} |")

    # Transient detail belongs in per-rate reports, not the consolidated rollup.
    trans_block = metrics.get("transients", {})
    trans_pairs = trans_block.get("pairs", [])
    if include_transients and trans_pairs:
        t_improved = sum(1 for p in trans_pairs if p["dnper"] <= -TRANSIENT_FLAG_DB and p["dres"] < TRANSIENT_FLAG_DB)
        t_regressed = [p for p in trans_pairs if p["dnper"] >= TRANSIENT_FLAG_DB or (p["dres"] >= TRANSIENT_FLAG_DB and p["dnper"] > -TRANSIENT_FLAG_DB)]
        t_degraded = len(t_regressed)
        avg_dnper = sum(p["dnper"] for p in trans_pairs) / len(trans_pairs)
        t_icon = "🚀" if avg_dnper < -0.1 else "⚠️" if t_degraded > 0 else "✅"

        t_clip_parts = []
        if t_improved > 0:
            t_clip_parts.append(f"{t_improved} clip{'s' if t_improved != 1 else ''} improved")
        if t_degraded > 0:
            t_clip_parts.append(f"{t_degraded} degraded")
        t_clip_str = f" ({', '.join(t_clip_parts)})" if t_clip_parts else ""

        lines.append(f"| **Avg Transient Δ** | {avg_dnper:+.1f} dB NPER {t_icon}{t_clip_str} |")
        if t_regressed:
            worst_p = max(t_regressed, key=lambda p: max(p["dnper"], p["dres"]))
            worst_val = max(worst_p["dnper"], worst_p["dres"])
            lines.append(f"| **Worst Transient Drop** | {worst_val:+.1f} dB ({worst_p['clip']} @ {worst_p['scenario']}) ⚠️ |")

    if metrics["total_decode_errors"] > 0:
        gate = "hard-failed" if STRICT_DECODE else "warning only — pass --strict-decode to gate"
        lines.append(f"| **Decode Errors** | {metrics['total_decode_errors']} 🧨 ({gate}) |")

    if metrics["total_missing_mos"] > 0:
        lines.append(f"\n⚠️ **Warning**: {metrics['total_missing_mos']} MOS scores were missing/failed (treated as ❌).")

    if include_transients:
        lines.extend(render_transient_block(metrics))
    return lines


def find_result_pairs(inputs):
    """Find (base, cand) file pairs from positional CLI inputs or directories."""
    if not inputs:
        return {}

    if len(inputs) == 2 and all(os.path.isfile(p) for p in inputs):
        p1, p2 = inputs[0], inputs[1]
        p1_base = os.path.basename(p1).lower()
        p2_base = os.path.basename(p2).lower()
        if ("base" in p2_base or "baseline" in p2_base) or ("cand" in p1_base or "candidate" in p1_base):
            return {"pair": (p2, p1)}
        return {"pair": (p1, p2)}

    suites = {}
    dirs_to_scan = []
    for inp in inputs:
        if os.path.isdir(inp):
            dirs_to_scan.append(inp)
        elif os.path.isfile(inp):
            dirs_to_scan.append(os.path.dirname(inp) or ".")

    cand_suffixes = [
        "_cand.json", "-cand.json", ".cand.json",
        "_candidate.json", "-candidate.json",
        "cand.json", "candidate.json"
    ]
    base_suffixes = [
        "_base.json", "-base.json", ".base.json",
        "_baseline.json", "-baseline.json",
        "base.json", "baseline.json"
    ]

    all_json_files = []

    for results_dir in dirs_to_scan:
        if not os.path.exists(results_dir):
            continue
        for root, _, files in os.walk(results_dir):
            json_files = [f for f in sorted(files) if f.endswith(".json")]
            for jf in json_files:
                all_json_files.append(os.path.join(root, jf))
            file_set = set(files)
            for f in json_files:
                for cand_suf in cand_suffixes:
                    if f.endswith(cand_suf):
                        prefix = f[:-len(cand_suf)]
                        for base_suf in base_suffixes:
                            base_f = prefix + base_suf
                            if base_f in file_set:
                                suite_name = prefix.strip("_-.") or "default"
                                if suite_name not in suites:
                                    suites[suite_name] = (
                                        os.path.join(root, base_f),
                                        os.path.join(root, f)
                                    )
                                break
                        if any(os.path.join(root, f) == cand for _, cand in suites.values()):
                            break

            # Fallback: if no suite found in this directory, check for single candidate/baseline pair
            if not suites and json_files:
                cand_candidates = []
                base_candidates = []
                for f in json_files:
                    f_lower = f.lower()
                    is_cand = any(f_lower.endswith(s) for s in cand_suffixes) or "cand" in f_lower
                    is_base = any(f_lower.endswith(s) for s in base_suffixes) or "base" in f_lower
                    if is_cand and not is_base:
                        cand_candidates.append(f)
                    elif is_base and not is_cand:
                        base_candidates.append(f)

                if len(cand_candidates) == 1 and len(base_candidates) == 1:
                    suites["default"] = (
                        os.path.join(root, base_candidates[0]),
                        os.path.join(root, cand_candidates[0])
                    )

    if not suites:
        if all_json_files:
            sys.stderr.write("No result pairs found in directory.\n")
            sys.stderr.write(f"  Scanned directory contained JSON file(s): {', '.join(all_json_files)}\n")
            sys.stderr.write("  Expected matching pair suffixes (e.g. '<prefix>_base.json' and '<prefix>_cand.json').\n")
        else:
            sys.stderr.write("No result pairs found in directory.\n")
            sys.stderr.write("  No .json files were found in the scanned directory.\n")

    return suites


def main():
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

    parser = argparse.ArgumentParser(description="Consolidate FAAC benchmark results.")
    parser.add_argument("results_dir", nargs="*", default=None,
                        help="Path to directory containing result JSON files, or explicit result JSON files")
    parser.add_argument("--base-sha", help="Baseline commit SHA")
    parser.add_argument("--cand-sha", help="Candidate commit SHA")
    parser.add_argument("--summary-only", action="store_true", help="Generate only the high-signal summary")
    parser.add_argument("--output", help="Path to write the Markdown report file")
    parser.add_argument("--summary-output", help="Path to write the Markdown summary file")
    parser.add_argument("--cases-output", help="Path to write the individual test cases Markdown file")
    parser.add_argument("--strict-decode", action="store_true",
                        help="Treat candidate decode-validation failures as hard regressions "
                             "(default: report only, do not fail the run)")
    parser.add_argument("--gates", metavar="NAMES",
                        help="Comma-separated gate names allowed to fail "
                             "(mos, footprint, throughput, bd_rate, haze, decoder, gapless, onesided). Default: all. "
                             "Unselected gates are reported as skips.")
    parser.add_argument("--footprint-allow", type=int, default=0, metavar="BYTES",
                        help="Accept up to BYTES of .text+.rodata+.data growth without failing. "
                             "For changes whose size cost is intended and stated in the PR.")
    parser.add_argument("--skip-graphs", action="store_true",
                        help="Skip generating Mermaid.js charts in the report.")

    args = parser.parse_args()
    skip_graphs = args.skip_graphs

    global STRICT_DECODE
    STRICT_DECODE = args.strict_decode
    global FOOTPRINT_ALLOW
    FOOTPRINT_ALLOW = args.footprint_allow
    global ENABLED_GATES
    if args.gates:
        ENABLED_GATES = {g.strip() for g in args.gates.split(",") if g.strip()}

    raw_inputs = args.results_dir
    if not raw_inputs:
        raw_inputs = [os.path.join(SCRIPT_DIR, "results")]
    elif isinstance(raw_inputs, str):
        raw_inputs = [raw_inputs]

    summary_only = args.summary_only
    base_sha = args.base_sha
    cand_sha = args.cand_sha

    suites = find_result_pairs(raw_inputs)

    if not suites:
        sys.exit(1)

    sanity_inputs = {}
    for name, (base_file, cand_file) in suites.items():
        try:
            with open(base_file) as f:
                base = json.load(f)
            with open(cand_file) as f:
                cand = json.load(f)
        except Exception as e:
            sys.stderr.write(f"HARNESS ERROR: could not read {name}: {e}\n")
            sys.exit(1)
        sanity_inputs[name] = (base, cand)
    sanity_errors = harness_sanity_errors(sanity_inputs)
    for error in sanity_errors:
        sys.stderr.write(f"HARNESS ERROR: {error}\n")
    if sanity_errors:
        sys.exit(1)

    all_suite_data = {}
    overall_regression = False
    overall_missing = False
    final_base_sha = base_sha
    final_cand_sha = cand_sha

    for name, (base, cand) in sorted(suites.items()):
        data = analyze_pair(base, cand)
        if data:
            all_suite_data[name] = data
            if data["has_regression"]:
                overall_regression = True
            if data["missing_data"]:
                overall_missing = True
            if not final_base_sha and data["base_sha"]:
                final_base_sha = data["base_sha"]
            if not final_cand_sha and data["cand_sha"]:
                final_cand_sha = data["cand_sha"]

    # Pooled across every suite: drives the pass/fail headline, which must
    # reflect a regression in ANY mode, not an average across modes.
    global_metrics = aggregate_suite_metrics(sorted(all_suite_data.items()))
    avg_tp_reduction = global_metrics["avg_tp_reduction"]
    bit_exact_percent = global_metrics["bit_exact_percent"]
    total_new_wins = global_metrics["total_new_wins"]
    total_significant_wins = global_metrics["total_significant_wins"]
    total_mos_count = global_metrics["total_mos_count"]
    total_mos_delta = global_metrics["total_mos_delta"]
    worst_tp_delta = global_metrics["worst_tp_delta"]

    # Rate-control modes present in this report. When both ABR and VBR ran
    # (the common case per docs/ci.md's matrix), the Summary and Scenario
    # Performance tables below are split per mode -- pooling ABR's bitrate
    # accuracy with VBR's allocation accuracy into one averaged number would
    # hide a regression confined to a single mode.
    modes_present = sorted({d.get("rate_control_mode", "abr")
                            for d in all_suite_data.values()}) or ["abr"]

    # Name the gates that failed rather than always saying "Quality": the
    # verdict now covers footprint and throughput too, and a footprint failure
    # reported as a quality failure sends the reader to the wrong table.
    failed_gates = sorted({g["name"] for d in all_suite_data.values()
                           for g in d.get("gates", []) if g["status"] == "fail"})

    warned_gates = {g["name"] for d in all_suite_data.values()
                    for g in d.get("gates", []) if g["status"] == "warn"}
    slower = worst_tp_delta < -5.0 or "throughput" in warned_gates

    has_failed_or_warned = overall_regression or slower or (overall_missing and ENABLED_GATES is None)

    summary_lines = []
    if overall_regression:
        what = ", ".join(g.capitalize() for g in failed_gates) or "Quality"
        summary_lines.append(f"## ❌ {what} Regression Detected")
    elif slower:
        summary_lines.append("## ⚠️ Performance Regression Detected")
    elif overall_missing and ENABLED_GATES is None:
        summary_lines.append("## ❌ Incomplete/Missing Data Detected")
    elif overall_missing:
        # Narrowed run: the absent numbers are absent on purpose, and the job
        # exits 0, so the headline must not read like a failure.
        summary_lines.append(
            f"## ✅ Gates Passed ({', '.join(sorted(ENABLED_GATES))})")
    elif "decoder" in warned_gates:
        summary_lines.append("## ⚠️ Decoder Output Changed, No Loss Measured")
    elif bit_exact_percent == 100.0:
        summary_lines.append("## ✅ Refactor Verified (Bit-Identical)")
    elif total_new_wins > 0 or total_significant_wins > 0 or (total_mos_count > 0 and (total_mos_delta / total_mos_count) > 0.01) or avg_tp_reduction > 5:
        summary_lines.append("## 🚀 Perceptual & Efficiency Improvement")
    else:
        summary_lines.append("## 📊 Benchmark Summary")

    mos_label = "MOS"

    # Executive 3-Pillar Balance View (Quality, Performance, Footprint)
    summary_lines.append("\n### Executive 3-Pillar Balance")

    avg_mos_delta_val = (global_metrics["total_mos_delta"] / global_metrics["total_mos_count"]) if global_metrics["total_mos_count"] > 0 else 0.0
    mos_status = "✅ Pass" if avg_mos_delta_val >= -0.005 else "❌ Fail" if avg_mos_delta_val < -0.05 else "⚠️ Minor Drop"
    tp_status = "✅ Pass" if global_metrics["avg_tp_reduction"] >= -1.0 else "⚠️ Slowdown"
    lib_scope_na = global_metrics.get("lib_scope_na")
    lib_status = "⚪ n/a" if lib_scope_na else (
        "✅ Pass" if global_metrics["avg_lib_chg"] <= 0.5 else "⚠️ Growth")

    if bit_exact_percent == 100.0:
        quality_metric_label = "Bitstream Consistency"
        mos_str_val = "100.0% (MD5 Match)"
        mos_status = "✅ Pass"
    else:
        quality_metric_label = "Perceptual MOS Δ"
        mos_str_val = f"{avg_mos_delta_val:+.3f} MOS" if global_metrics["total_mos_count"] > 0 else "N/A"

    tp_str_val = f"{global_metrics['avg_tp_reduction']:+.1f}%"
    lib_str_val = ("n/a (scope mismatch)" if lib_scope_na
                   else f"{global_metrics['avg_lib_chg']:+.2f}%")

    summary_lines.append("| Pillar | Metric | Change vs Baseline | Status |")
    summary_lines.append("| :--- | :--- | :---: | :---: |")
    summary_lines.append(f"| 🎧 **Quality** | {quality_metric_label} | `{mos_str_val}` | {mos_status} |")
    summary_lines.append(f"| ⚡ **Performance** | Speed (Throughput Δ) | `{tp_str_val}` | {tp_status} |")
    summary_lines.append(f"| 📦 **Footprint** | Code Footprint Δ | `{lib_str_val}` | {lib_status} |")

    summary_lines.append("\n### Summary Details")
    if len(modes_present) > 1:
        # Both ABR and VBR ran: one table per mode
        for mode in modes_present:
            mode_items = sorted((n, d) for n, d in all_suite_data.items()
                                 if d.get("rate_control_mode", "abr") == mode)
            mode_metrics = aggregate_suite_metrics(mode_items)
            summary_lines.append(f"\n#### {mode.upper()}")
            summary_lines.extend(render_summary_table(
                mode_metrics, mos_label, mode.upper(), include_transients=not summary_only))
    else:
        summary_lines.extend(render_summary_table(
            global_metrics, mos_label, modes_present[0].upper(), include_transients=not summary_only))

    # Per-family MOS rollup
    family_deltas = defaultdict(list)
    for suite_data in all_suite_data.values():
        for sc_name, sc_stats in suite_data["scenario_stats"].items():
            if not is_xhe_scenario(sc_name):
                family_deltas[scenario_family(sc_name)] += sc_stats.get("mos_deltas", [])

    families_with_data = [f for f in scenario_families(family_deltas.keys())
                          if family_deltas[f]]
    if len(families_with_data) > 1 and bit_exact_percent < 100.0:
        summary_lines.append(f"\n#### {mos_label} Δ by Rate Family")
        if not skip_graphs:
            fam_labels = [f'"{family_label(fam)}"' for fam in families_with_data]
            fam_means = [(sum(family_deltas[fam]) / len(family_deltas[fam])) for fam in families_with_data]
            fam_vals = [f"{m:.3f}" for m in fam_means]
            max_fam_m = max(abs(m) for m in fam_means) if fam_means else 0.1
            f_bound = max(round(max_fam_m * 1.5, 2), 0.05)

            summary_lines.append("```mermaid")
            summary_lines.append("xychart-beta")
            summary_lines.append(f'    title "MOS Δ by Rate Family"')
            summary_lines.append(f"    x-axis [{', '.join(fam_labels)}]")
            summary_lines.append(f'    y-axis "MOS Δ" {-f_bound:.2f} --> {f_bound:.2f}')
            summary_lines.append(f'    bar "MOS Δ" [{", ".join(fam_vals)}]')
            summary_lines.append("```\n")

        summary_lines.append(f"| Family | {mos_label} Δ | 95% Conf. Interval | Clips |")
        summary_lines.append("| :--- | :---: | :---: | :---: |")
        for fam in families_with_data:
            deltas = family_deltas[fam]
            mean = sum(deltas) / len(deltas)
            ci = bootstrap_mean_ci(deltas)
            ci_str = f"[{ci['lo']:+.3f}, {ci['hi']:+.3f}]" if ci else "N/A"
            if ci and not (ci["lo"] <= 0 <= ci["hi"]):
                ci_str += " ✳"
            summary_lines.append(
                f"| {family_label(fam)} | {mean:+.3f} | {ci_str} | {len(deltas)} |")

    summary_lines.extend(render_xhe_section(list(all_suite_data.values()), mos_label))

    # Smart Adaptive Visibility: If a failure or regression exists, surface
    # regression details and failed gates directly in the top view!
    if has_failed_or_warned:
        total_regressions = global_metrics["total_regressions"]
        if total_regressions > 0:
            summary_lines.append(f"\n### ❌ Top Regression Details (Top 3 of {total_regressions})")
            for name, data in sorted(all_suite_data.items()):
                if data["regressions"]:
                    summary_lines.append(f"\n#### {name}")
                    summary_lines.append(
                        f"| Test Case | Status | {mos_label} (Base) | Delta | Target | Actual | Acc % | Speed Δ | Bit-Exact |")
                    summary_lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
                    displayed_regs = data["regressions"][:3]
                    for r in displayed_regs:
                        summary_lines.append(r["line"])
                    if len(data["regressions"]) > 3:
                        summary_lines.append(f"\n_...and {len(data['regressions']) - 3} additional regressed clips collapsed below._\n")

    # Build the full report
    if not summary_only:
        from phase5_decoder_diff import summary as decoder_summary
        decoder_blocks = [c.get("decoder_diff") for b, c in sanity_inputs.values()]
        measured = [b for b in decoder_blocks if b and "skipped" not in b]
        errors = [b["error"] for b in decoder_blocks if b and "error" in b]
        if errors:
            summary_lines.append("\n" + decoder_summary({"error": "; ".join(errors)}))
        elif measured:
            combined = {"streams": sum(b["streams"] for b in measured),
                        "unchanged": sum(b["unchanged"] for b in measured),
                        "changed": [x for b in measured for x in b["changed"]],
                        "failed": [x for b in measured for x in b["failed"]],
                        "reference_decoder": measured[0].get("reference_decoder"),
                        "candidate_decoder": measured[0].get("candidate_decoder")}
            summary_lines.append("\n" + decoder_summary(combined))
        else:
            summary_lines.append("\n" + decoder_summary(next((b for b in decoder_blocks if b), None)))

    report = list(summary_lines)

    if not summary_only and (final_base_sha or final_cand_sha):
        report.insert(1, "\n### Environment")
        if final_base_sha:
            report.insert(2, f"- **Baseline SHA**: `{final_base_sha}`")
        if final_cand_sha:
            report.insert(3, f"- **Candidate SHA**: `{final_cand_sha}`")

    if not summary_only:
        # Scenario Performance Tables separated per rate control mode
        if len(modes_present) == 1:
            report.append("\n<details><summary><b>📋 View Scenario Performance Details</b></summary>\n")
            report.append("### Scenario Performance")
            has_sig_mark = False

            for mode in modes_present:
                if len(modes_present) > 1:
                    report.append(f"\n#### {mode.upper()} Scenario Performance")

                bitrate_header = "Bitrate Δ (vs Base)" if mode == "vbr" else "Bitrate Acc"
                report.append(f"| Scenario | Rate | {mos_label} Δ | 95% Conf. Interval | Wins / Losses | Stereo Fid. Δ | Transient Δ | Throughput Δ | {bitrate_header} |")
                report.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")

                mode_scenario_stats = defaultdict(lambda: {"mos_delta": 0, "mos_count": 0, "ic_delta": 0, "ic_count": 0, "transient_nper_delta": 0, "transient_count": 0, "transient_wins": 0, "transient_losses": 0, "tp_cand": 0, "tp_base": 0, "acc_sum": 0, "acc_count": 0, "vbr_chg_sum": 0, "vbr_chg_count": 0, "mos_deltas": []})
                for suite_data in all_suite_data.values():
                    if suite_data.get("rate_control_mode", "abr") != mode:
                        continue
                    for sc_name, sc_stats in suite_data["scenario_stats"].items():
                        mode_scenario_stats[sc_name]["mos_delta"] += sc_stats["mos_delta_sum"]
                        mode_scenario_stats[sc_name]["mos_count"] += sc_stats["mos_count"]
                        mode_scenario_stats[sc_name]["ic_delta"] += sc_stats["ic_delta_sum"]
                        mode_scenario_stats[sc_name]["ic_count"] += sc_stats["ic_count"]
                        mode_scenario_stats[sc_name]["transient_nper_delta"] += sc_stats.get("transient_nper_delta_sum", 0)
                        mode_scenario_stats[sc_name]["transient_count"] += sc_stats.get("transient_count", 0)
                        mode_scenario_stats[sc_name]["transient_wins"] += sc_stats.get("transient_wins", 0)
                        mode_scenario_stats[sc_name]["transient_losses"] += sc_stats.get("transient_losses", 0)
                        mode_scenario_stats[sc_name]["tp_cand"] += sc_stats["tp_sum_cand"]
                        mode_scenario_stats[sc_name]["tp_base"] += sc_stats["tp_sum_base"]
                        mode_scenario_stats[sc_name]["acc_sum"] += sc_stats["bitrate_acc_sum"]
                        mode_scenario_stats[sc_name]["acc_count"] += sc_stats["bitrate_acc_count"]
                        mode_scenario_stats[sc_name]["vbr_chg_sum"] += sc_stats.get("vbr_bitrate_chg_sum", 0)
                        mode_scenario_stats[sc_name]["vbr_chg_count"] += sc_stats.get("vbr_bitrate_chg_count", 0)
                        mode_scenario_stats[sc_name]["mos_deltas"] += sc_stats.get("mos_deltas", [])

                # One table, not one per family: in CI the job here is "scan for a
                # regressed row", and five tables means five places to look. The
                # sort key keeps families contiguous; a bold separator row renders
                # as a subhead inside the single table.
                current_family = None
                for sc_name in sorted(mode_scenario_stats.keys(), key=get_scenario_sort_key):
                    fam = scenario_family(sc_name)
                    if fam != current_family:
                        current_family = fam
                        report.append(f"| **{family_label(fam)}** | | | | | | | | |")
                    gs = mode_scenario_stats[sc_name]
                    sc_mos_delta = f"{(gs['mos_delta'] / gs['mos_count']):+.3f}" if gs['mos_count'] > 0 else "N/A"
                    sc_ic_delta = f"{(gs['ic_delta'] / gs['ic_count']):+.4f}" if gs['ic_count'] > 0 else "N/A"
                    if gs['transient_count'] > 0:
                        sc_trans_nper = f"{(gs['transient_nper_delta'] / gs['transient_count']):+.1f} dB [{gs['transient_wins']}/{gs['transient_losses']}]"
                    else:
                        sc_trans_nper = "N/A"
                    sc_tp_delta = f"{(1 - gs['tp_cand'] / gs['tp_base']) * 100:+.1f}%" if gs['tp_base'] > 0 else "N/A"

                    if mode == "vbr":
                        sc_bitrate_val = f"{(gs['vbr_chg_sum'] / gs['vbr_chg_count']):+.2f}%" if gs['vbr_chg_count'] > 0 else "N/A"
                    else:
                        sc_bitrate_val = f"{(gs['acc_sum'] / gs['acc_count']):.1f}%" if gs['acc_count'] > 0 else "N/A"

                    ci = bootstrap_mean_ci(gs["mos_deltas"])
                    if ci:
                        if ci["lo"] <= 0 <= ci["hi"]:
                            sig = ""
                        else:
                            sig = " ✳"
                            has_sig_mark = True
                        sc_ci = f"[{ci['lo']:+.3f}, {ci['hi']:+.3f}]{sig}"
                        sc_wl = f"{ci['wins']}/{ci['losses']}"
                    else:
                        sc_ci, sc_wl = "N/A", "N/A"

                    report.append(
                        f"| {sc_name} | {format_scenario_rate(sc_name)} | {sc_mos_delta} | {sc_ci} | {sc_wl} | "
                        f"{sc_ic_delta} | {sc_trans_nper} | {sc_tp_delta} | {sc_bitrate_val} |")

            if has_sig_mark:
                report.append("_✳ Statistically significant change (95% confidence interval excludes 0)_")
            report.append("\n</details>")

        # 1. Collapsible Details: Regressions
        total_regressions = global_metrics["total_regressions"]
        if total_regressions > 0:
            report.append(
                "\n<details><summary><b>❌ View Regression Details ({})</b></summary>\n".format(total_regressions))
            for name, data in sorted(all_suite_data.items()):
                if data["regressions"]:
                    report.append(f"\n#### {name}")
                    report.append(
                        f"| Test Case | Status | {mos_label} (Base) | Delta | Target | Actual | Acc % | Speed Δ | Bit-Exact |")
                    report.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
                    for r in data["regressions"]:
                        report.append(r["line"])
            report.append("\n</details>")

        # Collapsible Details: Significant Wins
        total_sig_wins = global_metrics["total_significant_wins"]
        if total_sig_wins > 0:
            report.append(
                "\n<details><summary><b>🌟 View Significant Win Details ({})</b></summary>\n".format(total_sig_wins))
            for name, data in sorted(all_suite_data.items()):
                if data["significant_wins"]:
                    report.append(f"\n#### {name}")
                    report.append(
                        f"| Test Case | Status | {mos_label} (Base) | Delta | Target | Actual | Acc % | Speed Δ | Bit-Exact |")
                    report.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
                    for w in data["significant_wins"]:
                        report.append(w["line"])
            report.append("\n</details>")

        # 2. Collapsible Additional Details
        if len(modes_present) == 1:
            report.append(
                "\n<details><summary><b>View Additional Suite Details</b></summary>\n")

            rendered_object_movers = False
            seen_footprint_details = set()

            for name, data in sorted(all_suite_data.items()):
                status_icon = "✅"
                if data["has_regression"]:
                    status_icon = "❌"
                elif data["missing_data"]:
                    status_icon = "❌"

                avg_mos_suite = f"{(data['mos_delta_sum'] /
                                    data['mos_count']):+.3f}" if data["mos_count"] > 0 else "N/A"
                suite_bit_exact_percent = (
                    data["bit_exact_count"] /
                    data["comparable_cases"] *
                    100) if data["comparable_cases"] > 0 else 0

                report.append(f"\n#### {status_icon} {name}")
                size_delta = ("n/a (scope mismatch)"
                              if data.get("footprint_scope_mismatch")
                              else f"{data['lib_size_chg']:+.2f}%")
                report.append(
                    f"- MOS Δ: {avg_mos_suite}, TP Δ: {data['tp_reduction']:+.1f}%, Size Δ: {size_delta}")
                report.append(
                    f"- Bitstream Consistency: {suite_bit_exact_percent:.1f}%")

                # Named gate decisions. Deduplicate footprint gate if identical across suites.
                if data.get("gates"):
                    icons = {"pass": "✅", "warn": "⚠️", "fail": "❌", "skip": "⏭️"}
                    report.append("\n**Gates**")
                    for g in data["gates"]:
                        if not gate_is_reported(g):
                            continue
                        if g["name"] == "footprint":
                            fp_key = f"{g['status']}:{g['detail']}"
                            if fp_key in seen_footprint_details and len(all_suite_data) > 1:
                                continue
                            seen_footprint_details.add(fp_key)
                        report.append(
                            f"- {icons.get(g['status'], '?')} `{g['name']}`: {g['detail']}")

                # The rate-quality curve, per object type. Pooling these two
                # segments reports a smaller number than either of them, so they
                # are printed apart and never summed.
                if data.get("bd_rate_segments"):
                    report.append("\n**BD-rate** (positive = more bits for equal "
                                  "quality = worse)")
                    report.append("| Ladder | Rungs | Clips | Mean | Median |")
                    report.append("| :--- | :---: | :---: | :---: | :---: |")
                    for seg in data["bd_rate_segments"]:
                        st = seg["stats"]
                        ot = seg["object_type"] or "pooled (object type unrecorded)"
                        report.append(
                            f"| {seg['corpus']} / {ot} | {len(seg['rungs'])} | "
                            f"{st['n']} | {st['mean']:+.3f}% | {st['median']:+.3f}% |")
                    for note in data.get("bd_rate_notes", []):
                        report.append(f"- {note}")

                # The stereo image, every band and rung, for a reader who wants to see why the
                # summary says what it says. Positive = closer to the source.
                stereo = data.get("stereo_axis")
                if stereo and stereo.get("ladders"):
                    import stereo_axis as sa
                    report.append("\n**Stereo image vs source, by band** (PS-ICC steps; positive = candidate closer; "
                                  "each cell is the ladder figure, then its per-rung values; the aggregate is the "
                                  "mean of the gated bands both builds delivered)")
                    for lad in stereo["ladders"]:
                        ot = lad["object_type"] or "pooled"
                        decoders = sorted(lad["decoders"])
                        report.append(f"\n_{lad['corpus']} / {ot}_")
                        report.append("| Band | " + " | ".join(decoders) + " |")
                        report.append("| :--- | " + " | ".join(":---:" for _ in decoders) + " |")
                        for band in sa.BANDS:
                            cells = []
                            for d in decoders:
                                r = lad["decoders"][d]["bands"].get(band)
                                if r is None:
                                    cells.append("n/a")
                                elif not r["included"]:
                                    cells.append("not comparable")
                                else:
                                    cells.append(f"{r['bd'] + 0.0:+.3f} ({' '.join(f'{x + 0.0:+.2f}' for x in r['per_rung'])})")
                            label = sa.band_label(band) + ("" if sa.is_gated(band) else " (not gated)")
                            report.append(f"| {label} | " + " | ".join(cells) + " |")
                        report.append("| **aggregate** | " + " | ".join(
                            "n/a" if lad["decoders"][d]["aggregate"] is None else f"**{lad['decoders'][d]['aggregate'] + 0.0:+.3f}**"
                            for d in decoders) + " |")
                        shifts = next((r["rate_shift"] for d in decoders for r in lad["decoders"][d]["bands"].values()), None)
                        if shifts:
                            report.append("bitrate Δ per rung: " + " ".join(f"{100 * x + 0.0:+.1f}%" for x in shifts))
                    for note in stereo.get("notes", []):
                        report.append(f"- {note}")

                if data.get("object_movers") and not rendered_object_movers:
                    rendered_object_movers = True
                    report.append("\n**Object .text movers**")
                    if not skip_graphs and data["object_movers"]:
                        objs = [f'"{obj}"' for _, obj in data["object_movers"][:6]]
                        diffs = [f"{d}" for d, _ in data["object_movers"][:6]]
                        max_d = max(abs(d) for d, _ in data["object_movers"][:6]) if data["object_movers"] else 100
                        d_bound = max(int(max_d * 1.25) + 1, 10)
                        report.append("```mermaid")
                        report.append("xychart-beta")
                        report.append('    title "Object File .text Size Movers (Bytes)"')
                        report.append(f"    x-axis [{', '.join(objs)}]")
                        report.append(f'    y-axis "Byte Change" {-d_bound} --> {d_bound}')
                        report.append(f'    bar "Byte Change" [{", ".join(diffs)}]')
                        report.append("```\n")
                    report.append(", ".join(
                        f"`{obj}` {d:+d}" for d, obj in data["object_movers"]))

            report.append("\n</details>")

    # Build individual test cases document
    cases_lines = ["<details><summary><b>📋 View Individual Test Cases</b></summary>\n", "# Individual Test Cases Report\n"]
    for name, (base, cand) in sorted(sanity_inputs.items()):
        block = cand.get("decoder_diff") or {}
        if block.get("changed") or block.get("failed"):
            cases_lines.append(f"\n### Decoder output: {name}\n")
            for case in block.get("changed", []):
                cases_lines.append("- " + json.dumps(case, ensure_ascii=False))
            for case in block.get("failed", []):
                cases_lines.append("- " + json.dumps(case, ensure_ascii=False))

    total_cases_count = sum(len(d["all_cases"]) for d in all_suite_data.values())
    cases_filename = args.cases_output

    if cases_filename:
        for name, data in sorted(all_suite_data.items()):
            if data["all_cases"]:
                cases_lines.append(f"### {name} ({len(data['all_cases'])} test cases)\n")

                if data["new_wins"]:
                    cases_lines.append("**🆕 New Wins**")
                    cases_lines.append(f"| Test Case | {mos_label} (Base) | Delta |")
                    cases_lines.append("| :--- | :---: | :---: |")
                    for w in data["new_wins"]:
                        cases_lines.append("| {} | {:.2f} ({:.2f}) | {:+.2f} |".format(
                            w["display_name"], w["mos"], w["b_mos"], w["delta"]))
                    cases_lines.append("")

                if data["significant_wins"]:
                    cases_lines.append("**🌟 Significant Wins**")
                    cases_lines.append(
                        f"| Test Case | Status | {mos_label} (Base) | Delta | Target | Actual | Acc % | Speed Δ | Bit-Exact |")
                    cases_lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
                    for w in data["significant_wins"]:
                        cases_lines.append(w["line"])
                    cases_lines.append("")

                if data["opportunities"]:
                    cases_lines.append("**💡 Opportunities**")
                    cases_lines.append(
                        f"| Test Case | Status | {mos_label} (Base) | Delta | Target | Actual | Acc % | Speed Δ | Bit-Exact |")
                    cases_lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
                    for o in data["opportunities"]:
                        cases_lines.append(o["line"])
                    cases_lines.append("")

                cases_lines.append("**All Test Cases**")
                cases_lines.append(
                    f"| Test Case | Status | {mos_label} (Base) | Delta | Target | Actual | Acc % | Speed Δ | Bit-Exact |")
                cases_lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
                for c in data["all_cases"]:
                    cases_lines.append(c["line"])
                cases_lines.append("")

        cases_lines.append("</details>")

        if total_cases_count > 0:
            report.append(f"\n_Full per-clip test cases ({total_cases_count} total) exported to `{os.path.basename(cases_filename)}`._\n")

    # Prepare outputs
    full_output = "\n".join(report) + "\n"
    cases_output = "\n".join(cases_lines) + "\n"

    # Add link to full report in summary if requested
    github_server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    github_repository = os.environ.get("GITHUB_REPOSITORY", "")
    github_run_id = os.environ.get("GITHUB_RUN_ID", "")

    if github_repository and github_run_id:
        full_report_url = f"{github_server_url}/{github_repository}/actions/runs/{github_run_id}"
        summary_lines.append(f"\n[View Full Report]({full_report_url})")

    summary_output = "\n".join(summary_lines) + "\n"

    # Write to stdout
    if summary_only:
        sys.stdout.write(summary_output)
    else:
        sys.stdout.write(full_output)

    # Write to files
    if args.output:
        try:
            with open(args.output, "w") as f:
                f.write(full_output)
        except Exception as e:
            sys.stderr.write(f"Error: Could not write report to {args.output}: {e}\n")

    if args.summary_output:
        try:
            with open(args.summary_output, "w") as f:
                f.write(summary_output)
        except Exception as e:
            sys.stderr.write(f"Error: Could not write summary to {args.summary_output}: {e}\n")

    if args.cases_output:
        try:
            with open(args.cases_output, "w") as f:
                f.write(cases_output)
        except Exception as e:
            sys.stderr.write(f"Error: Could not write test cases report to {args.cases_output}: {e}\n")

    # overall_missing means "a number we expected is absent". When --gates
    # narrows the run, absence of the unselected numbers is the point, not a
    # failure.
    if overall_regression or (overall_missing and ENABLED_GATES is None):
        sys.exit(1)


if __name__ == "__main__":
    main()
