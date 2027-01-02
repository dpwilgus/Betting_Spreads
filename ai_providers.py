"""Multi-provider AI client with local credential storage and bounded fallback."""
from __future__ import annotations

import json
import math
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

import certifi
import keyring

SERVICE_NAME = "Betting Spreads"
PROVIDER_ORDER = ("gemini", "groq", "openrouter", "nvidia")  # Ordered fallback chain; ensemble is opt-in.
_SKIP_PROVIDER_FOR_RUN: set[str] = set()
_CONFIGURED_PROVIDERS_CACHE: list[tuple["Provider", str]] | None = None
_PROVIDER_USAGE: dict[str, dict[str, int]] = {}
_PREFERRED_VERIFIED_PROVIDER: str | None = None

def remember_verified_provider(name: str) -> None:
    """Prefer a successful free provider only after all verified output checks pass."""
    global _PREFERRED_VERIFIED_PROVIDER
    if name in PROVIDER_ORDER:
        _PREFERRED_VERIFIED_PROVIDER = name


def reset_provider_run_state() -> None:
    """Allow all configured providers to be tried in a new analysis run."""
    global _CONFIGURED_PROVIDERS_CACHE, _PREFERRED_VERIFIED_PROVIDER
    _PREFERRED_VERIFIED_PROVIDER = None
    _SKIP_PROVIDER_FOR_RUN.clear()
    _CONFIGURED_PROVIDERS_CACHE = None
    _PROVIDER_USAGE.clear()


class IncompleteResponseError(RuntimeError):
    """A provider explicitly reported that its generated response was truncated."""


def _estimate_prompt_tokens(system_prompt: str, user_prompt: str) -> int:
    """Conservative character-based estimate used for provider TPM preflight checks."""
    return math.ceil((len(system_prompt or "") + len(user_prompt or "")) / 3.5)


@dataclass(frozen=True)
class Provider:
    name: str
    env_var: str
    account: str
    endpoint: str
    default_model: str
    style: str


PROVIDERS = {
    "gemini": Provider(
        "gemini", "GEMINI_API_KEY", "gemini_api_key",
        "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        "gemini-3.8-flash", "gemini",
    ),
    "groq": Provider(
        "groq", "GROQ_API_KEY", "groq_api_key",
        "https://api.groq.com/openai/v1/chat/completions",
        "openai/gpt-oss-20b", "openai",
    ),
    "openrouter": Provider(
        "openrouter", "OPENROUTER_API_KEY", "openrouter_api_key",
        "https://openrouter.ai/api/v1/chat/completions",
        "openrouter/free", "openai",
    ),
    # NVIDIA-hosted NIM endpoint; included whenever a key is configured.
    "nvidia": Provider(
        "nvidia", "NVIDIA_API_KEY", "nvidia_api_key",
        "https://integrate.api.nvidia.com/v1/chat/completions",
        "nvidia/nemotron-3-ultra-550b-a55b", "openai",
    ),
    # Optional paid fallback. ChatGPT subscriptions do not include API credits.
    "openai": Provider(
        "openai", "OPENAI_API_KEY", "openai_api_key",
        "https://api.openai.com/v1/chat/completions",
        "gpt-5-mini", "openai",
    ),
}


def _saved_key(provider: Provider) -> str:
    value = os.environ.get(provider.env_var, "").strip()
    if value:
        return value
    try:
        return (keyring.get_password(SERVICE_NAME, provider.account) or "").strip()
    except Exception:
        return ""


def _save_key(provider: Provider, value: str) -> None:
    if value:
        keyring.set_password(SERVICE_NAME, provider.account, value.strip())


def _configure_keys() -> None:
    """Collect any combination of free provider keys; all fields are optional."""
    try:
        import tkinter as tk
        from tkinter import messagebox
    except Exception as exc:
        raise RuntimeError(
            "No AI API keys are configured for the selected providers. Set a key for one of the selected providers (for example NVIDIA_API_KEY), "
            "and AI_PROVIDER_ORDER if you want to override the default order, then restart."
        ) from exc

    root = tk.Tk()
    root.title("Set up Betting Spreads AI")
    root.geometry("640x380")
    root.resizable(False, False)
    root.attributes("-topmost", True)
    tk.Label(
        root,
        text=("Add one or more API keys. Gemini, Groq and OpenRouter offer free usage "
              "with limits. NVIDIA NIM is an additional fallback; its limits may vary. "
              "OpenAI is optional and usage is paid. Keys are stored in your computer's "
              "secure credential store."),
        wraplength=580, justify="left",
    ).pack(padx=18, pady=(16, 10), anchor="w")

    entries: dict[str, Any] = {}
    labels = [
        ("gemini", "Google Gemini API key (free tier)"),
        ("groq", "Groq API key (free tier)"),
        ("openrouter", "OpenRouter API key (free models)"),
        ("nvidia", "NVIDIA NIM API key (experimental)"),
        ("openai", "OpenAI API key (optional, paid)"),
    ]
    for name, label in labels:
        row = tk.Frame(root)
        row.pack(fill="x", padx=18, pady=4)
        tk.Label(row, text=label, width=34, anchor="w").pack(side="left")
        entry = tk.Entry(row, show="*", width=43)
        entry.pack(side="left", fill="x", expand=True)
        entries[name] = entry

    result = {"saved": False}

    def save() -> None:
        supplied = 0
        try:
            for name, entry in entries.items():
                value = entry.get().strip()
                if value:
                    _save_key(PROVIDERS[name], value)
                    supplied += 1
        except Exception as exc:
            messagebox.showerror("Could not save API keys", str(exc), parent=root)
            return
        if not supplied:
            messagebox.showwarning(
                "No API keys entered",
                "Enter at least one key, or close this window and configure an API key later.",
                parent=root,
            )
            return
        result["saved"] = True
        root.destroy()

    tk.Button(root, text="Save API keys", command=save).pack(pady=15)
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    root.mainloop()
    if not result["saved"]:
        raise RuntimeError(
            "No AI API keys were saved. Add a Gemini, Groq, OpenRouter or NVIDIA key to continue."
        )


def ensure_configured(allow_key_prompt: bool = True) -> list[tuple[Provider, str]]:
    """Return providers with credentials cached for the current analysis run."""
    global _CONFIGURED_PROVIDERS_CACHE
    if _CONFIGURED_PROVIDERS_CACHE is not None:
        return list(_CONFIGURED_PROVIDERS_CACHE)

    configured = _configured_providers()
    if not configured and allow_key_prompt:
        _configure_keys()
        configured = _configured_providers()
    if not configured:
        raise RuntimeError(
            "No AI API keys are configured for the selected providers. Set the relevant "
            "provider key (for example NVIDIA_API_KEY) and AI_PROVIDER_ORDER, then restart."
        )
    _CONFIGURED_PROVIDERS_CACHE = list(configured)
    return list(_CONFIGURED_PROVIDERS_CACHE)

def _configured_providers() -> list[tuple[Provider, str]]:
    configured = []
    # AI_PROVIDER_ORDER changes fallback preference; other configured providers
    # remain available if an earlier provider fails or returns invalid output.
    preferred = [
        part.strip().lower()
        for part in os.environ.get("AI_PROVIDER_ORDER", "").split(",")
        if part.strip()
    ]
    names = list(dict.fromkeys([*preferred, *PROVIDER_ORDER]))
    for name in names:
        if name == "openai" and os.environ.get("AI_ALLOW_PAID", "").strip().lower() not in {"1", "true", "yes"}:
            continue
        provider = PROVIDERS.get(name)
        if provider:
            key = _saved_key(provider)
            if key:
                configured.append((provider, key))
    return configured


def _request_json(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json",
                 "User-Agent": "Betting-Spreads/3.0"},
        method="POST",
    )
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(request, timeout=180, context=context) as response:
        return json.loads(response.read().decode("utf-8"))


def _response_text(provider: Provider, result: dict[str, Any]) -> str:
    if provider.style == "gemini":
        candidates = result.get("candidates") or []
        if not candidates:
            raise RuntimeError("Gemini returned no candidates.")
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(part.get("text", "") for part in parts)
    else:
        choices = result.get("choices") or []
        if not choices:
            raise RuntimeError(f"{provider.name} returned no choices.")
        text = choices[0].get("message", {}).get("content", "")
        if isinstance(text, list):
            text = "".join(item.get("text", "") for item in text if isinstance(item, dict))
    text = str(text).strip()
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.I)
    if not text:
        raise RuntimeError(f"{provider.name} returned an empty response.")
    return text



def get_provider_usage_stats() -> dict[str, dict[str, int]]:
    """Return a copy of per-run provider request and token usage counters."""
    return {name: dict(values) for name, values in _PROVIDER_USAGE.items()}


def _record_provider_request(provider: Provider, system_prompt: str, user_prompt: str) -> None:
    usage = _PROVIDER_USAGE.setdefault(provider.name, {
        "requests": 0,
        "successful_responses": 0,
        "prompt_characters": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
    })
    usage["requests"] += 1
    usage["prompt_characters"] += len(system_prompt) + len(user_prompt)


def _record_provider_response(provider: Provider, result: dict[str, Any]) -> None:
    usage = _PROVIDER_USAGE.setdefault(provider.name, {
        "requests": 0,
        "successful_responses": 0,
        "prompt_characters": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
    })
    usage["successful_responses"] += 1
    metadata = result.get("usage") or result.get("usageMetadata") or {}
    prompt_tokens = metadata.get("prompt_tokens", metadata.get("promptTokenCount", 0))
    completion_tokens = metadata.get(
        "completion_tokens", metadata.get("candidatesTokenCount", 0)
    )
    if isinstance(prompt_tokens, (int, float)):
        usage["prompt_tokens"] += int(prompt_tokens)
    if isinstance(completion_tokens, (int, float)):
        usage["completion_tokens"] += int(completion_tokens)

def _call_provider(
    provider: Provider, key: str, system_prompt: str, user_prompt: str, *, compact_research: bool = False
) -> dict[str, Any]:
    model = os.environ.get(f"{provider.name.upper()}_MODEL", provider.default_model)
    _record_provider_request(provider, system_prompt, user_prompt)
    if provider.style == "gemini":
        url = provider.endpoint.format(model=urllib.parse.quote(model, safe=""))
        url += "?key=" + urllib.parse.quote(key, safe="")
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2, "maxOutputTokens": max(256, min(int(os.environ.get("GEMINI_MAX_OUTPUT_TOKENS", "3500" if compact_research else "6000")), 8192))},
        }
        result = _request_json(url, payload, {})
    else:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
        }
        if provider.name == "nvidia":
            # NVIDIA's hosted Nemotron endpoint uses max_tokens. Its API does
            # not guarantee JSON mode, so rely on the prompt and our validator.
            payload["max_tokens"] = int(os.environ.get("NVIDIA_MAX_TOKENS", "5000"))
            # Nemotron 3 Ultra defaults to high-effort internal reasoning. Those
            # tokens consume the same max_tokens budget as the JSON answer. Keep
            # reasoning off by default for this structured-output workload; users
            # can opt into medium/high effort when experimenting.
            if "nemotron-3-ultra" in model.lower():
                reasoning_effort = os.environ.get(
                    "NVIDIA_REASONING_EFFORT", "none"
                ).strip().lower()
                if reasoning_effort not in {"none", "medium", "high"}:
                    raise RuntimeError(
                        "NVIDIA_REASONING_EFFORT must be none, medium, or high."
                    )
                payload["reasoning_effort"] = reasoning_effort
        else:
            if provider.name == "groq":
                payload["max_completion_tokens"] = max(
                    256, min(int(os.environ.get("GROQ_MAX_COMPLETION_TOKENS", "1600")), 1600)
                )
            elif provider.name == "openrouter":
                payload["max_completion_tokens"] = max(256, min(int(os.environ.get("OPENROUTER_MAX_COMPLETION_TOKENS", "1400" if compact_research else "3200")), 4096))
            else:
                payload["max_completion_tokens"] = 1400
            payload["response_format"] = {"type": "json_object"}
        if provider.name == "groq":
            if model.startswith("openai/gpt-oss"):
                payload["include_reasoning"] = False
                payload["reasoning_effort"] = "low"
            else:
                payload["reasoning_format"] = "hidden"

        headers = {"Authorization": f"Bearer {key}"}
        if provider.name == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/dpwilgus/Betting_Spreads"
            headers["X-Title"] = "Betting Spreads"
        try:
            result = _request_json(provider.endpoint, payload, headers)
        except urllib.error.HTTPError as exc:
            # Some free OpenRouter model routes do not support JSON mode.
            if provider.name != "openrouter" or exc.code != 400:
                raise
            payload.pop("response_format", None)
            _record_provider_request(provider, system_prompt, user_prompt)
            result = _request_json(provider.endpoint, payload, headers)
    _record_provider_response(provider, result)

    # Detect provider-reported truncation before attempting JSON parsing. Retrying
    # the identical oversized prompt only burns another full output allowance.
    if provider.style == "gemini":
        candidates = result.get("candidates") or []
        finish_reason = candidates[0].get("finishReason", "") if candidates else ""
        truncated = str(finish_reason).upper() in {"MAX_TOKENS", "LENGTH"}
    else:
        choices = result.get("choices") or []
        finish_reason = choices[0].get("finish_reason", "") if choices else ""
        truncated = str(finish_reason).lower() in {"length", "max_tokens"}
    limit = (payload["generationConfig"]["maxOutputTokens"] if provider.style == "gemini"
             else payload.get("max_tokens", payload.get("max_completion_tokens")))
    if provider.name == "nvidia" and not finish_reason and isinstance(limit, int):
        # Some compatible gateways omit finish_reason. If usage exactly reaches
        # max_tokens, treat the response as truncated rather than retrying blindly.
        metadata = result.get("usage") or {}
        completion_tokens = metadata.get("completion_tokens")
        if isinstance(completion_tokens, (int, float)) and completion_tokens >= limit:
            truncated = True
            finish_reason = "token_limit_reached"
    if truncated:
        raise IncompleteResponseError(
            f"{provider.name} truncated its response (finish_reason={finish_reason}; "
            f"output limit={limit}). Shorten the requested analysis or raise the "
            "provider output limit if the account permits it."
        )
    return json.loads(_response_text(provider, result))


def generate_json(
    system_prompt: str, user_prompt: str,
    validator: Callable[[dict[str, Any]], None] | None = None,
    prompt_factory: Callable[[str], tuple[str, str]] | None = None,
    provider_filter: str | None = None,
    compact_research: bool = False,
    failure_log: list[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Try configured providers in order, optionally restricting the call to one provider."""
    configured = [
        item for item in ensure_configured()
        if item[0].name not in _SKIP_PROVIDER_FOR_RUN
        and (provider_filter is None or item[0].name == provider_filter)
    ]
    if (not compact_research and provider_filter is None and _PREFERRED_VERIFIED_PROVIDER
            and not os.environ.get("AI_PROVIDER_ORDER", "").strip()
            and os.environ.get("BETTING_AI_ENSEMBLE", "0").strip() != "1"):
        configured.sort(key=lambda item: item[0].name != _PREFERRED_VERIFIED_PROVIDER)
    if not configured:
        raise RuntimeError("No configured AI providers remain available for this run. Check API keys and quotas.")

    failures = failure_log if failure_log is not None else []
    for provider, key in configured:
        try:
            provider_system, provider_user = (
                prompt_factory(provider.name) if prompt_factory else (system_prompt, user_prompt)
            )
            if provider.name == "groq":
                output_tokens = max(
                    256, min(int(os.environ.get("GROQ_MAX_COMPLETION_TOKENS", "1600")), 1600)
                )
                estimated_total = _estimate_prompt_tokens(provider_system, provider_user) + output_tokens
                if estimated_total > 6500:
                    failures.append(
                        "groq: request skipped by local TPM preflight "
                        f"(estimated prompt + output {estimated_total} tokens; 6,500-token safety budget under the 8,000 TPM limit)."
                    )
                    continue
        except Exception as exc:
            failures.append(f"{provider.name}: prompt setup failed: {exc}")
            continue
        request_user_prompt = provider_user
        for attempt in range(2 if compact_research else 3):
            try:
                if provider.name == "groq" and _estimate_prompt_tokens(provider_system, request_user_prompt) + output_tokens > 6500:
                    failures.append("groq: validation retry skipped by local TPM preflight (6,500-token safety budget).")
                    break
                result = _call_provider(provider, key, provider_system, request_user_prompt,
                                        **({"compact_research": True} if compact_research else {}))
                if not isinstance(result, dict):
                    raise RuntimeError("The AI response was not a JSON object.")
                if validator is not None:
                    validator(result)
                return result, provider.name
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")[:600]
                # 429 may be a short per-minute throttle or a depleted daily quota.
                retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                wait_match = re.search(
                    r"try again in\s+([0-9]+(?:\.[0-9]+)?)\s*s",
                    body,
                    flags=re.I,
                )
                try:
                    delay = float(retry_after) if retry_after else (
                        float(wait_match.group(1)) if wait_match else 1.0
                    )
                except ValueError:
                    delay = 1.0
                # Groq's TPM response reports the exact refill time, but retrying
                # at that exact boundary can race the rolling-window counter.
                # A TPM 429 is a rolling-window capacity failure, not a generic
                # transient error. Retrying the same large prompt can immediately
                # exceed the same window again; record it and fall through to the
                # next configured provider for this matchup instead.
                if exc.code == 429 and "tokens per minute" in body.lower():
                    if compact_research and attempt == 0 and (retry_after or wait_match) and 0 < delay <= 15:
                        time.sleep(delay + 0.5)
                        continue
                    failures.append(f"{provider.name}: HTTP {exc.code} {body}")
                    break
                quota_exhausted = exc.code == 429 and any(
                    marker in body.lower()
                    for marker in ("quota", "insufficient_quota", "resource_exhausted",
                                   "daily limit", "billing")
                )
                transient = exc.code >= 500 or (exc.code == 429 and not quota_exhausted)
                if transient and attempt < (1 if compact_research else 2):
                    # Respect provider-supplied retry windows instead of retrying too early.
                    time.sleep(min(max(delay, 0.5), 60))
                    continue
                failures.append(f"{provider.name}: HTTP {exc.code} {body}")
                # Temporary TPM/5xx failures apply to this request, not the whole slate.
                if quota_exhausted or exc.code in (401, 403, 404):
                    _SKIP_PROVIDER_FOR_RUN.add(provider.name)
                break
            except (urllib.error.URLError, TimeoutError, ssl.SSLError) as exc:
                if attempt == 0:
                    time.sleep(1)
                    continue
                failures.append(f"{provider.name}: connection error: {exc}")
                break
            except IncompleteResponseError as exc:
                # The provider confirmed that the output hit its cap. Repeating the
                # same request cannot fix truncation and wastes tokens; try fallback.
                failures.append(f"{provider.name}: {exc}")
                break
            except (ValueError, KeyError, RuntimeError) as exc:
                # Give the same provider actionable validation feedback instead of
                # spending a retry on an identical prompt. This is especially useful
                # for structured fields such as the required output schema.
                if attempt == 0:
                    request_user_prompt = (
                        provider_user
                        + "\n\nVALIDATION CORRECTION REQUIRED: Your previous JSON response "
                        + "was rejected: " + str(exc)[:700] + ". Return the complete corrected "
                        + "JSON object. Preserve valid analysis, fix the stated issue, and do "
                        + "not omit required fields. Do not add commentary or Markdown."
                    )
                    time.sleep(1)
                    continue
                failures.append(f"{provider.name}: {exc}")
                break
            except Exception as exc:
                failures.append(f"{provider.name}: unexpected error: {exc}")
                _SKIP_PROVIDER_FOR_RUN.add(provider.name)
                break

    details = "\n".join(failures)
    failure_summary = (
        f"Provider '{provider_filter}' failed after retries."
        if provider_filter
        else "All configured AI providers failed."
    )
    raise RuntimeError(
        failure_summary + " Check provider quotas, keys, and model availability. "
        "The independent NFL research step still runs before AI analysis.\n" + details
    )


def generate_json_ensemble(
    system_prompt: str,
    user_prompt: str,
    validator: Callable[[dict[str, Any]], None] | None = None,
    prompt_factory: Callable[[str], tuple[str, str]] | None = None,
    allow_key_prompt: bool = True,
    compact_research: bool = False,
) -> tuple[list[tuple[dict[str, Any], str]], list[str], list[str]]:
    """Use one successful provider with automatic fallback; opt into multi-model voting explicitly."""
    configured = ensure_configured() if allow_key_prompt else ensure_configured(allow_key_prompt=False)
    configured_names = [provider.name for provider, _ in configured]
    # Free-tier default: use the first successful provider with automatic fallback.
    # Set BETTING_AI_ENSEMBLE=1 only to opt into multi-provider ensemble voting.
    ensemble_setting = os.environ.get("BETTING_AI_ENSEMBLE", "0").strip().lower()
    ensemble_enabled = ensemble_setting == "1"
    if not ensemble_enabled:
        failures: list[str] = []
        result, provider_name = generate_json(
            system_prompt,
            user_prompt,
            validator=validator,
            prompt_factory=prompt_factory,
            failure_log=failures,
            **({"compact_research": True} if compact_research else {}),
        )
        return [(result, provider_name)], failures, configured_names

    results: list[tuple[dict[str, Any], str]] = []
    failures: list[str] = []
    for provider, _key in configured:
        try:
            result, provider_name = generate_json(
                system_prompt,
                user_prompt,
                validator=validator,
                prompt_factory=prompt_factory,
                provider_filter=provider.name,
                **({"compact_research": True} if compact_research else {}),
            )
            results.append((result, provider_name))
        except Exception as exc:
            failures.append(f"{provider.name}: {exc}")
    if not results:
        details = "\n".join(failures)
        raise RuntimeError(
            "No configured AI provider returned a valid matchup analysis.\n" + details
        )
    return results, failures, configured_names
