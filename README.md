@OFAC_Tracker on Twitter/X
https://x.com/OFAC_Tracker

A tool that tracks the Consolidated Screening List (CSL) and persons/entities subject to trade restrictions by US Gov't. Unofficial tool, not affiliated with OFAC or any US Gov't Agency. 
The CSL is available here: https://www.trade.gov/consolidated-screening-list

Built by Justin Diamond, @justindiamondhq on Twitter/X. Buy me a coffee: https://buymeacoffee.com/justindiamond

## Deployment variables

Set `OPENAI_API_KEY` for sanctions context research, importance classification, and follow-up tweet drafting. Optional overrides: `OPENAI_MODEL` defaults to `gpt-5.5`; `OPENAI_SEARCH_CONTEXT_SIZE` defaults to `medium`.

## Running the tracker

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
