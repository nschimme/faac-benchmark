"""
 * FAAC Benchmark Suite — Phase 5: Decoder Output Equality
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.

 Exact PCM equality between baseline and candidate faad. Streams that differ
 are scored against the original, to tell a fix from a regression.
"""
import argparse
from itertools import zip_longest
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from codec_bench.wav_pcm import wav_pcm_info
from config import SCENARIOS
from utils import WorkerPool, corpus_dir, scenario_channels, start_orphan_watchdog, wav_conv

import numpy as np

MAX_STREAMS = 200
MAX_SCORED = 60


def read_pcm(path):
    # faad's default WAV output is signed 16-bit PCM. Headers are not compared.
    info = wav_pcm_info(path)
    tag, channels, rate, _, bits, _, _ = info['format']
    if tag != 1 or bits != 16:
        raise ValueError('expected uncompressed 16-bit PCM')
    with open(path, 'rb') as wav:
        wav.seek(info['data_offset'])
        pcm = np.frombuffer(wav.read(info['pcm_bytes']), dtype='<i2').astype(np.int64)
    if len(pcm) % channels:
        raise ValueError('incomplete PCM frame')
    return pcm, channels, rate


def take_turns(groups):
    return [item for turn in zip_longest(*groups) for item in turn if item is not None]


def pick_streams(streams, limit):
    """Give every profile the same share of the limit, and every scenario the
    same share of its profile, so that a profile of few scenarios is covered."""
    kinds = {}
    for stream in sorted(streams, key=lambda s: str(s['path'])):
        profile = kinds.setdefault(str(stream.get('profile')), {})
        profile.setdefault(str(stream.get('scenario')), []).append(stream)
    profiles = [take_turns([scenarios[s] for s in sorted(scenarios)])
                for _, scenarios in sorted(kinds.items())]
    return take_turns(profiles)[:limit]


def score_decodes(reference, scenario, wavs):
    """MOS and stereo error of each decode against the original."""
    from phase2_mos import score_wav_pair
    from phase3_stereo import coherence_error
    cfg = SCENARIOS[scenario]
    speech = cfg['mode'] == 'speech'
    rate, channels = (16000, 1) if speech else (48000, scenario_channels(cfg))
    scores = {}
    with tempfile.TemporaryDirectory(prefix='decoder-score-') as tmp:
        ref = os.path.join(tmp, 'ref.wav')
        if not wav_conv(reference, ref, rate, channels):
            return {}
        for side, wav in wavs.items():
            deg = os.path.join(tmp, side + '.wav')
            if not wav_conv(wav, deg, rate, channels):
                return {}
            mos, _ = score_wav_pair(ref, deg, cfg['mode'])
            if mos is None:
                return {}
            scores['mos_' + side] = mos
            if channels > 1:
                error = coherence_error(ref, deg)
                if error is not None:
                    scores['stereo_error_' + side] = error
    return scores


def score_changed(jobs):
    """Add the scores to the details they belong to. A stream that cannot be
    scored gets none, which fails the gate."""
    if not jobs:
        return
    with WorkerPool(max_workers=os.cpu_count() or 1, initializer=start_orphan_watchdog) as pool:
        futures = [(detail, pool.submit(score_decodes, *args)) for detail, *args in jobs]
        for detail, future in futures:
            try:
                detail.update(future.result())
            except Exception as exc:
                print(f"Warning: could not score {detail['file']}: {exc}")


def compare_streams(base_bin, cand_bin, streams, external_data_dir=None):
    for side, binary in (('baseline', base_bin), ('candidate', cand_bin)):
        if not binary or not shutil.which(str(binary)):
            return {'skipped': f'{side} faad binary missing: {binary or "not supplied"}'}
    if not streams:
        return {'skipped': 'no Phase 1 .m4a streams available'}
    block = {'reference_decoder': Path(str(base_bin)).name,
             'candidate_decoder': Path(str(cand_bin)).name,
             'streams': 0, 'unchanged': 0, 'changed': [], 'failed': []}
    # Sort and cap deterministically; never select stale files outside the matrix.
    streams = pick_streams(streams, MAX_STREAMS)
    jobs = []
    with tempfile.TemporaryDirectory(prefix='decoder-diff-') as tmp:
        for i, stream in enumerate(streams):
            wavs = {side: str(Path(tmp) / f'{i}-{side}.wav') for side in ('base', 'cand')}
            block['streams'] += 1
            decoded = {}
            for side, binary in (('base', base_bin), ('cand', cand_bin)):
                out = wavs[side]  # does not exist before faad runs
                try:
                    proc = subprocess.run([str(binary), '-o', str(out), str(stream['path'])],
                                          capture_output=True, text=True, timeout=120)
                    if proc.returncode:
                        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f'exit {proc.returncode}')
                    decoded[side] = read_pcm(out)
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    block['failed'].append({'file': stream['file'], 'side': side, 'error': str(exc)})
            if len(decoded) != 2:
                continue
            b, bc, br = decoded['base']
            c, cc, cr = decoded['cand']
            if bc == cc and br == cr and np.array_equal(b, c):
                block['unchanged'] += 1
                for wav in wavs.values():
                    os.remove(wav)
                continue
            n = min(len(b), len(c))
            delta = c[:n] - b[:n]
            indices = np.flatnonzero(delta)
            first = int(indices[0]) if len(indices) else (n if len(b) != len(c) else None)
            # Zero-pad the shorter output for diagnostics; equality never uses a tolerance.
            padded_b = np.pad(b, (0, max(0, len(c) - len(b))))
            padded_c = np.pad(c, (0, max(0, len(b) - len(c))))
            error = padded_c - padded_b
            noise = float(np.dot(error.astype(float), error.astype(float)))
            signal = float(np.dot(padded_b.astype(float), padded_b.astype(float)))
            snr = 10 * math.log10(signal / noise) if signal and noise else None
            detail = {'file': stream['file'], 'scenario': stream.get('scenario'),
                      'profile': stream.get('profile'), 'base_frames': len(b) // bc,
                      'cand_frames': len(c) // cc, 'first_diff_sample': first,
                      'max_abs_diff': int(np.abs(error).max()) if len(error) else 0,
                      'snr_db_vs_base': snr}
            if bc != cc or br != cr:
                detail['format_change'] = f'{bc}ch/{br}Hz -> {cc}ch/{cr}Hz'
            block['changed'].append(detail)
            cfg = SCENARIOS.get(stream.get('scenario'))
            reference = cfg and stream.get('source') and os.path.join(
                corpus_dir(cfg, external_data_dir), stream['source'])
            if reference and os.path.exists(reference) and len(jobs) < MAX_SCORED:
                jobs.append((detail, reference, stream['scenario'], wavs))
            else:
                for wav in wavs.values():
                    os.remove(wav)
        score_changed(jobs)
    return block


def matrix_streams(data, directory):
    return [{'path': Path(directory) / clip['aac'], 'file': clip['aac'],
             'scenario': clip.get('scenario'), 'profile': clip.get('object_type'),
             'source': clip.get('filename')}
            for clip in data.get('matrix', {}).values()
            if clip.get('aac', '').endswith('.m4a')]


def store_block(path, block):
    with open(path) as f:
        data = json.load(f)
    data['decoder_diff'] = block
    tmp = str(path) + '.tmp'
    try:
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def summary(block):
    lines = [
        "### Decoder Output Comparison",
        "",
        "_This checks exact PCM equality. Streams that differ are scored against the original, up to a limit. See per-stream cases for details._",
        "",
    ]
    if block is not None and 'error' in block:
        lines.extend(["**Status:** Did not run — " + str(block['error'])])
        return "\n".join(lines)
    if not block or 'skipped' in block:
        reason = (block or {}).get('skipped', 'no decoder_diff block')
        lines.extend(["**Status:** Skipped — " + str(reason)])
        return "\n".join(lines)

    reference = block.get('reference_decoder')
    candidate = block.get('candidate_decoder')
    if reference or candidate:
        lines.extend([f"**Compared:** `{reference or 'reference'}` vs `{candidate or 'candidate'}`", ""])

    streams = block['streams']
    unchanged = block['unchanged']
    changed = len(block['changed'])
    failed = len({x['file'] for x in block['failed']})
    lines.extend([
        "| Result | Streams |",
        "| :--- | ---: |",
        f"| Bit-identical PCM | {unchanged}/{streams} |",
        f"| Different PCM or format | {changed}/{streams} |",
        f"| Decode failed on either side | {failed} |",
    ])
    scored = [x for x in block['changed'] if 'mos_cand' in x]
    if scored:
        lines.extend(["", f"**Quality of {len(scored)} changed stream(s) against the original:**", "",
                      "| Measure | Baseline | Candidate | Largest loss |",
                      "| :--- | ---: | ---: | ---: |"])
        for name, key, sign in (('MOS', 'mos', 1), ('Stereo error (lower is better)', 'stereo_error', -1)):
            pairs = [(x[key + '_base'], x[key + '_cand']) for x in scored if key + '_cand' in x and key + '_base' in x]
            if pairs:
                base, cand = (sum(side) / len(pairs) for side in zip(*pairs))
                loss = max(0, max(sign * (b - c) for b, c in pairs))
                lines.append(f"| {name} | {base:.4f} | {cand:.4f} | {loss:.4f} |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('results_json', help='Result JSON to update in place')
    parser.add_argument('streams_dir', help='Phase 1 output directory, or standalone stream directory')
    parser.add_argument('--decoder-ref-bin')
    parser.add_argument('--decoder-bin')
    parser.add_argument('--external-data-dir', help='Corpora with the originals (default: data/external)')
    parser.add_argument('--all-streams', action='store_true', help='Use directory .m4a files instead of the result matrix')
    args = parser.parse_args()
    with open(args.results_json) as f:
        data = json.load(f)
    if args.all_streams:
        streams = []
        for path in sorted(Path(args.streams_dir).rglob('*.m4a')):
            profile = None
            try:
                probe = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                                        '-show_entries', 'stream=profile', '-of', 'json', str(path)],
                                       capture_output=True, text=True, check=True)
                profile = json.loads(probe.stdout)['streams'][0]['profile']
            except (OSError, subprocess.SubprocessError, KeyError, IndexError, ValueError):
                pass
            streams.append({'path': path, 'file': str(path.relative_to(args.streams_dir)), 'profile': profile})
    else:
        streams = matrix_streams(data, args.streams_dir)
    block = compare_streams(args.decoder_ref_bin, args.decoder_bin, streams, args.external_data_dir)
    store_block(args.results_json, block)
    print(summary(block))


if __name__ == '__main__':
    main()
