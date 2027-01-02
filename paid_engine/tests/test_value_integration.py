import unittest
import json
from unittest.mock import Mock
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import ai_analysis
import main
from contract_incentives import applies as incentive_week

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
    def test_unranked_requires_explicit_boolean_opt_out(self):
        m=self.fixture()
        m["games"][0]["away_rank"]=None
        m["top25_only"]=False
        self.assertEqual(main.validate_manifest(m)[0],m["games"])
        m["top25_only"]="false"
        with self.assertRaises(ValueError):main.validate_manifest(m)
        m["top25_only"]=False
        m["games"][0]["scoreboard_state"]="in"
        with self.assertRaises(ValueError):main.validate_manifest(m)
    def test_invalid_stale_and_duplicates(self):
        m=self.fixture();m["games"]*=2
        with self.assertRaises(ValueError):main.validate_manifest(m)
        m=self.fixture();m["created_at"]=(datetime.now(timezone.utc)-timedelta(hours=3)).isoformat()
        with self.assertRaises(ValueError):main.validate_manifest(m)
    def test_nfl_manifest_event_metadata_is_propagated_and_conflicts_rejected(self):
        m=self.fixture()
        m.update(sport="nfl",week=17)
        m["games"][0]["sport"]="nfl"
        game=main.validate_manifest(m)[0][0]
        self.assertEqual(game["season"],2026)
        self.assertEqual(game["week"],17)
        self.assertTrue(incentive_week(game))
        for field, value in (("season",2025),("week",16)):
            conflict={**m,"games":[{**m["games"][0],field:value}]}
            with self.assertRaisesRegex(ValueError,"Conflicting NFL"):
                main.validate_manifest(conflict)
        self.assertNotIn("week",m["games"][0])

    def test_cache_key_uses_normalized_event_identity(self):
        g=self.fixture()["games"][0]
        self.assertNotEqual(main._analysis_cache_path(g),main._analysis_cache_path({**g,"event_id":"456"}))
        self.assertNotEqual(main._analysis_cache_path(g),main._analysis_cache_path({**g,"event_start_utc":(datetime.fromisoformat(g["event_start_utc"])+timedelta(days=1)).isoformat()}))
        self.assertEqual(main._analysis_cache_path(g),main._analysis_cache_path({**g,"event_start_utc":g["event_start_utc"].replace("+00:00","Z"),"Game Date (ET)":"different display"}))

    def test_college_does_not_weaken_nfl_schema(self):
        nfl=ai_analysis._analysis_schema(True);college=ai_analysis._analysis_schema(False,True)
        self.assertEqual(nfl["properties"]["picks"]["minItems"],5)
        self.assertEqual(nfl["properties"]["touchdown_scorers"]["minItems"],3)
        self.assertEqual(college["properties"]["picks"]["maxItems"],5)
        self.assertEqual(college["properties"]["touchdown_scorers"]["maxItems"],3)
        self.assertNotIn("weekly_research",college["properties"])
        self.assertEqual(college["properties"]["picks"]["minItems"],0)


class PaidContextSafetyTests(unittest.TestCase):
    def fixture(self):
        now=datetime.now(timezone.utc)
        kickoff=(now+timedelta(hours=2)).isoformat()
        game={"sport":"college","event_id":"123","event_start_utc":kickoff,
              "Away Team":"Team A","Home Team":"Team B","Game Status":"Scheduled","scoreboard_state":"pre"}
        quote={"sport":"college","event_id":"123","kickoff":kickoff,"team":"Team A",
               "player":"Eligible Player","market":"player_rush_yds","side":"over","point":50.5,
               "price":-110,"sportsbook":"Book","observed_at":(now-timedelta(minutes=2)).isoformat(),
               "market_updated_at":(now-timedelta(minutes=3)).isoformat(),"source_url":"https://example.com/quote"}
        return game, quote, now

    def test_fresh_quotes_are_bound_to_selected_event_and_college_prompt(self):
        game, quote, now = self.fixture()
        game["value_context"]={"captured_quotes":[quote,
            {**quote,"event_id":"456","player":"Wrong Event"},
            {**quote,"sport":"nfl","player":"Wrong Sport"},
            {**quote,"kickoff":(now+timedelta(hours=3)).isoformat(),"player":"Wrong Kickoff"},
            {**quote,"team":"Other Team","player":"Wrong Team"},
            {**quote,"market_updated_at":None,"player":"Undated Quote"},
            {**quote,"market_updated_at":(now-timedelta(hours=2)).isoformat(),"player":"Old Update"},
            {**quote,"observed_at":(now-timedelta(hours=2)).isoformat(),
             "market_updated_at":(now-timedelta(hours=2)).isoformat(),"player":"Stale Quote"}]}
        with patch("market_history.read_for_game",return_value=[]), \
             patch.object(ai_analysis.urllib.request,"urlopen",side_effect=RuntimeError("stop before network")) as request:
            with self.assertRaisesRegex(RuntimeError,"stop before network"):
                ai_analysis.analyze_game(game,"fake")
        prompt=json.loads(request.call_args.args[0].data)["input"][1]["content"]
        self.assertIn("Eligible Player",prompt)
        for name in ("Wrong Event","Wrong Sport","Wrong Kickoff","Wrong Team","Stale Quote","Undated Quote","Old Update"):
            self.assertNotIn(name,prompt)
        self.assertNotIn("Retain the original NFL research depth",prompt)
        self.assertIn("up to five supported props and three supported TDs",prompt)

    def test_paid_prompt_rechecks_watch_prices_at_consumption(self):
        game, _, now = self.fixture()
        row={"team":"Team A","player":"Watch Player","basis":"Current independent line",
             "price":"Book +250","break_even":0.2857,"comparison":0.3,
             "observed_at":(now-timedelta(minutes=16)).isoformat(),
             "market_updated_at":(now-timedelta(minutes=17)).isoformat()}
        game["value_context"]={"role_value_watch":[row]}
        with patch("market_history.read_for_game",return_value=[]), \
             patch.object(ai_analysis.urllib.request,"urlopen",side_effect=RuntimeError("stop before network")) as request:
            with self.assertRaisesRegex(RuntimeError,"stop before network"):
                ai_analysis.analyze_game(game,"fake")
        prompt=json.loads(request.call_args.args[0].data)["input"][1]["content"]
        self.assertIn("Saved same-event line (not current)",prompt)
        self.assertNotIn("Book +250",prompt)
        self.assertIn('"break_even":null',prompt)

    def test_kickoff_rechecked_after_history_read(self):
        game, _, now = self.fixture()
        game["event_start_utc"]=(now+timedelta(seconds=1)).isoformat()
        clock=Mock(wraps=datetime)
        clock.now.side_effect=[now, now+timedelta(seconds=2)]
        with patch("market_history.read_for_game",return_value=[]), \
             patch.object(ai_analysis,"datetime",clock), \
             patch.object(ai_analysis.urllib.request,"urlopen") as request:
            with self.assertRaisesRegex(RuntimeError,"no longer pregame"):
                ai_analysis.analyze_game(game,"fake")
            request.assert_not_called()

    def test_paid_late_season_prompt_checks_incentives_without_separate_api_request(self):
        game, _, now = self.fixture()
        game.update(sport="nfl",season_type=2)
        game=main.validate_manifest({"sport":"nfl","season":2026,"week":17,
                     "created_at":now.isoformat(),"games":[game]})[0][0]
        report={"team":"Team A","player":"Example Runner","metric":"rushing yards","remaining":50,
                "market":"player_rush_yds","published":(now-timedelta(hours=1)).isoformat(),
                "url":"https://example.com/incentive","eligible":True,"status":"Usage-supported"}
        game["value_context"]={"contract_incentive_context":{"reports":[report],"feeds_available":2}}
        with patch("market_history.read_for_game",return_value=[]), \
             patch.object(ai_analysis.urllib.request,"urlopen",side_effect=RuntimeError("stop before network")) as request:
            with self.assertRaisesRegex(RuntimeError,"stop before network"):
                ai_analysis.analyze_game(game,"fake")
        request.assert_called_once()
        payload=json.loads(request.call_args.args[0].data)
        prompt=payload["input"][1]["content"]
        self.assertIn("LATE-SEASON CONTRACT INCENTIVES",prompt)
        self.assertIn("Example Runner",prompt)
        self.assertIn("not a probability uplift",prompt)
        self.assertEqual(payload["text"]["format"]["schema"]["properties"]["picks"]["minItems"],5)
