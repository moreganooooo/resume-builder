import os
import shutil
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import embedding_cache  # noqa: E402


def fake_embed(calls):
    def embed(texts):
        calls.append(list(texts))
        return [[float(len(t)), 1.0] for t in texts]

    return embed


class VectorCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.base = os.path.join(self.tmp, "embedding_cache_ge2_d2")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _cache(self, model="m", dim=2):
        return embedding_cache.VectorCache(self.base, model, dim)

    def test_adding_one_name_embeds_exactly_one_phrase(self):
        calls = []
        embedding_cache.embed_missing(
            self._cache(), ["Figma", "Salesforce"], fake_embed(calls), 20
        )
        calls.clear()
        names = ["Excel", "Figma", "Salesforce"]
        cache = self._cache()
        embedding_cache.embed_missing(cache, names, fake_embed(calls), 20)
        self.assertEqual(calls, [["Excel"]])
        self.assertEqual(cache.matrix_for(names)[:, 0].tolist(), [5.0, 5.0, 10.0])

    def test_rows_follow_the_requested_order_after_adds_removals_and_renames(self):
        embedding_cache.embed_missing(
            self._cache(), ["a", "bb", "ccc"], fake_embed([]), 20
        )
        cache = self._cache()
        embedding_cache.embed_missing(cache, ["dddd", "a"], fake_embed([]), 20)
        self.assertEqual(cache.matrix_for(["dddd", "a"])[:, 0].tolist(), [4.0, 1.0])

    def test_keys_ignore_case_and_spacing(self):
        calls = []
        cache = self._cache()
        embedding_cache.embed_missing(cache, ["Salesforce CRM"], fake_embed(calls), 20)
        embedding_cache.embed_missing(
            cache, ["salesforce   crm"], fake_embed(calls), 20
        )
        self.assertEqual(len(calls), 1)

    def test_another_model_or_dimension_starts_fresh(self):
        embedding_cache.embed_missing(self._cache(), ["Figma"], fake_embed([]), 20)
        self.assertEqual(self._cache(model="other").missing(["Figma"]), ["Figma"])
        self.assertEqual(self._cache(dim=3).missing(["Figma"]), ["Figma"])

    def test_an_interrupted_run_keeps_the_batches_it_finished(self):
        calls = []

        def flaky(texts):
            if len(calls) == 1:
                raise RuntimeError("rate limited")
            return fake_embed(calls)(texts)

        with self.assertRaises(RuntimeError):
            embedding_cache.embed_missing(self._cache(), ["a", "b", "c", "d"], flaky, 2)
        self.assertEqual(self._cache().missing(["a", "b", "c", "d"]), ["c", "d"])

    def test_two_writers_keep_each_others_rows(self):
        first, second = self._cache(), self._cache()
        first.add(["a"], [[1.0, 0.0]])
        first.save()
        second.add(["b"], [[2.0, 0.0]])
        second.save()
        self.assertEqual(self._cache().missing(["a", "b"]), [])

    def test_missing_text_raises_instead_of_misaligning(self):
        with self.assertRaises(KeyError):
            self._cache().matrix_for(["never embedded"])
        with self.assertRaises(ValueError):
            self._cache().add(["a", "b"], [[1.0, 0.0]])

    def test_a_truncated_write_keeps_the_common_prefix(self):
        cache = self._cache()
        cache.add(["a", "b"], [[1.0, 0.0], [2.0, 0.0]])
        cache.save()
        np.save(self.base + ".npy", np.array([[1.0, 0.0]], dtype=np.float32))
        self.assertEqual(self._cache().missing(["a", "b"]), ["b"])


if __name__ == "__main__":
    unittest.main()


class SkillsEmbedTest(unittest.TestCase):
    def setUp(self):
        import json
        from unittest.mock import patch

        import embed_verified_skills as evs

        self.evs, self.json = evs, json
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.tools = os.path.join(self.tmp, "verified_tools.json")
        # The matrix refresh walks the real job list; its own tests cover it.
        p = patch("dashboard_actions.refresh_outdated_matrices", return_value={})
        p.start()
        self.addCleanup(p.stop)
        for attr, name in (
            ("TOOLS_JSON_PATH", "verified_tools.json"),
            ("NPY_PATH", "skills.npy"),
            ("META_PATH", "skills.meta"),
            ("CHECKPOINT_PATH", "skills.checkpoint.npz"),
        ):
            p = patch.object(evs, attr, os.path.join(self.tmp, name))
            p.start()
            self.addCleanup(p.stop)

    def _write(self, names):
        with open(self.tools, "w") as f:
            self.json.dump({"tools": [{"name": n} for n in names]}, f)

    def test_adding_one_skill_embeds_only_that_name(self):
        from unittest.mock import patch

        dim = self.evs.EMBED_DIM
        calls = []

        def embed(texts):
            calls.append(list(texts))
            return [[float(len(t))] * dim for t in texts]

        with patch.object(self.evs, "embed_batch", side_effect=embed):
            self._write(["Salesforce", "Figma"])
            self.evs.main()
            calls.clear()
            self._write(["Salesforce", "Figma", "Canva"])
            self.evs.main()
            self.assertEqual(calls, [["Canva"]])
            calls.clear()
            self.evs.main()
            self.assertEqual(calls, [])
        matrix = np.load(self.evs.NPY_PATH)
        self.assertEqual(matrix[:, 0].tolist(), [5.0, 5.0, 10.0])

    def test_refresh_embeds_new_names_and_reports_nothing(self):
        from unittest.mock import patch

        dim = self.evs.EMBED_DIM
        self._write(["Salesforce"])
        with patch.object(
            self.evs, "embed_batch", side_effect=lambda t: [[1.0] * dim for _ in t]
        ):
            self.assertIsNone(self.evs.refresh(self.tools))
        self.assertTrue(self.evs.index_is_current(["Salesforce"]))
        self.assertEqual(
            self.evs.names_for_sha(self.evs._names_sha(["Salesforce"])), ["Salesforce"]
        )

    def test_refresh_never_raises_and_keeps_the_save(self):
        from unittest.mock import patch

        self._write(["Salesforce"])
        with patch.object(
            self.evs, "embed_batch", side_effect=RuntimeError("rate limited")
        ):
            warning = self.evs.refresh(self.tools)
        self.assertIn("rate limited", warning)
        self.assertIn("next save or build tries again", warning)

    def test_refresh_leaves_a_big_backlog_to_the_menu_step(self):
        from unittest.mock import patch

        self._write([f"Skill {i}" for i in range(self.evs.SAVE_EMBED_LIMIT + 1)])
        with patch.object(self.evs, "embed_batch") as embed:
            warning = self.evs.refresh(self.tools)
        embed.assert_not_called()
        self.assertIn("Embed verified skills", warning)

    def test_refresh_ignores_another_profiles_tools_file(self):
        self.assertIsNone(self.evs.refresh(os.path.join(self.tmp, "elsewhere.json")))

    def test_saving_tools_refreshes_vectors_and_shows_any_warning(self):
        from unittest.mock import patch

        import skills_menu

        with (
            patch.object(
                skills_menu, "_get_verified_tools_path", return_value=self.tools
            ),
            patch.object(
                self.evs, "refresh", return_value="vectors not updated"
            ) as refresh,
            patch.object(skills_menu.cli_art, "display_error") as shown,
        ):
            self.assertTrue(
                skills_menu._save_verified_tools({"tools": [{"name": "Canva"}]})
            )
        refresh.assert_called_once_with(self.tools)
        shown.assert_called_once_with("vectors not updated")
        with open(self.tools) as f:
            self.assertEqual(self.json.load(f)["tools"], [{"name": "Canva"}])


class RealProfileGuardTest(unittest.TestCase):
    def test_a_cache_in_the_real_profile_is_memory_only_under_test(self):
        base = embedding_cache.cache_base(
            os.path.join(
                embedding_cache._REAL_PROFILES_DIR, "morgan", "knowledge_base"
            ),
            "ge2",
            768,
        )
        cache = embedding_cache.VectorCache(base, "gemini-embedding-2", 768)
        self.assertEqual(cache.keys, [])
        cache.add(["test-only phrase"], [[0.0] * 768])
        cache.save()
        if os.path.exists(base + ".keys.json"):
            with open(base + ".keys.json", encoding="utf-8") as f:
                self.assertNotIn("test-only phrase", f.read())
