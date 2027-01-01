"""
 * FAAC Benchmark Suite
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.
"""

import os
import sys
import json
import subprocess
import argparse
import platform
import hashlib
import shutil
import copy

from utils import calculate_provenance_hash, get_git_tag
from codec_bench.decoders import get_decoder_instance, resolve_scoring_decoder

def main():
    parser = argparse.ArgumentParser(description="FAAC Benchmark Suite")
    parser.add_argument("name", help="Name for this run")
    parser.add_argument("output", help="Output JSON path")
    parser.add_argument("--encoder", default="faac", help="Encoder type: faac, ffmpeg, fdkaac, aac_enc, falabaac, afconvert, opus, lame, exhale, xhe")
    parser.add_argument("--encoder-bin", "--faac-bin", dest="encoder_bin", help="Path to encoder binary")
    parser.add_argument("--encoder-lib", "--lib-path", dest="encoder_lib", help="Path to encoder shared library override")
    parser.add_argument("--decoder", default="auto", help="Decoder type: auto (provided FAAD3 if given, else the merged FAAD3 build), ffmpeg, faad, fdkdec, helix, afconvert")
    parser.add_argument("--decoder-bin", help="Path to decoder binary")
    parser.add_argument("--decoder-ref-bin", help="Baseline faad binary for exact decoder comparison")
    parser.add_argument("--skip-decoder-diff", action="store_true", help="Skip Phase 5 decoder comparison")
    parser.add_argument("--decoder-lib", help="Path to decoder shared library override")
    parser.add_argument("--coverage", type=int, default=100, help="Coverage percentage (1-100)")
    parser.add_argument("--skip-mos", action="store_true", help="Skip perceptual quality (MOS) computation")
    parser.add_argument("--skip-encode", action="store_true",
                        help="Skip the encode matrix entirely (footprint-only runs)")
    parser.add_argument("--throughput-only", action="store_true",
                        help="Measure only throughput and merge into an existing output JSON")
    parser.add_argument("--skip-stereo", action="store_true", help="Skip stereo image (inter-channel coherence) computation")
    parser.add_argument("--skip-transient", action="store_true", help="Skip transient fidelity (attack-centroid-shift) computation")
    parser.add_argument("--skip-gapless", action="store_true", help="Skip the gapless-playback check")
    parser.add_argument("--skip-onesided", action="store_true", help="Skip the one-sided sound check")
    parser.add_argument("--skip-haze", action="store_true", help="Skip the bass-haze check (synthetic clip, faac only)")
    parser.add_argument("--sha", help="Commit SHA to associate with these results")
    parser.add_argument("--scenarios", help="Comma-separated list of scenarios to run")
    parser.add_argument("--include-tests", help="Comma-separated list of test filename globs to include")
    parser.add_argument("--exclude-tests", help="Comma-separated list of test filename globs to exclude")
    parser.add_argument("--extra-args", nargs="*", help="Extra arguments to pass to faac encoder (e.g. '--tns')")
    parser.add_argument("--compare", nargs="+", help="A/B comparison mode: 'A:--args' 'B:--args'")
    parser.add_argument("--sweep", help="Parameter sweep mode: 'KEY=v1,v2,...' where KEY is a faac flag (e.g. --pns) or an env var")
    parser.add_argument("--gate", action="store_true", help="Use the fast fixed gate subset (config.GATE_CLIPS)")
    parser.add_argument("--rate-control", choices=["abr", "vbr", "cbr"], default="abr",
                        help="Rate control mode: abr (-b), vbr (-q), or cbr (-b --cbr: bit reservoir, exact rate)")
    parser.add_argument("--build-dir", help="Meson build directory, for per-object sizes and toolchain identity")
    parser.add_argument("--faac-git-sha", help="Provenance: FAAC Git SHA")
    parser.add_argument("--diff", nargs=2, help="Standalone diff of two result JSONs")

    args, unknown = parser.parse_known_args()

    decoder_inst, scoring_decoder, scoring_decoder_bin = resolve_scoring_decoder(args.decoder, args.decoder_bin, args.decoder_lib)

    # A bare filename (no directory component) is an ad hoc/manual run --
    # default it under results/ instead of littering the repo root. Callers
    # that already pass a path with a directory (CI's action.yml always does,
    # e.g. "./results/base.json") are untouched.
    if not os.path.dirname(args.output):
        os.makedirs("results", exist_ok=True)
        args.output = os.path.join("results", args.output)

    if args.diff:
        subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "scripts", "compare_clips.py"), args.diff[0], args.diff[1]])
        return

    # Combine explicit extra args and any unknown args (which might be hyphenated flags)
    extra_args_list = []
    if args.extra_args:
        extra_args_list.extend(args.extra_args)
    if unknown:
        extra_args_list.extend(unknown)

    # A throughput refresh reuses the cached matrix, so scoring it again would
    # spend the ViSQOL time the cache exists to avoid.
    if args.throughput_only:
        args.skip_mos = True
        args.skip_encode = True

    script_dir = os.path.dirname(os.path.abspath(__file__))
    phase1_script = os.path.join(script_dir, "phase1_encode.py")
    phase2_script = os.path.join(script_dir, "phase2_mos.py")
    phase3_script = os.path.join(script_dir, "phase3_stereo.py")
    phase4_script = os.path.join(script_dir, "phase4_haze.py")
    external_data_dir = os.environ.get("EXTERNAL_DATA_DIR") or os.path.join(script_dir, "data", "external")

    # Logic for A/B or Sweep
    runs = []
    if args.compare:
        for item in args.compare:
            if ":" in item:
                tag, r_args = item.split(":", 1)
                runs.append({"tag": tag, "extra_args": r_args.split(), "output": args.output.replace(".json", f"_{tag}.json"), "env": {}})
            else:
                runs.append({"tag": item, "extra_args": extra_args_list, "output": args.output.replace(".json", f"_{item}.json"), "env": {}})
    elif args.sweep:
        if "=" not in args.sweep:
            print("Error: --sweep must be 'KEY=v1,v2,...' (KEY is an env var, or a faac flag like --pns).")
            sys.exit(1)
        key, vals = args.sweep.split("=", 1)
        # Bitrate is a scenario's identity (e.g. music_low == 64k); sweeping it
        # would mislabel results. Study bitrate ranges with dedicated scenarios.
        if key in ("-b", "--bitrate", "-q"):
            print(f"Error: cannot sweep '{key}' — bitrate/quality define a scenario. "
                  "Add a scenario at the target bitrate in config.py instead.")
            sys.exit(1)
        is_flag = key.startswith("-")
        for val in vals.split(","):
            tag = f"{key.lstrip('-')}{val}"
            run = {"tag": tag,
                   "extra_args": extra_args_list + ([key, val] if is_flag else []),
                   "output": args.output.replace(".json", f"_{tag}.json"),
                   "env": {} if is_flag else {key: val}}
            runs.append(run)
    else:
        runs.append({"tag": args.name, "extra_args": extra_args_list, "output": args.output, "env": {}})

    if not runs:
        print("Error: No runs defined.")
        sys.exit(1)

    run_results = []

    for run in runs:
        print(f"\n>>> Starting run: {run['tag']}")
        run_env = os.environ.copy()
        run_env.update(run["env"])
        if args.faac_git_sha: run_env["FAAC_GIT_SHA"] = args.faac_git_sha

        # Phase 1: Encoding
        print(">>> Phase 1: Encoding and Basic Metrics")
        cmd_phase1 = [
            sys.executable, phase1_script,
            run["tag"], run["output"],
            "--encoder", args.encoder,
            "--coverage", str(args.coverage),
            "--rate-control", args.rate_control
        ]
        if args.encoder_bin:
            cmd_phase1.extend(["--encoder-bin", args.encoder_bin])
        if args.encoder_lib:
            cmd_phase1.extend(["--encoder-lib", args.encoder_lib])
        if scoring_decoder == "faad" and scoring_decoder_bin:
            cmd_phase1.extend(["--faad-bin", scoring_decoder_bin])
        if args.sha:
            cmd_phase1.extend(["--sha", args.sha])
        if args.scenarios:
            cmd_phase1.extend(["--scenarios", args.scenarios])
        if args.include_tests:
            cmd_phase1.extend(["--include-tests", args.include_tests])
        if args.exclude_tests:
            cmd_phase1.extend(["--exclude-tests", args.exclude_tests])
        if args.gate:
            cmd_phase1.append("--gate")
        # --skip-mos means "do not score", not "do not encode": the e2e run and
        # any bitstream-only check need a matrix without paying for ViSQOL. Only
        # --skip-encode suppresses the corpus, which is what a footprint- or
        # throughput-only run wants.
        if args.skip_encode:
            cmd_phase1.append("--skip-encode")
        # Refreshes a cached baseline's timings on the machine that is about to
        # measure the candidate. Implies --skip-mos: the matrix is already on
        # disk and re-encoding it would defeat the point of the cache.
        if args.throughput_only:
            cmd_phase1.append("--throughput-only")
        if args.build_dir:
            cmd_phase1.extend(["--build-dir", args.build_dir])
        if run["extra_args"]:
            cmd_phase1.append(f"--extra-args={' '.join(run['extra_args'])}")

        subprocess.run(cmd_phase1, env=run_env, check=True)

        # The gapless check needs only the Phase 1 streams, so it runs
        # alongside Phase 2. It reads a snapshot and writes a side file because
        # Phase 2 rewrites the result JSON; the block is merged in below.
        gapless_job = None
        if not args.skip_gapless and args.encoder == "faac" and not args.skip_encode and os.path.exists(run["output"]):
            from gapless import faad_bin_args
            snapshot, side = run["output"] + ".gapless-in", run["output"] + ".gapless-out"
            shutil.copyfile(run["output"], snapshot)
            gapless_job = (subprocess.Popen(
                [sys.executable, os.path.join(script_dir, "gapless.py"), run["output"],
                 os.path.join(script_dir, "output"), external_data_dir, "--snapshot", snapshot, "--out", side,
                 *faad_bin_args(scoring_decoder, scoring_decoder_bin),
                 *(["--encoder-bin", args.encoder_bin] if args.encoder_bin else [])],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True), snapshot, side)

        # Phase 2: MOS
        if args.skip_mos:
            print(">>> Skipping Phase 2 as requested.")
        else:
            print(f">>> Phase 2: Perceptual Quality (MOS) using decoder: {decoder_inst.name}")
            cmd_phase2 = [
                sys.executable, phase2_script,
                run["output"],
                os.path.join(script_dir, "output"),
                external_data_dir,
                "--decoder", scoring_decoder
            ]
            if args.encoder_bin and args.encoder_lib:
                cmd_phase2.extend(["--encoder-bin", args.encoder_bin, "--encoder-lib", args.encoder_lib])
            if scoring_decoder_bin:
                cmd_phase2.extend(["--decoder-bin", scoring_decoder_bin])
            if args.decoder_lib:
                cmd_phase2.extend(["--decoder-lib", args.decoder_lib])
            if run["extra_args"]:
                cmd_phase2.append(f"--extra-args={' '.join(run['extra_args'])}")
            subprocess.run(cmd_phase2, env=run_env, check=True)

        # Phase 3: Stereo image fidelity + transient fidelity.
        if not args.skip_encode and not (args.skip_stereo and args.skip_transient):
            print(f">>> Phase 3: Stereo Image Fidelity + Transient Fidelity using decoder: {decoder_inst.name}")
            cmd_phase3 = [
                sys.executable, phase3_script,
                run["output"],
                os.path.join(script_dir, "output"),
                external_data_dir,
                "--decoder", scoring_decoder
            ]
            if scoring_decoder_bin:
                cmd_phase3.extend(["--decoder-bin", scoring_decoder_bin])
            if args.decoder_lib:
                cmd_phase3.extend(["--decoder-lib", args.decoder_lib])
            if args.skip_stereo:
                cmd_phase3.append("--skip-stereo")
            if args.skip_transient:
                cmd_phase3.append("--skip-transient")
            subprocess.run(cmd_phase3, check=True)

        # Phase 4: bass haze. A synthetic clip encoded with fixed options; it only
        # reads the faac binary, so other encoders and refresh-only runs skip it.
        if (args.encoder == "faac" and not args.skip_encode and not args.skip_haze
                and os.path.exists(run["output"])):
            print(">>> Phase 4: Bass Haze")
            cmd_phase4 = [sys.executable, phase4_script, run["output"]]
            if args.encoder_bin:
                cmd_phase4.extend(["--encoder-bin", args.encoder_bin])
            if args.encoder_lib:
                cmd_phase4.extend(["--encoder-lib", args.encoder_lib])
            # A measurement that cannot run (no faac, a stub binary) leaves the haze
            # block out and the gate skips; it must not take the whole run down.
            if subprocess.run(cmd_phase4, env=run_env).returncode != 0:
                print("Warning: Phase 4 (bass haze) failed; the haze gate will skip.")

        # Phase 5 compares both faad binaries on this run's phase 1 streams.
        if (args.decoder_ref_bin and args.decoder_bin and not args.skip_decoder_diff
                and not args.skip_encode and os.path.exists(run["output"])):
            from phase5_decoder_diff import store_block
            try:
                subprocess.run(
                    [sys.executable, os.path.join(script_dir, "phase5_decoder_diff.py"),
                     run["output"], os.path.join(script_dir, "output"),
                     "--decoder-ref-bin", args.decoder_ref_bin,
                     "--decoder-bin", args.decoder_bin,
                     "--external-data-dir", external_data_dir],
                    check=True, stderr=subprocess.PIPE, text=True)
            except Exception as exc:
                code = getattr(exc, "returncode", None)
                stderr = getattr(exc, "stderr", None) or ""
                lines = (stderr.strip() or str(exc) or type(exc).__name__).splitlines()
                last_line = lines[-1]
                reason = f"exit code {code}: {last_line}" if code is not None else f"{type(exc).__name__}: {last_line}"
                store_block(run["output"], {"error": reason})
                print(f"Warning: Phase 5 (decoder diff) failed: {reason}")

        # The gapless check joins here, after Phases 2-5 have finished writing the result JSON.
        if gapless_job:
            from gapless import store_block as store_gapless
            proc, snapshot, side = gapless_job
            _, err = proc.communicate()
            try:
                if proc.returncode == 0:
                    with open(side) as f:
                        store_gapless(run["output"], json.load(f))
                else:
                    reason = (err.strip() or f"exit code {proc.returncode}").splitlines()[-1]
                    store_gapless(run["output"], {"error": reason})
                    print(f"Warning: gapless check failed: {reason}")
            finally:
                for tmp in (snapshot, side):
                    if os.path.exists(tmp):
                        os.remove(tmp)

        # One-sided sounds: a few seconds of synthetic encodes, so it needs no side job.
        if (args.encoder == "faac" and not args.skip_encode and not args.skip_onesided
                and os.path.exists(run["output"])):
            from gapless import faad_bin_args
            print(">>> One-Sided Sounds")
            cmd_onesided = [sys.executable, os.path.join(script_dir, "onesided.py"), run["output"],
                            *faad_bin_args(scoring_decoder, scoring_decoder_bin)]
            if args.encoder_bin:
                cmd_onesided.extend(["--encoder-bin", args.encoder_bin])
            if args.encoder_lib:
                cmd_onesided.extend(["--encoder-lib", args.encoder_lib])
            if subprocess.run(cmd_onesided, env=run_env).returncode != 0:
                print("Warning: the one-sided check failed.")

        # Update JSON with decoder metadata
        if os.path.exists(run["output"]):
            try:
                with open(run["output"], "r") as f:
                    res_data = json.load(f)
                res_data["decoder_name"] = decoder_inst.name
                res_data["decoder_version"] = getattr(decoder_inst, "tool_id", "unknown")
                with open(run["output"], "w") as f:
                    json.dump(res_data, f, indent=2)
            except Exception as e:
                print(f"Warning: Failed to update decoder metadata in {run['output']}: {e}")


        print(f">>> Benchmark run {run['tag']} complete.")
        run_results.append(run)

        # Post-run comparison for Compare/Sweep
        if (args.compare or args.sweep) and len(run_results) >= 2:
            print("\n>>> Intermediate Comparison Results:")
            base_run = run_results[0]
            subprocess.run([sys.executable, os.path.join(script_dir, "scripts", "compare_clips.py"), base_run["output"], run["output"]])

    print("\n>>> All benchmarks complete.")

if __name__ == "__main__":
    main()
