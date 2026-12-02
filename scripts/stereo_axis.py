"""
 * FAAC Benchmark Suite - stereo image axis
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.

How far the decoded left/right image is from the source's, per band, in the units of the
parametric-stereo coherence quantiser (see phase3_stereo.band_icc_error), compared between two
builds across a rate ladder.

This is a second quality axis next to MOS, not a term in it. MOS is monaural, so a change that
trades timbre for image, or the reverse, moves one axis and not the other, and a blended number
would hide exactly the trade a reviewer needs to see.

Positive = the candidate's image is closer to the source = better. Each rung is the mean over the
clips both builds scored, placed at the bitrate it delivered; the ladder figure is the difference
between the two builds' curves integrated over the log bitrate they share, so a build is judged
across the rates it ships at and not at the one rung where its change happens to be large, and
bits it spent or saved are not counted as image. Ladders are the same ones bd_rate.py fits: one corpus at one object
type, because above the SBR crossover an HE band measures the decoder's SBR stereo, not noise
substitution, and the two families never share a baseline.

A decoder is scored only where both builds carry its score. Fallback names ("faad3->ffmpeg")
are not that decoder's score and are left out.
"""

import os
import sys

import numpy as np

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))
import bd_rate as bdr  # noqa: E402

BANDS = ("200-500", "500-1000", "1000-2000", "2000-3500", "3500-5000",
         "5000-8000", "8000-12000", "12000-16000", "16000-20000")

# A band whose decode carries less than this fraction of the source's energy (dB) was removed by
# the encoder's bandwidth choice, not by its stereo coding; it is left out of that clip.
DELIVERED_DB = -20.0

# A band whose decoded level differs between the two builds by more than this (dB) is not
# comparable for that clip: one build carries more or less of the band, so a change in its image
# score may be the change in what is there (a lowpass that stops short of the band edge, a
# decorrelating noise one build dropped) and not in how it is coded. Identical encoders moved the
# level by at most 0.16 dB (99th percentile) between rungs 2 kbps apart.
LEVEL_MATCH_DB = 0.5

# The aggregate and the gate use the bands whose upper edge is at or below this. The 16-20 kHz band
# is scored and shown, but it is the noisiest (its 95th percentile is five times the others') and
# the least audible, and encoders' lowpasses sit near it, so it does not decide a verdict.
GATED_UPPER_HZ = 16000

# Smallest aggregate (PS steps) that routine encoder changes cannot produce. Measured on CI's own full
# dataset (48 clips per 44.1 kHz scenario, 77 per 48 kHz one) with two bitstream-changing changes that
# are not stereo changes: aiming ABR 1% high (bitrate +0.86%) moved the aggregate by at most .00018, and
# reverting a past CBR rate-control commit by at most .00052, on both decoders and both LC ladders.
# Twice the larger, rounded up, with a minimum of .003. An earlier threshold of .009 came from 19-clip
# subsets of the corpus and was ten times too coarse for CI. VBR was not exercised by either change, so
# its floor is not known. A single band or rung is much noisier, so gates read the aggregate.
MDE_STEPS = 0.003

# The aggregate beyond which a build would fail ABR and CBR runs when its image is farther on both
# decoders and bd_rate has not improved. Deliberately None: the gap between FAAC and Apple, integrated
# over the LC ladder, is +.0055, under twice MDE_STEPS, and reverting an accepted masking change moves
# the aggregate by .0049, so a line anywhere above detection would block ordinary psy and quantizer
# work and fail no real regression. The gate warns and flags trades instead; a line can be set here
# if the metric is ever anchored to something listeners have confirmed.
FAIL_STEPS = None


def band_label(band):
    lo, hi = (int(x) for x in band.split("-"))
    f = lambda hz: f"{hz / 1000:g}"
    return f"{f(lo)}-{f(hi)} kHz"


def is_gated(band):
    return int(band.split("-")[1]) <= GATED_UPPER_HZ


def is_lc(object_type):
    return bool(object_type) and ("low complexity" in object_type.lower() or object_type.upper() == "LC")


def _field(rec, decoder, kind, band):
    block = (rec.get("ic_icc") or {}).get("decoders", {}).get(decoder)
    value = None if block is None else (block.get(kind) or {}).get(band)
    return value if isinstance(value, (int, float)) and np.isfinite(value) else None


def _decoders(*by_scen):
    names = set()
    for scenarios in by_scen:
        for clips in scenarios.values():
            for rec in clips.values():
                names |= set(((rec.get("ic_icc") or {}).get("decoders") or {}))
    return sorted(n for n in names if "->" not in n)


def _ladder_band(base_by_scen, cand_by_scen, rungs, decoder, band):
    """One band's ladder figure, or None: {"bd", "per_rung", "clips", "kept", "rate_shift"}.

    Each build's rungs are placed at the bitrate they actually delivered and joined by a monotone
    curve, and the two curves are compared over the bitrate range they share. Comparing at the
    nominal rungs would credit a build for bits it spent (VBR moves several percent) and charge
    a leaner one for bits it saved, which is the mistake bd_rate exists to avoid.

    A clip counts only where both builds delivered the band at a matching level (DELIVERED_DB,
    LEVEL_MATCH_DB); "clips" is how many both scored and "kept" how many of those that was."""
    from scipy.interpolate import PchipInterpolator

    pts_b, pts_c, per_rung, matched, kept, shifts = [], [], [], [], [], []
    for scen in rungs:
        err_b, err_c, rate_b, rate_c, n_matched = [], [], [], [], 0
        for fn, b in base_by_scen[scen].items():
            c = cand_by_scen[scen].get(fn)
            if c is None:
                continue
            bv, cv = _field(b, decoder, "ps", band), _field(c, decoder, "ps", band)
            br, cr = b.get("bitrate"), c.get("bitrate")
            if bv is None or cv is None or not br or not cr or br <= 0 or cr <= 0:
                continue
            n_matched += 1
            bl, cl = _field(b, decoder, "level_db", band), _field(c, decoder, "level_db", band)
            if bl is None or cl is None or bl < DELIVERED_DB or cl < DELIVERED_DB \
                    or abs(bl - cl) > LEVEL_MATCH_DB:
                continue
            err_b.append(bv)
            err_c.append(cv)
            rate_b.append(br)
            rate_c.append(cr)
        if not err_b:
            # Scored, but not delivered by both builds at this rung: say so instead of vanishing.
            return {"bd": None, "per_rung": [], "clips": [n_matched], "kept": [0], "rate_shift": []} \
                if n_matched else None
        pts_b.append((float(np.mean(rate_b)), float(np.mean(err_b))))
        pts_c.append((float(np.mean(rate_c)), float(np.mean(err_c))))
        per_rung.append(float(np.mean(err_b) - np.mean(err_c)))
        shifts.append(float(np.mean(rate_c) / np.mean(rate_b) - 1.0))
        matched.append(n_matched)
        kept.append(len(err_b))
    xb, yb = (np.log(np.array(v)) if i == 0 else np.array(v) for i, v in enumerate(zip(*pts_b)))
    xc, yc = (np.log(np.array(v)) if i == 0 else np.array(v) for i, v in enumerate(zip(*pts_c)))
    if np.any(np.diff(xb) <= 0) or np.any(np.diff(xc) <= 0):
        return None  # rungs that did not rise in delivered bitrate cannot be joined by a curve
    lo, hi = max(xb[0], xc[0]), min(xb[-1], xc[-1])
    if hi <= lo:
        return None
    area_b = PchipInterpolator(xb, yb).integrate(lo, hi)
    area_c = PchipInterpolator(xc, yc).integrate(lo, hi)
    return {"bd": float((area_b - area_c) / (hi - lo)), "per_rung": per_rung, "clips": matched,
            "kept": kept, "rate_shift": shifts}


def _aggregate(bands):
    """Unweighted mean of the gated bands that kept at least half their clips at every rung.

    A band that most clips did not deliver says nothing about the stereo coding, so it is listed
    as excluded and not averaged in; a band above GATED_UPPER_HZ is shown but not averaged in.
    The weights are equal and fixed: they are not tuned."""
    for band, res in bands.items():
        res["included"] = res["bd"] is not None and all(2 * k >= m for k, m in zip(res["kept"], res["clips"]))
    used = {b: r for b, r in bands.items() if r["included"] and is_gated(b)}
    if not used:
        return None, None
    lead = max(used, key=lambda b: abs(used[b]["bd"]))
    return float(np.mean([r["bd"] for r in used.values()])), lead


def analyze(base_matrix, cand_matrix, min_rungs=bdr.MIN_RUNGS):
    """{"ladders": [...], "notes": [...]}; one ladder per corpus and object type, per decoder.

    Each decoder entry holds every band's figure, the aggregate over the bands that count, and
    the band that moved most."""
    base_by_scen = bdr.index_by_scenario(base_matrix)
    cand_by_scen = bdr.index_by_scenario(cand_matrix)
    ladders, notes = bdr.find_ladders(base_by_scen, cand_by_scen, min_rungs)
    out = []
    for lad in ladders:
        entry = {"corpus": lad["corpus"], "object_type": lad["object_type"], "rungs": lad["rungs"],
                 "lc": is_lc(lad["object_type"]), "decoders": {}}
        in_ladder_b = {s: base_by_scen[s] for s in lad["rungs"]}
        in_ladder_c = {s: cand_by_scen[s] for s in lad["rungs"]}
        for decoder in _decoders(in_ladder_b, in_ladder_c):
            bands = {}
            for band in BANDS:
                res = _ladder_band(base_by_scen, cand_by_scen, lad["rungs"], decoder, band)
                if res is not None:
                    bands[band] = res
            if bands:
                aggregate, lead = _aggregate(bands)
                entry["decoders"][decoder] = {"bands": bands, "aggregate": aggregate, "lead": lead}
        if entry["decoders"]:
            out.append(entry)
        else:
            notes.append(f"{lad['corpus']} / {lad['object_type'] or 'object type unrecorded'}: "
                         "no stereo scores in both builds")
    return {"ladders": out, "notes": notes}
