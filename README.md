# Jaiden: sports betting research agent

Jaiden is an AI research analyst for **NFL, NBA and MLB** betting. It runs on Claude Managed Agents
(`claude-opus-5-5`) with 17 custom research tools that run on your machine, plus web search for news.

What Jaiden does that a general chatbot can't:

| | |
|---|---|
| **Live prices across books** | Every book's line, the best price in *your* books, no-vig fair odds (Pinnacle or consensus), hold, EV% |
| **+EV scanner** | Ranks bets where a book's price beats the fair line, sized with fractional Kelly from your bankroll |
| **Tested trends, not anecdotes** | ATS / O-U / ML records under any situational filter, with n, ROI, p-value, 95% CI and a split-half stability check |
| **Automatic angle discovery** | `scan_slate` tests thousands of situation combinations for upcoming games and keeps only those that survive false-discovery-rate correction |
| **Prop models from real game logs** | Hit rates over last 5/10/20 games, home/away and vs-opponent splits, distributions, minutes trends, a model probability and EV vs the live prop price |
| **Line movement** | Jaiden snapshots odds on a schedule, so it can show open → current, key-number crosses and steam |
| **Your results** | Bet log with ROI and closing-line value (CLV) by sport, market, book and odds range |
| **Personal** | Profile (books, bankroll, unit, Kelly fraction, focus) plus a memory store of what it learns about you |

## Data sources (free)

| Source | Used for |
|---|---|
| [nflverse](https://github.com/nflverse/nflverse-data) | NFL results since 1999 with closing spread/total/moneyline, rest, weather, referees; weekly player stats and EPA |
| ESPN public JSON | NBA/MLB scores and consensus lines (multi-season ATS/O-U history), injuries, schedules |
| stats.nba.com (`nba_api`) | NBA player game logs; team pace and offensive/defensive ratings |
| MLB Stats API | MLB player game logs, probable pitchers, pitcher profiles, game-day weather |
| [The Odds API](https://the-odds-api.com) (free key, 500 credits/month) | Live odds and player props across US books and Pinnacle |
| Open-Meteo | Game-time wind, temperature and precipitation |

## Setup

```bash
cd jaiden
pip install -e ".[dev]"
cp .env.example .env        # add ODDS_API_KEY (free at the-odds-api.com)
```

Anthropic credentials: sign in with `ant auth login` (no key needed), or set `ANTHROPIC_API_KEY` in `.env`.

Create the agent, its cloud environment and your memory store (re-run after changing the prompt or tools):

```bash
python scripts/provision.py
```

Start the app and open http://localhost:8000:

```bash
uvicorn jaiden.web.app:app --port 8000
```

### Pages

- **Chat**: ask anything, including any situational trend ("how do NFL road dogs off a bye do ATS?") or a scan of the upcoming slate. The start screen shows today's games (from ESPN, no Odds API credits); click one to have Jaiden break it down. While Jaiden works, each tool call appears in a numbered research trail, and EV / CLV / p-values in answers are highlighted.
- **My Bets**: log and settle bets; see profit, ROI, CLV, exposure and a profit-over-time chart.
- **Profile**: books, bankroll, unit size, Kelly fraction, focus and notes.

## Notes and limits

- **Odds API budget**: a full-slate odds call costs 1 credit per market. The snapshot scheduler (3×/day per sport with games soon, plus mid-week NFL snapshots) uses 2 credits per snapshot and backs off when usage gets ahead of `JAIDEN_MONTHLY_ODDS_BUDGET`. Set `JAIDEN_SNAPSHOTS=0` to turn it off.
- **stats.nba.com** often blocks cloud and datacenter IP addresses. Run Jaiden from a home connection for NBA player props.
- **NBA/MLB trend history** is built from ESPN scoreboards on first use: about 9 requests per season, cached permanently after that. Your own pre-game odds snapshots take priority as closing lines.
- **Statistical honesty is deliberate.** The scanner tests many hypotheses, so most raw "trends" are noise. Angles that don't survive correction appear as "exploratory leans", never as recommendations.
- **Managed Agents** is in beta. It bills session runtime on top of tokens and keeps session history until it is deleted.

## Layout

```
jaiden/agent/       prompt.md (system prompt), definition.py (agent + environment), runner.py (session event loop)
jaiden/tools/       registry + research tools (sports.py) + personal tools (account.py)
jaiden/data/        nfl, nba, mlb, espn, odds_api, weather, history, teams, cache
jaiden/analytics/   odds_math, market (devig/EV), trends, props, scanner
jaiden/store/db.py  SQLite: profile, bets, odds snapshots, chats, cache
jaiden/scheduler.py odds snapshot jobs
jaiden/web/         FastAPI app + static frontend
scripts/provision.py
tests/              pytest suite (no network needed)
```

Gamble responsibly. Jaiden provides research, not guarantees. Problem gambling help: 1-800-GAMBLER.
