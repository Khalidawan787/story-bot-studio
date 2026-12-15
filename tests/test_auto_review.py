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


if __name__ == "__main__":
    unittest.main()
