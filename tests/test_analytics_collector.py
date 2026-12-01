import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import analytics_collector as ac


class TestAnalyticsCollectorGuards(unittest.TestCase):
    def test_publisher_stamps_pipeline_version_v2(self):
        pub_path = os.path.join(ROOT, "workflows", "gta6_smart_publisher.json")
        with open(pub_path, "r", encoding="utf-8") as f:
            wf = json.load(f)
        nodes = {n["name"]: n for n in wf["nodes"]}
        code = nodes["Record Publish & Delete Clip"]["parameters"]["jsCode"]
        self.assertIn("pipeline_version: 'v2'", code)

    def test_guard1_v1_never_feeds_channel_learnings_and_v2_cooldown_requires_5_over_7d(self):
        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc)
        # 6 failing v1 clips over 10 days -> must NOT trigger cooldown or enter learnings
        v1_snaps = [
            {
                "videoId": f"v1_{i}",
                "pipeline_version": "v1",
                "published_at_iso": (now - dt.timedelta(days=10 - i)).isoformat(),
                "streamer": "OldBadStreamer",
                "detected_game": "Fortnite",
                "archetype": "CHAOS",
                "data_api_views": 12,
                "likes": 0,
                "comment_count": 0,
                "analytics_api_views": 12,
                "avg_view_pct": 25.0,
            }
            for i in range(6)
        ]
        # 5 failing v2 clips over 8 days -> MUST trigger 14-day cooldown
        v2_snaps = [
            {
                "videoId": f"v2_{i}",
                "pipeline_version": "v2",
                "published_at_iso": (now - dt.timedelta(days=10 - i * 2)).isoformat(),
                "streamer": "V2FlopStreamer",
                "detected_game": "Roblox",
                "archetype": "CHAOS",
                "data_api_views": 20,
                "likes": 1,
                "comment_count": 0,
                "analytics_api_views": 20,
                "avg_view_pct": 30.0,
            }
            for i in range(5)
        ]
        graded, learnings = ac.grade_snapshots(v1_snaps + v2_snaps, analytics_api_ready=True, now_utc=now)
        self.assertEqual(learnings["v2_graded_count"], 5)
        self.assertEqual(learnings["v1_ignored_for_learnings"], 6)
        cooldown_names = [c["streamer"] for c in learnings["streamer_cooldowns"]]
        self.assertNotIn("OldBadStreamer", cooldown_names)
        self.assertIn("V2FlopStreamer", cooldown_names)

    def test_guard2_analytics_lag_skips_grading_when_views_gt_50_and_analytics_0(self):
        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc)
        snaps = [{
            "videoId": "lag_1",
            "pipeline_version": "v2",
            "published_at_iso": (now - dt.timedelta(hours=52)).isoformat(),
            "streamer": "TypicalGamer",
            "detected_game": "Fortnite",
            "archetype": "CLUTCH",
            "data_api_views": 120,
            "analytics_api_views": 0,
            "avg_view_pct": 0.0,
        }]
        graded, learnings = ac.grade_snapshots(snaps, analytics_api_ready=True, now_utc=now)
        self.assertEqual(graded[0]["grade_status"], "pending_analytics_lag")
        self.assertEqual(learnings["v2_graded_count"], 0)

    def test_guard3_comment_intelligence_gated_at_5_comments(self):
        with tempfile.TemporaryDirectory() as td:
            hist_p = os.path.join(td, "published_history.json")
            with open(hist_p, "w", encoding="utf-8") as f:
                json.dump([
                    {"videoId": "low_c", "title": "Low", "filename": "low.mp4", "published_at_iso": "2026-11-20T00:00:00Z"},
                    {"videoId": "high_c", "title": "High", "filename": "high.mp4", "published_at_iso": "2026-11-20T00:00:00Z", "pipeline_version": "v2"},
                ], f)

            with mock.patch.object(ac, "_get_youtube_access_token_from_n8n", return_value=("tok", ["youtube"], "ok")), \
                 mock.patch.object(ac, "fetch_youtube_data_stats", return_value={
                     "low_c": {"data_api_views": 200, "likes": 5, "comment_count": 4, "yt_published_at": "2026-11-20T00:00:00Z"},
                     "high_c": {"data_api_views": 900, "likes": 50, "comment_count": 5, "yt_published_at": "2026-11-20T00:00:00Z"},
                 }), \
                 mock.patch.object(ac, "fetch_youtube_analytics_stats", return_value=(False, {}, "403 disabled")), \
                 mock.patch.object(ac, "fetch_video_comments", return_value=["LMAO", "W clip"]) as mock_comments:
                res = ac.run_collector(
                    history_path=hist_p,
                    scoreboard_path=os.path.join(td, "sb.csv"),
                    archive_dir=td,
                    snapshots_out=os.path.join(td, "snaps.json"),
                    learnings_out=os.path.join(td, "learn.json"),
                    report_out=os.path.join(td, "report.md"),
                )
            self.assertEqual(res["comments_analyzed_videos"], 1)
            mock_comments.assert_called_once_with("high_c", "tok")


if __name__ == "__main__":
    unittest.main()
