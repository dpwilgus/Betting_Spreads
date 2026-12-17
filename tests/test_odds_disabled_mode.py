import unittest
from unittest.mock import patch

import main


class OddsApiDisabledModeTests(unittest.TestCase):
    def test_disabling_odds_api_skips_all_odds_requests_and_marks_research_mode(self):
        research = {"research_text": "ESPN player usage evidence."}
        with patch.object(main, "fetch_event_quotes") as fetch:
            main.attach_sportsbook_quotes(
                {"Away Team": "Seattle Seahawks", "Home Team": "Philadelphia Eagles"},
                research,
                use_odds_api=False,
            )
        fetch.assert_not_called()
        self.assertIs(research["odds_api_enabled"], False)
        self.assertEqual(research["odds_api_status"], "disabled_by_user")
        self.assertEqual(research["verified_player_prop_markets"], [])
        self.assertEqual(research["verified_sportsbook_game_markets"], [])
        self.assertIn("unverified research ideas", research["research_text"])


if __name__ == "__main__":
    unittest.main()
