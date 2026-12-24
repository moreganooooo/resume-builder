import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import embed_bullet_bank  # noqa: E402
import embed_verified_skills as evs  # noqa: E402
import jd_manager  # noqa: E402
import picker  # noqa: E402
import skill_staleness  # noqa: E402

OLD = ["Excel", "Salesforce"]
DIM = embed_bullet_bank.EMBED_DIM


class TouchesJobTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        for target, attr, value in (
            (evs, "NPY_PATH", os.path.join(self.tmp, "skills.npy")),
            (evs, "KB_DIR", self.tmp),
        ):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        skill_staleness.changed_names.cache_clear()
        skill_staleness._cache.cache_clear()
        self.addCleanup(skill_staleness._cache.cache_clear)
        evs.record_names(OLD)
        self.old_sha = evs._names_sha(OLD)

    def _now(self, names, vectors=None):
        evs.record_names(names)
        if vectors:
            cache = embed_bullet_bank.vector_cache(self.tmp)
            cache.add(list(vectors), list(vectors.values()))
            cache.save()
            skill_staleness._cache.cache_clear()
        p = patch.object(
            jd_manager, "_current_skills_hash", return_value=evs._names_sha(names)
        )
        p.start()
        self.addCleanup(p.stop)

    def _evaluation(self, *skills, sha=None):
        return {
            "skills_ledger_hash": sha or self.old_sha,
            "skill_matrix": [{"skill": s, "coverage": 50.0} for s in skills],
        }

    def test_an_unchanged_list_is_never_stale(self):
        self._now(OLD)
        self.assertFalse(skill_staleness.touches_job(self._evaluation("Excel")))

    def test_an_unrelated_new_skill_leaves_the_score_alone(self):
        self._now(OLD + ["Canva"])
        self.assertFalse(skill_staleness.touches_job(self._evaluation("Python", "Go")))

    def test_a_new_skill_the_job_names_makes_it_stale(self):
        self._now(OLD + ["Canva"])
        self.assertTrue(
            skill_staleness.touches_job(self._evaluation("Python", "canva"))
        )

    def test_a_removed_skill_the_job_names_makes_it_stale(self):
        self._now(["Excel"])
        self.assertTrue(skill_staleness.touches_job(self._evaluation("Salesforce")))

    def test_a_new_skill_close_in_meaning_makes_it_stale(self):
        near = [1.0] + [0.0] * (DIM - 1)
        far = [0.0, 1.0] + [0.0] * (DIM - 2)
        self._now(
            OLD + ["Microsoft Office Suite"],
            {"Microsoft Office Suite": near, "MS Office": near, "Go": far},
        )
        self.assertTrue(skill_staleness.touches_job(self._evaluation("MS Office")))
        self.assertFalse(skill_staleness.touches_job(self._evaluation("Go")))

    def test_an_unrecorded_old_list_still_counts_as_stale(self):
        self._now(OLD + ["Canva"])
        self.assertTrue(
            skill_staleness.touches_job(self._evaluation("Python", sha="f" * 64))
        )

    def test_a_job_with_no_skill_list_still_counts_as_stale(self):
        self._now(OLD + ["Canva"])
        self.assertTrue(skill_staleness.touches_job(self._evaluation()))

    def test_picker_keeps_current_scores_an_unrelated_skill_cannot_change(self):
        self._now(OLD + ["Canva"])
        evaluation = self._evaluation("Python")
        evaluation["scoring_version"] = jd_manager.SCORING_VERSION
        self.assertFalse(picker._evaluation_is_stale(evaluation, "2000-01-01"))
        evaluation["skill_matrix"].append({"skill": "Canva", "coverage": 0.0})
        self.assertTrue(picker._evaluation_is_stale(evaluation, "2000-01-01"))


if __name__ == "__main__":
    unittest.main()
