"""
 * FAAC Benchmark Suite - Codec Comparison & Leaderboard Orchestrator
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.
"""

import os
import queue
import re
import sys
import json
import time
import argparse
import atexit
import fnmatch
import subprocess
import shutil
import tempfile
import wave
import concurrent.futures
from collections import Counter, defaultdict
from utils import (default_worker_count, get_scenario_sort_key, names_xhe, safe_run, corpus_dir,
                   select_corpus_clips, scenario_channels, scenario_rate,
                   get_audio_es_bytes, measure_peak_ram, wav_conv,
                   decode_validate_for, wav_conv_for, scoring_decoder, get_fdkdec_path,
                   ffmpeg_probe, expand_scenario_list,
                   get_cached_ref_wav, input_signature, WorkerPool,
                   start_orphan_watchdog)
import os
if sys.platform == "darwin":
    os.environ["NUMBA_THREADING_LAYER"] = "workqueue"
else:
    os.environ.setdefault("NUMBA_THREADING_LAYER", "omp")
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
os.environ["NUMEXPR_NUM_THREADS"] = "1"

# Bitstreams whose reference decodes are on disk together, about 3 MB each.
DECODER_BATCH = 1000


def init_worker():
    """Initializes worker process with single-threaded constraints and CPU core affinity pinning."""
    start_orphan_watchdog()
    # Set explicitly in the initializer (not just relied on via fork
    # inheriting the parent's already-mutated os.environ) so a pool worker
    # is single-threaded regardless of process start method, and every BLAS
    # call a worker makes -- or any subprocess it launches with env=None --
    # picks these up rather than oversubscribing the CPU count with 16
    # workers each spawning their own thread pool.
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
    os.environ["NUMEXPR_NUM_THREADS"] = "1"
    if hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
        try:
            pid = os.getpid()
            cpus = list(os.sched_getaffinity(0))
            if cpus:
                target_cpu = cpus[pid % len(cpus)]
                os.sched_setaffinity(0, {target_cpu})
        except Exception:
            pass

import soundfile as sf
import phase2_mos
import phase3_stereo
import transient
from config import SCENARIOS, CORPORA, FAMILY_ORDER, GATE_CLIPS, GATE_FALLBACK_N

# Re-export everything from codec_bench package for 100% backward compatibility
from codec_bench.score_cache import ScoreCache
from codec_bench import (
    PROFILE_LABELS, profile_label, encoder_row_key, decoder_row_key, row_key,
    Encoder, FAACEncoder, FFmpegEncoder,
    FDKAACEncoder, AACEncEncoder, FalabaacEncoder, AFConvertEncoder,
    OpusEncoder, LameEncoder, probe_faac_version, probe_encoder_capability,
    detect_encoders, Decoder, FAADDecoder, FFmpegDecoder, AFConvertDecoder,
    detect_decoders, process_decoder_task, time_decoder_serial, process_decoder_robustness_task,
    CLIP_PEER_BUG_GAP, cell_peer_gap, generate_leaderboard, generate_decoder_leaderboard,
    generate_decoder_report, get_conformance_ref_wav, SCORING_DECODER_IDS, SCORING_DECODER_NAMES, CONFORMANCE_SNR_FLOOR_DB
)
from codec_bench.decoders import decoder_timing_protocol, SPEED_TARGET_SEC
from muxer_bench import run_muxer_bench
from gate_check import evaluate_gate

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

if SCRIPT_DIR not in sys.path:
    sys.path.append(SCRIPT_DIR)
scripts_dir = os.path.join(SCRIPT_DIR, "scripts")
if scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)


def filter_encoders(encoders, patterns_arg):
    """Filter detected encoders by comma-separated fnmatch globs on tool_id:profile or row_key."""
    if not patterns_arg:
        return encoders
    patterns = [p.strip() for p in patterns_arg.split(",") if p.strip()]
    if not patterns:
        return encoders
    kept = []
    for enc in encoders:
        tp = f"{enc.tool_id}:{enc.profile}"
        rk = encoder_row_key(enc)
        if any(fnmatch.fnmatch(tp, pat) or fnmatch.fnmatch(rk, pat) for pat in patterns):
            kept.append(enc)
    return kept


def gate_filter(name, filtered_samples):
    """Filters dataset samples for --gate mode."""
    gate_list = GATE_CLIPS.get(name)
    if gate_list:
        gate_set = set(gate_list)
        selected = [f for f in filtered_samples if f in gate_set]
        if selected:
            return selected
    return filtered_samples[:GATE_FALLBACK_N]


def get_audio_info(path):
    """Probes sample rate and channel count of a WAV file."""
    try:
        with wave.open(path, "rb") as w:
            return w.getframerate(), w.getnchannels()
    except Exception:
        return 44100, 2


def _pre_echo_error_fields(message):
    """Return an explicit failed measurement; an empty score list means no events."""
    return {
        "pre_echo_error": str(message),
        "pre_echo_metric_version": transient.PRE_ECHO_METRIC_VERSION,
        "post_onset_metric_version": transient.POST_ONSET_METRIC_VERSION,
    }


def _replace_pre_echo_fields(row, fields):
    if transient.has_current_pre_echo(row) and "pre_echo_error" in fields:
        return
    for key in ("pre_echo_db", "pre_echo_coverage", "pre_echo_metric_version",
                "pre_echo_lag_samples", "pre_echo_error",
                "post_onset_residual_db", "post_onset_metric_version"):
        row.pop(key, None)
    row.update(fields)


def _pre_echo_fields(ref_data, dec_data, sample_rate):
    try:
        values = transient.pre_echo_metrics(ref_data, dec_data, sample_rate)
        if not transient.has_current_post_onset(values):
            raise TypeError("pre_echo_metrics returned an incomplete or stale result")
        return values
    except Exception as exc:
        return _pre_echo_error_fields(exc)


def _resolve_existing_row_path(row, path_key, saved_jsons=(), output_dir=None):
    """Resolve only recorded paths or an exact, unambiguous legacy AAC name."""
    recorded = row.get(path_key)
    if path_key == "aac_path" and not recorded:
        recorded = row.get("aac")
    if recorded:
        if os.path.isabs(recorded) and os.path.exists(recorded):
            return recorded
        bases = [os.path.dirname(os.path.abspath(p)) for p in saved_jsons if p]
        if output_dir:
            bases.append(output_dir)
        recorded_matches = set()
        for base in bases:
            candidate = os.path.join(base, recorded)
            if os.path.exists(candidate):
                recorded_matches.add(os.path.realpath(candidate))
        if len(recorded_matches) > 1:
            raise ValueError("ambiguous recorded audio path: " + ", ".join(sorted(recorded_matches)))
        if recorded_matches:
            return next(iter(recorded_matches))
        # A row that records an exact path must not silently bind to another
        # file whose name happens to match its inferred clip key.
        return None
    if path_key != "aac_path":
        return None

    key = row.get("row_key")
    if not key:
        return None
    scenario = row.get("scenario", "")
    filename = row.get("filename", "")
    clip_key = f"{key}_{scenario}_{filename}".replace(" ", "_")
    roots = [output_dir] if output_dir else []
    roots.extend(os.path.dirname(os.path.abspath(p)) for p in saved_jsons if p)
    suffixes = {"", "_base", "_cand"}
    matches = set()
    for root in roots:
        if not root:
            continue
        for suffix in suffixes:
            for ext in (".m4a", ".mp4", ".aac", ".opus", ".mp3"):
                candidate = os.path.join(root, f"{clip_key}{suffix}{ext}")
                if os.path.isfile(candidate):
                    matches.add(os.path.realpath(candidate))
    if len(matches) > 1:
        raise ValueError("ambiguous exact AAC candidates: " + ", ".join(sorted(matches)))
    if matches:
        return next(iter(matches))
    return None


def _resolve_existing_reference(row, external_data_dir, saved_jsons=()):
    recorded = row.get("ref_path")
    if recorded:
        if os.path.isabs(recorded) and os.path.exists(recorded):
            return recorded
        recorded_matches = set()
        for result_path in saved_jsons:
            candidate = os.path.join(os.path.dirname(os.path.abspath(result_path)), recorded)
            if os.path.exists(candidate):
                recorded_matches.add(os.path.realpath(candidate))
        if len(recorded_matches) > 1:
            raise ValueError("ambiguous recorded reference path: "
                             + ", ".join(sorted(recorded_matches)))
        if recorded_matches:
            return next(iter(recorded_matches))
        # Do not silently replace a missing recorded source with a different
        # corpus file that happens to have the same basename.
        return None
    cfg = SCENARIOS.get(row.get("scenario"), {})
    filename = row.get("filename")
    if cfg and filename:
        candidate = os.path.join(corpus_dir(cfg, external_data_dir), filename)
        if os.path.exists(candidate):
            return candidate
    return None


def refresh_pre_echo_results(rows, external_data_dir, saved_jsons=(), output_dir=None,
                             skip_transient=False):
    """Backfill only the new metric from existing bitstreams and source WAVs.

    This path never encodes, scores MOS, or recomputes stereo/centroid values.
    Returns the number of rows updated.
    """
    if skip_transient:
        return 0
    updated = 0
    for row in rows:
        if row.get("decode_valid") is False:
            _replace_pre_echo_fields(
                row, _pre_echo_error_fields("cannot backfill a row whose stream failed decode validation"))
            updated += 1
            continue
        if transient.has_current_post_onset(row):
            continue
        try:
            aac_path = _resolve_existing_row_path(row, "aac_path", saved_jsons, output_dir)
            ref_path = _resolve_existing_reference(row, external_data_dir, saved_jsons)
        except Exception as exc:
            _replace_pre_echo_fields(row, _pre_echo_error_fields(exc))
            updated += 1
            continue
        if not aac_path or not ref_path:
            missing = []
            if not aac_path:
                missing.append("existing AAC path unavailable")
            if not ref_path:
                missing.append("existing reference WAV unavailable")
            _replace_pre_echo_fields(row, _pre_echo_error_fields("; ".join(missing)))
            updated += 1
            continue
        try:
            expected_sig = row.get("input_sig")
            if expected_sig is not None and input_signature(ref_path) != expected_sig:
                raise ValueError("recorded reference WAV no longer matches input_sig")
            sample_rate, channels = get_audio_info(ref_path)
            with tempfile.TemporaryDirectory(prefix="pre-echo-backfill-") as td:
                ref_wav = os.path.join(td, "reference.wav")
                dec_wav = os.path.join(td, "decoded.wav")
                if not wav_conv(ref_path, ref_wav, rate=sample_rate, channels=channels):
                    raise RuntimeError("reference WAV conversion failed")
                if not wav_conv_for(row.get("profile"), aac_path, dec_wav, rate=sample_rate, channels=channels):
                    raise RuntimeError("AAC decode/conversion failed")
                r_data, r_sr = sf.read(ref_wav, dtype="float32", always_2d=True)
                d_data, d_sr = sf.read(dec_wav, dtype="float32", always_2d=True)
                if r_sr != d_sr or r_sr != sample_rate:
                    raise ValueError(f"pre-echo input rate mismatch: {r_sr} vs {d_sr}, expected {sample_rate}")
                if r_data.shape[1] != d_data.shape[1]:
                    raise ValueError(f"pre-echo channel mismatch: {r_data.shape[1]} vs {d_data.shape[1]}")
                _replace_pre_echo_fields(row, _pre_echo_fields(r_data, d_data, r_sr))
        except Exception as exc:
            _replace_pre_echo_fields(row, _pre_echo_error_fields(exc))
        updated += 1
    return updated


def process_encoder_task(encoder, scenario_name, cfg, sample, data_dir, output_dir, skip_mos=False, skip_stereo=False, skip_transient=False, ref_cache_dir=None,
                         score_cache=None):
    """Executes single encoder task in worker thread with colocated metric evaluation."""
    input_path = os.path.join(data_dir, sample)
    sample_rate, channels = get_audio_info(input_path)
    bitrate_kbps = cfg["bitrate"]

    supported, reason = encoder.supports_scenario(bitrate_kbps, channels, sample_rate)
    if not supported:
        return None

    output_filename = f"{encoder_row_key(encoder)}_{scenario_name}_{sample}{encoder.file_ext}".replace(" ", "_")
    output_path = os.path.join(output_dir, output_filename)

    cmd = encoder.get_encode_cmd(input_path, output_path, bitrate_kbps, channels, sample_rate)

    try:
        # exhale refuses to overwrite, and a leftover file could be scored
        # in place of a failed encode.
        if os.path.exists(output_path):
            os.remove(output_path)
        res, duration, peak_ram_kb = measure_peak_ram(cmd, env=encoder.get_run_env() or None)

        if res.returncode != 0:
            stderr_text = res.stderr.decode(errors="replace") if isinstance(res.stderr, bytes) else (res.stderr or "")
            stderr_clean = stderr_text.strip()
            if stderr_clean:
                stderr_tail = next((l for l in reversed(stderr_clean.splitlines()) if l.strip()), "")
                detail = f"exit code {res.returncode}: {stderr_tail}"
            elif res.returncode < 0:
                detail = f"Process terminated by signal {-res.returncode}"
            else:
                detail = f"exit code {res.returncode}"

            return {
                "tool": encoder.name,
                "row_key": encoder_row_key(encoder),
                "scenario": scenario_name,
                "filename": sample,
                "profile": encoder.profile,
                "duration": 0,
                "audio_duration": None,
                "peak_ram_kb": None,
                "size": 0,
                "actual_bitrate": None,
                "target_bitrate": bitrate_kbps,
                "decode_valid": False,
                "decode_error": f"Encoding failed: {detail}",
                "aac_path": None,
                "ref_path": input_path,
                **(_pre_echo_error_fields("encoding failed before transient analysis")
                   if not skip_transient else {})
            }

        # A variant that muxes its elementary stream through a second tool
        # (e.g. faam, to exercise a signalling form no encoder emits).
        mux_cmd = encoder.get_mux_cmd(output_path)
        if mux_cmd:
            es_path = output_path + ".es"
            res = subprocess.run(mux_cmd, capture_output=True)
            if os.path.exists(es_path):
                os.remove(es_path)
            if res.returncode != 0 or not os.path.exists(output_path):
                return {
                    "tool": encoder.name, "row_key": encoder_row_key(encoder),
                    "scenario": scenario_name, "filename": sample, "profile": encoder.profile,
                    "duration": 0, "audio_duration": None, "peak_ram_kb": None, "size": 0,
                    "actual_bitrate": None, "target_bitrate": bitrate_kbps, "decode_valid": False,
                    "decode_error": f"Muxing failed: exit code {res.returncode}",
                    "aac_path": None, "ref_path": input_path,
                    **(_pre_echo_error_fields("muxing failed before transient analysis")
                       if not skip_transient else {}),
                }

        audio_duration = ffmpeg_probe(input_path)
        mos_val = None
        ic_err_val = None
        centroid_deltas = None
        cached = None
        provenance = {}
        pre_echo_fields = (_pre_echo_error_fields("decode or reference unavailable")
                           if not skip_transient else {})

        with tempfile.TemporaryDirectory() as td:
            decoded_wav = os.path.join(td, "decoded.wav")
            # Decode once, natively: the score cache looks the audio up, and the
            # scenario-rate copy used for MOS/stereo/transient below is a cheap
            # WAV->WAV resample of it. Not kept for the decoder phase, as the
            # decodes of a full run take more than 100 GB.
            native_ref_wav = (get_conformance_ref_wav(output_path, td, encoder.profile)
                              if ref_cache_dir else None)
            if native_ref_wav:
                decode_ok = wav_conv(native_ref_wav, decoded_wav, rate=sample_rate, channels=channels)
            else:
                decode_ok = wav_conv_for(encoder.profile, output_path, decoded_wav, rate=sample_rate, channels=channels)
            if decode_ok:
                valid, decode_err = decode_validate_for(encoder.profile, output_path)

                score_key = None
                if valid and score_cache and native_ref_wav:
                    score_key = score_cache.key(
                        "encoder", input_path, native_ref_wav, rate=sample_rate, channels=channels,
                        mode=cfg.get("mode", "audio"), scorer_rate=cfg.get("rate"),
                        skip=[skip_mos, skip_stereo, skip_transient])
                    cached = score_cache.get(score_key)
                if cached:
                    mos_val, ic_err_val = cached.pop("mos"), cached.pop("ic_err")
                    centroid_deltas = cached.pop("attack_centroid_ms")
                    provenance = {k: cached.pop(k) for k in ("scored_by_commit", "score_reused")}
                    pre_echo_fields = cached
                elif valid:
                    ref_wav = get_cached_ref_wav(ref_cache_dir or td, input_path, sample_rate, channels) if ref_cache_dir else None
                    if not ref_wav:
                        ref_wav = os.path.join(td, "ref_conv.wav")
                        if not wav_conv(input_path, ref_wav, rate=sample_rate, channels=channels):
                            ref_wav = None

                    if ref_wav and os.path.exists(ref_wav):
                        if not skip_mos:
                            mos_val, _backend = phase2_mos.score_wav_pair(ref_wav, decoded_wav, mode_str=cfg.get("mode", "audio"), sample_rate=cfg.get("rate"))

                        if not skip_stereo:
                            ic_err_val = phase3_stereo.coherence_error(ref_wav, decoded_wav)

                        if not skip_transient:
                            try:
                                r_data, r_sr = sf.read(ref_wav, dtype="float32", always_2d=True)
                                c_data, c_sr = sf.read(decoded_wav, dtype="float32", always_2d=True)
                                centroid_deltas = transient.attack_centroid_deltas(r_data.mean(axis=1), c_data.mean(axis=1), r_sr)
                            except Exception:
                                pass
                            try:
                                if r_sr != c_sr:
                                    raise ValueError(f"reference/decode sample-rate mismatch: {r_sr} vs {c_sr}")
                                if r_data.shape[1] != c_data.shape[1]:
                                    raise ValueError(f"reference/decode channel mismatch: {r_data.shape[1]} vs {c_data.shape[1]}")
                                pre_echo_fields = _pre_echo_fields(r_data, c_data, r_sr)
                            except Exception as exc:
                                pre_echo_fields = _pre_echo_error_fields(exc)

                    # A score that failed is tried again by the next run.
                    if score_key and ((skip_mos or mos_val is not None)
                                      and (skip_stereo or channels < 2 or ic_err_val is not None)
                                      and "pre_echo_error" not in pre_echo_fields):
                        kept = score_cache.put(score_key, {"mos": mos_val, "ic_err": ic_err_val,
                                                           "attack_centroid_ms": centroid_deltas, **pre_echo_fields})
                        provenance = {k: kept[k] for k in ("scored_by_commit", "score_reused")}
            else:
                valid, decode_err = False, "Decode failed (wav_conv)"

        es_bytes = get_audio_es_bytes(output_path) if valid else None
        actual_br = None
        if es_bytes and audio_duration and audio_duration > 0:
            actual_br = (es_bytes * 8.0 / audio_duration) / 1000.0

        return {
            "tool": encoder.name,
            "row_key": encoder_row_key(encoder),
            "scenario": scenario_name,
            "filename": sample,
            "profile": encoder.profile,
            "duration": duration,
            "audio_duration": audio_duration,
            "peak_ram_kb": peak_ram_kb,
            "size": os.path.getsize(output_path) if os.path.exists(output_path) else 0,
            "actual_bitrate": actual_br,
            "target_bitrate": bitrate_kbps,
            "decode_valid": valid,
            "decode_error": decode_err,
            "mos": mos_val,
            "ic_err": ic_err_val,
            "attack_centroid_ms": centroid_deltas,
            **pre_echo_fields,
            **provenance,
            "aac_path": output_path if valid else None,
            "ref_path": input_path,
            "input_sig": input_signature(input_path),
            "decoder_name": SCORING_DECODER_NAMES[scoring_decoder(encoder.profile)],
            "decoder_id": SCORING_DECODER_IDS[scoring_decoder(encoder.profile)],
            "scoring_decoder": scoring_decoder(encoder.profile),
        }

    except BaseException as e:
        detail = str(e)
        if isinstance(e, subprocess.CalledProcessError):
            stderr_text = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
            stderr_tail = next((l for l in reversed(stderr_text.splitlines()) if l.strip()), "")
            if stderr_tail:
                detail = f"exit code {e.returncode}: {stderr_tail}"
        return {
            "tool": encoder.name,
            "row_key": encoder_row_key(encoder),
            "scenario": scenario_name,
            "filename": sample,
            "profile": encoder.profile,
            "duration": 0,
            "audio_duration": None,
            "peak_ram_kb": None,
            "size": 0,
            "actual_bitrate": None,
            "target_bitrate": bitrate_kbps,
            "decode_valid": False,
            "decode_error": f"Encoding failed: {detail}",
            "aac_path": None,
            "ref_path": input_path,
            **(_pre_echo_error_fields("encoding or decode failed before transient analysis")
               if not skip_transient else {})
        }


def remove_abandoned_conformance_dirs(output_dir):
    """A run that is killed cannot remove its own, which holds gigabytes."""
    if os.name == "nt":
        return  # os.kill(pid, 0) would end the process there
    for name in os.listdir(output_dir):
        m = re.fullmatch(r"conformance_(\d+)_.*", name)
        if not m:
            continue
        try:
            os.kill(int(m.group(1)), 0)
        except ProcessLookupError:
            shutil.rmtree(os.path.join(output_dir, name), ignore_errors=True)
        except OSError:
            pass  # another user's process: alive


def decoder_batches(bitstreams, decoders, conformance_dir, size=DECODER_BATCH):
    """Yields (bitstreams, decoder). Every decoder takes a batch before the next one
    starts, so that the reference decodes they share can be deleted in between."""
    for start in range(0, len(bitstreams), size):
        for decoder in decoders:
            yield bitstreams[start:start + size], decoder
        for name in os.listdir(conformance_dir):
            # Not "._x.wav", which macOS keeps on exFAT and removes with x.wav.
            if name.endswith(".wav") and not name.startswith("."):
                os.remove(os.path.join(conformance_dir, name))


def supported_decoder_rows(rows, decoders):
    """Saved rows without the profiles their decoder does not support."""
    by_name = {d.name: d for d in decoders}
    return [r for r in rows if r.get("tool") not in by_name
            or by_name[r["tool"]].supports_profile(r.get("profile", "lc"))]


def rows_in_report(rows, encoder_results):
    """Decoder rows of the encodes in the report. Saved results may hold more,
    and a file that only some decoders were given would count against the rest."""
    if not encoder_results:
        return rows
    encodes = {(r.get("row_key"), r.get("scenario"), r.get("filename")) for r in encoder_results}
    return [r for r in rows if (r.get("encoder_row_key"), r.get("scenario"), r.get("filename")) in encodes]


def print_reuse(kind, rows):
    reused = sum(1 for r in rows if r.get("score_reused"))
    scored = sum(1 for r in rows if r.get("score_reused") is False)
    if reused or scored:
        print(f"==> {kind.capitalize()} scores: {reused} reused for unchanged audio, {scored} computed")


def auto_detect_saved_json_files(explicit_results_json):
    """Auto-detects saved JSON result files in the current working directory and results/."""
    json_paths = []
    seen = set()

    def add(path):
        # Compare real paths: "x.json" and "./x.json" are the same file, and
        # loading it twice doubles every row (and then writes that back).
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            json_paths.append(path)

    if explicit_results_json and os.path.exists(explicit_results_json):
        add(explicit_results_json)

    search_dirs = [".", "results"]
    for d in search_dirs:
        if os.path.isdir(d):
            for fname in os.listdir(d):
                if fname.endswith(".json") and not fname.endswith(".decoders.json"):
                    full_p = os.path.join(d, fname)
                    add(full_p)
    return json_paths


def saved_result_paths(args, run_encoders=True):
    if args.saved_jsons:
        return args.saved_jsons
    # Without encoders to run, the bitstreams of an earlier run are the input.
    if not run_encoders:
        return auto_detect_saved_json_files(args.results_json)
    return []


def supported_encoder_scenarios(encoders, scenario_list):
    """Probe Apple against the exact scenario format once, before scheduling clips."""
    eligible = {}
    probe_cache = {}
    for name in scenario_list:
        cfg = SCENARIOS[name]
        bitrate = cfg["bitrate"]
        channels = scenario_channels(cfg)
        rate = scenario_rate(cfg)
        eligible[name] = []
        for encoder in encoders:
            supported, _ = encoder.supports_scenario(bitrate, channels, rate)
            if not supported:
                continue
            if isinstance(encoder, AFConvertEncoder):
                key = (encoder.binary_path, encoder.profile, bitrate, channels, rate)
                if key not in probe_cache:
                    probe_cache[key] = probe_encoder_capability(encoder, bitrate, channels, rate)
                if not probe_cache[key]:
                    print(f"  Apple AAC {profile_label(encoder.profile)} unsupported: {name} "
                          f"({bitrate} kbps, {channels} ch, {rate} Hz)")
                    continue
            eligible[name].append(encoder)
    return eligible


def reusable_encoder_results(results, encoders, scenario_list, eligible, require_mos=False):
    """Old failures must be retried, unsupported combinations must not reappear, and
    xHE-AAC scores of different decoders must not mix."""
    active_keys = {encoder_row_key(e) for e in encoders}
    legacy_keys = defaultdict(list)
    for encoder in encoders:
        legacy_keys[(encoder.name, encoder.profile)].append(encoder_row_key(encoder))
    allowed = {(encoder_row_key(e), name) for name in scenario_list for e in eligible[name]}
    reusable = []
    for row in results:
        if row.get("scenario") not in scenario_list or row.get("decode_valid") is not True:
            continue
        if row.get("profile") == "usac" and row.get("scoring_decoder") != scoring_decoder("usac"):
            continue
        if require_mos and row.get("mos") is None:
            continue
        key = row.get("row_key")
        if not key:
            matches = legacy_keys[(row.get("tool"), row.get("profile"))]
            if len(matches) != 1:
                continue
            key = matches[0]
        if key not in active_keys or (key, row["scenario"]) not in allowed:
            continue
        reusable.append({**row, "row_key": key})
    return reusable


def check_speech_metric(scenario_list, external_data_dir):
    speech_names = [name for name in scenario_list if SCENARIOS[name]["mode"] == "speech"]
    if not speech_names:
        return
    failures = []
    script = ("import sys, phase2_mos; "
              "mos, _ = phase2_mos.score_wav_pair(sys.argv[1], sys.argv[1], mode_str='speech'); "
              "sys.exit(0 if mos is not None else 1)")
    for name in speech_names:
        directory = corpus_dir(SCENARIOS[name], external_data_dir)
        if not os.path.isdir(directory):
            failures.append(f"{name}: corpus directory missing: {directory}")
            continue
        sample = next((os.path.join(directory, filename) for filename in sorted(os.listdir(directory))
                       if filename.endswith(".wav")), None)
        if not sample:
            failures.append(f"{name}: no speech WAV found in {directory}")
            continue
        try:
            proc = subprocess.run([sys.executable, "-c", script, sample],
                                  capture_output=True, text=True, timeout=60)
            if proc.returncode:
                detail = (proc.stdout + proc.stderr).strip()
                failures.append(f"{name}: {detail or f'exit code {proc.returncode}'}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            failures.append(f"{name}: {exc}")
    if failures:
        raise RuntimeError("ViSQOL speech preflight failed: " + "; ".join(failures))


def replaced_clip_names():
    """Older clips a lossless copy supersedes (duplicate_clips.json): they are no
    longer in the corpus, so saved rows under those names must not be scored."""
    try:
        with open(os.path.join(SCRIPT_DIR, "duplicate_clips.json")) as f:
            dupes = json.load(f)["duplicates"]
    except (OSError, ValueError, KeyError):
        return set()
    return {d["matches"] for d in dupes.values() if d.get("action") == "replace"}


def drop_stale_input_rows(rows, external_data_dir, replaced=None):
    """Drop saved encoder rows whose input clip changed or was superseded.

    Returns (rows to keep, {(scenario, filename)} found stale). Rows under a
    superseded clip's name are always dropped (the recording is scored under
    its new name). Other rows carry an input_sig and are dropped when the clip
    on disk no longer matches; rows saved before it existed can't be verified
    and are kept. A clip that is no longer on disk can't be checked either, so
    its rows are kept."""
    replaced = replaced_clip_names() if replaced is None else replaced
    sigs, kept, stale = {}, [], set()
    for row in rows:
        if row.get("filename") in replaced:
            stale.add((row.get("scenario"), row.get("filename")))
            continue
        want = row.get("input_sig")
        if want is None:
            kept.append(row)
            continue
        cfg = SCENARIOS.get(row.get("scenario"))
        path = os.path.join(corpus_dir(cfg, external_data_dir), row["filename"]) if cfg else None
        if path not in sigs:
            sigs[path] = input_signature(path) if path and os.path.exists(path) else None
        if sigs[path] is None or sigs[path] == want:
            kept.append(row)
        else:
            stale.add((row.get("scenario"), row.get("filename")))
    return kept, stale


def drop_stale_clip_rows(rows, stale_clips, replaced=None):
    """Drop decoder/robustness rows (which carry no signature) for stale clips."""
    replaced = replaced_clip_names() if replaced is None else replaced
    return [r for r in rows
            if (r.get("scenario"), r.get("filename")) not in stale_clips
            and r.get("filename") not in replaced]


def save_decoder_results(results_json, decoder_results, robustness_results):
    """Atomically write the sibling decoders file (temp + rename, so a crash
    mid-dump can't truncate the previous good copy)."""
    path = f"{results_json}.decoders.json"
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump({"decoder_results": decoder_results,
                   "decoder_robustness_results": robustness_results}, f, indent=2)
    os.replace(tmp, path)
    return path


def migrate_row(row):
    """Older results filed an exhale found on PATH under "standard", with Opus and MP3,
    and named FFmpeg as the decoder of xHE-AAC rows that another one had scored."""
    row = dict(row)
    if row.get("profile") == "standard" and "exhale" in f"{row.get('tool')} {row.get('row_key')}".lower():
        row["profile"] = "usac"
        if row.get("row_key"):
            row["row_key"] = row["row_key"].removesuffix("_standard") + "_usac"
    if not row.get("profile") and names_xhe(row.get("object_type")):
        row["profile"] = "usac"
    scored_by = row.get("scoring_decoder")
    if row.get("profile") == "usac" and scored_by:
        row["decoder_id"] = SCORING_DECODER_IDS.get(scored_by, scored_by)
        row["decoder_name"] = SCORING_DECODER_NAMES.get(scored_by, scored_by)
    return row


def load_all_saved_results(json_paths):
    """Loads and aggregates encoder, decoder, and robustness results from JSON files."""
    loaded_encoders = []
    loaded_decoders = []
    loaded_robustness = []

    for jp in json_paths:
        try:
            with open(jp, "r") as f:
                data = json.load(f)
                if isinstance(data, list):
                    loaded_encoders.extend(data)
                elif isinstance(data, dict):
                    if "matrix" in data and isinstance(data["matrix"], dict):
                        enc_name = data.get("encoder_name") or data.get("name")
                        dec_id = data.get("decoder_id") or "ffmpeg_aac"
                        dec_name = data.get("decoder_name") or "FFmpeg AAC"
                        for k, v in data["matrix"].items():
                            if isinstance(v, dict):
                                item = dict(v)
                                if not item.get("tool") and enc_name:
                                    item["tool"] = enc_name
                                if not item.get("decoder_id"):
                                    item["decoder_id"] = dec_id
                                if not item.get("decoder_name"):
                                    item["decoder_name"] = dec_name
                                # Re-construct aac_path if missing or relative
                                if not item.get("aac_path") and item.get("aac"):
                                    cand = os.path.join(SCRIPT_DIR, "output", item["aac"])
                                    if os.path.exists(cand):
                                        item["aac_path"] = cand
                                loaded_encoders.append(item)
                    elif "encoder_results" in data and isinstance(data["encoder_results"], list):
                        loaded_encoders.extend(data["encoder_results"])

                    if "decoder_results" in data and isinstance(data["decoder_results"], list):
                        loaded_decoders.extend(data["decoder_results"])
                    if "decoder_robustness_results" in data and isinstance(data["decoder_robustness_results"], list):
                        loaded_robustness.extend(data["decoder_robustness_results"])

            dec_jp = f"{jp}.decoders.json"
            if os.path.exists(dec_jp):
                with open(dec_jp, "r") as f:
                    dec_data = json.load(f)
                    if isinstance(dec_data, dict):
                        loaded_decoders.extend(dec_data.get("decoder_results", []))
                        loaded_robustness.extend(dec_data.get("decoder_robustness_results", []))
        except Exception:
            pass

    return [migrate_row(r) for r in loaded_encoders], loaded_decoders, loaded_robustness


def main():
    parser = argparse.ArgumentParser(description="FAAC Benchmark Suite - Codec Comparison & Leaderboard Generator")
    parser.add_argument("saved_jsons", nargs="*", help="Optional positional path(s) to saved benchmark result JSON file(s)")
    parser.add_argument("--mode", choices=["encoder", "decoder", "both"], default="both", help="Benchmarking mode: encoder, decoder, or both (default: both)")
    parser.add_argument("--faac-bin", help="Path to faac binary (supports comma-separated list or multiple flags)")
    parser.add_argument("--faac-lib", help="Path to libfaac.so library override")
    parser.add_argument("--faac-bin-version", help="Explicit version string for faac binary")
    parser.add_argument("--fdkaac-bin", action="append", help="Path to fdkaac binary")
    parser.add_argument("--aac-enc-bin", action="append", help="Path to aac-enc binary")
    parser.add_argument("--falabaac-bin", action="append", help="Path to falabaac binary")
    parser.add_argument("--faad-bin", action="append", help="Path to faad binary")
    parser.add_argument("--faad-lib", action="append", help="Path to libfaad library override")
    parser.add_argument("--faad-bin-version", action="append", help="Explicit version string for faad binary")
    parser.add_argument("--xaac-enc-bin", action="append", help="Path to xaacenc (Ittiam libxaac) encoder binary")
    parser.add_argument("--helix-bin", action="append", help="Path to Helix AAC decoder binary")
    parser.add_argument("--fdkdec-bin", action="append", help="Path to fdkdec (libfdk-aac) decoder binary")
    parser.add_argument("--xaac-dec-bin", action="append", help="Path to xaacdec (Ittiam libxaac) decoder binary")
    parser.add_argument("--ffmpeg-bin", help="Path to ffmpeg binary")
    parser.add_argument("--afconvert-bin", help="Path to afconvert binary (macOS)")
    parser.add_argument("--opusenc-bin", help="Path to opusenc binary")
    parser.add_argument("--lame-bin", help="Path to lame binary")
    parser.add_argument("--exhale-bin", "--xhe-bin", help="Path to exhale (xHE-AAC) binary (default: the one on PATH)")
    parser.add_argument("--fdkenc-bin", help="Path to fdkenc (Fraunhofer FDK) encoder binary (default: bin/fdkenc, used instead of fdkaac)")
    parser.add_argument("--include-other-codecs", action="store_true", help="Include non-AAC encoders (Opus, LAME MP3)")
    parser.add_argument("--encoders", help="Comma-separated fnmatch globs matched against tool_id:profile or row_key")
    parser.add_argument("--include-pns-off", "--pns-off", action="store_true", help="Include PNS-off encoder variations")
    parser.add_argument("--include-adts", "--adts-variations", action="store_true", help="Include ADTS container encoder variations")
    parser.add_argument("--include-faam-variations", action="store_true", help="Include faam SBR/PS signaling encoder variations")
    parser.add_argument("--include-encoder-variations", action="store_true", help="Include all non-standard encoder variations (PNS-off, ADTS, faam signaling)")
    parser.add_argument("--output", "-o", default="leaderboard.md", help="Output Markdown report path (default: leaderboard.md)")
    parser.add_argument("--results-json", default="comparison_results.json", help="Path to save raw benchmark results JSON")
    parser.add_argument("--scenarios", help="Comma-separated list of scenarios to run")
    parser.add_argument("--gate", action="store_true", help="Use fast fixed gate clip subset")
    parser.add_argument("--coverage", type=int, default=100, help="Percentage of dataset to cover (1-100)")
    parser.add_argument("--skip-mos", action="store_true", help="Skip perceptual MOS calculation")
    parser.add_argument("--skip-stereo", action="store_true", help="Skip inter-channel coherence calculation")
    parser.add_argument("--skip-transient", action="store_true", help="Skip attack-centroid and pre-echo transient measurements")
    parser.add_argument("--skip-graphs", action="store_true", help="Skip generating Mermaid xychart-beta plots")
    parser.add_argument("--no-score-cache", action="store_true",
                        help="Score everything again instead of reusing the scores of audio that did not change")
    parser.add_argument("--iterations", type=int, default=1,
                        help="Repeat each decode this many times (output discarded) for mean/std latency, xRT, MB/s (default: 1 = single timed decode only)")
    parser.add_argument("--speed-iterations", type=int, default=5,
                        help="Measured decodes per timing job after a separate warmup; leaderboard uses the median (0 = pooled single-run duration)")
    parser.add_argument("--speed-audio-seconds", type=float, default=SPEED_TARGET_SEC,
                        help="Minimum stream-copy timing workload duration in audio seconds (default: 60)")
    parser.add_argument("--speed-workers", type=int, default=0,
                        help="Concurrent decoder timing jobs (default: 0 = pinned cores, or on macOS the performance cores less one; 1 = serial)")
    parser.add_argument("--faam-bin", help="Path to faam binary, for --muxer-bench")
    parser.add_argument("--muxer-bench", action="store_true",
                        help="Benchmark faam vs ffmpeg -c:a copy vs MP4Box on the largest ADTS stream from this run")
    parser.add_argument("--decoder-report", help="Write a decoder/muxer Markdown report (see docs/) to this path")
    parser.add_argument("--keep-decodes", action="store_true",
                        help="Keep each decoder's decoded WAV on disk instead of deleting it once its metrics are computed")

    args = parser.parse_args()
    if args.speed_iterations < 0 or not (0 < args.speed_audio_seconds < float("inf")):
        parser.error("--speed-iterations must be nonnegative and --speed-audio-seconds finite and positive")
    if args.speed_workers < 0:
        parser.error("--speed-workers must be nonnegative")

    if args.gate:
        args.iterations = max(args.iterations, 3)

    run_encoders = args.mode in ("encoder", "both")
    run_decoders = args.mode in ("decoder", "both")

    external_data_dir = os.environ.get("EXTERNAL_DATA_DIR") or os.path.join(SCRIPT_DIR, "data", "external")
    output_dir = os.path.join(SCRIPT_DIR, "output")
    os.makedirs(output_dir, exist_ok=True)
    # The conformance references (one WAV per bitstream) are only reused
    # within a run, and a path-keyed copy outliving a re-encode would score the
    # new bitstream against the old decode, so they live in a run-scoped dir.
    remove_abandoned_conformance_dirs(output_dir)
    conformance_dir = tempfile.mkdtemp(prefix=f"conformance_{os.getpid()}_", dir=output_dir)
    atexit.register(shutil.rmtree, conformance_dir, ignore_errors=True)
    stale_clips = set()
    score_cache = ScoreCache(os.path.join(output_dir, "score_cache"), reuse=not args.no_score_cache)

    if args.scenarios:
        scenario_list = expand_scenario_list(args.scenarios)
    else:
        scenario_list = sorted((n for n, cfg in SCENARIOS.items() if not cfg.get("object_type")), key=get_scenario_sort_key)

    num_cpus = default_worker_count()
    encoder_results = []
    encoders = []
    candidate_jsons = saved_result_paths(args, run_encoders)

    if run_encoders and not args.skip_mos:
        check_speech_metric(scenario_list, external_data_dir)

    # Workers score xHE-AAC rows with it; resolved once, as it may have to be built.
    fdkdec = args.fdkdec_bin[0] if args.fdkdec_bin else get_fdkdec_path()
    if fdkdec:
        os.environ["FDKDEC_BIN"] = os.path.abspath(fdkdec)

    if run_encoders:
        encoders = detect_encoders(args)
        if getattr(args, "encoders", None):
            encoders = filter_encoders(encoders, args.encoders)
            print(f"Filtered encoders (--encoders {args.encoders}): {', '.join(f'{e.tool_id}:{e.profile}' for e in encoders) or '(none)'}")
        if not fdkdec and any(e.profile == "usac" for e in encoders):
            print("Skipping the xHE-AAC encoders: scoring them needs fdkdec (scripts/build_fdkdec.sh)")
            encoders = [e for e in encoders if e.profile != "usac"]
        # CBR wherever the encoder offers it, so "bitrate" means the same thing
        # across the field; set here so the capability probe and the real
        # encode build the same command. faac defaults to ABR and older builds
        # lack --cbr. (exhale has no rate control beyond its presets.)
        for e in encoders:
            if isinstance(e, FAACEncoder) and e.supports_cbr:
                e.default_rate_control = "cbr"
        if not encoders:
            print("No encoders detected!")
            if not run_decoders:
                sys.exit(1)
        else:
            print(f"Detected encoders ({len(encoders)} variants): {', '.join(f'{e.name} ({profile_label(e.profile)})' for e in encoders)}")

        eligible = supported_encoder_scenarios(encoders, scenario_list)

        # Auto-detect and merge saved runs
        loaded_enc, loaded_dec, loaded_rob = load_all_saved_results(candidate_jsons)
        if loaded_enc:
            print(f"==> Auto-detected and loaded {len(loaded_enc)} encoder entries from: {', '.join(candidate_jsons)}")
            encoder_results = reusable_encoder_results(loaded_enc, encoders, scenario_list, eligible,
                                                       require_mos=not args.skip_mos)
            n_reusable = len(encoder_results)
            encoder_results, stale_clips = drop_stale_input_rows(encoder_results, external_data_dir)
            if stale_clips:
                print(f"==> Dropping {n_reusable - len(encoder_results)} saved encoder entries for "
                      f"{len(stale_clips)} clip(s) changed or superseded since they were run.")

        # Identify missing encoder tasks using smart reuse (encoder_version, scenario, filename)
        existing_keys = {(r.get("row_key"), r.get("scenario"), r.get("filename"))
                         for r in encoder_results if r.get("decode_valid") is True}

        total_tasks = 0
        tasks = []
        for s_name in scenario_list:
            cfg = SCENARIOS[s_name]
            d_dir = corpus_dir(cfg, external_data_dir)
            if not os.path.exists(d_dir):
                continue

            corpus = CORPORA.get(cfg["corpus"])
            samples = sorted([f for f in os.listdir(d_dir) if f.endswith(".wav")])

            if args.coverage < 100 and not args.gate:
                max_clips = max(1, int(len(samples) * (args.coverage / 100.0)))
                samples = select_corpus_clips(samples, {"max_clips": max_clips, "strata": (corpus or {}).get("strata")})

            if args.gate:
                samples = gate_filter(s_name, samples)

            for sample in samples:
                for encoder in eligible[s_name]:
                    if (encoder_row_key(encoder), s_name, sample) not in existing_keys:
                        tasks.append((encoder, s_name, cfg, sample, d_dir))

        if tasks:
            total_tasks = len(tasks)
            print(f"\n>>> Running missing Encoder Scenarios across {total_tasks} tasks ({num_cpus} threads)...")

            ref_cache_dir = os.path.join(output_dir, "ref_cache")
            os.makedirs(ref_cache_dir, exist_ok=True)

            completed = 0
            with WorkerPool(max_workers=num_cpus, initializer=init_worker) as executor:
                futures = [executor.submit(process_encoder_task, enc, s_name, cfg, sample, d_dir, output_dir,
                                          args.skip_mos, args.skip_stereo, args.skip_transient, ref_cache_dir,
                                          score_cache)
                           for enc, s_name, cfg, sample, d_dir in tasks]

                for future in concurrent.futures.as_completed(futures):
                    res = future.result()
                    completed += 1
                    if res:
                        encoder_results.append(res)
                        status_mark = "OK" if res["decode_valid"] else "FAIL"
                        print(f"  [{completed}/{total_tasks}] {res['tool']} ({profile_label(res['profile'])}) | {res['scenario']} | {res['filename']} -> {status_mark}")

            print_reuse("encoder", encoder_results[-completed:])
            with open(args.results_json, "w") as f:
                json.dump(encoder_results, f, indent=2)
        elif encoders:
            print("==> All encoder tasks satisfied from cached JSON runs!")

        if not encoder_results and encoders:
            total_tasks = 0
            tasks = []
            for s_name in scenario_list:
                cfg = SCENARIOS[s_name]
                d_dir = corpus_dir(cfg, external_data_dir)
                if not os.path.exists(d_dir):
                    continue

                corpus = CORPORA.get(cfg["corpus"])
                samples = sorted([f for f in os.listdir(d_dir) if f.endswith(".wav")])

                if args.coverage < 100 and not args.gate:
                    max_clips = max(1, int(len(samples) * (args.coverage / 100.0)))
                    samples = select_corpus_clips(samples, {"max_clips": max_clips, "strata": (corpus or {}).get("strata")})

                if args.gate:
                    samples = gate_filter(s_name, samples)

                for sample in samples:
                    for encoder in eligible[s_name]:
                        tasks.append((encoder, s_name, cfg, sample, d_dir))

            total_tasks = len(tasks)
            print(f"\n>>> Running Encoder Scenarios across {total_tasks} tasks ({num_cpus} threads)...")

            ref_cache_dir = os.path.join(output_dir, "ref_cache")
            os.makedirs(ref_cache_dir, exist_ok=True)

            completed = 0
            with WorkerPool(max_workers=num_cpus, initializer=init_worker) as executor:
                futures = [executor.submit(process_encoder_task, enc, s_name, cfg, sample, d_dir, output_dir,
                                          args.skip_mos, args.skip_stereo, args.skip_transient, ref_cache_dir,
                                          score_cache)
                           for enc, s_name, cfg, sample, d_dir in tasks]

                for future in concurrent.futures.as_completed(futures):
                    res = future.result()
                    completed += 1
                    if res:
                        encoder_results.append(res)
                        status_mark = "OK" if res["decode_valid"] else "FAIL"
                        print(f"  [{completed}/{total_tasks}] {res['tool']} ({profile_label(res['profile'])}) | {res['scenario']} | {res['filename']} -> {status_mark}")

            with open(args.results_json, "w") as f:
                json.dump(encoder_results, f, indent=2)

    elif candidate_jsons:
        # Decoder-only/report runs may be pointed at explicit saved results.
        # Load their encoder rows so metric backfill can use only the recorded
        # AAC/reference paths; this does not schedule any encoding work.
        encoder_results, _, _ = load_all_saved_results(candidate_jsons)

    if not args.skip_transient and encoder_results:
        refreshed = refresh_pre_echo_results(
            encoder_results, external_data_dir, candidate_jsons, output_dir,
            skip_transient=args.skip_transient)
        if refreshed:
            # Persist upgrades even when the saved results left nothing to encode.
            with open(args.results_json, "w") as f:
                json.dump(encoder_results, f, indent=2)
            print(f"==> Added/refreshed pre-echo metric for {refreshed} saved rows.")

    # Decoder Benchmarking Phase
    decoder_results = []
    decoder_robustness_results = []
    decoders = []
    if run_decoders:
        if not encoder_results and os.path.exists(args.results_json):
            try:
                with open(args.results_json) as f:
                    encoder_results = json.load(f)
            except Exception:
                pass

        decoders = detect_decoders(args)
        if not decoders:
            print("No decoders detected!")
            if not run_encoders:
                sys.exit(1)
        else:
            print(f"Detected decoders: {', '.join(d.name for d in decoders)}")

        valid_encoder_bitstreams = [r for r in encoder_results if r.get("decode_valid") and r.get("aac_path") and os.path.exists(r["aac_path"])]
        if args.gate and valid_encoder_bitstreams:
            gate_filenames = set()
            for s_name in scenario_list:
                gate_filenames.update(GATE_CLIPS.get(s_name, []))
            if gate_filenames:
                valid_encoder_bitstreams = [r for r in valid_encoder_bitstreams if r.get("filename") in gate_filenames]
        ref_cache_dir = os.path.join(output_dir, "ref_cache")
        os.makedirs(ref_cache_dir, exist_ok=True)

        # Repeated timing and corruption of every bitrate/scenario of a clip
        # add nothing over one scenario per clip and encoder row, and they
        # dominate a full run; sample them. The gate is already one clip per
        # scenario, so it keeps its own robustness sampling below.
        sampled_ids = set()
        seen_sample = set()
        for item in sorted(valid_encoder_bitstreams, key=lambda r: r.get("scenario", "")):
            key = (item.get("filename"), item.get("row_key"))
            if key not in seen_sample:
                seen_sample.add(key)
                sampled_ids.add(id(item))

        # Load any existing decoder results
        _enc_res, loaded_dec, loaded_rob = load_all_saved_results(candidate_jsons)
        if loaded_dec:
            decoder_results.extend(supported_decoder_rows(drop_stale_clip_rows(loaded_dec, stale_clips), decoders))
        if loaded_rob:
            decoder_robustness_results.extend(supported_decoder_rows(drop_stale_clip_rows(loaded_rob, stale_clips), decoders))

        n_loaded = len(decoder_results)
        existing_dec_keys = {(r.get("tool"), r.get("encoder_row_key"), r.get("scenario"), r.get("filename")) for r in decoder_results if r.get("decode_valid") is not None}
        existing_rob_keys = {(r.get("tool"), r.get("encoder_row_key"), r.get("scenario"), r.get("filename")) for r in decoder_robustness_results if r.get("passed") is not None}

        if valid_encoder_bitstreams and decoders:
            total_dec_tasks = len(valid_encoder_bitstreams)
            print(f"\n>>> Running Decoder Benchmarks across {total_dec_tasks} bitstreams x {len(decoders)} decoders...")

            with WorkerPool(max_workers=num_cpus, initializer=init_worker) as executor:
                for batch, decoder in decoder_batches(valid_encoder_bitstreams, decoders, conformance_dir):
                    dec_tasks = []
                    for item in batch:
                        if not decoder.supports_profile(item.get("profile", "lc")):
                            continue
                        dec_key = (decoder.name, item.get("row_key"), item.get("scenario"), item.get("filename"))
                        if dec_key in existing_dec_keys:
                            continue

                        item_dec_id = item.get("decoder_id") or ""
                        item_dec_name = item.get("decoder_name") or ""
                        is_matching_dec = (
                            (decoder.tool_id and item_dec_id and decoder.tool_id.lower() == item_dec_id.lower()) or
                            (decoder.name and item_dec_name and decoder.name.lower() == item_dec_name.lower()) or
                            (decoder.tool_id in ("ffmpeg_aac", "ffmpeg") and not item_dec_id)
                        )

                        if is_matching_dec and item.get("mos") is not None:
                            reused_res = {
                                "tool": decoder.name,
                                "row_key": decoder_row_key(decoder),
                                "encoder_row_key": item["row_key"],
                                "scenario": item["scenario"],
                                "filename": item["filename"],
                                "profile": item.get("profile", "lc"),
                                "container": "ADTS" if item.get("aac_path", "").lower().endswith((".aac", ".adts")) else "M4A",
                                "duration": item.get("duration", 0),
                                "audio_duration": item.get("audio_duration"),
                                "decode_valid": item.get("decode_valid", True),
                                "decode_error": item.get("decode_error"),
                                "mos": item.get("mos"),
                                "mos_source": "inherited",
                                "snr_db": float("inf"),
                                "conformance_snr_db": "ref",
                                "alignment_delay_ms": 0.0,
                                "gapless_offset_samples": 0,
                                "gapless_length_delta": 0,
                                "peak_ram_kb": item.get("peak_ram_kb"),
                                "decoded_wav": None,
                                "dec_channels": None,
                                "mono_downmix": False
                            }
                            decoder_results.append(reused_res)
                            existing_dec_keys.add(dec_key)
                        else:
                            dec_tasks.append(item)

                    if dec_tasks:
                        print(f"  Decoding with {decoder.name} ({len(dec_tasks)} pending bitstreams)...")
                        completed_dec = 0
                        futures = [executor.submit(process_decoder_task, decoder, item, output_dir, args.skip_mos, ref_cache_dir,
                                                   args.iterations if (args.gate or id(item) in sampled_ids) else 1, args.keep_decodes,
                                                   conformance_dir, score_cache)
                                   for item in dec_tasks]
                        for future in concurrent.futures.as_completed(futures):
                            res = future.result()
                            completed_dec += 1
                            if res:
                                decoder_results.append(res)
                                status_mark = "Timeout" if res.get("timeout") else ("OK" if res["decode_valid"] else "Failed")
                                mos_tag = {"inherited": " inh", "scored": ""}.get(res.get("mos_source"), "")
                                mos_str = f", MOS: {res['mos']:.2f}{mos_tag}" if res.get("mos") is not None else ""
                                snr_str = f", SNR: {res['snr_db']:.1f} dB" if res.get("snr_db") is not None else ""
                                ch_tag = " (1ch)" if res.get("mono_downmix") else ""
                                prof_str = profile_label(res.get('profile', 'lc'))
                                print(f"    [{completed_dec}/{len(dec_tasks)}] {decoder.name} ({prof_str}) | {res['scenario']} | {res['filename']} -> {status_mark}{ch_tag}{mos_str}{snr_str}")
                    else:
                        print(f"  Decoder tasks for {decoder.name} satisfied from cache/reuse.")

            print_reuse("decoder", decoder_results[n_loaded:])
            # Checkpoint before the (long, fragile) timing pass so a crash there
            # cannot discard the decode/MOS work; the results file given again reloads it.
            save_decoder_results(args.results_json, decoder_results, decoder_robustness_results)

            if args.speed_iterations == 0:
                for row in decoder_results:
                    for key in ("speed_best_ms", "speed_median_ms", "speed_timing", "speed_protocol"):
                        row.pop(key, None)
            if args.speed_iterations > 0:
                # Like the encoder throughput pass, time a small fixed set, not
                # the corpus: one clip per encoder row and scenario, the longest
                # (bitrate is fixed within a scenario, so bitstream size tracks
                # duration) since a long decode drowns process-startup noise,
                # as run_benchmark.py's full-length throughput clips do. The
                # choice ignores the decoder, so all of them time the same clip.
                timed_items = {}
                for i in sorted(valid_encoder_bitstreams,
                                key=lambda r: (-os.path.getsize(r["aac_path"]), r.get("filename") or "")):
                    timed_items.setdefault((i.get("row_key"), i.get("scenario")), i)
                timed_items = {(k[0], k[1], i.get("filename")): i for k, i in timed_items.items()}
                speed_todo = [(d, r) for d in decoders for r in decoder_results
                              if r.get("tool") == d.name and r.get("decode_valid")
                              and (r.get("encoder_row_key"), r.get("scenario"), r.get("filename")) in timed_items]
                print(f"\n>>> Timing up to {len(speed_todo)} decodes (median of {args.speed_iterations})...")
                # Use the full timing pool by default; one worker isolates timing
                # for a small baseline/candidate check.
                avail = sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else []
                cores = avail
                available_workers = len(cores) if cores else num_cpus
                n_workers = min(args.speed_workers, available_workers) if args.speed_workers else available_workers
                protocols = {}
                pending = []
                for decoder, row in speed_todo:
                    item = timed_items[(row.get("encoder_row_key"), row.get("scenario"), row.get("filename"))]
                    protocol = decoder_timing_protocol(decoder, item["aac_path"], args.speed_iterations,
                                                       args.speed_audio_seconds, n_workers)
                    protocols[id(row)] = protocol
                    # Fresh paired timing avoids comparing a cached baseline
                    # from another machine/run against a newly measured candidate.
                    for key in ("speed_best_ms", "speed_median_ms", "speed_timing", "speed_protocol"):
                        row.pop(key, None)
                    pending.append((decoder, row))
                speed_todo = pending
                print(f"    {len(speed_todo)} jobs; {n_workers} timing worker(s), "
                      f"{'serial' if n_workers == 1 else 'concurrent'}")
                core_q = queue.Queue()
                for c in cores:
                    core_q.put(c)

                def _time_one(job):
                    decoder, r = job
                    core = core_q.get() if cores else None
                    try:
                        if core is not None:
                            try:
                                os.sched_setaffinity(0, [core])
                            except Exception:
                                pass
                        item = timed_items[(r.get("encoder_row_key"), r.get("scenario"), r.get("filename"))]
                        return r, time_decoder_serial(decoder, item, output_dir, args.speed_iterations,
                                                      target_seconds=args.speed_audio_seconds,
                                                      return_stats=True), None
                    except (RuntimeError, OSError) as exc:
                        return r, None, str(exc)
                    finally:
                        if core is not None:
                            core_q.put(core)

                timing_failures = Counter()
                with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as tpool:
                    futs = {tpool.submit(_time_one, job): job for job in speed_todo}
                    for n_done, fut in enumerate(concurrent.futures.as_completed(futs), 1):
                        r, timing_stats, error = fut.result()
                        if timing_stats:
                            r["speed_best_ms"] = timing_stats["best_ms"]
                            r["speed_median_ms"] = timing_stats["median_ms"]
                            r["speed_timing"] = timing_stats
                            r["speed_protocol"] = protocols[id(r)]
                        else:
                            timing_failures[r["tool"]] += 1
                        prof_str = profile_label(r.get('profile', 'lc'))
                        timing = f"{timing_stats['median_ms']:.0f} ms median" if timing_stats else f"Failed: {error}"
                        print(f"    [{n_done}/{len(futs)}] {r['tool']} ({prof_str}) | {r['scenario']} | {r['filename']} -> {timing}")
                for tool, count in sorted(timing_failures.items()):
                    total = sum(1 for d, _ in speed_todo if d.name == tool)
                    print(f"WARNING: {tool} has no timing for {count} of {total} clips; see the reasons above")

            mos_scored = decoder_results and any(r.get("mos_source") for r in decoder_results)
            if mos_scored:
                n_inherited = sum(1 for r in decoder_results if r.get("mos_source") == "inherited")
                n_scored = sum(1 for r in decoder_results if r.get("mos_source") == "scored")
                n_mismatch = sum(1 for r in decoder_results if r.get("mos_source") == "duration_mismatch")
                print(f"\n>>> MOS: {n_inherited} inherited from the encoder phase's score "
                      f"(conformance SNR >= {CONFORMANCE_SNR_FLOOR_DB:.0f} dB), {n_scored} scored directly"
                      f"{f', {n_mismatch} duration mismatch (MOS 1.0)' if n_mismatch else ''}")

            print(f"\n>>> Running Decoder Robustness Pass (Corrupted Bitstreams)...")
            robustness_bitstreams = valid_encoder_bitstreams
            if args.gate and valid_encoder_bitstreams:
                seen_scenarios = set()
                gate_robustness = []
                for item in valid_encoder_bitstreams:
                    sc_key = (item.get("scenario"), item.get("row_key"))
                    if sc_key not in seen_scenarios:
                        seen_scenarios.add(sc_key)
                        gate_robustness.append(item)
                robustness_bitstreams = gate_robustness
            else:
                robustness_bitstreams = [r for r in valid_encoder_bitstreams if id(r) in sampled_ids]

            for decoder in decoders:
                rob_tasks = [item for item in robustness_bitstreams if decoder.supports_profile(item.get("profile", "lc")) and (decoder.name, item.get("row_key"), item.get("scenario"), item.get("filename")) not in existing_rob_keys]
                if rob_tasks:
                    print(f"  Testing robustness for {decoder.name} ({len(rob_tasks)} pending bitstreams)...")
                    completed_rob = 0
                    with WorkerPool(max_workers=num_cpus, initializer=init_worker) as executor:
                        futures = [executor.submit(process_decoder_robustness_task, decoder, item, output_dir) for item in rob_tasks]
                        for future in concurrent.futures.as_completed(futures):
                            res = future.result()
                            completed_rob += 1
                            if res:
                                decoder_robustness_results.append(res)
                                status_mark = "Timeout" if res.get("timeout") else ("Runaway" if res.get("runaway") else ("Passed" if res.get("passed") else "Failed"))
                                prof_str = profile_label(res.get('profile', 'lc'))
                                print(f"    [{completed_rob}/{len(rob_tasks)}] {decoder.name} ({prof_str}) | {res['scenario']} | {res['filename']} -> {status_mark}")
                else:
                    print(f"  Robustness tasks for {decoder.name} satisfied from cache/reuse.")

    # Decoder results carry different fields (mos/snr_db/alignment/speed per
    # decoder+profile) than encoder_results, and args.results_json is kept as
    # a bare list for backward compatibility with the reload logic above and
    # external consumers. Persist decoder data to a sibling file instead of
    # reshaping args.results_json.
    if run_decoders and decoders:
        decoders_json_path = save_decoder_results(args.results_json, decoder_results, decoder_robustness_results)
        print(f"==> Decoder results saved to {decoders_json_path}")

    # Muxer benchmark: times faam vs ffmpeg vs MP4Box on the largest ADTS
    # elementary stream this run produced. Independent of encoder/decoder
    # mode since it only needs one bitstream to work with.
    muxer_results = []
    if args.muxer_bench:
        adts_candidates = [r["aac_path"] for r in encoder_results
                           if r.get("aac_path") and os.path.exists(r["aac_path"])
                           and r["aac_path"].lower().endswith((".aac", ".adts"))]
        largest_adts = max(adts_candidates, key=os.path.getsize) if adts_candidates else None
        faam_bin = args.faam_bin or shutil.which("faam")
        ffmpeg_bin = args.ffmpeg_bin or shutil.which("ffmpeg")
        if not largest_adts and ffmpeg_bin:
            # An M4A-only run still has bitstreams: pull the largest one out
            # as an ADTS elementary stream so the muxers have something to mux.
            m4a_candidates = [r["aac_path"] for r in encoder_results
                              if r.get("aac_path") and os.path.exists(r["aac_path"])
                              and r["aac_path"].lower().endswith((".m4a", ".mp4"))]
            if m4a_candidates:
                src = max(m4a_candidates, key=os.path.getsize)
                largest_adts = os.path.join(output_dir, "muxer_bench_src.aac")
                res = subprocess.run([ffmpeg_bin, "-y", "-v", "error", "-i", src, "-c:a", "copy",
                                      "-f", "adts", largest_adts], capture_output=True)
                if res.returncode != 0:
                    largest_adts = None
        if not largest_adts:
            print("==> --muxer-bench: no ADTS bitstream available in this run, skipping")
        else:
            print(f"\n>>> Running Muxer Benchmark on {os.path.basename(largest_adts)}...")
            muxer_results = run_muxer_bench(faam_bin, ffmpeg_bin, largest_adts, output_dir, iterations=args.iterations)
            for r in muxer_results:
                status = r["note"] if r.get("note") else f"{r['mean_ms']:.2f} ms"
                print(f"    {r['tool']:<10} {r['op']:<20} {status}")

    # Final Leaderboard Generation
    out_file = args.output
    reported_decodes = rows_in_report(decoder_results, encoder_results)
    if run_encoders and run_decoders and decoders:
        generate_leaderboard(encoders, encoder_results, out_file, scenario_list, skip_graphs=args.skip_graphs, has_decoders=True)
        generate_decoder_leaderboard(decoders, reported_decodes, out_file, scenario_list, skip_graphs=args.skip_graphs, encoder_results=encoder_results, robustness_results=decoder_robustness_results, append_mode=True)
    elif run_encoders:
        generate_leaderboard(encoders, encoder_results, out_file, scenario_list, skip_graphs=args.skip_graphs)
    elif run_decoders and decoders:
        generate_decoder_leaderboard(decoders, reported_decodes, out_file, scenario_list, skip_graphs=args.skip_graphs, encoder_results=encoder_results, robustness_results=decoder_robustness_results)

    if args.decoder_report and run_decoders and decoders:
        generate_decoder_report(decoders, reported_decodes, decoder_robustness_results, args.decoder_report,
                                muxer_results=muxer_results)

    if run_encoders and not args.skip_mos:
        missing = [r for r in encoder_results if r.get("decode_valid")
                   and SCENARIOS.get(r.get("scenario"), {}).get("mode") == "speech"
                   and r.get("mos") is None]
        if missing:
            print(f"ERROR: ViSQOL speech scoring missing for {len(missing)} valid encodes; "
                  f"first: {missing[0].get('row_key')} / {missing[0].get('scenario')} / {missing[0].get('filename')}")
            sys.exit(1)

    if args.gate and run_decoders and decoders:
        gate_ok, gate_lines = evaluate_gate(decoder_results, decoder_robustness_results)
        print()
        for line in gate_lines:
            print(f"  {line}")
        print(f"\nGATE: {'PASS' if gate_ok else 'FAIL'}")
        if not gate_ok:
            sys.exit(1)


if __name__ == "__main__":
    main()
