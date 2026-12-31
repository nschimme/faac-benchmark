"""
 * FAAC Benchmark Suite - Bjontegaard-delta rate
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.

BD-rate answers the question a fixed-`-b` MOS delta cannot: how many more (or
fewer) bits does the candidate need to reach the same quality as the baseline?

Why this exists. The suite's headline metric is a MOS delta at a fixed target
bitrate, where MOS and the bitrate actually delivered are not independent -- a
build that overshoots its target is rewarded for the bits it stole, and any
rate-control fix that removes overshoot is charged for quality it never lost.
On nschimme/faac#454 the three available metrics gave three different verdicts:
raw MOS -0.021, bits-adjusted median +0.0004, BD-rate +0.8%. Only the last one
holds bitrate fixed by construction rather than by after-the-fact arithmetic,
which is why rate-control work is gated on it.

Positive BD-rate = the candidate needs MORE bits for equal quality = worse.

For each clip, MOS is the independent variable and log10(bitrate) the
dependent one. Each build's rate-quality curve is interpolated through its
rungs with monotone piecewise-linear interpolation, both are integrated
exactly over the union of knots in the MOS interval the two curves share, and
the mean log-rate difference is converted back to a percentage.

Why piecewise-linear and not a least-squares cubic or PCHIP. A cubic fitted
through 4-5 rungs is free to swing between them, and it does when the rungs
are unevenly spaced and MOS saturates at the top -- on nschimme/faac#595 the
44.1 kHz VBR ladder scored +1.07% mean (median -0.21%) with the cubic,
driven by clips where the candidate used fewer bits AND scored higher at every
rung (e.g. +11.8% for -2% bytes, +0.01 MOS on all five rungs). PCHIP prevents
overshoot within an interval, yet its interior knot derivatives couple
adjacent intervals non-locally: when a lower pair of rungs is unchanged and
only the top rung improves, the flatter upper secant slope bows the wider
lower interval upward. On nschimme/faac#285 the 3-rung audio_32k/HE-AAC v1
ladder (16k, 48k, 64k) had 16k and 48k bit-exact and 64k +0.011* (25/0
wins/losses) yet PCHIP scored +0.704% (e.g. +13.77% on a single dominating
curve). Piecewise-linear interpolation is strictly local, and replacing MOS
with its running maximum keeps every rung (a rung that fails to raise MOS over
a cheaper one stays at that MOS while advancing bitrate, so the next rising
segment charges the wasted bits). Segment-by-segment integration handles the
resulting flat MOS plateaus directly and guarantees dominance in both
directions even under MOS noise. Note that integration stops at the highest
MOS both curves share, so quality gained above the baseline's top rung is not
credited.
"""

import argparse
import fnmatch
import json
import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)

# Default minimum rungs required for a BD-rate ladder fit, so gate runs and
# partial scenario sweeps are evaluated without silent exclusions.
MIN_RUNGS = 3

# Clips whose fitted curves cross so badly that the integral is meaningless.
# Left out of the mean, but named in the notes rather than silently dropped.
IMPLAUSIBLE_PCT = 100.0


def _scenario_corpus(scenario):
    """Which corpus a scenario reads, so a ladder holds content constant.

    Corpus, not family: 16k_mono spans both the clean and the VoIP-degraded
    speech sets, and a ladder built across those two measures the content
    change, not the encoder. Falls back to the scenario-name prefix so runs
    whose scenarios are not in config (sweeps, ad-hoc matrices) still group.
    """
    try:
        from config import SCENARIOS
        cfg = SCENARIOS.get(scenario)
        if cfg:
            return cfg["corpus"]
    except Exception:
        pass
    return scenario.rsplit("_", 1)[0]


def _scenario_target(scenario, records):
    """The rung's target bitrate, for ordering. Prefers the recorded target."""
    for rec in records:
        t = rec.get("bitrate_target") or rec.get("expected_bitrate")
        if t:
            return float(t)
    try:
        from config import SCENARIOS
        return float(SCENARIOS[scenario]["bitrate"])
    except Exception:
        pass
    tail = scenario.rsplit("_", 1)[-1]
    try:
        return float(tail.rstrip("k"))
    except ValueError:
        return 0.0


def _scenario_object_type(records):
    """The object type AUTO resolved to for this scenario, or None.

    Resolution depends on sample rate, channel count and target bitrate -- all
    constants of the scenario -- so every clip in a scenario agrees and a
    majority vote is only defence against a partly-populated matrix.
    """
    votes = {}
    for rec in records:
        ot = rec.get("object_type")
        if ot:
            votes[ot] = votes.get(ot, 0) + 1
    if not votes:
        return None
    return max(votes.items(), key=lambda kv: kv[1])[0]


def index_by_scenario(matrix):
    """{scenario: {filename: record}} from a results matrix."""
    out = {}
    for rec in matrix.values():
        scen = rec.get("scenario")
        fn = rec.get("filename")
        if scen and fn:
            out.setdefault(scen, {})[fn] = rec
    return out


def find_ladders(base_by_scen, cand_by_scen, min_rungs=MIN_RUNGS):
    """Split the run into ladders that a BD-rate fit is actually valid over.

    One ladder = one corpus at one object type. The object-type split is
    load-bearing, not tidiness: the 48k_stereo ladder crosses AUTO's HE->LC
    switch between 96k and 128k, and fitting a single curve across that
    discontinuity halved the apparent loss on #454 (+0.401% pooled against
    +0.816% / +0.705% for the two segments measured separately).

    Returns (ladders, notes) where a ladder is a dict with keys
    corpus / object_type / rungs, and notes are human-readable exclusions.
    """
    notes = []
    groups = {}
    shared = sorted(set(base_by_scen) & set(cand_by_scen))

    for scen in shared:
        b_ot = _scenario_object_type(base_by_scen[scen].values())
        c_ot = _scenario_object_type(cand_by_scen[scen].values())
        if b_ot and c_ot and b_ot != c_ot:
            # The builds disagree about what codec this rung is. That is a real
            # and possibly intended change, but the two curves no longer
            # describe the same codec, so no BD-rate over this rung is
            # meaningful. Surface it rather than averaging through it.
            notes.append(
                f"{scen}: object type differs between builds "
                f"(base {b_ot}, candidate {c_ot}) -- excluded from every ladder")
            continue
        ot = b_ot or c_ot
        key = (_scenario_corpus(scen), ot)
        groups.setdefault(key, []).append(scen)

    ladders = []
    for (corpus, ot), scens in sorted(groups.items(), key=lambda kv: str(kv[0])):
        scens.sort(key=lambda s: _scenario_target(s, base_by_scen[s].values()))
        if len(scens) < min_rungs:
            notes.append(
                f"{corpus} / {ot or 'object type unrecorded'}: "
                f"{len(scens)} rung(s), needs {min_rungs} -- skipped")
            continue
        ladders.append({"corpus": corpus, "object_type": ot, "rungs": scens})
    return ladders, notes


def _running_max_pair(base_points, cand_points):
    """(b_mos, b_lr, c_mos, c_lr) arrays with MOS replaced by its running max.

    Rungs are ordered jointly by combined bitrate so both curves stay
    aligned even if actual bitrates slightly reorder on closely spaced
    rungs, while remaining symmetric under swapping baseline and candidate.
    Every rung is kept: a rung that fails to raise MOS over a cheaper one
    stays at that MOS while advancing bitrate, so the next rising segment
    starts from that higher bitrate and charges the wasted bits.
    """
    import numpy as np
    pairs = sorted(zip(base_points, cand_points), key=lambda p: p[0][0] + p[1][0])
    b_mos = np.maximum.accumulate([float(p[0][1]) for p in pairs])
    b_lr = np.log10([float(p[0][0]) for p in pairs])
    c_mos = np.maximum.accumulate([float(p[1][1]) for p in pairs])
    c_lr = np.log10([float(p[1][0]) for p in pairs])
    return b_mos, b_lr, c_mos, c_lr


def _integrate_piecewise_linear(mos, lr, lo, hi):
    """Exact integral of the piecewise-linear curve (mos, lr) over [lo, hi].

    Repeated MOS values (vertical jumps at a plateau) have zero width and
    contribute nothing; the next rising segment starts from the bitrate at
    the end of the plateau.
    """
    area = 0.0
    for i in range(len(mos) - 1):
        x0, x1 = mos[i], mos[i + 1]
        if x1 <= x0 or x1 <= lo or x0 >= hi:
            continue
        a = lo if lo > x0 else x0
        b = hi if hi < x1 else x1
        y0, y1 = lr[i], lr[i + 1]
        slope = (y1 - y0) / (x1 - x0)
        ya = y0 + slope * (a - x0)
        yb = y0 + slope * (b - x0)
        area += 0.5 * (ya + yb) * (b - a)
    return float(area)


def bd_rate_curve(base_points, cand_points):
    """BD-rate for one clip from two (bitrate, mos) point lists.

    Returns a percentage, or None when the curves share no quality overlap or
    too few rungs remain to interpolate.
    """
    if len(base_points) != len(cand_points) or len(base_points) < 3:
        return None
    if any(p[0] is None or p[0] <= 0 or p[1] is None
           for p in list(base_points) + list(cand_points)):
        return None

    b_mos, b_lr, c_mos, c_lr = _running_max_pair(base_points, cand_points)

    lo = max(b_mos[0], c_mos[0])
    hi = min(b_mos[-1], c_mos[-1])
    if hi <= lo:
        return None

    area_b = _integrate_piecewise_linear(b_mos, b_lr, lo, hi)
    area_c = _integrate_piecewise_linear(c_mos, c_lr, lo, hi)

    avg_diff = (area_c - area_b) / (hi - lo)
    return float((10.0 ** avg_diff - 1.0) * 100.0)


def bd_rate_ladder(base_by_scen, cand_by_scen, rungs):
    """Per-clip BD-rate across one ladder.

    Returns (results, skipped, implausible) where results is
    [(filename, bdrate)] for every clip present, decodable and scored at every
    rung in both builds. skipped counts the clips left out; implausible lists
    those of them whose BD-rate is past IMPLAUSIBLE_PCT.
    """
    results = []
    implausible = []
    skipped = 0

    sets = []
    for r in rungs:
        if r not in base_by_scen or r not in cand_by_scen:
            return [], 0, []
        sets.append(set(base_by_scen[r]) & set(cand_by_scen[r]))
    common = set.intersection(*sets) if sets else set()

    for fn in sorted(common):
        base_pts, cand_pts, usable = [], [], True
        for r in rungs:
            brec = base_by_scen[r][fn]
            crec = cand_by_scen[r][fn]
            if brec.get("decode_error") or crec.get("decode_error"):
                usable = False
                break
            if brec.get("mos") is None or crec.get("mos") is None:
                usable = False
                break
            base_pts.append((brec.get("bitrate"), brec["mos"]))
            cand_pts.append((crec.get("bitrate"), crec["mos"]))
        if not usable:
            skipped += 1
            continue

        bd = bd_rate_curve(base_pts, cand_pts)
        if bd is None or abs(bd) > IMPLAUSIBLE_PCT:
            skipped += 1
            if bd is not None:
                implausible.append((fn, bd))
            continue
        results.append((fn, bd))

    return results, skipped, implausible


def summarize(results):
    """Mean/median/spread over a ladder's per-clip BD-rates."""
    import numpy as np
    if not results:
        return None
    vals = np.array([r[1] for r in results], dtype=float)
    return {
        "n": int(vals.size),
        "mean": float(vals.mean()),
        "median": float(np.median(vals)),
        "min": float(vals.min()),
        "max": float(vals.max()),
        "better": int((vals < 0).sum()),
        "worse": int((vals > 0).sum()),
    }


def analyze(base_matrix, cand_matrix, min_rungs=MIN_RUNGS):
    """Full BD-rate analysis of two result matrices.

    Returns {"segments": [...], "notes": [...]}, one segment per valid ladder.
    """
    base_by_scen = index_by_scenario(base_matrix)
    cand_by_scen = index_by_scenario(cand_matrix)
    ladders, notes = find_ladders(base_by_scen, cand_by_scen, min_rungs)

    any_object_type = any(
        rec.get("object_type") for rec in list(base_matrix.values())[:5000])
    if not any_object_type:
        notes.append(
            "No object_type recorded in the baseline results: ladders are "
            "pooled per corpus. A pooled fit across an HE->LC switch understates "
            "the loss (it halved it on #454). Re-run phase1_encode.py with a "
            "build whose frontend prints the resolved object type.")

    segments = []
    for lad in ladders:
        results, skipped, implausible = bd_rate_ladder(
            base_by_scen, cand_by_scen, lad["rungs"])
        stats = summarize(results)
        if implausible:
            worst = sorted(implausible, key=lambda r: -abs(r[1]))
            named = ", ".join(f"{fn} {bd:+.0f}%" for fn, bd in worst[:3])
            more = f" and {len(worst) - 3} more" if len(worst) > 3 else ""
            # First, so the routine ladder exclusions do not bury it.
            notes.insert(
                0,
                f"{lad['corpus']} / {lad['object_type'] or 'object type unrecorded'}: "
                f"{len(worst)} clip(s) beyond ±{IMPLAUSIBLE_PCT:.0f}% left out "
                f"of the mean: {named}{more}")
        segments.append({
            "corpus": lad["corpus"],
            "object_type": lad["object_type"],
            "rungs": lad["rungs"],
            "clips": results,
            "skipped": skipped,
            "implausible": implausible,
            "stats": stats,
        })
    return {"segments": segments, "notes": notes}


def self_check(matrix, min_rungs=MIN_RUNGS):
    """BD-rate of a run against itself. Must be identically zero.

    Cheap, and it is the only test that catches a fit or overlap bug without a
    second run to compare against: identical curves have to integrate to
    identical areas whatever the interpolant does in between.
    """
    out = analyze(matrix, matrix, min_rungs)
    worst = 0.0
    for seg in out["segments"]:
        for _, bd in seg["clips"]:
            worst = max(worst, abs(bd))
    return worst, out


def format_report(analysis, top=5):
    lines = []
    for seg in analysis["segments"]:
        ot = seg["object_type"] or "object type unrecorded"
        label = f"{seg['corpus']} / {ot}"
        rungs = ", ".join(seg["rungs"])
        lines.append(f"## BD-rate: {label}")
        lines.append("")
        lines.append(f"- rungs ({len(seg['rungs'])}, piecewise-linear): {rungs}")
        st = seg["stats"]
        if not st:
            lines.append("- no clip scored at every rung in both builds")
            lines.append("")
            continue
        lines.append(f"- clips: {st['n']} (skipped {seg['skipped']})")
        lines.append(f"- **mean BD-rate: {st['mean']:+.3f}%**  "
                     f"(median {st['median']:+.3f}%, "
                     f"range {st['min']:+.3f}%..{st['max']:+.3f}%)")
        lines.append(f"- candidate better on {st['better']} clip(s), "
                     f"worse on {st['worse']}")
        lines.append("")
        ranked = sorted(seg["clips"], key=lambda r: r[1])
        lines.append("| clip | BD-rate % |")
        lines.append("|---|---|")
        for fn, bd in ranked[:top]:
            lines.append(f"| {fn} | {bd:+.3f} |")
        if len(ranked) > 2 * top:
            lines.append("| ... | |")
        for fn, bd in ranked[-top:][::-1]:
            lines.append(f"| {fn} | {bd:+.3f} |")
        lines.append("")

    if analysis["notes"]:
        lines.append("### Notes")
        lines.append("")
        for n in analysis["notes"]:
            lines.append(f"- {n}")
        lines.append("")

    lines.append("Positive = candidate needs more bits for equal quality "
                 "= worse. Never pool segments: an object-type switch inside a "
                 "ladder makes the pooled figure smaller than either half.")
    return "\n".join(lines)


def _select_list_rows(rows, row_glob, scenarios=None, object_type_override=None):
    """Convert compare_codecs list JSON records to a matrix dict for one row_key.

    Returns (matrix, matched_row_keys).
    """
    matched = sorted({r.get("row_key") for r in rows
                      if r.get("row_key") and fnmatch.fnmatch(r["row_key"], row_glob)})
    scen_set = set(scenarios) if scenarios else None
    matrix = {}
    for rec in rows:
        rk = rec.get("row_key")
        if not rk or rk not in matched:
            continue
        scen = rec.get("scenario")
        fn = rec.get("filename")
        if not scen or not fn:
            continue
        if scen_set is not None and scen not in scen_set:
            continue
        mapped = dict(rec)
        if "bitrate" not in mapped and mapped.get("actual_bitrate") is not None:
            mapped["bitrate"] = mapped["actual_bitrate"]
        if "bitrate_target" not in mapped and mapped.get("target_bitrate") is not None:
            mapped["bitrate_target"] = mapped["target_bitrate"]
        if object_type_override is not None:
            mapped["object_type"] = object_type_override
        elif not mapped.get("object_type") and mapped.get("profile"):
            mapped["object_type"] = mapped["profile"]
        matrix[f"{scen}::{fn}"] = mapped
    return matrix, matched


def _filter_matrix_scenarios(matrix, scenarios):
    if not scenarios:
        return matrix
    scen_set = set(scenarios)
    return {k: v for k, v in matrix.items() if v.get("scenario") in scen_set}


def format_per_rung(base_matrix, cand_matrix, scenarios=None):
    """Format a per-scenario mean MOS / bitrate delta table."""
    base_by_scen = index_by_scenario(base_matrix)
    cand_by_scen = index_by_scenario(cand_matrix)
    shared = set(base_by_scen) & set(cand_by_scen)
    if scenarios:
        shared &= set(scenarios)
    ordered = sorted(shared, key=lambda s: _scenario_target(s, base_by_scen[s].values()))
    if not ordered:
        return "### Per-rung comparison\n\n- no shared scenarios"

    lines = [
        "### Per-rung comparison",
        "",
        "| scenario | n | base MOS | cand MOS | delta | cand>=base | base kbps | cand kbps |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for s in ordered:
        common = sorted(set(base_by_scen[s]) & set(cand_by_scen[s]))
        b_mos, c_mos, b_br, c_br = [], [], [], []
        non_neg = 0
        for fn in common:
            br = base_by_scen[s][fn]
            cr = cand_by_scen[s][fn]
            if br.get("decode_error") or cr.get("decode_error"):
                continue
            bm, cm = br.get("mos"), cr.get("mos")
            if bm is None or cm is None:
                continue
            b_mos.append(float(bm))
            c_mos.append(float(cm))
            if cm >= bm:
                non_neg += 1
            if br.get("bitrate") is not None:
                b_br.append(float(br["bitrate"]))
            if cr.get("bitrate") is not None:
                c_br.append(float(cr["bitrate"]))
        if not b_mos:
            lines.append(f"| {s} | 0 | - | - | - | - | - | - |")
            continue
        bm_avg = sum(b_mos) / len(b_mos)
        cm_avg = sum(c_mos) / len(c_mos)
        bb_avg = sum(b_br) / len(b_br) if b_br else 0.0
        cb_avg = sum(c_br) / len(c_br) if c_br else 0.0
        lines.append(
            f"| {s} | {len(b_mos)} | {bm_avg:.3f} | {cm_avg:.3f} | "
            f"{cm_avg - bm_avg:+.3f} | {non_neg}/{len(b_mos)} | {bb_avg:.2f} | {cb_avg:.2f} |"
        )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        description="Bjontegaard-delta rate between two benchmark result JSONs.")
    parser.add_argument("base", help="Baseline result JSON")
    parser.add_argument("cand", nargs="?",
                        help="Candidate result JSON (omit for --self-check or same-file --base-row/--cand-row)")
    parser.add_argument("--self-check", action="store_true",
                        help="BD-rate of the baseline against itself; must be 0")
    parser.add_argument("--min-rungs", type=int, default=MIN_RUNGS,
                        help=f"Rungs a ladder needs to be fitted (default {MIN_RUNGS})")
    parser.add_argument("--top", type=int, default=5,
                        help="Best/worst clips to list per segment")
    parser.add_argument("--base-row", help="row_key glob for baseline rows in compare_codecs list JSON")
    parser.add_argument("--cand-row", help="row_key glob for candidate rows in compare_codecs list JSON")
    parser.add_argument("--scenarios", help="Comma-separated list of scenarios to include")
    parser.add_argument("--per-rung", action="store_true",
                        help="Print per-scenario mean MOS, delta, wins and mean actual bitrate")
    args = parser.parse_args()

    from utils import load_results

    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()] if args.scenarios else None
    base_raw = load_results(args.base)

    if isinstance(base_raw, list):
        if args.self_check:
            if args.base_row:
                base, matched = _select_list_rows(base_raw, args.base_row, scenarios=scenarios)
                if len(matched) != 1:
                    sys.stderr.write(f"--base-row {args.base_row!r} matched {len(matched)} row_key(s): {matched}\n")
                    return 2
                worst, out = self_check(base, args.min_rungs)
                print(format_report(out, args.top))
            else:
                row_keys = sorted({r.get("row_key") for r in base_raw if r.get("row_key")})
                worst = 0.0
                for rk in row_keys:
                    mat, _ = _select_list_rows(base_raw, rk, scenarios=scenarios)
                    w, _ = self_check(mat, args.min_rungs)
                    worst = max(worst, w)
                    print(f"Row {rk}: max |BD-rate| = {w:.6f}%")
            print(f"\nSelf-check: max |BD-rate| = {worst:.6f}%")
            if worst > 1e-6:
                sys.stderr.write("Self-check FAILED: a run must score 0 against itself\n")
                return 1
            return 0

        if not args.base_row or not args.cand_row:
            parser.error("compare_codecs list JSON requires --base-row and --cand-row (or --self-check)")

        cand_raw = load_results(args.cand) if args.cand else base_raw
        if not isinstance(cand_raw, list):
            sys.stderr.write(f"Expected compare_codecs list JSON in {args.cand}\n")
            return 2

        base, b_matched = _select_list_rows(base_raw, args.base_row, scenarios=scenarios,
                                            object_type_override="pair")
        cand, c_matched = _select_list_rows(cand_raw, args.cand_row, scenarios=scenarios,
                                            object_type_override="pair")
        if len(b_matched) != 1:
            sys.stderr.write(f"--base-row {args.base_row!r} matched {len(b_matched)} row_key(s): {b_matched}\n")
            return 2
        if len(c_matched) != 1:
            sys.stderr.write(f"--cand-row {args.cand_row!r} matched {len(c_matched)} row_key(s): {c_matched}\n")
            return 2

        analysis = analyze(base, cand, args.min_rungs)
        analysis["notes"].insert(
            0,
            f"List JSON pair mode: base={b_matched[0]}, cand={c_matched[0]}; "
            "mapped bitrate <- actual_bitrate and set shared object_type='pair' "
            "so cross-profile pairs fit one ladder."
        )
        print(format_report(analysis, args.top))
        if args.per_rung:
            print()
            print(format_per_rung(base, cand, scenarios=scenarios))
        return 0

    base = (base_raw or {}).get("matrix", {})
    if not base:
        sys.stderr.write(f"No matrix in {args.base}\n")
        return 2
    base = _filter_matrix_scenarios(base, scenarios)

    if args.self_check:
        worst, out = self_check(base, args.min_rungs)
        print(format_report(out, args.top))
        print(f"\nSelf-check: max |BD-rate| = {worst:.6f}%")
        if worst > 1e-6:
            sys.stderr.write("Self-check FAILED: a run must score 0 against itself\n")
            return 1
        return 0

    if not args.cand:
        parser.error("candidate JSON is required unless --self-check is given")

    cand = (load_results(args.cand) or {}).get("matrix", {})
    if not cand:
        sys.stderr.write(f"No matrix in {args.cand}\n")
        return 2
    cand = _filter_matrix_scenarios(cand, scenarios)

    print(format_report(analyze(base, cand, args.min_rungs), args.top))
    if args.per_rung:
        print()
        print(format_per_rung(base, cand, scenarios=scenarios))
    return 0


if __name__ == "__main__":
    sys.exit(main())
