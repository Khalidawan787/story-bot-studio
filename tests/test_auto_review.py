import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src import auto_review
from src.config import settings


class AutoReviewTest(unittest.TestCase):
    def test_policy_rules(self):
        reasons = [{"level": "review", "code": "clickbait", "text": "clickbait title"},
                   {"level": "review", "code": "hashtags", "text": "too many hashtags"},
                   {"level": "note", "code": "same_music", "text": "same music"},
                   {"level": "block", "code": "no_narration", "text": "no voice"}]
        self.assertEqual(auto_review.policy_rejects(reasons), ["clickbait title", "no voice"])
        self.assertEqual(auto_review.policy_rejects([reasons[1], reasons[2]]), [])

    def test_qa_rules(self):
        issues = [{"check": "sharpness", "severity": "review", "message": "blurry"},
                  {"check": "facts", "severity": "review", "message": "claim not in source"},
                  {"check": "facts", "severity": "minor", "message": "small"}]
        self.assertEqual(auto_review.qa_rejects(issues), ["claim not in source"])
        self.assertEqual(auto_review.qa_rejects(issues[:1]), [])

    def test_sweep_decides_held_videos(self):
        old = settings.db_path
        db = Path(tempfile.mkdtemp()) / "t.db"
        object.__setattr__(settings, "db_path", db)
        try:
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE videos (id INTEGER PRIMARY KEY, job_id TEXT, channel TEXT, status TEXT,"
                         " error TEXT, video_url TEXT)")
            conn.execute("CREATE TABLE policy_checks (id INTEGER PRIMARY KEY, job_id TEXT, reasons TEXT)")
            conn.executemany("INSERT INTO videos VALUES (?,?,?,?,?,?)", [
                (1, "j1", "c", "awaiting_approval", "", None),
                (2, "j2", "c", "awaiting_approval", "", None)])
            conn.execute("INSERT INTO policy_checks (job_id, reasons) VALUES (?, ?)",
                         ("j2", json.dumps([{"level": "review", "code": "misleading_title", "text": "bad title"}])))
            conn.commit()
            conn.close()
            auto_review.sweep("c")
            conn = sqlite3.connect(db)
            got = dict(conn.execute("SELECT id, status FROM videos").fetchall())
            conn.close()
            self.assertEqual(got, {1: "daily_upload_pending", 2: "quality_failed"})
        finally:
            object.__setattr__(settings, "db_path", old)

    def test_title_reedit(self):
        from unittest import mock
        from types import SimpleNamespace

        title_only = [{"level": "review", "code": "clickbait", "text": "x"},
                      {"level": "note", "code": "same_music", "text": "y"}]
        self.assertTrue(auto_review.title_fixable(title_only))
        self.assertFalse(auto_review.title_fixable(title_only + [{"level": "review", "code": "similar_script",
                                                                   "text": "z"}]))
        script = "The Visigoths under Alaric entered Rome in 410 and sacked the city for three days."
        ch = SimpleNamespace(name="Atlas")
        with mock.patch("src.genre_topics._script_json",
                        return_value={"title": "How Alaric's Visigoths Sacked Rome in 410"}):
            self.assertEqual(auto_review.honest_title("SHOCKING Rome!! | Atlas History", script, ch),
                             "How Alaric's Visigoths Sacked Rome in 410 | Atlas History")
        with mock.patch("src.genre_topics._script_json", return_value={"title": "You Won't Believe Rome"}):
            self.assertIsNone(auto_review.honest_title("Old", script, ch))

    def test_reasons_kept_for_remake(self):
        d = Path(tempfile.mkdtemp())
        auto_review.remember(d, ["bad title"])
        self.assertEqual(auto_review.remembered(d), ["bad title"])
        self.assertEqual(auto_review.remembered(Path(tempfile.mkdtemp())), [])


if __name__ == "__main__":
    unittest.main()
