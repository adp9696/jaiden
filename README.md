# Jaiden: sports betting research agent

Jaiden is an AI research analyst for **NFL, NBA, MLB and NHL** betting. It runs on Claude Managed Agents
(Claude Opus 5.5 and Claude Sonnet 5.5) with 17 custom research tools that run on your server, plus web search for news.

It runs two ways:

- **On your own computer** (the default): one user, no sign-in. See [Setup](#setup).
- **As a paid service** (`JAIDEN_MODE=saas`): sign-up and login, Free and Pro plans with Stripe billing,
  per-plan question limits and an admin page. See [Going live](#going-live-the-paid-version).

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
| ESPN public JSON | NBA/MLB/NHL results (team schedules), DraftKings lines per game (multi-season ATS/O-U history), injuries, schedules, NHL probable goalies |
| stats.nba.com (`nba_api`) | NBA player game logs; team pace and offensive/defensive ratings |
| MLB Stats API | MLB player game logs, probable pitchers, pitcher profiles, game-day weather |
| NHL API (`api-web.nhle.com`) | NHL skater and goalie game logs, standings and recent form, each game's goalie comparison |
| [The Odds API](https://the-odds-api.com) (free key, 500 credits/month) | Live odds and player props across US books and Pinnacle |
| Open-Meteo | Game-time wind, temperature and precipitation |

## Setup

```bash
cd jaiden
pip install -e ".[dev]"
cp .env.example .env        # add ODDS_API_KEY (free at the-odds-api.com)
```

Anthropic credentials: sign in with `ant auth login` (no key needed), or set `ANTHROPIC_API_KEY` in `.env`.

Create the two agents (Sonnet and Opus) and their cloud environment (re-run after changing the prompt or tools):

```bash
python scripts/provision.py
```

Start the app and open http://localhost:8000:

```bash
uvicorn jaiden.web.app:app --port 8000
```

### Pages

- **Chat**: ask anything, including any situational trend ("how do NFL road dogs off a bye do ATS?") or a scan of the upcoming slate. The start screen shows today's games (from ESPN, no Odds API credits); click one to have Jaiden break it down. While Jaiden works, each tool call appears in a numbered research trail, and EV / CLV / p-values in answers are highlighted.
- **Models** (off by default): a slider-based model builder. Set `JAIDEN_MODELS=admin` to show it to admins, or `on` for everyone.
- **Profile**: books, bankroll, unit size, Kelly fraction, focus and notes.

## Notes and limits

- **Odds API budget**: a full-slate odds call costs 1 credit per market. The snapshot scheduler (3×/day per sport with games soon, plus mid-week NFL snapshots) uses 2 credits per snapshot and backs off when usage gets ahead of `JAIDEN_MONTHLY_ODDS_BUDGET`. Set `JAIDEN_SNAPSHOTS=0` to turn it off.
- **stats.nba.com** often blocks cloud and datacenter IP addresses. NBA player game logs then fall back to ESPN's athlete game logs automatically (Jaiden skips stats.nba.com for 30 minutes after a failure). Team pace and ratings still come from stats.nba.com only.
- **Data source errors** are logged with the URL and HTTP status (`jaiden.data` and `jaiden.tools` loggers), so check the server log, or Render's Logs tab, when a tool reports an error.
- **NBA/MLB/NHL trend history** is built from ESPN team schedules on first use (about 60 requests per season, cached permanently once a season is over). ESPN no longer puts lines on finished games' scoreboards, so each game's line comes from its ESPN game page: the most recent 120 games are fetched when a history is first built, and a nightly job (2, 3 and 5 am Eastern, up to 1,500 games per sport per run) fills in the rest over the first few nights. Until then, older games count toward straight-up records but not ATS/O-U ones. Your own pre-game odds snapshots take priority as closing lines.
- **NHL** is treated like MLB: moneyline first, with the ±1.5 puck line. Goalie saves props use starts only. In hosted mode, each NHL odds snapshot costs 4 credits (2 markets × 20 books).
- **Storage is capped, not just cleaned.** Odds snapshots store game markets only and at most one set per game every 30 minutes for questions (the scheduler saves 3×/day); finished games are rolled up into one `closing_lines` row each and raw snapshots are deleted after 14 days; expired sign-in sessions and cache rows are deleted nightly (3:41 am Eastern); backups hold only accounts, bets, chats and profiles. A 64 MB `disk_reserve.bin` next to the database is released automatically when the disk fills so cleanup can run, and a check every 30 minutes cleans up early when under 15% (or 150 MB) is free. The admin page shows free disk, database size and row counts. Measured over 60 simulated days of launch-scale traffic the database levels off around 60 MB (the old behaviour grew about 80 MB a day).
- **Statistical honesty is deliberate.** The scanner tests many hypotheses, so most raw "trends" are noise. Angles that don't survive correction appear as "exploratory leans", never as recommendations.
- **Managed Agents** is in beta. It bills session runtime on top of tokens and keeps session history until it is deleted.

## Going live (the paid version)

The hosted version adds accounts, plans and billing on top of the same app.

| Plan | Price | Questions | Model |
|---|---|---|---|
| Free | $0 | 3 per rolling week | Claude Sonnet 5.5 |
| Pro | $59/month or $449/year | 120 per billing month | Claude Sonnet 5.5 |

Paid plans start with a 7-day trial (card collected up front, one trial per customer). One question is one
message to Jaiden. The trial is capped at 25 questions (`JAIDEN_TRIAL_QUESTIONS`). Plan prices and limits live in `jaiden/plans.py`; the real prices live in Stripe.

**Margins.** Every turn's real cost is read from the session's `list_cost` and stored on the question; the admin page shows real cost per question by model, AI spend, Stripe fees and the month's margin. Each chat has a spend cap (`JAIDEN_BUDGET_SONNET`, default $4; `JAIDEN_BUDGET_OPUS`, default $8) after which the user is asked to start a new chat. `web_fetch` returns at most 8,000 tokens and tool results are trimmed to 20,000 characters. Signups are limited to 5 per IP per day and disposable email domains are refused.

### Public track record

`/track-record` is a public page with a daily, automatic ledger of Jaiden's own picks for NFL, NBA, MLB and NHL: game lines and player props, one flat unit each. Once a day (12:30 pm Eastern) a fixed rule picks the best prices at US books (game lines: at least 2% expected value against Pinnacle's no-vig line; props: a market edge of at least 1% **and** a game-log model edge of at least 3% on the same side). Each pick is chained to the previous one with a hash, so editing or deleting an old pick breaks the chain; the page shows the head hash, and the CSV export lists every hash. A few minutes before each game the closing line is captured (closing-line value, the earliest sign of skill), and the pick is graded from ESPN final scores and official box-score logs every 30 minutes. Players who don't play void the pick, and picks that can't be graded after 72 hours are shown as void, never dropped.

It needs a **paid Odds API plan** (it uses roughly 100-250 credits a day; `JAIDEN_TRACKER_DAILY_CREDITS` caps it and a reserve is always left for users). Settings: `JAIDEN_TRACKER=0` turns it off (default on for the hosted app), the thresholds live in `jaiden/config.py`. From the admin page's API (`POST /api/admin/track/run?task=generate|close|grade`) you can trigger a job by hand. Save the ledger fingerprint now and then: it is the proof that nothing was changed later.

### Before you charge anyone

1. **Check the policies.** Confirm Anthropic's current Usage Policy allows a sports-betting research product, and that Stripe will accept your business (gambling-related businesses can be restricted). Do this before switching Stripe to live mode.
2. **Have a lawyer review** `/terms`, `/privacy` and `/responsible-gambling`. They are templates with `[bracketed]` gaps.
3. **Upgrade The Odds API.** The free 500 credits won't cover customers. Hosted mode requests one shared list of 20 books (`ODDS_BOOKS` in `jaiden/config.py`), so every customer shares the same cached odds; each market costs 2 credits per refresh. Set `JAIDEN_MONTHLY_ODDS_BUDGET` to your plan's credits.

### Step by step

1. **Provision the agents** on your computer (uses your Anthropic credentials):
   ```bash
   python scripts/provision.py
   ```
   Copy the one-line JSON it prints at the end. That is `JAIDEN_IDS_JSON`.
   After later prompt or tool changes, press **Update Jaiden** on the admin page instead. The new versions are kept in the server's database.
2. **Create a Render account** at render.com and connect your GitHub account.
3. **Create the service.** In Render: **New +** > **Blueprint** > pick the `jaiden` repo. `render.yaml` sets up a Starter web service with a 1 GB disk at `/var/data` for the database. Render then asks for the variables below; you can leave the Stripe ones blank for now.
4. **Set the environment variables** (Render > your service > Environment):

   | Variable | Value |
   |---|---|
   | `APP_URL` | Your Render URL, e.g. `https://jaiden.onrender.com` (no trailing slash) |
   | `ADMIN_EMAILS` | Your email. That account gets the Admin page |
   | `ANTHROPIC_API_KEY` | A key from console.anthropic.com |
   | `ODDS_API_KEY` | Your The Odds API key |
   | `JAIDEN_IDS_JSON` | The JSON from step 1 |
   | `RESEND_API_KEY` | From resend.com, for password-reset emails. Without it, reset links only appear in the server log |
   | `JAIDEN_EMAIL_FROM` | e.g. `Jaiden <support@yourdomain.com>` once you've verified your domain in Resend |
   | `JAIDEN_DAILY_QUESTION_LIMIT` | Spending kill switch: total questions per day across all users (`render.yaml` sets 500) |

5. **Set up Stripe in test mode.** In the Stripe dashboard, switch on **Test mode** and copy the test secret key (`sk_test_...`). On your computer, put it in `.env` as `STRIPE_SECRET_KEY`, then run:
   ```bash
   python scripts/stripe_setup.py --app-url https://jaiden.onrender.com
   ```
   It creates the Pro product with its monthly and yearly prices, a customer portal and the webhook, then prints `STRIPE_PRICE_PRO`, `STRIPE_PRICE_PRO_YEAR`, `STRIPE_PORTAL_CONFIG` and `STRIPE_WEBHOOK_SECRET`. Add those and `STRIPE_SECRET_KEY` to Render's environment.
6. **Test it end to end.** Open your Render URL, sign up with your admin email, click **Try Pro free for 7 days** and pay with Stripe's test card `4242 4242 4242 4242` (any future date, any CVC). You should land back in the app on the Pro trial, and `/admin` should show the user. Try **Manage billing** to switch plans or cancel.
7. **Go live** only after the checks above: repeat step 5 with your live Stripe key (`sk_live_...`) and replace the Stripe variables in Render.

### Operating it

- **Admin page** (`/admin`): users by plan, recurring revenue, questions today and this month by model, estimated AI spend and Odds API credits left. Spend is an estimate (`JAIDEN_COST_SONNET`, `JAIDEN_COST_OPUS` dollars per question); the Anthropic Console has the real numbers.
- **Backups**: the database is copied nightly to `/var/data/jaiden.backup.db`. For off-site copies, download it occasionally from a Render Shell, or add a job that uploads it to cloud storage.
- **Scaling**: SQLite on one instance comfortably handles hundreds of users. Before running more than one instance, move to Postgres and a shared rate limiter.
- **Local testing of hosted mode**: set `JAIDEN_MODE=saas` and `APP_URL=http://localhost:8000` in `.env`, and forward webhooks with the Stripe CLI: `stripe listen --forward-to localhost:8000/api/stripe/webhook`.

## Layout

```
jaiden/agent/       prompt.md (system prompt), definition.py (agent + environment), runner.py (session event loop)
jaiden/tools/       registry + research tools (sports.py) + personal tools (account.py)
jaiden/data/        nfl, nba, mlb, nhl, espn, odds_api, weather, history, teams, cache
jaiden/analytics/   odds_math, market (devig/EV), trends, props, scanner
jaiden/store/db.py  SQLite: profile, bets, odds snapshots, chats, cache, users, usage
jaiden/auth.py      accounts: passwords, sessions, CSRF checks, rate limits, reset emails (hosted mode)
jaiden/plans.py     plans, question caps and which model each plan uses
jaiden/billing.py   Stripe Checkout, customer portal and webhooks
jaiden/scheduler.py odds snapshot jobs, nightly database backup (hosted mode)
jaiden/web/         FastAPI app + static frontend (app, landing, login, legal and admin pages)
scripts/provision.py     create/update the environment and both agents
scripts/stripe_setup.py  create Stripe products, prices, portal and webhook
render.yaml              Render deployment
tests/              pytest suite (no network needed)
```

Gamble responsibly. Jaiden provides research, not guarantees. Problem gambling help: 1-800-GAMBLER.
