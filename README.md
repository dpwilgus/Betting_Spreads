# Betting Spreads

A one-click desktop app for Windows and macOS that retrieves the current NFL scoreboard week, independently collects ESPN game and injury information, then uses a configurable AI provider with automatic retries and fallback to analyze each matchup and export an Excel workbook.

## Downloads

Download the latest stable version from the repository's **Releases** page:

- **Windows:** `Betting_Spreads.exe`
- **macOS:** `Betting_Spreads-macOS.zip` (contains `Betting_Spreads.app`)

No Python installation or package setup is required for end users.

## AI providers and first-time setup

AI analysis is provider-independent. The app can use one or more API keys, tries providers in the configured order, retries transient failures, and falls back when a provider is unavailable, rate-limited, or out of quota.

### Free providers (recommended)

1. **Google Gemini API** — default model: `gemini-3.8-flash`. Free-tier token pricing is currently $0 for this model, subject to project/model rate limits. Google says free-tier content may be used to improve its products; do not submit private or sensitive information. See [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing) and [rate limits](https://ai.google.dev/gemini-api/docs/rate-limits).
2. **GroqCloud** — default model: `openai/gpt-oss-20b`. The Free plan currently includes hosted models with per-model RPM, RPD, and token limits. Check your organization's live [rate limits](https://console.groq.com/docs/rate-limits).
3. **OpenRouter** — default route: `openrouter/free`, which selects an available free model. Free-model requests currently have a 20 RPM / 50 RPD limit for accounts below the $10 lifetime-credit threshold. See [free models](https://openrouter.ai/collections/free-models) and [pricing/limits](https://openrouter.ai/pricing).

Free tiers, model availability, rate limits, and provider terms can change. The app cannot guarantee that a provider's free quota will cover an entire NFL slate. Users should review each provider's terms and dashboard before use.

### Optional paid provider

**OpenAI API** is supported as an optional fallback. ChatGPT subscriptions do not include API usage; OpenAI API usage is billed separately. See [OpenAI API pricing](https://developers.openai.com/api/docs/pricing).

### Create your keys

- Gemini: [Google AI Studio API keys](https://aistudio.google.com/app/apikey)
- Groq: [GroqCloud API keys](https://console.groq.com/keys)
- OpenRouter: [OpenRouter API keys](https://openrouter.ai/settings/keys)
- NVIDIA NIM: [NVIDIA API keys](https://build.nvidia.com/)
- OpenAI (optional): [OpenAI API keys](https://platform.openai.com/api-keys)

On first run, the app prompts for any combination of these keys. Leave providers you do not want to use blank. Keys are saved in the computer's secure credential store (macOS Keychain or Windows Credential Manager), not in the workbook or repository.

You can also configure environment variables before launching:
- `GEMINI_API_KEY`
- `GROQ_API_KEY`
- `OPENROUTER_API_KEY`
- `NVIDIA_API_KEY` (optional; final free-provider fallback)
- `OPENAI_API_KEY` (optional; paid)

The default free-provider order is Gemini → Groq → OpenRouter → NVIDIA. Providers without a saved key are skipped. OpenAI is excluded from normal rotation so a free run cannot unexpectedly incur OpenAI API charges. To deliberately enable the optional paid provider, set `AI_ALLOW_PAID=1` and include `openai` in `AI_PROVIDER_ORDER`, for example `AI_ALLOW_PAID=1` and `AI_PROVIDER_ORDER=GEMINI,GROQ,OPENROUTER,NVIDIA,OPENAI`. You can override the free-provider order with `AI_PROVIDER_ORDER`, for example `GROQ,OPENROUTER,GEMINI,NVIDIA`. After a complete verified five-prop/three-TD result, the successful free provider is preferred for the remainder of that run (unless an explicit provider order or ensemble mode is configured). Verified-mode output limits default to 6,000 for Gemini and 3,200 for OpenRouter; compact research retains the smaller 3,500 and 1,400 defaults. Override with `GEMINI_MAX_OUTPUT_TOKENS` or `OPENROUTER_MAX_COMPLETION_TOKENS` within the supported bounds. These are maximum allowances, not guaranteed token usage. Optional model overrides are `GEMINI_MODEL`, `GROQ_MODEL`, `OPENROUTER_MODEL`, `NVIDIA_MODEL`, and `OPENAI_MODEL`.

### NVIDIA NIM (experimental fallback)

NVIDIA NIM is included as the **fourth optional free-provider fallback** for personal analysis and testing. It is only contacted when its API key is configured and the first three providers cannot complete the analysis.

- Default model: `nvidia/nemotron-3-ultra-550b-a55b`
- Alternative model: `nvidia/nemotron-3.5-lightning-30b-a3b`
- API endpoint: `https://integrate.api.nvidia.com/v1/chat/completions`
- Credential: `NVIDIA_API_KEY` (stored in macOS Keychain / Windows Credential Manager as `nvidia_api_key`)
- Optional settings: `NVIDIA_MODEL` and `NVIDIA_MAX_TOKENS` (default 5000)

To run a local development test using NVIDIA only, set the provider order in the same Terminal session before launching:

```bash
AI_PROVIDER_ORDER=nvidia python main.py
```

To compare NVIDIA first and then fall back to the existing free providers:

```bash
AI_PROVIDER_ORDER=nvidia,gemini,groq,openrouter python main.py
```

The NVIDIA endpoint is OpenAI Chat Completions-compatible, but the Nemotron endpoint does not guarantee JSON-mode enforcement. The app therefore asks for strict JSON in its prompt and still validates the returned analysis. Explicitly truncated responses are detected and sent to fallback without repeating the same token-expensive request; other invalid responses may receive one retry. Check the NVIDIA account dashboard for current per-model limits and availability.

**Development/testing only:** NVIDIA says hosted Developer Program endpoints are for prototyping, research, development, and testing—not serving real end users. NVIDIA's free endpoint rate limits vary by model and current traffic, and are not an unlimited token allocation. See [NVIDIA NIM FAQ](https://docs.api.nvidia.com/nim/docs/product), [LLM API reference](https://docs.api.nvidia.com/nim/reference/llm-apis), and [Nemotron 3 Ultra model card](https://build.nvidia.com/nvidia/nemotron-3-ultra-550b-a55b/modelcard).

## Sportsbook odds (The Odds API)

The app uses the documented **The Odds API** service at [the-odds-api.com](https://the-odds-api.com/) (note the hyphens in the domain). Choose the free **Starter** plan, which currently includes 500 credits per month, all sports, most bookmakers, and all betting markets. Historical odds are not included on the free tier. The API key is issued through the provider's signup process.

On first launch, paste the API key into the app's Odds API setup window. The key is stored in macOS Keychain or Windows Credential Manager through the existing `keyring` dependency; it is not written to the repository or workbook. Do not commit the key or paste it into source code.

The app uses the official API endpoints only; it does not scrape sportsbook websites. It requests US-region odds one event at a time for player props. The `/sports` preflight endpoint is free and is used to refresh the live credit balance before a slate. The monitor records request/credit headers, displays the preflight balance, reports observed credits charged and latest remaining balance, and stops making new event requests when the configured reserve would be breached. The default reserve is 25 credits; change it before launching with `ODDS_API_RESERVE_CREDITS=10` (or another non-negative integer). The latest known balance is considered stale after one hour and is not presented as a live balance. Recent quotes are cached locally for five minutes.

By default, Odds API mode remains enabled and only exact timestamped sportsbook quotes can be labeled verified. To deliberately run without any Odds API calls or key prompt, use `--no-odds-api`. In that mode, independent ESPN roster, injury, workload and recent scoring evidence supports a target of five player-prop research thresholds and three anytime-TD research candidates per pregame matchup. Optional AI matchup discovery receives a compact, balanced menu of independently prevalidated multi-market options (including eligible alternative thresholds), rather than asking the model to calculate a line. The AI chooses exact option IDs and optionally cites only the evidence factors attached to each option. A valid choice is retained even if its optional explanation contains invalid references; those references are omitted and counted. The player-prop baseline remains independent; the TD baseline prioritizes documented season and recent scoring evidence. The model references independently supplied workload, opponent-defense, injury, conditional game-script, and outdoor-weather evidence; it does not supply factual claims, prices or probabilities. Every suggestion must pass independent role, availability, observed-outcome and threshold checks; unsupported suggestions and provider failures fall back to the same independent research. No new paid data source or additional model pass is required. The matchups show recommendation origin, AI-selected context, and agreement with the independent baseline. The log reports offered options, validated/rejected proposals with reasons, new markets versus threshold-only changes, invalid optional evidence references, and final baseline overlap. Novelty and agreement are diagnostic measures, not accuracy metrics. Use the same slate with `--no-ai --no-odds-api` to compare the independent baseline. Historical observations (for example 2/3 recent games) are not calibrated probabilities. If fewer than five eligible player-prop or three eligible TD candidates exist, the workbook and log explicitly disclose the shortfall rather than inventing a suggestion. These appear in separate workbook sections labeled **NOT SPORTSBOOK VERIFIED**; no bookmaker, current line, or price is invented, and they do not count toward verified pick targets. They can appear in Best Overall Bets with explicit unverified labels. The research-only mode is explicit and does not silently activate when the Odds API runs out of credits. Selected questionable players are explicitly conditional on active status and expected workload. If inactive, withdraw the original idea (including unders); the risk and injury-impact sections show an independently eligible unused same-team reserve when available, or say no supported reserve is available. Reserves are not additional ranked bets and do not assume inherited workload or verified prices. The weekly shortlist preserves the conditional warning.

The GUI lets you choose Sunday, non-Sunday, or the entire week, then select individual matchups. Every game in the selected slate is checked by default. The workbook includes a final `Best Overall Bets` tab ranking up to 10 eligible player props and anytime-TD candidates across the games you selected, including research-only runs with or without AI. Verified candidates use model hit estimates, with confidence/data quality as tie-breakers; historical candidates use a sample-size-aware Wilson lower bound of observed recent hit frequency for ranking only (not a predicted probability). Questionable availability lowers priority and weather risk breaks ties. If both kinds exist, verified candidates precede historical ideas. Research-only rows show observed results and leave model probability unestimated. The shortlist never invents missing evidence, quotes or prices. Use `--no-gui` to process the full ESPN scoreboard without the selection window. For a specific regular-season week, add `--week N`; combine it with `--matchup` to focus on one future or current-week game, for example `python main.py --week 15 --matchup "Indianapolis Colts at Houston Texans"`. To run a full research-only slate, use `python main.py --no-gui --week 15 --no-odds-api`.

Provider plan limits and market coverage can change. Check the provider's usage dashboard and the API response's remaining-credit header before expanding market requests.

## How to use

1. Download the file for your operating system from [Releases](../../releases).
2. Windows: double-click `Betting_Spreads.exe`.
3. macOS: unzip the download, then open `Betting_Spreads.app`. On first launch, macOS may require right-clicking the app and choosing **Open** because this app is not signed or notarized.
4. Enter one or more provider API keys on first run (Gemini, Groq, or OpenRouter are the recommended default free options; NVIDIA is optional and must be explicitly enabled for local development).
5. Choose Sunday or non-Sunday, uncheck any games to omit, then enter the Odds API key on first run if you want verified sportsbook quotes. The app researches selected matchups and creates or replaces `NFL_Weekly_Matchups.xlsx` beside the executable/app bundle.

## Workbook contents

- **Weekly Matchups:** kickoff in Eastern Time, away team, home team, ESPN betting line, and game status.
- **One tab per matchup:** matchup summary, expected game script, a target of at least five verified sportsbook player props (no model-only picks) and three verified anytime-touchdown props, a separate deterministic statistical game-level analysis, injury/news impacts, season and last-five team scoring/ATS evidence, data limitations, and a source index with clickable links.
- The redundant Spread and Sportsbook columns are intentionally omitted from the main schedule sheet.

## Research and probability limitations

- ESPN's public scoreboard endpoint supplies the schedule and available game line. It is unofficial and may change without notice.
- ESPN game summaries, rosters, depth charts, player game logs, team statistics, team-news headlines, and available team injury endpoints are fetched independently of the AI provider. The collector researches a broader core player pool and adds next-man-up candidates for relevant injuries before AI analysis. Candidate evidence is retained in the workbook even when the AI does not recommend that player. The selected AI provider analyzes this evidence; it does not automatically have web search. Current player-prop prices must be independently present in the evidence to be labeled verified.
- Every recommended player prop and anytime-touchdown prop must match an exact live Odds API quote, including player, market, side, point where applicable, price, sportsbook, and retrieval/source evidence. Unverified or model-only props are removed and never shown as bets. If fewer than five player props or three anytime-TD quotes survive, the matchup is marked **DEGRADED** and the shortfall is disclosed; the app never invents a replacement.
- Estimated hit probabilities and 1–10 confidence ratings are research estimates, not guarantees or independently audited forecasts. Confidence reflects the reliability of available data and the stability of the estimate; it is not the same as probability.
- The game-level section is calculated without an AI model. It compares each team's season points scored/allowed per game with its last-five-game scoring/allowance averages, shows ESPN ATS season and last-five records when available, projects each team's points, and compares the projected margin and combined total with verified sportsbook spread/total quotes. The methodology is shown in the workbook. Missing source data is labeled unavailable rather than estimated. ESPN Core injury statuses are applied as a deterministic safety check so players listed Out, Doubtful, or on injured reserve are removed from player-prop and touchdown recommendations. Research source URLs and material data gaps are included in each game tab.
- API use is subject to each selected provider's free-tier limits or paid pricing. An internet connection is required. Provider fallback does not combine quotas and cannot guarantee uninterrupted free access.

This tool is for research and informational purposes only. It does not guarantee outcomes or constitute financial advice.

## Build locally (developers)

Python 3.10 or newer is recommended.

```bash
python -m pip install -r requirements.txt
python main.py
```

To create a standalone executable, include the agent instruction resources and certificate/keyring dependencies:

Windows:
```bash
pyinstaller --noconfirm --clean --onefile --console --collect-all tzdata --collect-data certifi --collect-all keyring --collect-data agents --name Betting_Spreads main.py
```

macOS:
```bash
pyinstaller --noconfirm --clean --windowed --collect-data certifi --collect-all keyring --collect-data agents --name Betting_Spreads main.py
```

## Local development: reuse saved AI analysis

For local testing only, the Python script supports a cache-only workbook refresh:

1. Run a normal update once. Each successful matchup analysis is saved as JSON in the local `analysis_cache/` folder.
2. Later, run `python main.py --reuse-cache` to fetch the current ESPN scoreboard and rebuild the workbook from those saved analyses without calling any AI API.
3. Cached analyses are clearly marked in the workbook because injuries, player availability, weather, usage, and sportsbook markets are not refreshed.

Use `python main.py --refresh-incomplete` to reuse analyses created with the current output format, while making API calls only for missing or outdated cache entries. This is useful when importing older analyses or after changing the required output structure. Games that are already live or completed are still skipped.

Run a focused analysis for one game without spending AI calls on the rest of the slate:

```bash
AI_PROVIDER_ORDER=nvidia python main.py --matchup "Patriots at Lions"
```


The first run for a new slate may require API usage for games that have no cache entry. Existing workbooks created before caching do not automatically contain the structured cache. These options are intended for developers and are not exposed in the packaged end-user app.

```bash
python main.py --reuse-cache
python main.py --refresh-incomplete
```

## Publishing a release

Push a version tag (for example, `v2.0.0`) to trigger GitHub Actions. It builds the Windows and macOS downloads and attaches both to a GitHub Release. You can also run the workflow manually from the Actions tab to test builds; manual runs create build artifacts but do not publish a release.

```bash
git tag v2.0.0
git push origin v2.0.0
```

## Free-tier analysis profile

The free-first branch uses one successful AI provider per matchup by default. The provider chain automatically falls back to the next configured provider when a request fails, is truncated, or returns invalid analysis. It does not spend tokens querying every configured provider for an ensemble by default.

The compact free-tier workbook targets at least five ranked verified player props and three verified anytime-touchdown candidates when evidence supports them; evidence-limited matchups are marked DEGRADED with the supported subset and shortfall disclosed. It also includes material injury/news impact and source links. It omits sneaky props and underdog/upset watch. The single optional game-level recommendation is restricted to full-game moneyline, spread, or total markets; first-half and first-quarter markets are excluded.

To opt into the more expensive multi-provider ensemble when desired, set `BETTING_AI_ENSEMBLE=1` before launching. Without that setting, configured providers remain available as automatic fallbacks. The research prompt budget is capped at 24,000 characters, while prioritizing verified quotes, injury/news, and balanced player usage evidence.

### Run only the Sunday slate

To analyze only games kicking off on Sunday in Eastern Time (excluding Thursday, Friday, and Monday games in the same NFL week):

```bash
python main.py --week 12 --sunday-only
```


### Research-only summaries, weather and offline AI

Use `python main.py --no-gui --week 16 --no-odds-api --no-ai` to run fresh ESPN research and public weather forecasts without AI or Odds API calls. Omit `--no-ai` for optional compact AI ranking. Each pregame sheet includes a historical scoring baseline, a conditional game-script summary, venue exposure and weather implications. Open-Meteo hourly forecasts use venue coordinates where available, or a matching US city/state; only the kickoff window within seven days is requested. Indoor games skip the weather call. Retractable or open-sided roofs are explicitly conditional; when forecast data cannot be verified, the workbook says so. Strong wind (20 mph sustained or 30 mph gusts), rain (2.5 mm/h), snow (0.5 cm/h), and cold (25°F or below) are qualitative screening thresholds, not fitted adjustments. Historical prop rows remain unverified and never imply a live price or guaranteed outcome. The CLI log reports full prop and TD coverage separately.


For an already-exported research-only workbook (including a run made before the shortlist fix), run
`python rebuild_shortlist.py` from the project directory after the export finishes. It writes
`NFL_Weekly_Matchups_Shortlist.xlsx` without changing the original or making network requests.
It ranks only rows already displayed in the research-only workbook with matching ESPN source links.

### Independent TD analysis and late-season starter workload

The compact model request presents a separate touchdown menu first (T IDs), followed by independently validated player-prop options (P IDs). It evaluates demonstrated offensive scoring, current touches/targets, explicitly supplied player red-zone/goal-line fields when present, opponent scoring defense, team scoring form and relevant context. Missing scoring-zone evidence is not inferred. Strong season scorers may still qualify after a scoreless stretch; low-form and volume-only candidates are lower-tier fallbacks. An injury reserve must have stronger documented scoring form. Same-player overlap is permitted, but the log now reports TD/prop overlap, contextual TD options and scoreless recent selections separately. No additional AI request is required; the separate TD menu shares the original compact prompt budget.

For regular-season weeks 15–18, the independent collector checks ESPN standings and existing team/Schefter reporting, plus bounded team-specific public news searches for starter rest, snap limits and playoff implications. Only dated, current-game news is used for availability decisions. A clinched berth or seed alone is not proof of rest; unsupported seed codes are not interpreted. Explicit named nonparticipation reports exclude the player from research-only recommendations; possible rest/limited workload is conditional and has a sourced warning. The matchup sheet includes a dedicated Late-Season Playoff / Starter Workload Context section. No automatic replacement workload or adjusted probability is invented. If evidence is unavailable, the workbook says so; confirm final game-day rosters and the coach's intended workload.

### Historical results tracker (research-only)

A fresh pregame `--no-odds-api` run automatically records the first eligible selection snapshot per game/cohort in the local `research_history.sqlite3` database. AI-assisted snapshots also freeze the independent baseline from that exact research run (no second AI request); standalone no-AI snapshots are reported separately. Reruns do not overwrite frozen snapshots; games whose kickoff has passed are not backfilled. The **Historical Results** sheet shows individual thresholds and observed hit rates by strategy, analysis version and market, including season/week breakdowns for all selections, player props and anytime TDs, with source links. The tracker is local and ignored by Git; back it up if you want to retain multiweek history.

Pending games are checked against final ESPN box scores on future research-only runs. To update results without running analysis, use:

```bash
python main.py --history-only
```

This exports `NFL_Research_History.xlsx` without changing the weekly workbook or calling AI or the Odds API, and prints weekly hit/miss/pending/unresolved counts. Incomplete final-stat responses are retried on later runs; an event is graded atomically rather than partially committed on a parsing error. Only final, attributable statistics are graded. A hit/miss is performance against the frozen research threshold, not actual sportsbook settlement or profit. Anytime TD tracking uses own rushing and receiving touchdowns (not passing or return TDs). Explicit inactive/DNP entries are void; missing or incomplete evidence remains unresolved, and conditional normal-workload picks require review. Hit rate excludes pushes, voids, conditional reviews, pending and unresolved entries. Automatic statistical weighting is intentionally deferred until sufficient out-of-sample results are collected; do not optimize on the same games used to measure performance.


### College football (experimental)

The College football option is separate from NFL and limits each run to 16
games, by default with at least one ESPN-ranked Top 25 team. CFP games and matchups with
two ranked teams receive selection priority before kickoff ordering. All dates
are Eastern. Use the sport and date controls in the GUI, or:

```bash
# Jan 1, 2027 CFP quarterfinals, zero Odds API requests
python main.py --no-gui --sport college --date 2027-01-01 --cfp-only --no-odds-api
# Completely API-key-free research, not using AI or Odds API
python main.py --no-gui --sport college --date 2027-01-01 --cfp-only --no-odds-api --no-ai
# Verified odds mode when credits are available
python main.py --no-gui --sport college --date 2027-01-01 --cfp-only
```

The GUI's **Top 25 Rankings Only** checkbox is checked by default. Uncheck it to include unranked FBS games (still capped at 16), or pass `--all-college-games` on the CLI.
Omit `--cfp-only` for all ranked games on the date, or omit `--date` for the
next seven Eastern calendar days. `--matchup` can further narrow the selection.
The spreadsheet is `CFB_Matchups.xlsx`, with a separate log and cache.
College mode targets five distinct player props and three anytime TD candidates
where evidence supports them. The same compact AI option menu, historical
fallback, weather and game-level analysis power research mode. Season averages
are computed from completed current-team game log rows including earlier
postseason rounds; receptions are a documented workload proxy when targets are
missing. Roster membership is not game-day availability; check opt-outs,
transfers, and injuries before considering any market. No NFL late-season
logic or history grader runs on college games. College historical grading and
cache reuse are not yet implemented.

The Odds API uses `americanfootball_ncaaf` and discovers available markets before
requesting them, protecting the same account reserve as NFL. Availability varies
by event and sportsbook; no missing quote is classified as verified.

## Unified football launcher and sportsbook history (experimental)

Run from a source checkout with the existing Python virtual environment:
```sh
python unified_gui.py
```
The wizard chooses free/research or paid Gold Standard, configures keys via the
OS keychain or environment, lets you check NFL/college football and then the
specific pregame games. Up to 16 events total; the college Top 25 filter defaults to on. NBA, college basketball and hockey are future placeholders. Free mode
disables the OpenAI paid fallback. Disabling AI uses the existing deterministic
no-Odds research engine. Odds API is off by default; enabling it uses the
existing reserve and quota protections. Loading schedules spends neither AI
nor Odds API credits. Paid AI uses the existing web-assisted OpenAI engine in
`paid_engine/`; its output and cache remain separate. College paid analysis is
experimental and permits evidence-driven shortfalls rather than fake picks.
The source wizard is not yet a packaged desktop release.

The top-right paid estimate uses an editable USD/game planning allowance
(default $1.50 based on a previous two-game run, not a tariff), or the recent
median from your own completed usage ledger with user-entered current token
and web-search pricing. It is not a dollar cap or guarantee. ChatGPT Plus
does not include OpenAI API credits. A selected slate limits paid analysis
attempts to its selected games. Independent preparation uses public ESPN and
optional Odds API, then hands only the selected games to the paid engine.

Each fresh run adds **Sportsbook History** and **Role & Value Watch**. The local
SQLite archive (~/.betting_spreads/market_history.sqlite3; override with
BETTING_MARKET_HISTORY_PATH) retains independently captured exact pregame
player/market/side/line/book/price/source timestamps, with NFL and college
separated. Repeated identical observations deduplicate. Prior games and earlier
saved quotes for the current event are labeled historical, not current. Never
infer a closing line, predictive hit probability or positive expected value
from these observations. No paid historical Odds API endpoint is used. New
history begins with the next actual quote capture; the research-only workbook
cannot reconstruct historical prices. Research-only runs read the archive
without requesting odds. Explicit CSV imports are labeled user-supplied and
are not used for automatic threshold anchors.
```sh
python market_history.py template market_import.csv
python market_history.py import market_import.csv
python market_history.py export market_export.csv
```
The watchlist surfaces documented recent workload growth, one-game breakouts,
named current reporting (review cues, not confirmation), and exact fresh
prices when present. It excludes out/confirmed-rest players and flags
questionable or uncertain roles. Observed hits versus implied break-even are
descriptive, not calibrated winning probabilities. Existing verified
selection eligibility is preserved; prior-event reference lines can inform
research-only thresholds but never become verified quotes. The paid Gold
Standard still performs its original fresh web research and retains the NFL
sections, including sneaky props. College outcome grading is not yet enabled
in the existing NFL-specific results trackers; both sports have the shared
market archive.

For standalone testing:
```sh
python -m unittest discover -s tests -q
(cd paid_engine && python -m unittest discover -s tests -q)
```

## Research line accuracy
Both sports now target five player props and three TD candidates. Each research
threshold is preselected before evaluating sides: a plausible independently
archived same-event line, then a prior-event reference, otherwise a conservative
season/recent median reference. These are not live quotes. An Under is only
line-eligible at a sportsbook line equal to or above the threshold; an Over
is only line-eligible at a line equal to or below the threshold. A worse line
is a pass. Price and availability must still be verified. No fixed Over/Under
ratio is imposed. The log records the distribution for diagnosis. Historical
records cannot restore prices that were never captured. Five verified free-tier
selections may require additional supplemental market discovery; reserve and
quota protections remain in effect.


### NFL late-season contract incentive watch

For regular-season Weeks 15–18, fresh NFL research checks current public
team/player reports for explicit remaining contract bonus milestones. The
unified free and paid launcher add at most two public RSS requests per
selected matchup; no separate AI or Odds API request is made for this feature.
The paid analyst also has an explicit current-week web-research task in its
existing request (web-tool/token usage may vary). College and postseason
matchups do not use this NFL contract-incentive rule.

The matchup workbook shows **Late-Season Contract Incentive Watch** with
reported requirements, publication date, source links, and independent
season/recent usage where available. Missing or conflicting reports do not
establish a contract term or a bet. Research-only AI options may use a matching
eligible incentive factor; the no-AI market choice uses it only after ordinary
historical/line checks. A report is never a direct probability adjustment,
a reason to alter a sportsbook threshold, or permission to bypass roster,
availability, normal usage or exact-quote validation. One offensive touchdown
is distinct from a passing touchdown. The tracker does not infer the contract,
a coach's plan, or current odds from a reported bonus. News feeds are limited to
explicit dated named reports; absence of a result is not absence of a bonus.
Use a fresh run rather than cached output to retrieve current reporting.

Contract incentive reports preserve initials and suffixes in player names.
Only a dated accomplishment with a matching statistic and identifiable
bonus amount can supersede an older remaining-stat report. Reports with
additional statistical requirements are excluded from single-market context.

Role & Value Watch requires both a real market-update timestamp and a
recent retrieval before displaying a price as current. The age is checked
again at prompt/workbook consumption: observations over 15 minutes old or
market updates over one hour old are not current, and price-derived
comparisons are cleared. Old undated watch rows remain research-only.

Matchup cache keys use sport, event ID and normalized UTC kickoff for
identified events. Older display-date-based files remain on disk but are
not automatically reused for identified events; obtain fresh analysis for
selected games. A refresh-incomplete run may see these old entries as
missing, so keep the selected slate and paid request cap small.

## Experimental NHL hockey (feature/nhl-experimental only)

The unified launcher has a separate NHL checkbox and Eastern game date field.
Select the sport, date, then the individual **pregame** matchups. The combined
GUI selection limit stays at 16 games. NFL/college commands and paid-engine
files are unchanged; every NHL run uses `nhl_runner.py`.

### First live test (no AI or Odds API)
```bash
python nhl_runner.py --date 2027-01-02 --no-ai --no-odds-api
```

With free-model ranking:
```bash
python nhl_runner.py --date 2027-01-02 --no-odds-api
```

To use the existing paid OpenAI key and model, opt in with `--paid`.
To request sportsbook quotes, opt in with `--odds-api` (the NHL CLI defaults
to disabled). The GUI passes only checked event IDs; when using the CLI without
`--event-ids`, all eligible pregame games on the selected date are selected,
up to 16. Paid NHL makes at most one OpenAI Responses request per selected
game, with web research and usage logged to the existing usage ledger. Free
AI uses the existing free-provider fallback; it never enables paid fallback.
No-AI analysis still uses source-backed player and team data.

### Output and evidence

- `NHL_Matchups.xlsx` (free or no AI), `NHL_Matchups_Paid.xlsx` (paid), and
  `NHL_Research_History.xlsx` are separate from football files.
- Daily Matchups, Best Overall Bets (up to ten), individual matchup sheets
  with form/game summary, up to five player props and three distinct anytime
  goalscorers, live game-market snapshots, availability, gaps and links.
- Public NHL schedule, active roster, club stats, player game logs and completed
  team results; ESPN injury reports where available. Player research is bounded
  to fourteen candidate log requests and three recent final boxscores per team. Only prior-date logs with known
  statistics are used; no missing stat is replaced with zero. Out, day-to-day,
  questionable, suspended and scratched players are excluded when reported.
  Recent time on ice is included where supplied.
- Supported full-game skater markets: shots on goal, points, assists, blocked
  shots, power-play points (only where actual per-game values are supplied).
  Anytime goals are separate and never duplicate the goal market as a prop.
  Goalies are deliberately excluded until a reliable starting-goalie source
  is integrated; no weather adjustment for the usual indoor venue. Actual
  availability, lines and opponent goalie must be confirmed. Evidence shortages
  are disclosed rather than inventing a fixed count.
- The Odds API uses its documented `icehockey_nhl` sport key, exact event
  matching and listed-market discovery, with the shared quota reserve. One
  US region and at most nine listed markets plus discovery per game (up to ten
  credits/game conservatively; actual charges may be lower). An API failure
  or unavailable balance stops subsequent requests; no speculative retry.
  Exact player/side/point/book/price and actual market update time are required
  for verification. No line or price is created by the AI. Captured prices
  expire after 15 minutes of retrieval or one hour of market age.
- Independent historical hit proportions plus recent usage inform choices;
  displayed weighted rates are descriptive, not calibrated probabilities or
  expected value. AI chooses among validated candidate IDs, not invented
  player markets. The paid model can investigate matchup context via web search;
  its narrative is labeled separately as AI interpretation.
- NHL history freezes the first pregame selection set per event/strategy,
  stores exact captured price observations separately, and settles against
  official final NHL boxscores on subsequent runs. Three distinct prior events
  with comparable same-player/team market observations may anchor a research
  threshold, but a prior line is **not** a live line. Missing player/stat
  results are Review, never assumed zeros or automatically graded as voids.
  Grade/update with no AI or Odds API requests:
```bash
python nhl_runner.py --history-only
```

The initial NHL model has generated a real research-only workbook on the user's Mac. Model v2 must be validated against a new live
slate. It uses source-specific public JSON endpoints, which can change without
notice. Regression fixtures cover the supported shapes, quota guards,
selection and grading; verify a small live slate before expanding. No NHL
or football PR is merged automatically.


### NHL model v2: opportunity-aware ranking and historical comparison

The initial two-matchup research-only workbook had nine Unders among ten
player props, including five Under 0.5 power-play-point ideas. Unquoted
model thresholds can favor near-zero statistics despite high historical hit
frequency. V2 evaluates both sides at one season/recent anchor and requires
meaningful season involvement and a nontrivial historical distribution when
no current or comparable historical line exists. Power-play-point ideas
require sustained production or observed power-play opportunity. Verified
quotes and historical anchors remain separate; no Over/Under quota is used.

Research now interleaves season production rates and recent final-boxscore
scoring, shot and defensive signals to discover secondary skaters; at most
14 player game logs and three prior final boxscores per team, cached across
the run. Ranking uses separate older-season and recent-ten samples,
sample shrinkage, recent goal/point streaks, shot volume and conversion,
ice-time changes, and bounded opponent/team recent form adjustments. Missing
statistics are not zero. Shooting conversion and neutral shot references
are explicit heuristics, not league-wide estimates or calibrated win
probabilities. Actual price comparisons remain heuristic, not expected value.

The workbook adds last-ten averages/hits, opportunity context, a labeled
research ranking score, an Over/Under option audit, and a separate
scoring-opportunity watch for qualifying nonselected players. Watch entries
are not additional frozen picks. The top-ten shortlist now uses the
context-adjusted ranking rather than raw historical frequency.

V2 freezes a separate strategy label for each pregame event. The original
unversioned v1 records are not overwritten or retroactively backfilled.
Re-run a previously analyzed **still-pregame** matchup to capture a paired
v2 selection set before puck drop. After games finish, run
`python nhl_runner.py --history-only`. Historical results now break down
hit rates by strategy/model, market and direction. If a final boxscore
confirms the player but omits a supported stat, the exact official player
game-log event may supply the missing actual; otherwise the outcome stays
Review. No future scores enter pregame selection. Two matchups are useful
for a first comparison but far too few to tune or calibrate the model.
No outcomes are used to tune ranking weights automatically.

### Accumulate selected matchups in the current slate workbook

On the **feature/slate-workbook-accumulation** branch, each output workbook
retains matchup tabs already generated for the same NFL season/week or
college/NHL date. The GUI and existing CLI commands work unchanged.

- Selecting additional games appends their sheets; selecting a previously
  generated event replaces only that event's sheet. A failed or skipped
  regeneration does not delete its prior successful sheet.
- The overview records each matchup's last generation time and whether it
  was retained. All eligible upcoming picks from the cumulative slate are
  re-ranked into Best Overall Bets without additional research requests.
  Started/completed games are retained on the slate, not shown as new bets.
  Earlier verified quotes are snapshots and require refresh.
- NFL, CFB and NHL, and paid/free output paths remain isolated. Changing
  dates/weeks starts a new slate in that output file. Keep a copy if you
  want a permanent workbook for each previous slate; history databases
  continue storing frozen predictions independently.
- A hidden, checksummed snapshot stores the generated analysis inputs (it does not
  access stored API keys), so do not delete the hidden sheet or resave the working
  workbook through an application that strips hidden sheets. Keep a separate
  copy for manual editing/import into Numbers.
- Older workbooks with no snapshot retain identifiable same-slate matchup
  tabs. Visible research-only NHL or NFL rows and paid reported-line rows
  may be reconstructed conservatively when their evidence is present. If
  complete old ranking inputs are unavailable, the old shortlist is kept
  separately and the new shortlist discloses that limitation; regenerate
  eligible old games to include fresh full-context ranking.
- All output updates are written atomically. A malformed snapshot or
  detected concurrent workbook change stops the save instead of silently
  overwriting the original.
