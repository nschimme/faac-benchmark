"""Scores kept between runs of compare_codecs.py.

Encoding and decoding always run, which keeps the speed and memory figures of a
run comparable with each other. What is kept is the scoring, the slow part. A
score is found by the audio it was given and by everything that computed it, so
a changed encoder, decoder, option, library or clip needs no rule of its own: it
either yields the same audio or misses.
"""
import ast
import functools
import hashlib
import importlib.metadata
import json
import os
import platform
import subprocess

from utils import get_ffmpeg_path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Where the code of a score is. config.py is not here because the scenario
# settings a score depends on are in its key, so adding scenarios keeps the others.
SOURCES = ("utils.py", "compare_codecs.py", "phase2_mos.py", "phase3_stereo.py", "transient.py",
           "codec_bench/decoders.py", "codec_bench/wav_pcm.py")
SCORERS = {"encoder": "process_encoder_task", "decoder": "process_decoder_task"}
PACKAGES = ("numpy", "scipy", "soundfile", "zimtohrli", "visqol-python")


def file_sha(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") \
            else hashlib.sha256(f.read()).hexdigest()


@functools.lru_cache(maxsize=None)
def _clip_sha(path, size, mtime_ns):
    return file_sha(path)


def clip_sha(path):
    """file_sha for a corpus clip, which many rows of a run share."""
    st = os.stat(path)
    return _clip_sha(path, st.st_size, st.st_mtime_ns)


def _package_id(name):
    try:
        dist = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        return None
    # RECORD lists a hash of every file, so a rebuilt package counts as changed.
    return [dist.version, dist.read_text("RECORD")]


def scoring_code(sources, scorers):
    """The source of every top-level definition the scorers can reach, by file and name.

    The rest of these files is reports, options and detection, which must not
    cost a run its scores. Names are matched without regard to their module, so
    this can take in too much but not too little.
    """
    found = {}
    for name, text in sources.items():
        for node in ast.parse(text).body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names = {node.name}
            else:
                names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            for defined in names:
                found.setdefault(defined, []).append((name, node, text))
    code, todo = {}, list(scorers)
    while todo:
        defined = todo.pop()
        for name, node, text in found.pop(defined, ()):
            code[f"{name}:{defined}"] = ast.get_source_segment(text, node)
            todo += [n.id if isinstance(n, ast.Name) else n.attr for n in ast.walk(node)
                     if isinstance(n, (ast.Name, ast.Attribute))]
    return code


def _read_source(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


def scoring_identity(kind):
    """A hash of all that turns two pieces of audio into the scores of an encoder or a decoder."""
    ffmpeg = get_ffmpeg_path()
    version = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True).stdout if ffmpeg else None
    parts = [scoring_code({s: _read_source(s) for s in SOURCES}, [SCORERS[kind]]), file_sha(__file__),
             {p: _package_id(p) for p in PACKAGES},
             platform.python_version(), platform.machine(), version, file_sha(ffmpeg) if ffmpeg else None]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def harness_commit():
    """The commit of this checkout, for the reader of a result, or None."""
    res = subprocess.run(["git", "-C", ROOT, "describe", "--always", "--dirty", "--exclude=*"],
                         capture_output=True, text=True)
    return res.stdout.strip() or None


class ScoreCache:
    """Plain attributes only: it is sent to the worker processes."""

    def __init__(self, root, reuse=True):
        self.root = root
        self.reuse = reuse
        self.identity = {kind: scoring_identity(kind) for kind in SCORERS}
        self.commit = harness_commit()

    def key(self, kind, clip, *audio, **settings):
        """clip is the source recording; audio are the decoded WAVs."""
        parts = [self.identity[kind], kind, clip_sha(clip), [file_sha(a) if a else None for a in audio], settings]
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def _path(self, key):
        return os.path.join(self.root, key[:2], key + ".json")

    def get(self, key):
        if not self.reuse:
            return None
        try:
            with open(self._path(key)) as f:
                return {**json.load(f), "score_reused": True}
        except (OSError, ValueError):
            return None

    def put(self, key, scores):
        """Returns the scores as a row should carry them."""
        scores = {**scores, "scored_by_commit": self.commit}
        path = self._path(key)
        tmp = f"{path}.{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w") as f:
                json.dump(scores, f)
            os.replace(tmp, path)
        except (OSError, TypeError) as e:
            print(f"  Score not kept for later runs: {e}")
        return {**scores, "score_reused": False}
