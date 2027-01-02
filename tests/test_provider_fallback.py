import io
import unittest
import urllib.error
from unittest.mock import patch

from ai_analysis import (_apply_independent_injury_statuses, _bounded_research_text,
                         _filter_injury_impacts, _filter_player_props_by_usage, _filter_td_scorers_by_usage,
                         _research_player_usage, _separate_unverified_player_props,
                         _normalize_name, _validate_analysis, analyze_game)
from ai_providers import (Provider, _call_provider, _response_text, generate_json,
                          generate_json_ensemble, get_provider_usage_stats,
                          reset_provider_run_state)
from live_research import collect_game_research, _extract_roster_names


def valid_analysis():
    pick = {
        "rank": 1, "market_type": "Player Prop", "player_or_team": "Player A",
        "bet_description": "Over 50.5 receiving yards", "market_line": "Not verified",
        "play_threshold": "50.5 yards", "estimated_hit_probability": 55.0,
        "confidence": 5, "statistical_rationale": "Example rationale",
        "risk_factors": "Example risk", "data_quality": "Limited",
    }
    scorer = {
        "rank": 1, "player": "Player A", "team": "Team A",
        "availability": "Active",
        "availability_evidence": "Latest team injury report lists no designation.",
        "estimated_td_probability": 20.0, "confidence": 4,
        "rationale": "Example role", "risk_factors": "Example risk",
    }
    return {
        "summary": "Example summary", "game_script": "Example script",
        "picks": [dict(pick, rank=i) for i in range(1, 6)],
        "touchdown_scorers": [dict(scorer, rank=i) for i in range(1, 4)],
        "injury_impact": [],
        "data_gaps": [],
    }


class ProviderFallbackTests(unittest.TestCase):

    def test_verified_provider_preference_is_run_local_and_respects_overrides(self):
        import ai_providers as module
        self.addCleanup(module.reset_provider_run_state)
        module.reset_provider_run_state()
        providers = [(module.PROVIDERS[name], "test") for name in ("gemini", "groq", "nvidia")]
        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "", "BETTING_AI_ENSEMBLE": "0"}), \
             patch.object(module, "ensure_configured", return_value=providers), \
             patch.object(module, "_call_provider", return_value={"summary": "ok"}):
            self.assertEqual(generate_json("system", "user")[1], "gemini")
            module.remember_verified_provider("nvidia")
            self.assertEqual(generate_json("system", "user")[1], "nvidia")
            self.assertEqual(generate_json("system", "user", compact_research=True)[1], "gemini")
            with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "gemini"}):
                self.assertEqual(generate_json("system", "user")[1], "gemini")
            module.reset_provider_run_state()
            self.assertEqual(generate_json("system", "user")[1], "gemini")

    def test_verified_provider_preference_preserves_fallback(self):
        import ai_providers as module
        self.addCleanup(module.reset_provider_run_state)
        module.remember_verified_provider("nvidia")
        providers = [(module.PROVIDERS[name], "test") for name in ("gemini", "nvidia")]
        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "", "BETTING_AI_ENSEMBLE": "0"}), \
             patch.object(module, "ensure_configured", return_value=providers), \
             patch.object(module, "_call_provider", side_effect=[module.IncompleteResponseError("length"), {"ok": True}]):
            self.assertEqual(generate_json("system", "user")[1], "gemini")

    def test_verified_output_limits_and_actual_gemini_truncation_diagnostic(self):
        import ai_providers as module
        for compact, expected_gemini, expected_router in ((False, 6000, 3200), (True, 3500, 1400)):
            with patch.dict("os.environ", {}):
                import os
                os.environ.pop("GEMINI_MAX_OUTPUT_TOKENS", None)
                os.environ.pop("OPENROUTER_MAX_COMPLETION_TOKENS", None)
                with patch.object(module, "_request_json", return_value={"candidates": [{"finishReason": "MAX_TOKENS"}]}) as request:
                    with self.assertRaisesRegex(module.IncompleteResponseError, f"output limit={expected_gemini}"):
                        _call_provider(module.PROVIDERS["gemini"], "test", "system", "user", compact_research=compact)
                    self.assertEqual(request.call_args.args[1]["generationConfig"]["maxOutputTokens"], expected_gemini)
                with patch.object(module, "_request_json", return_value={"choices": [{"finish_reason": "length"}]}) as request:
                    with self.assertRaisesRegex(module.IncompleteResponseError, f"output limit={expected_router}"):
                        _call_provider(module.PROVIDERS["openrouter"], "test", "system", "user", compact_research=compact)
                    self.assertEqual(request.call_args.args[1]["max_completion_tokens"], expected_router)

    def test_groq_correction_retry_must_fit_token_budget(self):
        import ai_providers as module
        providers = [(module.PROVIDERS[name], "test") for name in ("groq", "nvidia")]
        def validate(data):
            if not data.get("ok"):
                raise RuntimeError("invalid " + "x"*700)
        failures = []
        with patch.object(module, "ensure_configured", return_value=providers), \
             patch.object(module, "_call_provider", side_effect=[{}, {"ok": True}]) as call, \
             patch.object(module.time, "sleep"), \
             patch.dict("os.environ", {"AI_PROVIDER_ORDER": "groq", "GROQ_MAX_COMPLETION_TOKENS": "1600"}):
            self.assertEqual(generate_json("system", "x"*16900, validator=validate, failure_log=failures)[1], "nvidia")
            self.assertEqual([c.args[0].name for c in call.call_args_list], ["groq", "nvidia"])
            self.assertTrue(any("validation retry skipped" in msg for msg in failures))

    def test_provider_order_override_does_not_exclude_other_configured_models(self):
        keys = {"groq": "groq-key", "gemini": "gemini-key", "nvidia": "nvidia-key"}
        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "groq"}), patch(
            "ai_providers._saved_key",
            side_effect=lambda provider: keys.get(provider.name, ""),
        ):
            configured = [provider.name for provider, _key in __import__(
                "ai_providers"
            )._configured_providers()]
        self.assertEqual(configured, ["groq", "gemini", "nvidia"])

    def test_default_uses_one_successful_provider_and_keeps_fallback_available(self):
        gemini = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        nvidia = Provider("nvidia", "NVIDIA_API_KEY", "nvidia", "url", "model", "openai")
        with patch(
            "ai_providers.ensure_configured",
            return_value=[(gemini, "key-one"), (nvidia, "key-two")],
        ), patch(
            "ai_providers.generate_json",
            return_value=({"summary": "Gemini"}, "gemini"),
        ) as generate, patch.dict("os.environ", {}, clear=True):
            results, failures, configured = generate_json_ensemble("system", "user")
        self.assertEqual(configured, ["gemini", "nvidia"])
        self.assertEqual(results, [({"summary": "Gemini"}, "gemini")])
        self.assertEqual(failures, [])
        generate.assert_called_once()
        self.assertNotIn("provider_filter", generate.call_args.kwargs)

    def test_blank_or_non_one_ensemble_setting_keeps_single_provider_default(self):
        gemini = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        nvidia = Provider("nvidia", "NVIDIA_API_KEY", "nvidia", "url", "model", "openai")
        for setting in ("", "true", "yes", "0", "false"):
            with self.subTest(setting=setting), patch(
                "ai_providers.ensure_configured",
                return_value=[(gemini, "key-one"), (nvidia, "key-two")],
            ), patch(
                "ai_providers.generate_json",
                return_value=({"summary": "Gemini"}, "gemini"),
            ) as generate, patch.dict(
                "os.environ", {"BETTING_AI_ENSEMBLE": setting}, clear=True
            ):
                results, failures, configured = generate_json_ensemble("system", "user")
                self.assertEqual([name for _result, name in results], ["gemini"])
                self.assertEqual(failures, [])
                self.assertEqual(configured, ["gemini", "nvidia"])
                generate.assert_called_once()

    def test_provider_filter_failure_message_names_only_selected_provider(self):
        groq = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        nvidia = Provider("nvidia", "NVIDIA_API_KEY", "nvidia", "url", "model", "openai")
        with patch(
            "ai_providers.ensure_configured",
            return_value=[(groq, "groq-key"), (nvidia, "nvidia-key")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers._call_provider",
            side_effect=[RuntimeError("invalid JSON"), RuntimeError("invalid JSON")],
        ), patch(
            "ai_providers.time.sleep"
        ):
            with self.assertRaisesRegex(
                RuntimeError, "Provider 'groq' failed after retries"
            ) as error:
                generate_json("system", "user", provider_filter="groq")
        self.assertNotIn("All configured AI providers failed", str(error.exception))

    def test_opt_in_ensemble_queries_each_configured_provider(self):
        gemini = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        nvidia = Provider("nvidia", "NVIDIA_API_KEY", "nvidia", "url", "model", "openai")
        with patch(
            "ai_providers.ensure_configured",
            return_value=[(gemini, "key-one"), (nvidia, "key-two")],
        ), patch(
            "ai_providers.generate_json",
            side_effect=[({"summary": "Gemini"}, "gemini"), ({"summary": "NVIDIA"}, "nvidia")],
        ) as generate, patch.dict("os.environ", {"BETTING_AI_ENSEMBLE": "1"}):
            results, failures, configured = generate_json_ensemble("system", "user")
        self.assertEqual(configured, ["gemini", "nvidia"])
        self.assertEqual([name for _result, name in results], ["gemini", "nvidia"])
        self.assertEqual(failures, [])
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(
            [call.kwargs["provider_filter"] for call in generate.call_args_list],
            ["gemini", "nvidia"],
        )

    def test_provider_skip_list_resets_for_new_run(self):
        skipped = {"gemini", "groq"}

        with patch("ai_providers._SKIP_PROVIDER_FOR_RUN", skipped):
            reset_provider_run_state()

        self.assertEqual(skipped, set())

    def test_falls_back_after_quota_error(self):
        first = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        second = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")

        quota_error = urllib.error.HTTPError(
            "https://example.test", 429, "quota", {}, io.BytesIO(b"quota")
        )

        with patch(
            "ai_providers.ensure_configured",
            return_value=[(first, "key-one"), (second, "key-two")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers._call_provider",
            side_effect=[quota_error, {"summary": "ok"}],
        ) as call:
            result, provider = generate_json("system", "user")

        self.assertEqual(result["summary"], "ok")
        self.assertEqual(provider, "groq")
        self.assertEqual(call.call_count, 2)

    def test_tpm_429_falls_back_without_repeating_same_prompt(self):
        first = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        second = Provider("nvidia", "NVIDIA_API_KEY", "nvidia", "url", "model", "openai")
        tpm_error = urllib.error.HTTPError(
            "https://example.test", 429, "rate limit", {},
            io.BytesIO(b"Rate limit reached on tokens per minute: Limit 8000")
        )
        with patch(
            "ai_providers.ensure_configured",
            return_value=[(first, "groq-key"), (second, "nvidia-key")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers._call_provider",
            side_effect=[tpm_error, {"summary": "fallback succeeded"}],
        ) as call, patch("ai_providers.time.sleep") as sleep:
            result, provider = generate_json("system", "user")
        self.assertEqual(result["summary"], "fallback succeeded")
        self.assertEqual(provider, "nvidia")
        self.assertEqual(call.call_count, 2)
        sleep.assert_not_called()

    def test_retries_temporary_429_without_retry_after(self):
        first = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")

        rate_error = urllib.error.HTTPError(
            "https://example.test", 429, "rate limit", {},
            io.BytesIO(b"rate limit")
        )

        with patch(
            "ai_providers.ensure_configured",
            return_value=[(first, "key-one")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers.time.sleep"
        ) as sleep, patch(
            "ai_providers._call_provider",
            side_effect=[rate_error, {"summary": "ok"}],
        ) as call:
            result, provider = generate_json("system", "user")

        self.assertEqual(result["summary"], "ok")
        self.assertEqual(provider, "groq")
        self.assertEqual(call.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_retries_server_error_before_fallback(self):
        first = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        second = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")

        server_error = urllib.error.HTTPError(
            "https://example.test", 503, "unavailable", {}, io.BytesIO(b"server error")
        )

        with patch(
            "ai_providers.ensure_configured",
            return_value=[(first, "key-one"), (second, "key-two")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers.time.sleep"
        ) as sleep, patch(
            "ai_providers._call_provider",
            side_effect=[server_error, server_error, server_error, {"summary": "ok"}],
        ) as call:
            result, provider = generate_json("system", "user")

        self.assertEqual(result["summary"], "ok")
        self.assertEqual(provider, "groq")
        self.assertEqual(call.call_count, 4)
        self.assertEqual(sleep.call_count, 2)


    def test_groq_tpm_retry_honors_provider_wait_and_keeps_provider_available(self):
        first = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        rate_error = urllib.error.HTTPError(
            "https://example.test", 429, "rate limit", {},
            io.BytesIO(b"Rate limit reached. Please try again in 11.445s.")
        )
        skipped = set()
        with patch(
            "ai_providers.ensure_configured", return_value=[(first, "key-one")]
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", skipped
        ), patch(
            "ai_providers.time.sleep"
        ) as sleep, patch(
            "ai_providers._call_provider",
            side_effect=[rate_error, {"summary": "recovered"}],
        ) as call:
            result, provider = generate_json("system", "user")
        self.assertEqual(result["summary"], "recovered")
        self.assertEqual(provider, "groq")
        sleep.assert_called_once_with(11.445)
        self.assertNotIn("groq", skipped)
        self.assertEqual(call.call_count, 2)

    def test_compact_research_retries_short_explicit_tpm_wait_once(self):
        provider = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        rate_error = urllib.error.HTTPError(
            "https://example.test", 429, "rate limit", {},
            io.BytesIO(b"Rate limit reached on tokens per minute. Please try again in 3.25s.")
        )
        with patch("ai_providers.ensure_configured", return_value=[(provider, "key")]), \
                patch("ai_providers._SKIP_PROVIDER_FOR_RUN", set()), \
                patch("ai_providers._call_provider", side_effect=[rate_error, {"picks": ["P1"]}]) as call, \
                patch("ai_providers.time.sleep") as sleep:
            result, name = generate_json("system", "user", compact_research=True)
        self.assertEqual(name, "groq")
        self.assertEqual(result["picks"], ["P1"])
        self.assertEqual(call.call_count, 2)
        sleep.assert_called_once_with(3.75)

    def test_groq_tpm_error_falls_through_without_retrying_same_request(self):
        first = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        rate_error = urllib.error.HTTPError(
            "https://example.test", 429, "rate limit", {},
            io.BytesIO(
                b"Rate limit reached for model; tokens per minute (TPM): "
                b"Limit 8000, Used 4110, Requested 4465. Please try again in 4.3125s."
            )
        )
        with patch(
            "ai_providers.ensure_configured", return_value=[(first, "key-one")]
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers.time.sleep"
        ) as sleep, patch(
            "ai_providers._call_provider", side_effect=rate_error
        ) as call:
            with self.assertRaisesRegex(RuntimeError, "All configured AI providers failed"):
                generate_json("system", "user")
        sleep.assert_not_called()
        self.assertEqual(call.call_count, 1)

    def test_temporary_tpm_failure_does_not_disable_provider_for_next_game(self):
        first = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        rate_error = urllib.error.HTTPError(
            "https://example.test", 429, "rate limit", {},
            io.BytesIO(b"tokens per minute limit; try again in 45s")
        )
        skipped = set()
        with patch(
            "ai_providers.ensure_configured", return_value=[(first, "key-one")]
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", skipped
        ), patch(
            "ai_providers.time.sleep"
        ), patch(
            "ai_providers._call_provider",
            side_effect=[rate_error, {"summary": "next game"}],
        ) as call:
            with self.assertRaises(RuntimeError):
                generate_json("system", "first game")
            self.assertNotIn("groq", skipped)
            result, provider = generate_json("system", "second game")
        self.assertEqual(result["summary"], "next game")
        self.assertEqual(provider, "groq")
        self.assertEqual(call.call_count, 2)

    def test_groq_tpm_preflight_skips_oversized_request_and_uses_fallback(self):
        groq = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        gemini = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")

        with patch.dict("os.environ", {"GROQ_MAX_COMPLETION_TOKENS": "1600"}), patch(
            "ai_providers.ensure_configured",
            return_value=[(groq, "groq-key"), (gemini, "gemini-key")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers._estimate_prompt_tokens", return_value=5000
        ), patch(
            "ai_providers._call_provider", return_value={"summary": "fallback"}
        ) as call:
            result, selected = generate_json("system", "user")

        self.assertEqual(selected, "gemini")
        self.assertEqual(result["summary"], "fallback")
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[0].name, "gemini")

    def test_invalid_groq_setup_or_prompt_factory_falls_back_and_reports_failure(self):
        groq = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        nvidia = Provider("nvidia", "NVIDIA_API_KEY", "nvidia", "url", "model", "openai")
        for invalid_env in (True, False):
            def factory(name):
                if name == "groq" and not invalid_env:
                    raise ValueError("provider-specific prompt failed")
                return "system", "user"
            with self.subTest(invalid_env=invalid_env), patch.dict("os.environ", {
                "GROQ_MAX_COMPLETION_TOKENS": "" if invalid_env else "1600", "BETTING_AI_ENSEMBLE": "0"
            }), patch("ai_providers.ensure_configured", return_value=[(groq, "g"), (nvidia, "n")]), patch(
                "ai_providers._SKIP_PROVIDER_FOR_RUN", set()), patch(
                "ai_providers._call_provider", return_value={"summary": "fallback"}) as request:
                results, failures, configured = generate_json_ensemble("system", "user", prompt_factory=factory)
            self.assertEqual(results, [({"summary": "fallback"}, "nvidia")])
            self.assertEqual(configured, ["groq", "nvidia"])
            self.assertEqual(len(failures), 1)
            self.assertIn("groq: prompt setup failed", failures[0])
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0], nvidia)

    def test_successful_fallback_retains_prior_provider_error(self):
        gemini = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        nvidia = Provider("nvidia", "NVIDIA_API_KEY", "nvidia", "url", "model", "openai")
        error = urllib.error.HTTPError("https://example.test", 429, "quota", {}, io.BytesIO(b"daily quota"))
        with patch.dict("os.environ", {"BETTING_AI_ENSEMBLE": "0"}), patch(
            "ai_providers.ensure_configured", return_value=[(gemini, "g"), (nvidia, "n")]), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()), patch(
            "ai_providers._call_provider", side_effect=[error, {"summary": "fallback"}]):
            results, failures, _configured = generate_json_ensemble("system", "user")
        self.assertEqual(results[0][1], "nvidia")
        self.assertEqual(len(failures), 1)
        self.assertIn("gemini: HTTP 429", failures[0])

    def test_provider_validator_rejects_unavailable_player_before_accepting_result(self):
        import copy
        initial = valid_analysis()
        initial["picks"] = initial["picks"][:1]
        initial["touchdown_scorers"] = []
        good = copy.deepcopy(initial)
        good["picks"][0]["player_or_team"] = "Available Player"
        game = {"Away Team": "Team A", "Home Team": "Team B", "Game Date (ET)": "Sunday",
                "Betting Line": "Team A +2.5"}
        research = {"research_text": "Independent evidence.", "sources": [],
                    "injury_statuses": [{"player": "Player A", "status": "Out"}]}
        def fake_generate(_system, _user, validator=None, prompt_factory=None):
            with self.assertRaisesRegex(RuntimeError, "independently reported unavailable"):
                validator(initial)
            validator(good)
            return [(good, "nvidia")], [], ["nvidia"]
        with patch("ai_analysis.generate_json_ensemble", side_effect=fake_generate):
            analyze_game(game, research=research)

    def test_openai_compatible_response_extracts_json(self):
        provider = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        result = _response_text(provider, {
            "choices": [{"message": {"content": "```json\n{\"ok\": true}\n```"}}]
        })
        self.assertEqual(result, '{"ok": true}')

    def test_nvidia_is_last_in_default_provider_order(self):
        from ai_providers import PROVIDER_ORDER
        self.assertEqual(PROVIDER_ORDER, ("gemini", "groq", "openrouter", "nvidia"))

    def test_nvidia_is_optional_and_configured_only_with_a_saved_key(self):
        from ai_providers import _configured_providers
        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "gemini,groq,openrouter,nvidia"}, clear=False), patch(
            "ai_providers._saved_key",
            side_effect=lambda provider: "test-key" if provider.name != "nvidia" else "",
        ):
            providers = _configured_providers()
        self.assertEqual(
            [provider.name for provider, _ in providers],
            ["gemini", "groq", "openrouter"],
        )

        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "gemini,groq,openrouter,nvidia"}, clear=False), patch(
            "ai_providers._saved_key", return_value="test-key"
        ):
            providers = _configured_providers()
        self.assertEqual(
            [provider.name for provider, _ in providers],
            ["gemini", "groq", "openrouter", "nvidia"],
        )

        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "nvidia"}, clear=False), patch(
            "ai_providers._saved_key", return_value="test-key"
        ):
            providers = _configured_providers()
        self.assertEqual(
            [provider.name for provider, _ in providers],
            ["nvidia", "gemini", "groq", "openrouter"],
        )

    def test_nvidia_request_uses_hosted_nim_compatible_payload(self):
        provider = Provider(
            "nvidia", "NVIDIA_API_KEY", "nvidia_api_key",
            "https://integrate.api.nvidia.com/v1/chat/completions",
            "nvidia/nemotron-3-ultra-550b-a55b", "openai",
        )
        response = {
            "choices": [{"message": {"content": '{"summary":"ok"}'}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8},
        }
        with patch("ai_providers._request_json", return_value=response) as request, patch.dict(
            "os.environ", {
                "NVIDIA_MODEL": "nvidia/nemotron-3.5-lightning-30b-a3b",
                "NVIDIA_MAX_TOKENS": "1800",
            }
        ):
            result = _call_provider(provider, "nvidia-test-key", "system", "user")
        args = request.call_args
        self.assertEqual(args.args[0], provider.endpoint)
        self.assertEqual(args.args[2]["Authorization"], "Bearer nvidia-test-key")
        payload = args.args[1]
        self.assertEqual(payload["model"], "nvidia/nemotron-3.5-lightning-30b-a3b")
        self.assertEqual(payload["max_tokens"], 1800)
        self.assertNotIn("max_completion_tokens", payload)
        self.assertNotIn("response_format", payload)
        self.assertEqual(result, {"summary": "ok"})

    def test_analysis_schema_validation(self):
        _validate_analysis(valid_analysis())

    def test_analysis_rejects_more_than_five_recommendations(self):
        data = valid_analysis()
        data["picks"].extend(
            dict(data["picks"][0], rank=rank)
            for rank in range(6, 9)
        )
        with self.assertRaisesRegex(RuntimeError, "at most five"):
            _validate_analysis(data)

    def test_analysis_allows_fewer_evidence_supported_recommendations(self):
        data = valid_analysis()
        data["picks"] = data["picks"][:2]
        data["touchdown_scorers"] = data["touchdown_scorers"][:1]
        _validate_analysis(data)

    def test_touchdown_scorers_must_belong_to_matchup_roster(self):
        data = valid_analysis()
        data["touchdown_scorers"][0]["player"] = "Eli Manning"
        data["touchdown_scorers"][0]["team"] = "New York Giants"
        with self.assertRaisesRegex(RuntimeError, "not found on the current ESPN roster"):
            _validate_analysis(
                data,
                rosters={"Washington Commanders": ["Jayden Daniels", "Player A"],
                         "New York Giants": ["Daniel Jones"]},
                team_names=("Washington Commanders", "New York Giants"),
            )

    def test_touchdown_scorer_team_must_be_one_of_matchup_teams(self):
        data = valid_analysis()
        data["touchdown_scorers"][0]["team"] = "Dallas Cowboys"
        with self.assertRaisesRegex(RuntimeError, "outside this matchup"):
            _validate_analysis(
                data,
                rosters={"Team A": ["Player A"], "Team B": ["Player B"]},
                team_names=("Team A", "Team B"),
            )

    def test_player_prop_must_name_a_current_roster_player(self):
        data = valid_analysis()
        data["picks"][0]["player_or_team"] = "Eli Manning"
        with self.assertRaisesRegex(RuntimeError, "not found on either current ESPN roster"):
            _validate_analysis(
                data,
                rosters={"Team A": ["Player A"], "Team B": ["Player B"]},
                team_names=("Team A", "Team B"),
            )

    def test_roster_extractor_reads_nested_espn_athletes(self):
        names = _extract_roster_names({
            "athletes": [
                {"fullName": "Player One", "position": {"abbreviation": "QB"}},
                {"items": [{"displayName": "Player Two", "position": "WR"}]},
            ]
        })
        self.assertEqual(names, ["Player One", "Player Two"])

    def test_research_is_available_without_event_id_or_ai_key(self):
        with patch("live_research._collect_independent_news", return_value=([], [])):
            result = collect_game_research({
                "Away Team": "Away", "Home Team": "Home", "Game Date (ET)": "Sunday",
                "Betting Line": "Unavailable",
            })
        self.assertIn("No ESPN event ID", result["research_text"])
        self.assertTrue(result["sources"])


    def test_retries_connection_error_before_accepting_response(self):
        first = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        second = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")

        with patch(
            "ai_providers.ensure_configured",
            return_value=[(first, "key-one"), (second, "key-two")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers.time.sleep"
        ) as sleep, patch(
            "ai_providers._call_provider",
            side_effect=[urllib.error.URLError("temporary connection failure"), {"summary": "ok"}],
        ) as call:
            result, provider = generate_json("system", "user")

        self.assertEqual(result["summary"], "ok")
        self.assertEqual(provider, "gemini")
        self.assertEqual(call.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_skipped_provider_stays_skipped_for_rest_of_run(self):
        first = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        second = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")

        quota_error = urllib.error.HTTPError(
            "https://example.test", 429, "quota", {}, io.BytesIO(b"quota")
        )

        with patch(
            "ai_providers.ensure_configured",
            return_value=[(first, "key-one"), (second, "key-two")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ) as skipped, patch(
            "ai_providers._call_provider",
            side_effect=[
                quota_error,
                {"summary": "first game"},
                {"summary": "second game"},
            ],
        ) as call:
            first_result, first_provider = generate_json("system", "game one")
            self.assertIn("gemini", skipped)

            second_result, second_provider = generate_json("system", "game two")

        self.assertEqual(first_result["summary"], "first game")
        self.assertEqual(second_result["summary"], "second game")
        self.assertEqual(first_provider, "groq")
        self.assertEqual(second_provider, "groq")
        self.assertEqual(call.call_count, 3)
        self.assertEqual(
            [entry.args[0].name for entry in call.call_args_list],
            ["gemini", "groq", "groq"],
        )

    def test_validation_retry_includes_actionable_feedback(self):
        provider = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")

        def validator(result):
            if result.get("valid") is not True:
                raise RuntimeError("AI response omitted the required underdog assessment.")

        with patch(
            "ai_providers.ensure_configured", return_value=[(provider, "key-one")]
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers.time.sleep"
        ), patch(
            "ai_providers._call_provider",
            side_effect=[{"valid": False}, {"valid": True, "summary": "repaired"}],
        ) as call:
            result, selected = generate_json(
                "system", "original user prompt", validator=validator
            )

        self.assertEqual(selected, "gemini")
        self.assertEqual(result["summary"], "repaired")
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args_list[0].args[3], "original user prompt")
        retry_prompt = call.call_args_list[1].args[3]
        self.assertIn("VALIDATION CORRECTION REQUIRED", retry_prompt)
        self.assertIn("omitted the required underdog assessment", retry_prompt)

    def test_falls_back_when_provider_response_fails_validation(self):
        first = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        second = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")

        def validator(result):
            if result.get("valid") is not True:
                raise RuntimeError("Response failed schema validation.")

        with patch(
            "ai_providers.ensure_configured",
            return_value=[(first, "key-one"), (second, "key-two")],
        ), patch(
            "ai_providers._SKIP_PROVIDER_FOR_RUN", set()
        ), patch(
            "ai_providers._call_provider",
            side_effect=[
                {"valid": False},
                {"valid": False},
                {"valid": True, "summary": "accepted"},
            ],
        ) as call:
            result, provider = generate_json("system", "user", validator=validator)

        self.assertEqual(result["summary"], "accepted")
        self.assertEqual(provider, "groq")
        self.assertEqual(call.call_count, 3)


    def test_groq_gpt_oss_uses_supported_reasoning_parameter(self):
        provider = Provider(
            "groq", "GROQ_API_KEY", "groq",
            "https://api.groq.com/openai/v1/chat/completions",
            "openai/gpt-oss-20b", "openai",
        )

        with patch.dict("os.environ", {"GROQ_MAX_COMPLETION_TOKENS": "2400"}), patch(
            "ai_providers._request_json", return_value={}
        ) as request, patch(
            "ai_providers._response_text", return_value='{"ok": true}'
        ):
            result = _call_provider(provider, "test-key", "system", "user")

        payload = request.call_args.args[1]

        self.assertTrue(result["ok"])
        self.assertIs(payload["include_reasoning"], False)
        self.assertNotIn("reasoning_format", payload)
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["max_completion_tokens"], 1600)
        self.assertEqual(payload["response_format"], {"type": "json_object"})


    def test_research_prompt_truncates_only_between_complete_sections(self):
        research = "HEADER\n\nINJURIES: complete\n\nTEAM STATS: " + ("x" * 200)
        with patch("ai_analysis.MAX_RESEARCH_PROMPT_CHARS", 100):
            result, truncated = _bounded_research_text(research)

        self.assertTrue(truncated)
        self.assertIn("HEADER", result)
        self.assertIn("INJURIES: complete", result)
        self.assertNotIn("TEAM STATS:", result)
        self.assertIn("[Research truncated.]", result)
        self.assertLessEqual(len(result), 100)

    def test_research_truncation_skips_oversized_section_and_keeps_later_evidence(self):
        research = (
            "HEADER"
            + "\n\nINJURIES: " + ("x" * 120)
            + "\n\nPLAYER LOGS: compact evidence"
        )
        with patch("ai_analysis.MAX_RESEARCH_PROMPT_CHARS", 100):
            result, truncated = _bounded_research_text(research)

        self.assertTrue(truncated)
        self.assertIn("HEADER", result)
        self.assertNotIn("INJURIES:", result)
        self.assertIn("PLAYER LOGS: compact evidence", result)
        self.assertIn("[Research truncated.]", result)
        self.assertLessEqual(len(result), 100)

    def test_short_research_prompt_is_not_changed(self):
        research = "HEADER\n\nINJURIES: complete"
        result, truncated = _bounded_research_text(research)
        self.assertEqual(result, research)
        self.assertFalse(truncated)

    def test_provider_validator_rejects_unquoted_props_when_market_pool_supports_five(self):
        analysis = valid_analysis()
        quotes = []
        for index, pick in enumerate(analysis["picks"]):
            player = f"Player {index}"
            pick["player_or_team"] = player
            pick["bet_description"] = "Over 50.5 receiving yards"
            pick["play_threshold"] = "Over 50.5"
            quotes.append({
                "player": player, "market_key": "player_reception_yds",
                "market_type": "player", "side": "Over", "point": 50.5,
                "line": "Over 50.5", "price": "-110", "sportsbook": "DraftKings",
                "source_url": "https://the-odds-api.com/", "retrieved_at": "2026-11-29T12:00:00Z",
            })
        for index, scorer in enumerate(analysis["touchdown_scorers"]):
            scorer["player"] = f"Scorer {index}"
            quotes.append({
                "player": scorer["player"], "market_key": "player_anytime_td",
                "market_type": "player", "side": "Yes", "line": "Yes",
                "price": "+250", "sportsbook": "DraftKings",
                "source_url": "https://the-odds-api.com/", "retrieved_at": "2026-11-29T12:00:00Z",
            })

        captured = {}
        game = {
            "Away Team": "Team A", "Home Team": "Team B",
            "Game Date (ET)": "Sunday", "Betting Line": "Team A +2.5",
        }
        research = {
            "research_text": "Independent research without structured player logs.",
            "sources": [],
            "verified_player_prop_markets": quotes,
            "verified_sportsbook_game_markets": [],
        }

        def fake_generate(_system, _user, validator=None, prompt_factory=None):
            captured["validator"] = validator
            return [(analysis, "gemini")], [], ["gemini"]

        with patch("ai_analysis.generate_json_ensemble", side_effect=fake_generate):
            analyze_game(game, research=research)

        invalid = valid_analysis()
        invalid["picks"][0]["player_or_team"] = "Unquoted Player"
        with self.assertRaisesRegex(RuntimeError, "does not match an exact supplied sportsbook quote"):
            captured["validator"](invalid)

    def test_analysis_prompt_uses_compact_contract_and_keeps_research(self):
        game = {
            "Away Team": "Los Angeles Chargers", "Home Team": "Baltimore Ravens",
            "Game Date (ET)": "Monday", "Betting Line": "BAL -4.5",
        }
        research = {
            "research_text": (
                "CURRENT INJURY EVIDENCE: Example player is questionable.\\n\\n"
                "THE ODDS API VERIFIED PLAYER-PROP QUOTES: Player A | receiving yards | "
                "Over 50.5 | -110 | DraftKings | retrieved 2026-11-16T17:00:00Z"
            ),
            "sources": [{"title": "ESPN", "url": "https://example.test"}],
        }

        with patch(
            "ai_analysis.generate_json_ensemble",
            return_value=([(valid_analysis(), "gemini")], [], ["gemini"]),
        ) as generate:
            result = analyze_game(game, research=research)

        system_prompt, base_user_prompt = generate.call_args.args[:2]
        prompt_factory = generate.call_args.kwargs["prompt_factory"]
        system_prompt, user_prompt = prompt_factory("gemini")
        self.assertIn("Target three ranked VERIFIED PLAYER PROPS when at least three exact", system_prompt)
        self.assertIn("Target five ranked PLAYER PROPS when at least five exact", user_prompt)
        self.assertIn("Every returned pick must match an exact supplied Odds API player", user_prompt)
        self.assertIn("Do not produce any game-level recommendation", user_prompt)
        self.assertNotIn("Model-only leans remain separate", user_prompt)
        self.assertIn("CURRENT INJURY EVIDENCE", user_prompt)
        self.assertIn("THE ODDS API VERIFIED PLAYER-PROP QUOTES", user_prompt)
        self.assertIn("Evaluate the full quoted candidate pool", user_prompt)
        self.assertIn("Analyze this upcoming NFL matchup", base_user_prompt)
        self.assertIn("REQUIRED JSON OUTPUT SCHEMA", system_prompt)
        self.assertIn('"estimated_hit_probability"', system_prompt)
        self.assertIn('"estimated_td_probability"', system_prompt)
        self.assertIn("statistical_rationale", user_prompt)
        self.assertIn("touchdown_scorers", user_prompt)
        self.assertIn("Return three anytime-touchdown candidates when three verified", user_prompt)
        self.assertNotIn("full-game game-level recommendation", user_prompt)
        self.assertNotIn("Never recommend first-half, first-quarter", user_prompt)
        self.assertNotIn("underdog_analysis", user_prompt)
        self.assertNotIn("sneaky_props", user_prompt)
        self.assertIn("elite defensive absence", user_prompt)
        self.assertIn("summary <= 90 words", user_prompt)
        self.assertIn("statistical_rationale <= 24 words", user_prompt)
        self.assertIn("return no more than five material injury/news impacts", user_prompt)
        self.assertIn("Questionable TD risk_factors must start 'Questionable:'", user_prompt)
        self.assertNotIn('"additionalProperties"', user_prompt)
        self.assertLess(len(system_prompt) + len(user_prompt), 15000)
        self.assertEqual(result["ai_provider"], "gemini")
        self.assertEqual(result["sources"], research["sources"])

    def test_provider_usage_tracks_requests_and_reported_tokens(self):
        provider = Provider("groq", "GROQ_API_KEY", "groq", "url", "model", "openai")
        response = {
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 123, "completion_tokens": 45},
        }

        reset_provider_run_state()
        with patch("ai_providers._request_json", return_value=response):
            result = _call_provider(provider, "test-key", "system prompt", "user prompt")

        stats = get_provider_usage_stats()["groq"]
        self.assertTrue(result["ok"])
        self.assertEqual(stats["requests"], 1)
        self.assertEqual(stats["successful_responses"], 1)
        self.assertEqual(stats["prompt_characters"], len("system promptuser prompt"))
        self.assertEqual(stats["prompt_tokens"], 123)
        self.assertEqual(stats["completion_tokens"], 45)

    def test_provider_credentials_are_cached_for_one_run(self):
        provider = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        configured = [(provider, "test-key")]

        with patch("ai_providers._CONFIGURED_PROVIDERS_CACHE", None), patch(
            "ai_providers._configured_providers", return_value=configured
        ) as load:
            first = __import__("ai_providers").ensure_configured()
            second = __import__("ai_providers").ensure_configured()

        self.assertEqual(first, configured)
        self.assertEqual(second, configured)
        load.assert_called_once()

    def test_reset_provider_run_state_clears_cached_credentials(self):
        provider = Provider("gemini", "GEMINI_API_KEY", "gemini", "url", "model", "gemini")
        configured = [(provider, "test-key")]

        with patch("ai_providers._CONFIGURED_PROVIDERS_CACHE", None), patch(
            "ai_providers._configured_providers", return_value=configured
        ) as load:
            module = __import__("ai_providers")
            module.ensure_configured()
            module.reset_provider_run_state()
            module.ensure_configured()

        self.assertEqual(load.call_count, 2)


    def test_player_props_are_rejected_when_threshold_conflicts_with_espn_stats(self):
        research = """ESPN CURRENT-SEASON PLAYER GAME LOGS — Team (selected by ESPN depth chart; retrieved 2026-11-13): [{"player":"Josh Jacobs","position":"RB","season_game_log":{"games_available":9,"season_totals":{"Regular Season Stats":{"rushingYards":"80","rushingAttempts":"36"}},"recent_games":[{"stats":{"rushingYards":"3"}},{"stats":{"rushingYards":"-1"}}]}}]"""
        usage = _research_player_usage(research)
        data = {"picks":[{
            "market_type":"Player Prop","player_or_team":"Josh Jacobs",
            "bet_description":"Rushing Yards Over 65.5",
            "play_threshold":"65.5 yards",
        }]}
        gaps = _filter_player_props_by_usage(data, usage)
        self.assertEqual(data["picks"], [])
        self.assertTrue(any("materially conflicts" in gap for gap in gaps))

    def test_td_filter_rejects_quarterback_without_rushing_td_profile(self):
        usage = {
            "jordanlove": {
                "player":"Jordan Love","position":"QB","games_available":9,
                "season":{"rushingAttempts":12,"rushingTouchdowns":2},
                "recent":[]
            },
            "justinjefferson": {
                "player":"Justin Jefferson","position":"WR","games_available":9,
                "season":{"receivingTargets":65,"receivingTouchdowns":1},
                "recent":[]
            },
        }
        data = {"touchdown_scorers":[
            {"player":"Jordan Love","estimated_td_probability":30},
            {"player":"Justin Jefferson","estimated_td_probability":25},
        ]}
        gaps = _filter_td_scorers_by_usage(data, usage)
        self.assertEqual([p["player"] for p in data["touchdown_scorers"]], ["Justin Jefferson"])
        self.assertEqual(data["touchdown_scorers"][0]["rank"], 1)
        self.assertTrue(any("Jordan Love" in gap for gap in gaps))

    def test_missing_injury_record_never_gets_reported_as_active(self):
        data = {
            "picks":[{
                "market_type":"Player Prop","player_or_team":"Player A",
                "risk_factors":"No current risks",
            }],
            "touchdown_scorers":[{
                "player":"Player A","availability":"Active",
                "availability_evidence":"No injury report today",
                "confidence":7,"risk_factors":"",
            }],
        }
        _apply_independent_injury_statuses(data, [])
        self.assertEqual(data["touchdown_scorers"][0]["availability"], "No injury designation found")
        self.assertEqual(data["picks"][0]["availability"], "No injury designation found")
        self.assertIn("active status is not confirmed", data["touchdown_scorers"][0]["availability_evidence"])


    def test_model_only_player_props_are_not_actionable_sportsbook_picks(self):
        data = {"picks":[{
            "market_type":"Player Prop","player_or_team":"Jordan Love",
            "bet_description":"Passing Yards Over","market_line":"Not verified",
            "play_threshold":"255.5",
        }]}
        gaps = _separate_unverified_player_props(data, {"verified_player_prop_markets":[]})
        self.assertEqual(data["picks"], [])
        self.assertEqual(data["model_only_picks"], [])
        self.assertTrue(any("no exact player" in gap for gap in gaps))

    def test_player_prop_with_independent_sportsbook_quote_remains_actionable(self):
        data = {"picks":[{
            "market_type":"Player Prop","player_or_team":"Jordan Love",
            "bet_description":"Passing Yards Over 250.5","market_line":"Not verified",
            "play_threshold":"250.5 yards",
        }]}
        quote = {
            "player":"Jordan Love","market":"Passing Yards","market_key":"player_pass_yds",
            "side":"over","point":250.5,"line":"250.5",
            "price":"-110","sportsbook":"ExampleBook",
            "source_url":"https://sportsbook.example/market",
            "retrieved_at":"2026-11-14T00:00:00Z",
        }
        _separate_unverified_player_props(data, {"verified_player_prop_markets":[quote]})
        self.assertEqual(len(data["picks"]), 1)
        self.assertEqual(data["picks"][0]["market_line"], "250.5 (-110) — ExampleBook")
        self.assertEqual(data["model_only_picks"], [])

    def test_injury_impact_drops_affected_player_who_is_out(self):
        data = {"injury_impact":[{
            "injured_player":"Blake Cashman","team":"Minnesota Vikings",
            "affected_player":"Josh Jacobs","affected_team":"Green Bay Packers",
            "impact_direction":"Positive",
        }]}
        statuses = [
            {"player":"Blake Cashman","team":"Minnesota Vikings","status":"Out","position":"LB"},
            {"player":"Josh Jacobs","team":"Green Bay Packers","status":"Out","position":"RB"},
        ]
        rosters = {
            "Minnesota Vikings":["Blake Cashman"],
            "Green Bay Packers":["Josh Jacobs"],
        }
        gaps = _filter_injury_impacts(
            data,statuses,rosters,("Minnesota Vikings","Green Bay Packers")
        )
        self.assertEqual(data["injury_impact"], [])
        self.assertTrue(any("Josh Jacobs" in gap and "Out" in gap for gap in gaps))

    def test_injury_impact_keeps_cross_team_matchup_effect_for_available_player(self):
        data = {"injury_impact":[{
            "injured_player":"Blake Cashman","team":"Minnesota Vikings",
            "affected_player":"Matthew Golden","affected_team":"Green Bay Packers",
            "impact_direction":"Positive",
        }]}
        statuses = [
            {"player":"Blake Cashman","team":"Minnesota Vikings","status":"Out","position":"LB"},
        ]
        rosters = {
            "Minnesota Vikings":["Blake Cashman"],
            "Green Bay Packers":["Matthew Golden"],
        }
        _filter_injury_impacts(
            data,statuses,rosters,("Minnesota Vikings","Green Bay Packers")
        )
        self.assertEqual(len(data["injury_impact"]), 1)


    def test_td_filter_keeps_only_three_highest_scoring_skill_candidates(self):
        usage = {}
        scorers = []
        for index, (player, touchdowns, targets) in enumerate([
            ("Receiver One", 5, 80),
            ("Receiver Two", 4, 75),
            ("Receiver Three", 3, 70),
            ("Receiver Four", 1, 50),
        ]):
            key = _normalize_name(player)
            usage[key] = {
                "player":player,"position":"WR","games_available":9,
                "season":{"receivingTouchdowns":touchdowns,"receivingTargets":targets},
                "recent":[]
            }
            scorers.append({"player":player,"estimated_td_probability":20+index})
        data = {"touchdown_scorers":scorers}
        _filter_td_scorers_by_usage(data, usage)
        self.assertEqual(len(data["touchdown_scorers"]), 3)
        self.assertEqual(
            [item["player"] for item in data["touchdown_scorers"]],
            ["Receiver One","Receiver Two","Receiver Three"],
        )


    def test_high_volume_receiver_can_qualify_as_td_candidate_without_prior_td(self):
        data = {"touchdown_scorers":[{"player":"Justin Jefferson","estimated_td_probability":24}]}
        usage = {
            "justinjefferson":{
                "player":"Justin Jefferson","position":"WR","games_available":9,
                "season":{"receivingTargets":90,"receivingTouchdowns":0},
                "recent":[{"stats":{"receivingTargets":10,"receivingTouchdowns":0}}]
            }
        }
        _filter_td_scorers_by_usage(data,usage)
        self.assertEqual([item["player"] for item in data["touchdown_scorers"]],["Justin Jefferson"])


    def test_touchdown_scorer_accepts_espn_team_abbreviation(self):
        data = valid_analysis()
        for scorer in data["touchdown_scorers"]:
            scorer["team"] = "SF"
        _validate_analysis(
            data,
            rosters={"San Francisco 49ers": ["Player A"], "Dallas Cowboys": ["Player B"]},
            team_names=("San Francisco 49ers", "Dallas Cowboys"),
        )

    def test_injury_impact_accepts_team_abbreviations(self):
        data = {"injury_impact": [{
            "impact_type": "Injury", "injured_player": "Defender A", "team": "SF",
            "availability": "Out", "affected_player": "Player B", "affected_team": "DAL",
            "impact_direction": "Positive", "statistical_effect": "More targets",
            "prop_market": "Receiving yards", "evidence": "Verified injury report",
            "confidence": 6, "conditions": "If role expands",
        }]}
        gaps = _filter_injury_impacts(
            data,
            [{"team": "San Francisco 49ers", "player": "Defender A", "status": "Out"}],
            {"San Francisco 49ers": ["Defender A"], "Dallas Cowboys": ["Player B"]},
            ("San Francisco 49ers", "Dallas Cowboys"),
        )
        self.assertEqual(len(data["injury_impact"]), 1)
        self.assertEqual(gaps, [])

if __name__ == "__main__":
    unittest.main()
