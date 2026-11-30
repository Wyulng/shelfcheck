"""Programmatic scoring tests: fixed rubric, stuffing, competitor copying, key info."""

from __future__ import annotations

import unittest

from tests.helpers import CANDIDATES, COMPETITORS, GOOD_TAGS, GOOD_TITLE, product_row

from shelfcheck import rubric


def _passed() -> list[dict]:
    return [
        {"word": word, "origin": "word_source", "long_tail": len(word.split()) > 1}
        for word in CANDIDATES
    ]


def _product(**overrides) -> dict:
    product = product_row()
    product.update({
        "description": "Waterproof lightweight hiking shoes for men breathable trail sneakers",
        "category": "hiking shoes",
        "specs": "waterproof",
        "material": "mesh",
        "audience": "men",
    })
    product.update(overrides)
    return product


class ProgrammaticScoringTests(unittest.TestCase):
    def test_rubric_weights_and_programmatic_origin(self):
        score = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
            competitor_titles=[],
        )
        self.assertEqual(score["scored_by"], "plugin_program")
        self.assertTrue(score["rubric_version"].startswith(rubric.RUBRIC_VERSION))
        self.assertEqual(score["rubric_policy"], rubric.RUBRIC_VERSION)
        self.assertEqual(score["rubric_version"], f"{rubric.RUBRIC_VERSION}+pool.{score['pool_hash'][:12]}")
        self.assertEqual(
            {name: component["weight"] for name, component in score["components"].items()},
            {"tightness": 0.30, "long_tail": 0.25, "competitors": 0.20,
             "readability": 0.15, "key_info": 0.10},
        )
        self.assertAlmostEqual(sum(score["components"][name]["weight"] for name in score["components"]), 1.0)
        self.assertGreaterEqual(score["total"], 70)

    def test_stuffing_is_deducted_mechanically(self):
        normal = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
        )
        stuffed = rubric.score_draft(
            _product(),
            {
                "title": "Schuhe Schuhe Schuhe Schuhe Schuhe Schuhe",
                "tags": ["schuhe", "schuhe", "schuhe", "schuhe", "schuhe"],
            },
            _passed(),
        )
        self.assertTrue(stuffed["details"]["stuffing"]["hard_stuffing"])
        self.assertLess(stuffed["details"]["long_tail"]["stuffing_factor"], 1.0)
        self.assertGreaterEqual(normal["total"] - stuffed["total"], 15)
        self.assertTrue(any(item["code"] == "keyword_stuffing" for item in stuffed["findings"]))

    def test_almost_identical_single_competitor_title_gets_heavy_deduction(self):
        competitor_title = "Waterproof hiking shoes lightweight outdoor trail sneakers for men"
        copied = rubric.score_draft(
            _product(),
            {"title": competitor_title, "tags": GOOD_TAGS.split(",")},
            _passed(),
            competitor_words=[
                {"word": word, "origin": "competitor"}
                for word in competitor_title.split()
            ],
            competitor_titles=[competitor_title],
        )
        original = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
            competitor_words=[
                {"word": word, "origin": "competitor"}
                for word in competitor_title.split()
            ],
            competitor_titles=[competitor_title],
        )
        self.assertTrue(copied["details"]["competitors"]["near_identical"])
        self.assertEqual(copied["components"]["competitors"]["ratio"], 0.0)
        self.assertTrue(any(item["code"] == "competitor_copy" for item in copied["findings"]))
        self.assertIn({"code": "competitor_copy", "points": -25}, copied["penalties"])
        self.assertGreaterEqual(original["total"] - copied["total"], 30)

    def test_copied_long_passage_is_detected_even_when_titles_differ(self):
        base = "Wasserdichte leichte Wanderschuhe Herren atmungsaktive Trail Sneaker fuer Outdoor Trekking und Wandern"
        competitor = base + " mit robustem Profil"
        score = rubric.score_draft(
            _product(),
            {"title": base, "tags": GOOD_TAGS.split(",")},
            _passed(),
            competitor_words=[{"word": word} for word in competitor.split()],
            competitor_titles=[competitor],
        )
        self.assertTrue(score["details"]["competitors"]["near_identical"])
        self.assertTrue(any(item["code"] == "competitor_copy" for item in score["findings"]))

    def test_key_info_only_deducts_for_provided_fields(self):
        no_fields = rubric.score_draft(
            _product(specs="", material="", audience=""),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
        )
        self.assertEqual(no_fields["components"]["key_info"]["ratio"], 1.0)
        self.assertEqual(no_fields["details"]["key_info"]["provided_fields"], [])

        missing = rubric.score_draft(
            _product(specs="waterproof", material="mesh", audience="men"),
            {"title": "Leichte Wanderschuhe fuer Draussen", "tags": ["wandern"]},
            _passed(),
        )
        self.assertLess(missing["components"]["key_info"]["ratio"], 1.0)
        self.assertTrue(missing["details"]["key_info"]["missing_fields"])

    def test_unverifiable_non_latin_key_info_is_not_deducted(self):
        score = rubric.score_draft(
            _product(specs="防水", material="网面", audience="男士"),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
        )
        self.assertEqual(score["components"]["key_info"]["ratio"], 1.0)
        self.assertEqual(
            set(score["details"]["key_info"]["unverifiable_fields"]),
            {"specs", "material", "audience"},
        )

    def test_competitor_lookup_failure_is_neutral_not_a_score_failure(self):
        score = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
            competitor_titles=[],
            competitor_status="failed",
        )
        self.assertEqual(score["components"]["competitors"]["ratio"], 0.6)
        self.assertIn("中性分", score["details"]["competitors"]["note"])

    def test_matched_words_are_listed_in_the_score_details(self):
        score = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
        )
        self.assertTrue(score["matched_words"]["passed"])
        self.assertTrue(score["matched_words"]["long_tail"])
        self.assertEqual(
            len(score["matched_words"]["passed"]),
            score["details"]["tightness"]["passed_used"],
        )
        self.assertIn(
            "wasserdichte wanderschuhe herren",
            score["matched_words"]["long_tail"],
        )

    def test_rubric_version_is_bound_to_the_pool_hash(self):
        first = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
        )
        second = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
        )
        changed = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed()[:3],
        )
        self.assertEqual(first["pool_hash"], second["pool_hash"])
        self.assertEqual(first["rubric_version"], second["rubric_version"])
        self.assertNotEqual(first["pool_hash"], changed["pool_hash"])
        self.assertNotEqual(first["rubric_version"], changed["rubric_version"])

    def test_long_tail_coverage_uses_the_full_qualified_pool(self):
        small_pool = [
            {"word": f"small tail {index}", "long_tail": True}
            for index in range(6)
        ]
        large_pool = [
            {"word": f"large tail {index}", "long_tail": True}
            for index in range(30)
        ]
        small_draft = {
            "title": "small tail 0 small tail 1 small tail 2 small tail 3 small tail 4 small tail 5",
            "tags": ["small tail 0", "small tail 1"],
        }
        large_draft = {
            "title": "large tail 0 large tail 1 large tail 2 large tail 3 large tail 4 large tail 5",
            "tags": ["large tail 0", "large tail 1"],
        }
        small = rubric.score_draft(_product(), small_draft, small_pool)
        large = rubric.score_draft(_product(), large_draft, large_pool)
        self.assertEqual(small["details"]["long_tail"]["coverage_ratio"], 1.0)
        self.assertAlmostEqual(
            large["details"]["long_tail"]["coverage_ratio"], 0.2, places=2
        )
        self.assertLess(large["components"]["long_tail"]["points"], small["components"]["long_tail"]["points"])

    def test_threshold_is_applied_to_the_programmatic_total(self):
        low = rubric.score_draft(
            _product(),
            {"title": "Schuhe", "tags": ["schuhe"]},
            _passed(),
            threshold=70,
        )
        high = rubric.score_draft(
            _product(),
            {"title": GOOD_TITLE, "tags": GOOD_TAGS.split(",")},
            _passed(),
            threshold=70,
        )
        self.assertFalse(low["passed"])
        self.assertTrue(high["passed"])


if __name__ == "__main__":
    unittest.main()
