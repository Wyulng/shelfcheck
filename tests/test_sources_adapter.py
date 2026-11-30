"""External word-source adapter tests (no network access)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import CANDIDATES, make_batch

from shelfcheck import sources


class WordSourceAdapterTests(unittest.TestCase):
    def test_amazon_and_ebay_responses_are_parsed_and_deduped(self):
        def fake_get_json(url, params, timeout):
            if "amazon" in url:
                return {
                    "suggestions": [
                        {"value": "wanderschuhe herren"},
                        {"value": "wanderschuhe"},
                    ]
                }
            return ["wanderschuhe", ["trail schuhe", "wanderschuhe"]]

        with patch("shelfcheck.sources._get_json", side_effect=fake_get_json):
            report = sources.fetch_word_sources(
                "DE",
                ["wanderschuhe"],
                source_names=["amazon_suggest", "ebay_suggest"],
            )
        self.assertEqual(report["status"], "ok")
        words = [item["word"] for item in report["candidates"]]
        self.assertEqual(words, ["wanderschuhe herren", "trail schuhe"])
        self.assertEqual(
            [item["source"] for item in report["candidates"]],
            ["amazon_suggest", "ebay_suggest"],
        )
        self.assertTrue(all(item["source"] for item in report["sources"]))

    def test_failed_sources_return_an_empty_pool_without_raising(self):
        with patch("shelfcheck.sources._get_json", side_effect=sources.SourceFetchError("down")):
            report = sources.fetch_word_sources("DE", ["wanderschuhe"])
        self.assertEqual(report["status"], "empty")
        self.assertEqual(report["candidates"], [])
        self.assertEqual(
            {item["status"] for item in report["sources"]}, {"failed"}
        )

    def test_seed_resolution_uses_title_tags_and_latin_description(self):
        product = {
            "description": "Waterproof lightweight hiking shoes",
            "title": "Hiking shoes",
            "category": "",
            "tags": ["trail", "outdoor"],
        }
        seeds = sources.resolve_seeds(product)
        self.assertEqual(seeds[0], "Hiking shoes")
        self.assertIn("trail", seeds)
        self.assertIn("waterproof", {seed.lower() for seed in seeds})

    def test_candidate_origin_and_rank_metadata_are_kept(self):
        def fake_get_json(url, params, timeout):
            return {"suggestions": [{"value": "leichte trail sneaker"}]}

        with patch("shelfcheck.sources._get_json", side_effect=fake_get_json):
            report = sources.fetch_word_sources(
                "DE", ["trail"], source_names=["amazon_suggest"]
            )
        item = report["candidates"][0]
        self.assertEqual(item["origin"], "word_source")
        self.assertEqual(item["source"], "amazon_suggest")
        self.assertEqual(item["seed"], "trail")
        self.assertGreater(item["rank_score"], 0)


class WordSourceCacheAndTimeoutTests(unittest.TestCase):
    def test_cache_hit_avoids_a_second_network_call(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = {"count": 0}

            def fake_get_json(url, params, timeout):
                calls["count"] += 1
                return {"suggestions": [{"value": "leichte trail sneaker"}]}

            with patch("shelfcheck.sources._get_json", side_effect=fake_get_json):
                first = sources.fetch_word_sources(
                    "DE", ["trail"], source_names=["amazon_suggest"],
                    cache_dir=directory, clock=lambda: 1000.0,
                )
                second = sources.fetch_word_sources(
                    "DE", ["trail"], source_names=["amazon_suggest"],
                    cache_dir=directory, clock=lambda: 1000.0,
                )
            self.assertEqual(calls["count"], 1)
            self.assertEqual(first["candidates"][0]["word"], second["candidates"][0]["word"])
            self.assertEqual(second["sources"][0]["cached"], 1)
            self.assertTrue(any(Path(directory).glob("*.json")))

    def test_cache_expires_after_ttl(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = {"now": 1000.0}
            calls = {"count": 0}

            def fake_get_json(url, params, timeout):
                calls["count"] += 1
                return {"suggestions": [{"value": "leichte trail sneaker"}]}

            with patch("shelfcheck.sources._get_json", side_effect=fake_get_json):
                sources.fetch_word_sources(
                    "DE", ["trail"], source_names=["amazon_suggest"],
                    cache_dir=directory, cache_ttl=60, clock=lambda: clock["now"],
                )
                clock["now"] = 1061.0
                sources.fetch_word_sources(
                    "DE", ["trail"], source_names=["amazon_suggest"],
                    cache_dir=directory, cache_ttl=60, clock=lambda: clock["now"],
                )
            self.assertEqual(calls["count"], 2)

    def test_total_timeout_stops_without_calling_the_fetcher(self):
        calls = {"count": 0}

        def fake_get_json(url, params, timeout):
            calls["count"] += 1
            return {"suggestions": [{"value": "should not be used"}]}

        with patch("shelfcheck.sources._get_json", side_effect=fake_get_json):
            report = sources.fetch_word_sources(
                "DE", ["a", "b"], total_timeout=0.0,
                monotonic=lambda: 100.0,
            )
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["candidates"], [])
        self.assertEqual(calls["count"], 0)
        self.assertTrue(all(item["status"] == "timeout" for item in report["sources"]))

    def test_workflow_recovers_after_a_timed_out_source_query(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            batch.record_competitors(1, [{"title": "trail schuhe herren"}])
            timed_out = batch.query_word_sources(
                1, seeds=["trail"], total_timeout=0.0
            )
            self.assertEqual(batch.row(1)["status"], "paused_no_words")

            def fake_get_json(url, params, timeout):
                return {"suggestions": [{"value": "trekking schuhe"}]}

            with patch("shelfcheck.sources._get_json", side_effect=fake_get_json):
                recovered = batch.query_word_sources(
                    1, seeds=["trail"], total_timeout=5.0
                )
            self.assertEqual(recovered["status"], "pending")
            self.assertEqual(batch.row(1)["step"], "draft")
            self.assertGreater(batch.row(1)["screening"]["counts"]["passed"], 0)


if __name__ == "__main__":
    unittest.main()
