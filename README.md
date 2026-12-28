@OFAC_Tracker on Twitter/X
https://x.com/OFAC_Tracker

A tool that tracks the Consolidated Screening List (CSL) and persons/entities subject to trade restrictions by US Gov't. Unofficial tool, not affiliated with OFAC or any US Gov't Agency. 
The CSL is available here: https://www.trade.gov/consolidated-screening-list

Built by Justin Diamond, @justindiamondhq on Twitter/X. Buy me a coffee: https://buymeacoffee.com/justindiamond

## GitHub Actions

The OFACtivity workflow checks the public CSL at minute 17 of each hour.
Use Actions → OFACtivity → Run workflow on main to check immediately.
No Heroku account or Redis server is required. Keep any legacy schedulers
off to avoid duplicate posts. Do not run both deployments together.

Under Settings → Secrets and variables → Actions, add repository secrets
`CONSUMER_KEY`, `CONSUMER_SECRET`, `ACCESS_TOKEN`, and `ACCESS_TOKEN_SECRET`
for @OFAC_Tracker with read/write permission. The job checks the X identity
before delivery. Without those keys it only checks the feed and seeds a
baseline if absent. The first snapshot sends no posts.

The public tracker-state branch stores public CSL names and sources,
pending main alerts and confirmed public post IDs. Each successful main
post triggers a checkpoint. Never put credentials there. GitHub may pause
schedules after 60 days without repository activity. Watch Actions for
warnings or failures, especially after a prolonged quiet period.

## Deployment variables

Set `OPENAI_API_KEY` for sanctions context research, importance classification, and follow-up tweet drafting. Optional overrides: `OPENAI_MODEL` defaults to `gpt-5.5`; `OPENAI_SEARCH_CONTEXT_SIZE` defaults to `medium`.

## Legacy Redis mode

Use one Heroku worker for hourly polling with a ten-minute delay after errors.
For an existing external scheduler, keep the worker scaled to zero and run
`python app.py` once per scheduled check. Both modes share a Redis lock.
Set `REDIS_URL`, `CONSUMER_KEY`, `CONSUMER_SECRET`, `ACCESS_TOKEN` and
`ACCESS_TOKEN_SECRET`. The X app needs write access and available API credits.
Context replies are optional.

The first run establishes a baseline. Main threads longer than five posts
become one count summary. Failed deliveries remain in `ofactivity:pending`
with the confirmed X post IDs. Inspect logs for X rejection codes and check
the account manually after an ambiguous timeout before clearing any state.
An incomplete feed or a drop of more than 10% stops processing for review.

Run `python -m unittest discover -s tests` with Python 3.11 or later.
