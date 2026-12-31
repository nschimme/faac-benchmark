"""
 * FAAC Benchmark Suite - Decoder Classes & Auto-Detection
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.
"""

import os
import itertools
import math
import threading
import sys
import subprocess
import shutil
import re
from functools import lru_cache

from codec_bench.wav_pcm import wav_pcm_info

import statistics
import hashlib
import platform
from contextlib import contextmanager

from utils import (ffmpeg_aac_footprint, get_binary_size, get_elf_section_sizes, get_ffmpeg_path,
                   get_faad_path, get_fdkdec_path, ffmpeg_probe, durations_match, decode_validate, find_linked_lib,
                   resolve_wrapper_target, is_system_library, flatten_arg_list, scoring_decoder, fdk_decode,
                   probe_version, make_unique_name_and_id, compute_snr, safe_run,
                   measure_delay_offset, measure_peak_ram, corrupt_adts_bitstream,
                   get_cached_ref_wav, scenario_channels, scenario_rate, wav_conv, corpus_dir)

# Robustness runaway threshold: a corrupted-bitstream decode whose output PCM
# exceeds this multiple of the intact decode's size did not fail cleanly --
# it kept synthesizing audio past where the real stream ended (typically a
# desynced frame-length field read as huge). Left unbounded this has filled
# the output directory with multi-gigabyte WAVs; see process_decoder_robustness_task.
ROBUSTNESS_RUNAWAY_FACTOR = 4

# A decoder's conformance SNR against the ffmpeg reference decode at or above
# this floor means the two decodes are perceptually identical, so the
# ffmpeg row's already-computed MOS is inherited instead of re-scoring
# (mos_source: "inherited" vs "scored"). Must match gate_check's
# CONFORMANCE_SNR_FLOOR_DB -- kept as a separate constant since gate_check
# uses it as a pass/fail gate and this uses it as a scoring-reuse threshold.
CONFORMANCE_SNR_FLOOR_DB = 60.0

if sys.platform == "darwin":
    os.environ["NUMBA_THREADING_LAYER"] = "workqueue"
else:
    os.environ.setdefault("NUMBA_THREADING_LAYER", "omp")

from config import SCENARIOS

def decoder_row_key(decoder):
    """Stable identity key for a decoder tool."""
    return f"{decoder.tool_id}"


class Decoder:
    def __init__(self, name, binary_path, tool_id, lib_name_substr=None, lib_override=None, os_provided=False):
        self.name = name
        self.binary_path = binary_path
        self.tool_id = tool_id
        self.lib_override = lib_override
        self.lib_name_substr = lib_name_substr

        measure_bin = resolve_wrapper_target(binary_path) if binary_path else binary_path
        lib_path = lib_override or (find_linked_lib(measure_bin, lib_name_substr) if lib_name_substr else None)

        measured_path = None
        if os_provided:
            # Ships with the OS (Apple AAC): its codec lives in the dyld shared
            # cache / AudioCodecs.component, shared with other codecs and not
            # something an integrator budgets for. Same as a /System/ library:
            # zero, never the afconvert CLI stub.
            self.size = 0
        elif lib_path and not lib_override and is_system_library(lib_path):
            self.size = 0
        elif lib_path:
            self.size = get_binary_size(lib_path)
            measured_path = lib_path
        else:
            if is_system_library(measure_bin):
                self.size = 0
            else:
                self.size = get_binary_size(measure_bin) if measure_bin else 0
                measured_path = measure_bin if measure_bin and not is_system_library(measure_bin) else None

        sec_sizes = get_elf_section_sizes(measured_path) if measured_path else {"text": 0, "rodata": 0, "bss": 0, "data": 0}
        self.text_size = sec_sizes.get("text", 0)
        self.rodata_size = sec_sizes.get("rodata", 0)
        self.bss_size = sec_sizes.get("bss", 0)
        self.data_size = sec_sizes.get("data", 0)

    # Profiles the decoder was never written for. Asking for them would count a
    # missing feature as failed decodes.
    unsupported_profiles = ()

    def supports_profile(self, profile):
        return profile not in self.unsupported_profiles

    def get_decode_cmd(self, input_path, output_path):
        raise NotImplementedError

    def get_run_env(self):
        if not self.lib_override:
            return {}
        env = dict(os.environ)
        abs_lib = os.path.abspath(self.lib_override)
        lib_dir = os.path.dirname(abs_lib)
        if sys.platform == "darwin":
            env["DYLD_LIBRARY_PATH"] = lib_dir + os.pathsep + env.get("DYLD_LIBRARY_PATH", "")
            env["DYLD_INSERT_LIBRARIES"] = abs_lib
        else:
            env["LD_LIBRARY_PATH"] = lib_dir + os.pathsep + env.get("LD_LIBRARY_PATH", "")
            env["LD_PRELOAD"] = (abs_lib + " " + env.get("LD_PRELOAD", "")).strip()
        return env


class FAADDecoder(Decoder):
    def __init__(self, name, binary_path, tool_id="faad", lib_override=None, is_faad3=False):
        super().__init__(name, binary_path, tool_id, lib_name_substr="libfaad", lib_override=lib_override)
        self.is_faad3 = is_faad3 or "faad3" in tool_id.lower()

    def get_decode_cmd(self, input_path, output_path):
        cmd = [self.binary_path, "-q"]
        if self.is_faad3:
            cmd.append("--strict")
        cmd.extend(["-o", output_path, input_path])
        return cmd


class FFmpegDecoder(Decoder):
    def __init__(self, name, binary_path, tool_id="ffmpeg_aac"):
        super().__init__(name, binary_path, tool_id, lib_name_substr=None)
        # The ffmpeg launcher and shared libavcodec hold every codec; size
        # only the AAC objects when the install exposes them.
        aac = ffmpeg_aac_footprint(binary_path, "decoder")
        if aac:
            self.text_size, self.rodata_size = aac["text"], aac["rodata"]
            self.bss_size, self.data_size = aac["bss"], aac["data"]
            self.size = aac["text"] + aac["rodata"] + aac["data"]

    def get_decode_cmd(self, input_path, output_path):
        return [self.binary_path, "-y", "-i", input_path, "-sample_fmt", "s16", output_path]


class AFConvertDecoder(Decoder):
    # Without a layout afconvert writes surround in AAC's order, center first.
    # These are the WAVE order, which the other decoders write.
    WAVE_LAYOUTS = {3: "MPEG_3_0_A", 4: "MPEG_4_0_A", 5: "MPEG_5_0_A", 6: "MPEG_5_1_A", 8: "WAVE_7_1"}

    def __init__(self, name, binary_path, tool_id="afconvert"):
        super().__init__(name, binary_path, tool_id, lib_name_substr="AudioToolbox", os_provided=True)

    def get_decode_cmd(self, input_path, output_path):
        cmd = [self.binary_path, "-f", "WAVE", "-d", "LEI16"]
        layout = self.WAVE_LAYOUTS.get(self._channels(input_path))
        if layout:
            cmd += ["-l", layout]
        return cmd + [input_path, output_path]

    @staticmethod
    def _channels(path):
        afinfo = shutil.which("afinfo")
        if not afinfo:
            return 0
        try:
            out = subprocess.run([afinfo, path], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            return 0
        m = re.search(r"(\d+) ch,", out)
        return int(m.group(1)) if m else 0


class HelixAACDecoder(Decoder):
    unsupported_profiles = ("usac",)

    def __init__(self, name, binary_path, tool_id="helix_aac"):
        super().__init__(name, binary_path, tool_id, lib_name_substr=None)
        self.requires_adts = True

    def get_decode_cmd(self, input_path, output_path):
        return [self.binary_path, input_path, output_path]


class IttiamAACDecoder(Decoder):
    def __init__(self, name, binary_path, tool_id="xaac_dec"):
        super().__init__(name, binary_path, tool_id, lib_name_substr="libxaacdec")
        self.requires_adts = False

    def get_decode_cmd(self, input_path, output_path):
        return [self.binary_path, f"-ifile:{input_path}", f"-ofile:{output_path}"]


class FDKDecoder(Decoder):
    """Wraps scripts/fdkdec (AOSP's FDK decoder): decodes MP4/M4A via
    TT_MP4_RAW + FAAC's mp4read.c for gapless trim, or raw ADTS via
    TT_MP4_ADTS. fdkdec writes the gapless-trimmed decode straight to
    output_path, so no wrapper is needed. (Older builds also wrote an
    untrimmed "<stem>_raw.wav" unconditionally; it is now opt-in via --raw,
    but cleanup still removes one if a stale binary produces it.)"""
    def __init__(self, name, binary_path, tool_id="fdk_aac_dec"):
        super().__init__(name, binary_path, tool_id, lib_name_substr="libfdk-aac")

    def get_decode_cmd(self, input_path, output_path):
        return [self.binary_path, input_path, output_path]


import tempfile
import wave

def probe_decoder_capability(decoder):
    """Probes whether a decoder binary exists and is capable of decoding."""
    if not decoder.binary_path:
        return False
    if not os.path.exists(decoder.binary_path):
        return True

    ffmpeg_bin = get_ffmpeg_path()
    if not ffmpeg_bin:
        return True

    with tempfile.TemporaryDirectory() as td:
        dummy_wav = os.path.join(td, "test_ref.wav")
        dummy_aac = os.path.join(td, "test.aac")
        dummy_out = os.path.join(td, "test_out.wav")

        try:
            with wave.open(dummy_wav, "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(44100)
                w.writeframes(b"\x00\x00" * 44100)

            cmd_enc = [ffmpeg_bin, "-y", "-i", dummy_wav, "-c:a", "aac", "-b:a", "64k", "-ac", "2", dummy_aac]
            res_enc = safe_run(cmd_enc, capture_output=True, check=False)
            if res_enc.returncode != 0 or not os.path.exists(dummy_aac):
                return True

            bitstream_input = dummy_aac
            if getattr(decoder, "requires_adts", False):
                demux_aac = os.path.join(td, "test_demux.aac")
                cmd_demux = [ffmpeg_bin, "-y", "-i", dummy_aac, "-c:a", "copy", demux_aac]
                res_demux = safe_run(cmd_demux, capture_output=True, check=False)
                if res_demux.returncode == 0 and os.path.exists(demux_aac):
                    bitstream_input = demux_aac

            cmd_dec = decoder.get_decode_cmd(bitstream_input, dummy_out)
            res_dec, _duration, _ram = measure_peak_ram(cmd_dec, env=decoder.get_run_env() or None)

            return res_dec.returncode == 0 and os.path.exists(dummy_out) and os.path.getsize(dummy_out) > 0
        except Exception:
            return True


@lru_cache(maxsize=1)
def default_faad3_path():
    """Return the merged FAAD3 binary used for scoring."""
    bench_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    faac_root = os.environ.get("FAAC_SRC", os.path.join(bench_root, "..", "faac"))
    build_dir = os.environ.get("FAAC_BUILD_DIR", os.path.join(faac_root, "build"))
    binary = os.path.join(build_dir, "frontend", "faad")
    if os.path.isfile(binary) and os.access(binary, os.X_OK):
        return binary
    raise RuntimeError(f"FAAD3 is unavailable at {binary}; build FAAC/FAAD3 or use --decoder ffmpeg")


def resolve_scoring_decoder(decoder_type="auto", decoder_bin=None, lib_override=None):
    """Returns (instance, decoder type, binary) for the decoder that scores a run.

    "auto" scores with the run's own FAAD3 when decoder_bin is one (the caller
    passes it only when the baseline and the candidate both ship a FAAD3), and
    with the merged FAAD3 build otherwise. Any other type is used as given."""
    if (decoder_type or "auto").lower().strip() != "auto":
        return get_decoder_instance(decoder_type, binary_path=decoder_bin, lib_override=lib_override), decoder_type, decoder_bin
    if decoder_bin:
        inst = get_decoder_instance("faad", binary_path=decoder_bin, lib_override=lib_override)
        if inst.is_faad3:
            return inst, "faad", decoder_bin
    faad3 = default_faad3_path()
    return get_decoder_instance("faad", binary_path=faad3, lib_override=lib_override), "faad", faad3


def get_decoder_instance(decoder_type="ffmpeg", binary_path=None, lib_override=None, version=None):
    """Instantiates a Decoder instance for a given decoder type or binary path."""
    decoder_type = (decoder_type or "ffmpeg").lower().strip()

    if decoder_type in ("ffmpeg", "ffmpeg_aac"):
        f_bin = binary_path or get_ffmpeg_path()
        ver = version
        if not ver and f_bin and os.path.exists(f_bin):
            res = safe_run([f_bin, "-version"], capture_output=True, check=False)
            stdout_str = res.stdout if isinstance(res.stdout, str) else str(res.stdout or "")
            m = re.search(r"ffmpeg version (\S+)", stdout_str)
            ver = m.group(1) if m else None
        display_name = f"FFmpeg AAC {ver}" if ver else "FFmpeg AAC"
        return FFmpegDecoder(display_name, f_bin, "ffmpeg_aac")

    elif decoder_type in ("faad", "faad2", "faad3"):
        f_bin = binary_path or get_faad_path()
        raw_text = ""
        if f_bin and os.path.exists(f_bin):
            for flag in ["-h", "--help", "-v"]:
                try:
                    res = subprocess.run([f_bin, flag], capture_output=True, text=True, timeout=5)
                    raw_text += (res.stdout or "") + (res.stderr or "")
                except Exception:
                    pass
        is_faad3 = bool(re.search(r"FAAD 3", raw_text, re.IGNORECASE))
        base_name = "FAAD3" if is_faad3 else "FAAD"
        base_id = "faad3" if is_faad3 else "faad2"
        ver = version
        if not ver and f_bin and os.path.exists(f_bin):
            ver = probe_version(f_bin, ["-h", "--help", "-v"],
                                [r"\bFAAD\s+(\d+\.\d+(?:\.\d+)*(?:\s*\([0-9a-f]+\))?)",
                                 r"Freeware Advanced Audio Decoder\s*\(v?(\d+\.\d+(?:\.\d+)*)\)",
                                 r"FAAD2\s+v?(\d+\.\d+(?:\.\d+)*)",
                                 r"Decoder\s+V?(\d+\.\d+(?:\.\d+)*)",
                                 r"version\s+(\d+\.\d+(?:\.\d+)*)"])
        display_name = f"{base_name} {ver}" if ver else base_name
        return FAADDecoder(display_name, f_bin, base_id, lib_override=lib_override, is_faad3=is_faad3)

    elif decoder_type in ("helix", "helix_aac", "helix-aac-dec"):
        h_bin = binary_path
        if not h_bin:
            script_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            default_bin = os.path.join(script_root, "bin", "helix-aac-dec")
            if os.path.exists(default_bin):
                h_bin = default_bin
            else:
                build_script = os.path.join(script_root, "scripts", "build_helix_aac.sh")
                if os.path.exists(build_script):
                    try:
                        res = safe_run([build_script], capture_output=True, check=False)
                        if res.returncode == 0 and res.stdout.strip() and os.path.exists(res.stdout.strip()):
                            h_bin = res.stdout.strip()
                    except Exception:
                        pass
        ver = version
        if not ver and h_bin and os.path.exists(h_bin):
            ver = probe_version(h_bin, ["--version", "-v", "-h"], [r"Helix AAC Decoder v?(\d+\.\d+(?:\.\d+)*)"])
        display_name = f"Helix AAC {ver}" if ver else "Helix AAC"
        return HelixAACDecoder(display_name, h_bin, "helix_aac")

    elif decoder_type in ("fdkdec", "fdk", "fdk_aac", "fdk_aac_dec"):
        f_bin = binary_path
        if not f_bin:
            f_bin = get_fdkdec_path()
        ver = version
        if not ver and f_bin and os.path.exists(f_bin):
            # Builds against the system's library name its version instead.
            ver = probe_version(f_bin, ["-v", "--version"], [r"(AOSP \d{4}-\d{2})", r"libfdk-aac\s+(\d+\.\d+(?:\.\d+)*)"])
        display_name = f"FDK {ver}" if ver and ver.startswith("AOSP") else f"FDK AAC {ver}" if ver else "FDK AAC"
        return FDKDecoder(display_name, f_bin, "fdk_aac_dec")

    elif decoder_type in ("xaac", "xaacdec", "libxaac", "ittiam", "ittiam_aac"):
        x_bin = binary_path
        if not x_bin:
            script_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            default_bin = os.path.join(script_root, "bin", "xaacdec")
            if os.path.exists(default_bin):
                x_bin = default_bin
            else:
                build_script = os.path.join(script_root, "scripts", "build_libxaac.sh")
                if os.path.exists(build_script):
                    try:
                        res = safe_run([build_script], capture_output=True, check=False)
                        if res.returncode == 0 and os.path.exists(default_bin):
                            x_bin = default_bin
                    except Exception:
                        pass
                if not x_bin:
                    x_bin = shutil.which("xaacdec")
        ver = version
        if not ver and x_bin and os.path.exists(x_bin):
            ver = probe_version(x_bin, ["--version"], [r"libxaac (\d+\.\d+(?:\.\d+)*)"])
        display_name = f"Ittiam AAC {ver}" if ver else "Ittiam AAC"
        return IttiamAACDecoder(display_name, x_bin, "xaac_dec")

    elif decoder_type in ("afconvert", "apple"):
        a_bin = binary_path or shutil.which("afconvert")
        ver = version
        if not ver and a_bin and os.path.exists(a_bin):
            ver = probe_version(a_bin, ["-h"], [r"afconvert\s+version\s+(\d+\.\d+(?:\.\d+)*)", r"version\s+(\d+\.\d+(?:\.\d+)*)"])
            if not ver and sys.platform == "darwin":
                try:
                    import platform
                    mac_v = platform.mac_ver()[0]
                    if mac_v:
                        ver = mac_v
                except Exception:
                    pass
        display_name = f"Apple AAC {ver}" if ver else "Apple AAC"
        return AFConvertDecoder(display_name, a_bin, "afconvert")

    else:
        # If binary_path is provided directly or decoder_type is a file path
        if os.path.exists(decoder_type):
            # Infer type from binary filename
            base = os.path.basename(decoder_type).lower()
            if "faad" in base:
                return get_decoder_instance("faad", binary_path=decoder_type, lib_override=lib_override, version=version)
            elif "helix" in base:
                return get_decoder_instance("helix", binary_path=decoder_type, version=version)
            elif "fdk" in base:
                return get_decoder_instance("fdkdec", binary_path=decoder_type, version=version)
            elif "afconvert" in base:
                return get_decoder_instance("afconvert", binary_path=decoder_type, version=version)
            else:
                return get_decoder_instance("ffmpeg", binary_path=decoder_type, version=version)
        raise ValueError(f"Unknown decoder type or invalid binary path: {decoder_type}")


def detect_decoders(args):
    decoders = []
    existing_names = set()
    existing_ids = set()

    faad_bins = flatten_arg_list(getattr(args, "faad_bin", None))
    faad_libs = flatten_arg_list(getattr(args, "faad_lib", None))
    faad_vers = flatten_arg_list(getattr(args, "faad_bin_version", None))
    if not faad_bins:
        faad_path = get_faad_path()
        if faad_path:
            faad_bins = [faad_path]

    for idx, f_bin in enumerate(faad_bins):
        f_lib = faad_libs[idx] if idx < len(faad_libs) else None
        ver = faad_vers[idx] if idx < len(faad_vers) else None
        dec = get_decoder_instance("faad", binary_path=f_bin, lib_override=f_lib, version=ver)
        name, tool_id = make_unique_name_and_id(dec.name.rsplit(" ", 1)[0] if " " in dec.name else dec.name,
                                                dec.name.rsplit(" ", 1)[1] if " " in dec.name else None,
                                                dec.tool_id, existing_names, existing_ids)
        dec.name = name
        dec.tool_id = tool_id
        if probe_decoder_capability(dec):
            decoders.append(dec)

    ffmpeg_raw = getattr(args, "ffmpeg_bin", None)
    if isinstance(ffmpeg_raw, list):
        ffmpeg_bin = ffmpeg_raw[0] if ffmpeg_raw else None
    else:
        ffmpeg_bin = ffmpeg_raw or get_ffmpeg_path()

    if ffmpeg_bin and os.path.exists(ffmpeg_bin):
        dec = get_decoder_instance("ffmpeg", binary_path=ffmpeg_bin)
        name, tool_id = make_unique_name_and_id(dec.name.rsplit(" ", 1)[0] if " " in dec.name else dec.name,
                                                dec.name.rsplit(" ", 1)[1] if " " in dec.name else None,
                                                dec.tool_id, existing_names, existing_ids)
        dec.name = name
        dec.tool_id = tool_id
        if probe_decoder_capability(dec):
            decoders.append(dec)

    afconvert_bin = getattr(args, "afconvert_bin", None) or shutil.which("afconvert")
    if afconvert_bin and os.path.exists(afconvert_bin):
        dec = get_decoder_instance("afconvert", binary_path=afconvert_bin)
        name, tool_id = make_unique_name_and_id(dec.name.rsplit(" ", 1)[0] if " " in dec.name else dec.name,
                                                dec.name.rsplit(" ", 1)[1] if " " in dec.name else None,
                                                dec.tool_id, existing_names, existing_ids)
        dec.name = name
        dec.tool_id = tool_id
        if probe_decoder_capability(dec):
            decoders.append(dec)

    helix_bins = flatten_arg_list(getattr(args, "helix_bin", None))
    if not helix_bins:
        script_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        default_bin = os.path.join(script_root, "bin", "helix-aac-dec")
        if os.path.exists(default_bin):
            helix_bins = [default_bin]
        else:
            build_script = os.path.join(script_root, "scripts", "build_helix_aac.sh")
            if os.path.exists(build_script):
                try:
                    res = safe_run([build_script], capture_output=True, check=False)
                    if res.returncode == 0 and res.stdout.strip() and os.path.exists(res.stdout.strip()):
                        helix_bins = [res.stdout.strip()]
                except Exception:
                    pass

    for h_bin in helix_bins:
        if os.path.exists(h_bin):
            dec = get_decoder_instance("helix", binary_path=h_bin)
            name, tool_id = make_unique_name_and_id(dec.name.rsplit(" ", 1)[0] if " " in dec.name else dec.name,
                                                    dec.name.rsplit(" ", 1)[1] if " " in dec.name else None,
                                                    dec.tool_id, existing_names, existing_ids)
            dec.name = name
            dec.tool_id = tool_id
            if probe_decoder_capability(dec):
                decoders.append(dec)

    fdkdec_bins = flatten_arg_list(getattr(args, "fdkdec_bin", None))
    if not fdkdec_bins:
        fdkdec_bins = [b for b in [get_fdkdec_path()] if b]

    for f_bin in fdkdec_bins:
        if os.path.exists(f_bin):
            dec = get_decoder_instance("fdkdec", binary_path=f_bin)
            name, tool_id = make_unique_name_and_id(dec.name.rsplit(" ", 1)[0] if " " in dec.name else dec.name,
                                                    dec.name.rsplit(" ", 1)[1] if " " in dec.name else None,
                                                    dec.tool_id, existing_names, existing_ids)
            dec.name = name
            dec.tool_id = tool_id
            if probe_decoder_capability(dec):
                decoders.append(dec)

    xaac_dec_bins = flatten_arg_list(getattr(args, "xaac_dec_bin", None))
    if not xaac_dec_bins:
        script_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        default_bin = os.path.join(script_root, "bin", "xaacdec")
        if os.path.exists(default_bin):
            xaac_dec_bins = [default_bin]
        else:
            build_script = os.path.join(script_root, "scripts", "build_libxaac.sh")
            if os.path.exists(build_script):
                try:
                    res = safe_run([build_script], capture_output=True, check=False)
                    if res.returncode == 0 and os.path.exists(default_bin):
                        xaac_dec_bins = [default_bin]
                except Exception:
                    pass
            if not xaac_dec_bins:
                which_xaac = shutil.which("xaacdec")
                if which_xaac:
                    xaac_dec_bins = [which_xaac]

    for x_bin in xaac_dec_bins:
        if os.path.exists(x_bin):
            dec = get_decoder_instance("xaac", binary_path=x_bin)
            name, tool_id = make_unique_name_and_id(dec.name.rsplit(" ", 1)[0] if " " in dec.name else dec.name,
                                                    dec.name.rsplit(" ", 1)[1] if " " in dec.name else None,
                                                    dec.tool_id, existing_names, existing_ids)
            dec.name = name
            dec.tool_id = tool_id
            if probe_decoder_capability(dec):
                decoders.append(dec)

    return decoders


# Row fields of the decoders that score (utils.scoring_decoder).
SCORING_DECODER_IDS = {"ffmpeg": "ffmpeg_aac", "fdk": "fdk_aac_dec"}
SCORING_DECODER_NAMES = {"ffmpeg": "FFmpeg AAC", "fdk": "FDK AAC"}


def get_conformance_ref_wav(aac_path, cache_dir, profile="lc"):
    """The scoring decoder's decode of aac_path (utils.scoring_decoder), cached by content hash so every
    decoder under test in a run reuses the same one conformance reference
    instead of re-decoding it once per decoder."""
    if not cache_dir or not aac_path or not os.path.exists(aac_path):
        return None
    os.makedirs(cache_dir, exist_ok=True)
    import hashlib
    key = hashlib.sha1(os.path.abspath(aac_path).encode()).hexdigest()[:16]
    cached = os.path.join(cache_dir, f"conformance_ref_{key}.wav")
    if os.path.exists(cached):
        return cached
    # Must end in .wav: ffmpeg infers the muxer from the output extension,
    # and a bare ".tmp<pid>" suffix makes it refuse to write anything.
    tmp = os.path.join(cache_dir, f"conformance_ref_{key}.tmp{os.getpid()}.wav")
    ffmpeg_bin = get_ffmpeg_path() or "ffmpeg"
    try:
        if scoring_decoder(profile) == "fdk":
            decoded = fdk_decode(aac_path, tmp)[0]
        else:
            decoded = safe_run([ffmpeg_bin, "-y", "-i", aac_path, "-sample_fmt", "s16", tmp],
                               capture_output=True, check=False).returncode == 0
        if decoded and os.path.exists(tmp):
            try:
                os.replace(tmp, cached)
            except OSError:
                # Concurrent worker won the race (SMB can EEXIST on rename);
                # their identical file is already in place.
                if not os.path.exists(cached):
                    raise
            return cached
    except Exception:
        pass
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return None


def get_conformance_ref_offset(ref_path, conf_ref_wav, cache_dir):
    """Sample offset of the cached reference decode vs the original
    source WAV, disk-cached by (ref_path, conf_ref_wav) like
    get_conformance_ref_wav so it is computed once per bitstream and every
    decoder under test in a run reuses it, instead of each one
    cross-correlating its own output against the original from scratch.
    Returns (lag_samples, lag_ms), either possibly None on failure."""
    if not cache_dir or not ref_path or not conf_ref_wav or not os.path.exists(ref_path) or not os.path.exists(conf_ref_wav):
        return None, None
    os.makedirs(cache_dir, exist_ok=True)
    import hashlib
    import json
    key = hashlib.sha1(f"{os.path.abspath(ref_path)}|{os.path.abspath(conf_ref_wav)}".encode()).hexdigest()[:16]
    cached = os.path.join(cache_dir, f"conformance_offset_{key}.json")
    if os.path.exists(cached):
        try:
            with open(cached) as f:
                data = json.load(f)
            return data.get("lag_samples"), data.get("lag_ms")
        except Exception:
            pass

    lag_samples, lag_ms = measure_delay_offset(ref_path, conf_ref_wav)
    tmp = cached + f".tmp{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            json.dump({"lag_samples": lag_samples, "lag_ms": lag_ms}, f)
        os.replace(tmp, cached)
    except Exception:
        pass
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return lag_samples, lag_ms


def _last_line(output):
    """Last line a tool wrote, where the reason for a failure usually is."""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    lines = [line.strip() for line in (output or "").replace("\r", "\n").split("\n") if line.strip()]
    return lines[-1][:200] if lines else ""


def time_decode_once(decoder, bitstream_input, output_dir):
    """Measure the full CLI, including WAV writes; inspect output after timing."""
    import soundfile as sf
    scratch = os.path.join(output_dir, f"speed_scratch_{os.getpid()}_{threading.get_ident()}.wav")
    try:
        _remove_stale(scratch)
        command = decoder.get_decode_cmd(bitstream_input, scratch)
        res, seconds, rss = measure_peak_ram(command, env=decoder.get_run_env() or None)
        if res.returncode != 0 or not os.path.exists(scratch):
            raise RuntimeError(f"exit code {res.returncode}: {_last_line(res.stderr) or 'no error message'}")
        # A decoder can exit 0 yet leave a WAV the strict parser rejects
        # (e.g. a header declaring more data than was written). That is a
        # failed timing for this job, not a reason to abort the whole run.
        try:
            info = sf.info(scratch)
            pcm_bytes = wav_pcm_info(scratch)["pcm_bytes"]
        except (ValueError, sf.LibsndfileError) as exc:
            raise RuntimeError(f"Decoder wrote an unreadable WAV ({os.path.getsize(scratch)} bytes): {exc}") from exc
        return {"milliseconds": seconds * 1000.0, "peak_rss_kb": rss,
                "command": command, "output_bytes": os.path.getsize(scratch),
                "pcm_bytes": pcm_bytes,
                "output_info": {"rate": info.samplerate, "channels": info.channels,
                                "frames": info.frames, "subtype": info.subtype}}
    finally:
        _remove_stale(scratch)


def measure_decode_speed(decoder, bitstream_input, output_dir, iterations, audio_duration, warmups=0,
                         raise_errors=False):
    """Retain every measured latency, with warmups explicitly excluded. A failed
    decode gives None, or its error with raise_errors."""
    if iterations < 1 or (iterations == 1 and warmups == 0):
        return None
    measured, cold = [], []
    try:
        for i in range(warmups + iterations):
            sample = time_decode_once(decoder, bitstream_input, output_dir)
            (cold if i < warmups else measured).append(sample)
    except (RuntimeError, OSError):
        if raise_errors:
            raise
        return None
    latencies = [r["milliseconds"] for r in measured]
    mean = statistics.mean(latencies)
    pcm_bytes = measured[0].get("pcm_bytes", max(0, measured[0]["output_bytes"] - 44))
    return {"mean_ms": mean, "std_ms": statistics.pstdev(latencies),
            "median_ms": statistics.median(latencies), "best_ms": min(latencies),
            "samples_ms": latencies, "warmup_samples_ms": [r["milliseconds"] for r in cold],
            "samples": measured, "warmup_samples": cold,
            "xrt": audio_duration * 1000.0 / mean if audio_duration and mean > 0 else None,
            "mbps": pcm_bytes / (mean / 1000.0) / (1024 * 1024) if mean > 0 else None,
            "iterations": iterations}


SPEED_TARGET_SEC = 60.0
SPEED_PROTOCOL_VERSION = 3
# One name per workload: ffmpeg_probe caches durations by path, so a reused
# name would get the length of another clip.
_workload_ids = itertools.count()


def timing_file_identity(path):
    """Fingerprint the executable and shared library, not just their names."""
    if not path:
        return None
    path = os.path.realpath(path)
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        return {"path": path, "sha256": digest.hexdigest()}
    except OSError:
        return {"path": path, "sha256": None}


def resolved_decoder_library(decoder):
    if decoder.lib_override:
        return os.path.realpath(decoder.lib_override)
    binary = resolve_wrapper_target(decoder.binary_path)
    if os.path.realpath(binary) != os.path.realpath(decoder.binary_path):
        return None  # A wrapper can change loader paths; require an explicit library.
    name = decoder.lib_name_substr
    if not name:
        return None
    if sys.platform != "darwin":
        return find_linked_lib(binary, name)
    # otool -L reports @rpath rather than the loaded file for Meson builds.
    try:
        linked = subprocess.run(["otool", "-L", binary], capture_output=True, text=True, check=True).stdout
        entry = next(line.strip().split(" ")[0] for line in linked.splitlines()[1:] if name in line)
        directory = os.path.dirname(os.path.abspath(binary))
        def expand(path):
            return path.replace("@loader_path", directory).replace("@executable_path", directory)
        candidates = [os.path.join(d, os.path.basename(entry))
                      for d in os.environ.get("DYLD_LIBRARY_PATH", "").split(os.pathsep) if d]
        if entry.startswith("@rpath/"):
            loads = subprocess.run(["otool", "-l", binary], capture_output=True, text=True, check=True).stdout
            rpaths = re.findall(r"cmd LC_RPATH\s+cmdsize \d+\s+path (.*?) \(offset \d+\)", loads)
            candidates.extend(os.path.join(expand(rpath), entry[len("@rpath/"):]) for rpath in rpaths)
        else:
            candidates.append(expand(entry))
        return next((os.path.realpath(p) for p in candidates if os.path.isfile(p)), None)
    except (OSError, subprocess.CalledProcessError, StopIteration):
        return None


def decoder_timing_protocol(decoder, source, iterations, target_seconds, workers):
    binary = resolve_wrapper_target(decoder.binary_path)
    library = resolved_decoder_library(decoder)
    return {"version": SPEED_PROTOCOL_VERSION, "statistic": "median", "warmups": 1,
            "iterations": iterations, "target_audio_seconds": target_seconds,
            "workers": workers, "mode": "serial" if workers == 1 else "concurrent",
            "platform": platform.platform(), "binary": timing_file_identity(decoder.binary_path),
            "target_binary": timing_file_identity(binary),
            "library": timing_file_identity(library),
            "library_resolution": "resolved" if library else "unresolved or static/system/wrapper",
            "input": timing_file_identity(source)}


@contextmanager
def prepared_decode_input(decoder, source, output_dir, target_seconds=SPEED_TARGET_SEC):
    """Stream-copy a timing workload before measurements, and clean it up."""
    if target_seconds <= 0:
        raise ValueError("target_seconds must be positive")
    paths = []
    did_loop = False
    current = source
    tag = f"{os.getpid()}_{next(_workload_ids)}"
    try:
        if getattr(decoder, "requires_adts", False) and source.lower().endswith((".m4a", ".mp4")):
            current = os.path.join(output_dir, f"speed_demux_{tag}.aac")
            paths.append(current)
            res = safe_run([get_ffmpeg_path() or "ffmpeg", "-y", "-v", "error", "-i", source,
                            "-c:a", "copy", current], capture_output=True, check=False)
            if res.returncode != 0:
                raise RuntimeError("Timing demux failed")
        one_pass = ffmpeg_probe(current)
        if not one_pass or one_pass <= 0:
            raise RuntimeError("Cannot determine timing input duration")
        duration = one_pass
        if one_pass < target_seconds:
            looped = os.path.join(output_dir, f"speed_loop_{tag}{os.path.splitext(current)[1]}")
            paths.append(looped)
            res = safe_run([get_ffmpeg_path() or "ffmpeg", "-y", "-v", "error", "-stream_loop",
                            str(math.ceil(target_seconds / one_pass) - 1), "-i", current,
                            "-c:a", "copy", looped], capture_output=True, check=False)
            duration = ffmpeg_probe(looped) if res.returncode == 0 else None
            if not duration or duration <= one_pass:
                raise RuntimeError("Timing stream-copy loop failed")
            current = looped
            did_loop = True
        yield {"path": current, "scale": one_pass / duration,
               "source_duration_seconds": one_pass, "timed_duration_seconds": duration,
               "looped": did_loop}
    finally:
        for path in paths:
            if os.path.exists(path):
                os.remove(path)


# Decoders differ by a few percent in how much they trim from a looped clip.
TIMED_LENGTH_MIN = 0.9


def _check_timed_length(samples, expected_seconds):
    """A decoder can exit 0 and leave audio out, which would count as speed."""
    for sample in samples:
        info = sample["output_info"]
        seconds = info["frames"] / info["rate"]
        if seconds < TIMED_LENGTH_MIN * expected_seconds:
            raise RuntimeError(f"wrote {seconds:.1f} of {expected_seconds:.1f} seconds of audio")


def time_decoder_serial(decoder, res_item, output_dir, iterations,
                        target_seconds=SPEED_TARGET_SEC, return_stats=False):
    """Time one decoder job. The caller may run jobs concurrently. Raises
    RuntimeError or OSError with the reason when there is no usable timing."""
    source = res_item.get("aac_path")
    if not source or not os.path.exists(source):
        raise RuntimeError("the encoded file is missing")
    with prepared_decode_input(decoder, source, output_dir, target_seconds) as prepared:
        stats = measure_decode_speed(decoder, prepared["path"], output_dir, iterations, 0, warmups=1,
                                     raise_errors=True)
        if not stats:
            raise RuntimeError("too few iterations to time")
        scale = prepared["scale"]
        # The probed length of raw AAC is a guess from the bitrate, so the clip's
        # own length times the number of loops is what the output has to reach.
        audio_duration = res_item.get("audio_duration")
        if audio_duration:
            _check_timed_length(stats["samples"], audio_duration / scale)
        stats["unscaled_samples_ms"] = stats["samples_ms"]
        stats["samples_ms"] = [ms * scale for ms in stats["samples_ms"]]
        for key in ("best_ms", "mean_ms", "median_ms", "std_ms"):
            stats[key] *= scale
        stats["source_duration_seconds"] = prepared["source_duration_seconds"]
        stats["timed_duration_seconds"] = prepared["timed_duration_seconds"]
        stats["scale"] = scale
        return stats if return_stats else stats["best_ms"]


def _raw_sibling(path):
    """The untrimmed "<stem>_raw.wav" that fdkdec writes beside its output."""
    return os.path.splitext(path)[0] + "_raw.wav"


def _remove_stale(path):
    """Decoders differ on clobbering (FAAD3 refuses to overwrite, others vary
    in flag spelling), so clear leftovers from earlier runs before decoding."""
    for p in (path, _raw_sibling(path)):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


DECODE_SCORE_FIELDS = ("snr_db", "ic_err", "conformance_snr_db", "alignment_delay_ms",
                       "gapless_offset_samples", "gapless_length_delta", "mos", "mos_source",
                       "duration_mismatch")


def process_decoder_task(decoder, res_item, output_dir, skip_mos=False, ref_cache_dir=None, iterations=1, keep_decodes=False,
                         conformance_dir=None, score_cache=None):
    aac_path = res_item.get("aac_path")
    ref_path = res_item.get("ref_path")
    scenario_name = res_item["scenario"]
    sample = res_item["filename"]
    container = "ADTS" if aac_path and aac_path.lower().endswith((".aac", ".adts")) else "M4A"

    if not ref_path or not os.path.exists(ref_path):
        cfg = SCENARIOS.get(scenario_name, {})
        if cfg:
            external_data_dir = os.environ.get("EXTERNAL_DATA_DIR") or os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "external")
            fallback_ref = os.path.join(corpus_dir(cfg, external_data_dir), sample)
            if os.path.exists(fallback_ref):
                ref_path = fallback_ref

    if not aac_path or not os.path.exists(aac_path):
        return {
            "tool": decoder.name,
            "row_key": decoder_row_key(decoder),
            "encoder_row_key": res_item["row_key"],
            "scenario": scenario_name,
            "filename": sample,
            "profile": res_item.get("profile", "lc"),
            "duration": 0,
            "audio_duration": None,
            "decode_valid": False,
            "decode_error": "Input bitstream missing",
            "snr_db": None,
            "mos_source": None,
            "conformance_snr_db": None,
            "alignment_delay_ms": None,
            "gapless_offset_samples": None,
            "gapless_length_delta": None,
            "container": container,
            "peak_ram_kb": None,
            "decoded_wav": None
        }

    output_filename = f"dec_{decoder_row_key(decoder)}_{res_item['row_key']}_{scenario_name}_{sample}.wav".replace(" ", "_")
    output_path = os.path.join(output_dir, output_filename)

    requires_adts = getattr(decoder, "requires_adts", False)
    temp_adts = None
    bitstream_input = aac_path

    if requires_adts and aac_path.lower().endswith((".m4a", ".mp4")):
        temp_adts = os.path.join(output_dir, f"demux_{decoder_row_key(decoder)}_{res_item['row_key']}_{scenario_name}_{sample}.aac".replace(" ", "_"))
        cmd_demux = [get_ffmpeg_path() or "ffmpeg", "-y", "-i", aac_path, "-c:a", "copy", temp_adts]
        try:
            res_demux = safe_run(cmd_demux, capture_output=True, check=False)
            if res_demux.returncode == 0 and os.path.exists(temp_adts) and os.path.getsize(temp_adts) > 0:
                bitstream_input = temp_adts
        except Exception:
            pass

    _remove_stale(output_path)
    cmd = decoder.get_decode_cmd(bitstream_input, output_path)

    try:
        res, duration, peak_ram_kb = measure_peak_ram(cmd, env=decoder.get_run_env() or None)

        if res.returncode != 0:
            stderr_text = res.stderr.decode(errors="replace") if isinstance(res.stderr, bytes) else (res.stderr or "")
            stderr_clean = stderr_text.strip()
            is_timeout = (res.returncode in (-124, 124, 252)) or ("timed out" in stderr_clean.lower()) or ("timeout" in stderr_clean.lower())
            if is_timeout:
                err_detail = "Timeout expired"
            elif res.returncode < 0 or res.returncode in (132, 134, 135, 136, 139):
                sig_num = -res.returncode if res.returncode < 0 else (res.returncode - 128)
                err_detail = f"Process terminated by signal {sig_num}"
            elif stderr_clean:
                stderr_tail = next((l for l in reversed(stderr_clean.splitlines()) if l.strip()), "")
                err_detail = f"exit code {res.returncode}: {stderr_tail}"
            else:
                err_detail = f"exit code {res.returncode}"

            return {
                "tool": decoder.name,
                "row_key": decoder_row_key(decoder),
                "encoder_row_key": res_item["row_key"],
                "scenario": scenario_name,
                "filename": sample,
                "profile": res_item.get("profile", "lc"),
                "duration": 0,
                "audio_duration": None,
                "decode_valid": False,
                "decode_error": "Timeout expired" if is_timeout else f"Decode failed: {err_detail}",
                "timeout": is_timeout,
                "snr_db": None,
                "mos_source": None,
                "conformance_snr_db": None,
                "alignment_delay_ms": None,
                "gapless_offset_samples": None,
                "gapless_length_delta": None,
                "container": container,
                "peak_ram_kb": None,
                "decoded_wav": None
            }

        valid, decode_err = decode_validate(output_path)
        snr_db = None
        ic_err_val = None
        conformance_snr_db = None
        alignment_delay_ms = None
        gapless_offset_samples = None
        gapless_length_delta = None
        mos_val = None
        mos_source = None
        mismatch_durations = None
        dec_channels = None
        mono_downmix = False
        speed_stats = None
        provenance = {}

        if valid:
            try:
                dec_channels = wav_pcm_info(output_path)["format"][1]
            except Exception:
                dec_channels = None

            cfg = SCENARIOS.get(scenario_name, {})
            v_rate = cfg.get("visqol_rate") or cfg.get("rate") or 48000
            v_channels = scenario_channels(cfg) if cfg else 2
            mode_str = cfg.get("mode", "audio")

            if v_channels >= 2 and dec_channels == 1:
                mono_downmix = True

            profile = res_item.get("profile", "lc")
            # A saved xHE-AAC row may carry the score of another decoder.
            encoder_mos = res_item.get("mos")
            if profile == "usac" and res_item.get("scoring_decoder") != scoring_decoder(profile):
                encoder_mos = None
            conf_ref_wav = score_key = cached = None
            if ref_path and os.path.exists(ref_path):
                conf_ref_wav = get_conformance_ref_wav(aac_path, conformance_dir or ref_cache_dir, profile)
                if score_cache:
                    score_key = score_cache.key(
                        "decoder", ref_path, output_path, conf_ref_wav, rate=v_rate, channels=v_channels,
                        mode=mode_str, skip_mos=skip_mos, encoder_mos=encoder_mos,
                        is_reference=decoder.tool_id == SCORING_DECODER_IDS[scoring_decoder(profile)])
                    cached = score_cache.get(score_key)

            if cached:
                (snr_db, ic_err_val, conformance_snr_db, alignment_delay_ms,
                 gapless_offset_samples, gapless_length_delta, mos_val, mos_source,
                 mismatch_durations) = (cached[k] for k in DECODE_SCORE_FIELDS)
                provenance = {k: cached[k] for k in ("scored_by_commit", "score_reused")}
            elif ref_path and os.path.exists(ref_path):
                # Codec-quality SNR vs the uncompressed source (includes the
                # encoder's own lossy error, not just decoder bugs).
                snr_db = compute_snr(ref_path, output_path)
                try:
                    ri, di = wav_pcm_info(ref_path), wav_pcm_info(output_path)
                    gapless_length_delta = (di["pcm_bytes"] // di["format"][3] -
                                            ri["pcm_bytes"] // ri["format"][3])
                except Exception:
                    gapless_length_delta = None

                if v_channels >= 2:
                    try:
                        import phase3_stereo
                        with tempfile.TemporaryDirectory() as td:
                            ref_wav_stereo = get_cached_ref_wav(ref_cache_dir or td, ref_path, 48000, v_channels) if ref_cache_dir else None
                            if not ref_wav_stereo:
                                ref_wav_stereo = os.path.join(td, "ref_stereo.wav")
                                if not wav_conv(ref_path, ref_wav_stereo, rate=48000, channels=v_channels):
                                    ref_wav_stereo = ref_path

                            dec_wav_stereo = os.path.join(td, "dec_stereo.wav")
                            if not wav_conv(output_path, dec_wav_stereo, rate=48000, channels=v_channels):
                                dec_wav_stereo = output_path

                            ic_err_val = phase3_stereo.coherence_error(ref_wav_stereo, dec_wav_stereo)
                    except Exception:
                        ic_err_val = None

                # The scoring decoder (FFmpeg, or FDK for xHE-AAC) IS the
                # conformance reference; every other decoder is measured
                # against it, the same way as the
                # codec-quality snr_db above but against the reference
                # *decode* rather than the source WAV -- this isolates
                # decoder bugs from encoder lossy-compression error. That
                # reference decode is produced/cached once per bitstream (by
                # the encoder phase, or here on first use) and reused by
                # every decoder under test in this run rather than
                # re-decoded per decoder.
                base_lag, base_lag_ms = (None, None)
                if conf_ref_wav:
                    # The reference decode's own offset vs the original is
                    # also computed once per bitstream and cached; every
                    # decoder's alignment vs the original is then this base
                    # offset plus its own (much cheaper, already-aligned)
                    # offset vs the reference decode, instead of each decoder
                    # re-correlating a full window against the original.
                    base_lag, base_lag_ms = get_conformance_ref_offset(ref_path, conf_ref_wav, conformance_dir or ref_cache_dir)

                if decoder.tool_id == SCORING_DECODER_IDS[scoring_decoder(profile)]:
                    conformance_snr_db = "ref"
                    gapless_offset_samples, alignment_delay_ms = base_lag, base_lag_ms
                    if not skip_mos and encoder_mos is not None:
                        # This *is* the decode the encoder phase already
                        # scored -- reuse that MOS instead of re-scoring it.
                        mos_val, mos_source = encoder_mos, "inherited"
                else:
                    rel_lag, rel_lag_ms = (None, None)
                    if conf_ref_wav:
                        conformance_snr_db = compute_snr(conf_ref_wav, output_path)
                        rel_lag, rel_lag_ms = measure_delay_offset(conf_ref_wav, output_path)

                    if base_lag is not None and rel_lag is not None:
                        gapless_offset_samples = base_lag + rel_lag
                        alignment_delay_ms = (base_lag_ms or 0.0) + (rel_lag_ms or 0.0)

                    if not skip_mos:
                        inherit_ok = (isinstance(conformance_snr_db, (int, float))
                                      and conformance_snr_db >= CONFORMANCE_SNR_FLOOR_DB
                                      and encoder_mos is not None
                                      and durations_match(conf_ref_wav, output_path))
                        if inherit_ok:
                            # Perceptually identical to the reference decode
                            # already scored in the encoder phase -- reuse
                            # its MOS instead of launching a fresh scorer.
                            mos_val, mos_source = encoder_mos, "inherited"
                        else:
                            mos_source = "scored"
                            try:
                                with tempfile.TemporaryDirectory() as td:
                                    ref_wav = get_cached_ref_wav(ref_cache_dir or td, ref_path, v_rate, v_channels) if ref_cache_dir else None
                                    if not ref_wav:
                                        ref_wav = os.path.join(td, "ref_conv.wav")
                                        if not wav_conv(ref_path, ref_wav, rate=v_rate, channels=v_channels):
                                            ref_wav = ref_path

                                    dec_wav = os.path.join(td, "dec_conv.wav")
                                    if not wav_conv(output_path, dec_wav, rate=v_rate, channels=v_channels):
                                        dec_wav = output_path

                                    if not durations_match(ref_wav, dec_wav):
                                        ref_dur, dec_dur = ffmpeg_probe(ref_wav), ffmpeg_probe(dec_wav)
                                        # A truncated/extended decode can't be aligned for scoring;
                                        # treat it as a failure (lowest MOS) rather than a scorer error.
                                        print(f"Duration mismatch: encoder={res_item['row_key']} decoder={decoder.name} "
                                              f"{scenario_name}/{sample} ref={ref_dur:.3f}s decoded={dec_dur:.3f}s")
                                        mos_val, mos_source = 1.0, "duration_mismatch"
                                        mismatch_durations = {"ref_s": ref_dur, "decoded_s": dec_dur}
                                    else:
                                        import phase2_mos
                                        mos_val, _backend = phase2_mos.score_wav_pair(ref_wav, dec_wav, mode_str=mode_str)
                            except Exception as e:
                                print(f"Decoder MOS calculation failed for {scenario_name}/{sample}: {e}")

                if score_key and conf_ref_wav and (skip_mos or mos_val is not None):
                    kept = score_cache.put(score_key, dict(zip(DECODE_SCORE_FIELDS, (
                        snr_db, ic_err_val, conformance_snr_db, alignment_delay_ms,
                        gapless_offset_samples, gapless_length_delta, mos_val, mos_source,
                        mismatch_durations))))
                    provenance = {k: kept[k] for k in ("scored_by_commit", "score_reused")}

        audio_duration = ffmpeg_probe(ref_path) if ref_path else None

        if valid and iterations > 1:
            speed_stats = measure_decode_speed(decoder, bitstream_input, output_dir, iterations, audio_duration)

        result = {
            "tool": decoder.name,
            "row_key": decoder_row_key(decoder),
            "encoder_row_key": res_item["row_key"],
            "scenario": scenario_name,
            "filename": sample,
            "profile": res_item.get("profile", "lc"),
            "container": container,
            "duration": duration,
            "audio_duration": audio_duration,
            "decode_valid": valid,
            "decode_error": decode_err,
            "mos": mos_val,
            "mos_source": mos_source,
            "duration_mismatch": mismatch_durations,
            "snr_db": snr_db,
            "ic_err": ic_err_val,
            "conformance_snr_db": conformance_snr_db,
            "alignment_delay_ms": alignment_delay_ms,
            "gapless_offset_samples": gapless_offset_samples,
            "gapless_length_delta": gapless_length_delta,
            "peak_ram_kb": peak_ram_kb,
            "decoded_wav": output_path if keep_decodes else None,
            "dec_channels": dec_channels,
            "mono_downmix": mono_downmix,
            "speed_mean_ms": speed_stats["mean_ms"] if speed_stats else None,
            "speed_std_ms": speed_stats["std_ms"] if speed_stats else None,
            "speed_xrt": speed_stats["xrt"] if speed_stats else None,
            "speed_mbps": speed_stats["mbps"] if speed_stats else None,
            **provenance,
        }

        return result
    except BaseException as e:
        detail = str(e)
        is_timeout = False
        if isinstance(e, subprocess.CalledProcessError):
            stderr_text = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
            if e.returncode == -124 or "timed out" in stderr_text.lower() or "timeout" in stderr_text.lower():
                is_timeout = True
            stderr_tail = next((l for l in reversed(stderr_text.splitlines()) if l.strip()), "")
            if stderr_tail:
                detail = f"exit code {e.returncode}: {stderr_tail}"
        elif "timed out" in detail.lower() or "timeout" in detail.lower():
            is_timeout = True

        err_msg = "Timeout expired" if is_timeout else f"Decode failed: {detail}"
        return {
            "tool": decoder.name,
            "row_key": decoder_row_key(decoder),
            "encoder_row_key": res_item["row_key"],
            "scenario": scenario_name,
            "filename": sample,
            "profile": res_item.get("profile", "lc"),
            "duration": 0,
            "audio_duration": None,
            "decode_valid": False,
            "decode_error": err_msg,
            "timeout": is_timeout,
            "snr_db": None,
            "mos_source": None,
            "conformance_snr_db": None,
            "alignment_delay_ms": None,
            "gapless_offset_samples": None,
            "gapless_length_delta": None,
            "container": container,
            "peak_ram_kb": None,
            "decoded_wav": None
        }
    finally:
        if temp_adts and os.path.exists(temp_adts):
            try:
                os.remove(temp_adts)
            except OSError:
                pass
        if not keep_decodes:
            for scratch in (output_path, _raw_sibling(output_path)):
                if os.path.exists(scratch):
                    try:
                        os.remove(scratch)
                    except OSError:
                        pass


def process_decoder_robustness_task(decoder, res_item, output_dir):
    aac_path = res_item.get("aac_path")
    if not aac_path or not os.path.exists(aac_path):
        return None

    scenario_name = res_item["scenario"]
    sample = res_item["filename"]

    requires_adts = getattr(decoder, "requires_adts", False)
    temp_adts = None
    bitstream_input = aac_path

    if requires_adts and aac_path.lower().endswith((".m4a", ".mp4")):
        temp_adts = os.path.join(output_dir, f"demux_rob_{decoder_row_key(decoder)}_{res_item['row_key']}_{scenario_name}_{sample}.aac".replace(" ", "_"))
        cmd_demux = [get_ffmpeg_path() or "ffmpeg", "-y", "-i", aac_path, "-c:a", "copy", temp_adts]
        try:
            res_demux = safe_run(cmd_demux, capture_output=True, check=False)
            if res_demux.returncode == 0 and os.path.exists(temp_adts) and os.path.getsize(temp_adts) > 0:
                bitstream_input = temp_adts
        except Exception:
            pass

    corrupt_filename = f"corrupt_{decoder_row_key(decoder)}_{res_item['row_key']}_{scenario_name}_{sample}"
    corrupt_path = os.path.join(output_dir, corrupt_filename)
    dec_corrupt_wav = os.path.join(output_dir, f"{corrupt_filename}.wav")

    if not corrupt_adts_bitstream(bitstream_input, corrupt_path, seed=42):
        if temp_adts and os.path.exists(temp_adts):
            os.remove(temp_adts)
        return None

    _remove_stale(dec_corrupt_wav)
    cmd = decoder.get_decode_cmd(corrupt_path, dec_corrupt_wav)
    runaway = False
    is_crash = False
    is_timeout = False
    is_error_exit = False
    passed = False

    try:
        res, duration, _peak_ram = measure_peak_ram(cmd, env=decoder.get_run_env() or None)
        stderr_low = (res.stderr.decode(errors="replace") if isinstance(res.stderr, bytes) else (res.stderr or "")).lower()
        is_timeout = (res.returncode in (-124, 124, 252)) or ("timed out" in stderr_low) or ("timeout" in stderr_low)
        is_crash = (res.returncode < 0 or res.returncode in (132, 134, 135, 136, 139)) or ("segmentation fault" in stderr_low) or ("aborted" in stderr_low) or ("bus error" in stderr_low)

        if not is_timeout and not is_crash:
            if res.returncode == 0:
                passed = True
                if os.path.exists(dec_corrupt_wav):
                    cfg = SCENARIOS.get(scenario_name, {})
                    ref_path = res_item.get("ref_path")
                    duration_s = ffmpeg_probe(ref_path) if ref_path else None
                    if duration_s and cfg:
                        expected_bytes = duration_s * scenario_rate(cfg) * scenario_channels(cfg) * 2 + 44
                        if os.path.getsize(dec_corrupt_wav) > ROBUSTNESS_RUNAWAY_FACTOR * expected_bytes:
                            runaway = True
                            passed = False
            else:
                is_error_exit = True
    except BaseException as e:
        e_str = str(e).lower()
        if "timed out" in e_str or "timeout" in e_str:
            is_timeout = True
        else:
            is_crash = True
    finally:
        if temp_adts and os.path.exists(temp_adts):
            try:
                os.remove(temp_adts)
            except OSError:
                pass
        for scratch in (corrupt_path, dec_corrupt_wav, _raw_sibling(dec_corrupt_wav)):
            if os.path.exists(scratch):
                try:
                    os.remove(scratch)
                except OSError:
                    pass

    crash_free = (passed or is_error_exit) and not is_timeout and not runaway and not is_crash

    return {
        "tool": decoder.name,
        "row_key": decoder_row_key(decoder),
        "encoder_row_key": res_item["row_key"],
        "scenario": scenario_name,
        "filename": sample,
        "passed": passed,
        "error_exit": is_error_exit,
        "crash": is_crash,
        "timeout": is_timeout,
        "runaway": runaway,
        "crash_free": crash_free
    }
