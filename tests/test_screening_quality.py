"""Candidate-pool quality: romanized stopwords, n-grams, long-tail, Top-N."""

from __future__ import annotations

import unittest

from shelfcheck import screening


class StopwordAndLongTailTests(unittest.TestCase):
    def test_romanized_umlaut_stopwords_are_generated(self):
        self.assertIn("fuer", screening._STOPWORDS)
        self.assertIn("ueber", screening._STOPWORDS)
        self.assertTrue(screening.is_stopword("FUER"))
        self.assertTrue(screening.is_stopword("für"))

    def test_stopword_phrases_are_not_long_tail(self):
        self.assertFalse(screening.is_long_tail("fuer Trekking"))
        self.assertFalse(screening.is_long_tail("atmungsaktiv fuer"))
        self.assertFalse(screening.is_long_tail("atmungsaktiv fuer schuhe"))
        self.assertTrue(screening.is_long_tail("trekking schuhe"))

    def test_single_compound_is_not_counted_as_long_tail(self):
        self.assertFalse(screening.is_long_tail("wanderhalbschuhe"))

    def test_competitor_ngrams_never_span_a_stopword(self):
        phrases = screening.extract_phrase_candidates([
            "Herren Trekking Schuhe fuer Outdoor atmungsaktiv fuer"
        ])
        lowered = [phrase.casefold() for phrase in phrases]
        self.assertNotIn("fuer trekking", lowered)
        self.assertNotIn("atmungsaktiv fuer", lowered)
        self.assertIn("trekking schuhe", lowered)
        self.assertIn("herren trekking", lowered)

    def test_stopword_candidates_are_filtered_from_the_reusable_pool(self):
        result = screening.screen_candidate_pool(
            "DE",
            ["fuer Trekking", "atmungsaktiv fuer", "trekking schuhe"],
        )
        passed = [entry["word"] for entry in result["passed"]]
        self.assertEqual(passed, ["trekking schuhe"])
        self.assertEqual(
            {entry["word"] for entry in result["filtered"]},
            {"fuer Trekking", "atmungsaktiv fuer"},
        )
        self.assertEqual(result["counts"]["filtered"], 2)


class CandidateTopNTests(unittest.TestCase):
    def test_top_n_is_configurable_and_ranked_by_product_overlap(self):
        candidates = [
            "alpha beta", "gamma delta", "epsilon zeta", "eta theta",
            "iota kappa", "lambda mu", "nu xi", "omicron pi",
        ]
        result = screening.screen_candidate_pool(
            "DE",
            candidates,
            product={"description": "epsilon zeta special"},
            limit=3,
        )
        self.assertLessEqual(len(result["passed"]), 3)
        self.assertLessEqual(result["pool"]["after_limit"], 3)
        # The phrase sharing two description tokens must survive the Top-N cut.
        self.assertIn("epsilon zeta", [entry["word"] for entry in result["passed"]])

    def test_default_top_n_is_twenty(self):
        self.assertEqual(screening.DEFAULT_TOP_N, 20)
        candidates = [f"word{i:02d} extra" for i in range(30)]
        result = screening.screen_candidate_pool("DE", candidates)
        self.assertEqual(len(result["passed"]), 20)
        self.assertEqual(result["pool"]["limit"], 20)
        self.assertEqual(result["pool"]["before_limit"], 30)


if __name__ == "__main__":
    unittest.main()
