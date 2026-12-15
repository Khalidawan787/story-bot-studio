import unittest

from src import premium_edit as pe


class PremiumEditTests(unittest.TestCase):
    def test_scores(self):
        words = [("In", 0, .1), ("410", .1, .1), ("AD,", .2, .1), ("the", .3, .1), ("Visigoths", .4, .1),
                 ("never", .5, .1), ("stopped.", .6, .1), ("Rome", .7, .1)]
        self.assertEqual(pe.word_scores(words), [0, 3, 0, 0, 1, 2, 0, 0])  # "Rome" starts a sentence

    def test_emphasis_picks_number_first(self):
        group = [("Rome", 0, .1), ("lost", .1, .1), ("3", .2, .1), ("legions", .3, .1)]
        self.assertEqual(pe.emphasis_index(group), 2)
        self.assertIsNone(pe.emphasis_index([("and", 0, .1), ("then", .1, .1), ("so", .2, .1)]))

    def test_callouts_join_units_and_names(self):
        words = [("Back", 5.6, .2), ("in", 5.8, .2), ("410", 6.0, .3), ("AD", 6.3, .2), ("the", 6.6, .1),
                 ("city", 6.8, .2), ("of", 7.0, .1), ("Rome", 7.2, .3), ("fell.", 7.5, .3),
                 ("Then", 14.0, .2), ("the", 14.2, .1), ("Roman", 14.4, .3), ("Senate", 14.7, .3), ("met.", 15, .2)]
        labels = [c[2] for c in pe.pick_callouts(words, 60, "short")]
        self.assertEqual(labels, ["410 AD", "ROMAN SENATE"])

    def test_punches_skip_hook_and_keep_gap(self):
        words = [("never", t, .2) for t in (1.0, 6.0, 7.0, 9.5, 30.0)]
        self.assertEqual([p[0] for p in pe.pick_punches(words, 40, "short")], [6.0, 9.5, 30.0])

    def test_keep_segments_and_remap(self):
        keep = pe.keep_segments([(0.0, 0.5), (2.0, 3.0), (5.0, 5.6)], 5.6)
        self.assertAlmostEqual(keep[0][0], 0.45)
        removed_mid = (3.0 - 0.14) - (2.0 + 0.14)
        self.assertAlmostEqual(pe.remap(4.0, keep), 4.0 - 0.45 - removed_mid, places=3)
        self.assertAlmostEqual(pe.remap(0.2, keep), 0.0)

    def test_switch_off(self):
        import os

        os.environ["PREMIUM_EMPHASIS"] = "false"
        try:
            self.assertIsNone(pe.emphasis_index([("410", 0, .1)]))
        finally:
            del os.environ["PREMIUM_EMPHASIS"]


if __name__ == "__main__":
    unittest.main()
