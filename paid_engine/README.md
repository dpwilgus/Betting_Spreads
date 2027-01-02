# Betting Spreads

A one-click desktop app for Windows and macOS that retrieves the current NFL scoreboard week from ESPN, researches each matchup with the OpenAI API, and exports an Excel workbook with a separate analysis tab for every game.

## Downloads

Download the latest stable version from the repository's **Releases** page:

- **Windows:** `Betting_Spreads.exe`
- **macOS:** `Betting_Spreads-macOS.zip` (contains `Betting_Spreads.app`)

No Python installation or package setup is required for end users.

## First-time AI setup

The AI matchup research feature requires an OpenAI API key and API billing. ChatGPT subscriptions do not include API usage.

1. Create an API key at [OpenAI API keys](https://platform.openai.com/api-keys).
2. Run Betting Spreads.
3. On first launch, paste your API key into the setup prompt.
4. The key is saved in your computer's secure credential store (macOS Keychain or Windows Credential Manager). It is not written into the workbook or repository.

The app uses the OpenAI Responses API with web search to research each matchup. API usage and web-search tool charges are billed to the API account associated with the key. Review current [API pricing](https://developers.openai.com/api/docs/pricing) before use. The number of API research calls generally corresponds to the number of games on the current scoreboard.

To replace a saved key, remove the `Betting Spreads` / `openai_api_key` credential from macOS Keychain Access or Windows Credential Manager, then run the app again. An `OPENAI_API_KEY` environment variable can also be used instead of the saved key.

## How to use

1. Download the file for your operating system from [Releases](../../releases).
2. Windows: double-click `Betting_Spreads.exe`.
3. macOS: unzip the download, then open `Betting_Spreads.app`. On first launch, macOS may require right-clicking the app and choosing **Open** because this app is not signed or notarized.
4. Enter your OpenAI API key on first run.
5. The app retrieves the current ESPN scoreboard week, researches each matchup, and creates or replaces `NFL_Weekly_Matchups.xlsx` beside the executable/app bundle.

## Workbook contents

- **Weekly Matchups:** kickoff in Eastern Time, away team, home team, ESPN betting line, and game status.
- **One tab per matchup:** matchup summary, expected game script, up to five researched player/game prop ideas, up to three touchdown scorer candidates, confidence ratings, model-estimated probabilities, data limitations, and source links.
- The redundant Spread and Sportsbook columns are intentionally omitted from the main schedule sheet.

## Research and probability limitations

- ESPN's public scoreboard endpoint supplies the schedule and available game line. It is unofficial and may change without notice.
- OpenAI web search is used to research current statistics, player usage, injuries, matchup tendencies, weather, and publicly available prop markets.
- A market line is labeled **Not verified** when the research cannot confirm a live sportsbook offer. A model play threshold is an analytical target, not a claim that a sportsbook currently offers that number.
- Estimated hit probabilities and 1–10 confidence ratings are research estimates, not guarantees or independently audited forecasts. Confidence reflects the reliability of available data and the stability of the estimate; it is not the same as probability.
- The analyst is instructed not to invent stats or lines and not to pad the recommendations when evidence is weak. Sources and material data gaps are included in each game tab.
- API use is subject to OpenAI's usage-based pricing. An internet connection is required.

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
2. Later, run `python main.py --reuse-cache` to fetch the current ESPN scoreboard and rebuild the workbook from those saved analyses without calling the OpenAI API.
3. Cached analyses are clearly marked in the workbook because injuries, player availability, weather, usage, and sportsbook markets are not refreshed.

Use `python main.py --refresh-incomplete` to reuse cached analyses that already contain exactly five prop ideas and three touchdown candidates, while making API calls only for missing or incomplete cache entries. This is useful when importing older analyses or after changing the required output structure. Games that are already live or completed are still skipped.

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

### Optional paid-context experiment (not the default)
`--independent-context` adds an independent, timestamped public ESPN standings,
team-news/current-roster and venue check plus an Open-Meteo kickoff forecast
where supported. Clinching alone is never a starter-rest decision. Outdoor
forecasts are conditional on roof/exposure; public source failures leave the
original AI research available. No Odds API key or additional paid AI call is
used for the supplemental context. The model, reasoning effort, JSON schema,
existing market verification instructions and web search remain unchanged.
This adds input tokens and may save duplicate searches, but savings and
prediction quality are **not established** until measured on paired live runs.

Use a single upcoming matchup for a controlled (paid) comparison, retaining
both workbooks. Run both close together before kickoff, with the same model
and comparable shared weekly research. The second run uses a separate cache
key and `NFL_Weekly_Matchups_Context.xlsx`; the original workbook is unchanged.

```bash
python main.py --no-gui --matchup "Away Team at Home Team"
python main.py --no-gui --matchup "Away Team at Home Team" --independent-context
python usage_report.py --mode original --matchup "Away Team at Home Team" --since YYYY-MM-DD
python usage_report.py --mode context --matchup "Away Team at Home Team" --since YYYY-MM-DD
```

Review completeness, exact quotes and cited sources, freshness, injury and
starter-rest handling, and contextual rationale before considering any
default change. Compare tokens, cached input and web-search telemetry with
actual API billing; search call items are not a price estimate. Record future
outcomes against frozen pregame selections rather than tuning on one week.

### Paid historical tracker and bounded testing

Fresh complete paid responses now freeze the first pre-kickoff recommendations
per ESPN event, model and mode (original vs independent context). Reused cache,
incomplete responses and responses received after kickoff never create a new
historical snapshot. The paid database is separate from free research history:

- `paid_research_history.sqlite3`: immutable original response and selection metadata
  with separately updated outcome fields.
- `NFL_Paid_Research_History.xlsx`: standalone history, also included as the
  Paid Historical Results tab in a normal paid export.
- Supported exact full-game player stat descriptions, anytime *offensive* TD,
  explicit game spreads and totals (full game and first half), and clear
  moneylines are graded using final ESPN results. Actual numeric values for
  spreads are score margin before applying the signed handicap. The original
  model-reported market line and play threshold are retained separately; only
  the explicitly displayed recommendation is graded. Unclear, unsupported,
  first/team/half touchdown and conditional upset-watch ideas remain visible
  for review; they're not counted as losses. Missing results stay unresolved.
- Track hit rate by week, model, mode, section/market, and matched events where
  both modes have a frozen snapshot. Duplicate rows are listed separately.
  This is not independently verified book settlement, placed bet history or ROI.
  No algorithm weights are automatically changed.

Update results at any time without paid requests:

```bash
python main.py --history-only
```

To cap attempts without using a smaller model, reducing completion tokens,
or weakening research standards:

```bash
python main.py --no-gui --week 17 --season 2026 --max-ai-requests 1 --matchup "Away Team at Home Team" --independent-context
python usage_report.py --compare-modes
```

The cap counts attempted fresh paid calls including failures, skips further
fresh calls (existing complete cache reuse remains available with
`--refresh-incomplete`), and does not bound tokens/dollars per request. The
comparison shows same-event, same-model completed response telemetry and
flags different weekly-research requirements. Actual API billing may differ.
Keep the context mode experimental until a live pregame A/B comparison
confirms adequate prop, source and market quality. There is no automatic
model downgrade or reduced search budget.

## Value-aware context
The existing paid NFL model and output contract remain intact. The local
market archive is shared at ~/.betting_spreads/market_history.sqlite3.
Historical observations are not current odds. The paid prompt also evaluates
named, dated role changes and compares fresh prices with break-even
probability where available. The integrated football launcher can supply
independent role and quote context via --slate-file and limits paid attempts
to the selected games. Direct NFL CLI usage remains supported; without the
launcher, the paid engine reads previously archived quotes but makes no
dedicated Odds API requests. College paid context is experimental and uses
college-specific evidence; the NFL results grader is not applied to college.

For numeric research thresholds, an Over is line-eligible only at the same or lower sportsbook line; an Under only at the same or higher line. A worse line is a pass. Always confirm current price and availability.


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
