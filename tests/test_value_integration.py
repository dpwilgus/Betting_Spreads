import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import ai_analysis
import main

class ManifestTests(unittest.TestCase):
    def fixture(self):
        now=datetime.now(timezone.utc)
        game={"sport":"college","event_id":"123","event_start_utc":(now+timedelta(days=1)).isoformat(),
              "Away Team":"Team A","Home Team":"Team B","Game Status":"Scheduled","scoreboard_state":"pre","away_rank":8}
        return {"sport":"college","created_at":now.isoformat(),"games":[game],"season":2026,"week":"CFP"}
    def test_only_selected_pregame_ranked_events(self):
        m=self.fixture()
        self.assertEqual(main.validate_manifest(m)[0],m["games"])
        m["games"][0]["away_rank"]=26
        with self.assertRaises(ValueError):main.validate_manifest(m)
    def test_invalid_stale_and_duplicates(self):
        m=self.fixture();m["games"]*=2
        with self.assertRaises(ValueError):main.validate_manifest(m)
        m=self.fixture();m["created_at"]=(datetime.now(timezone.utc)-timedelta(hours=3)).isoformat()
        with self.assertRaises(ValueError):main.validate_manifest(m)
    def test_college_does_not_weaken_nfl_schema(self):
        nfl=ai_analysis._analysis_schema(True);college=ai_analysis._analysis_schema(False,True)
        self.assertEqual(nfl["properties"]["picks"]["minItems"],5)
        self.assertEqual(nfl["properties"]["touchdown_scorers"]["minItems"],3)
        self.assertEqual(college["properties"]["picks"]["maxItems"],5)
        self.assertEqual(college["properties"]["touchdown_scorers"]["maxItems"],3)
        self.assertNotIn("weekly_research",college["properties"])
        self.assertEqual(college["properties"]["picks"]["minItems"],0)
