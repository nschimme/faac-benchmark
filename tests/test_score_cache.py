import os
import tempfile
import unittest
from unittest import mock

from codec_bench import score_cache
from codec_bench.score_cache import ScoreCache


class TestScoreCache(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name
        self.clip, self.dec = self.file("clip.wav", b"clip"), self.file("dec.wav", b"decoded")

    def file(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def cache(self, identity="i", **kwargs):
        with mock.patch.object(score_cache, "scoring_identity", return_value=identity), \
             mock.patch.object(score_cache, "harness_commit", return_value="abc"):
            return ScoreCache(os.path.join(self.dir, "cache"), **kwargs)

    def test_a_score_is_reused_for_the_same_audio_under_any_name(self):
        first = self.cache()
        self.assertIsNone(first.get(first.key("encoder", self.clip, self.dec, rate=48000)))
        first.put(first.key("encoder", self.clip, self.dec, rate=48000), {"mos": 4.5, "snr_db": float("inf")})
        again = self.cache()
        same = self.file("other name.wav", b"decoded")
        self.assertEqual(again.get(again.key("encoder", self.clip, same, rate=48000)),
                         {"mos": 4.5, "snr_db": float("inf"), "scored_by_commit": "abc", "score_reused": True})

    def test_anything_that_affects_the_score_changes_the_key(self):
        c = self.cache()
        base = c.key("encoder", self.clip, self.dec, rate=48000)
        other = self.file("other.wav", b"something else")
        keys = [base, c.key("decoder", self.clip, self.dec, rate=48000), c.key("encoder", other, self.dec, rate=48000),
                c.key("encoder", self.clip, other, rate=48000), c.key("encoder", self.clip, self.dec, rate=44100),
                self.cache("changed harness").key("encoder", self.clip, self.dec, rate=48000)]
        self.assertEqual(len(set(keys)), len(keys))

    def test_turned_off_it_scores_again_and_replaces_the_entry(self):
        c = self.cache()
        key = c.key("encoder", self.clip, self.dec)
        c.put(key, {"mos": 1.0})
        off = self.cache(reuse=False)
        self.assertIsNone(off.get(key))
        off.put(key, {"mos": 2.0})
        self.assertEqual(self.cache().get(key)["mos"], 2.0)

    def test_a_damaged_entry_is_a_miss(self):
        c = self.cache()
        key = c.key("encoder", self.clip, self.dec)
        c.put(key, {"mos": 1.0})
        with open(c._path(key), "w") as f:
            f.write("{")
        self.assertIsNone(c.get(key))

    def test_the_identity_follows_the_scoring_code_alone(self):
        read, changed = score_cache._read_source, {}
        with mock.patch.object(score_cache, "_read_source", lambda name: changed.get(name) or read(name)):
            before = score_cache.scoring_identity("encoder")
            changed["utils.py"] = read("utils.py").replace("def find_linked_lib(", "def find_linked_lib(unused, ")
            self.assertNotEqual(changed["utils.py"], read("utils.py"))
            self.assertEqual(before, score_cache.scoring_identity("encoder"))
            changed["utils.py"] = read("utils.py").replace("def wav_conv(", "def wav_conv(unused, ")
            self.assertNotEqual(before, score_cache.scoring_identity("encoder"))

    def test_a_change_to_decoder_scoring_keeps_the_encoder_scores(self):
        read, changed = score_cache._read_source, {}
        with mock.patch.object(score_cache, "_read_source", lambda name: changed.get(name) or read(name)):
            before = {kind: score_cache.scoring_identity(kind) for kind in score_cache.SCORERS}
            changed["utils.py"] = read("utils.py").replace("def compute_snr(", "def compute_snr(unused, ")
            self.assertEqual(before["encoder"], score_cache.scoring_identity("encoder"))
            self.assertNotEqual(before["decoder"], score_cache.scoring_identity("decoder"))

    def test_scoring_code_is_followed_through_calls_and_constants(self):
        code = score_cache.scoring_code({
            "a.py": "import b\nLIMIT = 3\ndef score():\n    return b.helper()\ndef report():\n    pass\n",
            "b.py": "def helper():\n    return LIMIT\n"}, ["score"])
        self.assertEqual(set(code), {"a.py:score", "b.py:helper", "a.py:LIMIT"})


if __name__ == "__main__":
    unittest.main()
