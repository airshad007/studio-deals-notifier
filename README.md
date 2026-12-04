# Studio Deals Telegram Notifier

Sends a Telegram card for each below-market studio for sale in Arjan, JVC and JVT, Dubai.
It runs on GitHub Actions twice a day, so your laptop doesn't need to be on.

Listings come from the **UAE Real Estate API on RapidAPI**
([uae-real-estate-api by Happy Endpoint](https://rapidapi.com/happyendpoint/api/uae-real-estate-api)),
because the property sites block GitHub's servers. It uses Property Finder data by default
(`"platform": "propertyfinder"` in `config.json`; `"other"` switches to the alternative source).
The free Basic plan allows 900 requests a month. Each run makes one search per area (3 requests),
newest first, and only pages further if the 20-day window doesn't fit on one page. That's about
180 requests a month at two runs a day. The bot pauses itself at 800 and warns you when fewer
than 100 remain.

Each run:
1. **Hard filters:** drops off-plan units, listings older than **20 days**, and anything over
   AED 500K. Buildings completed before 2016 are dropped too.
2. **Scores** every remaining listing against `buildings.json`, the curated building table.
3. **Sends one card** per new listing. A listing is sent again only if its price drops.

## What's on a card
| Line | Meaning |
|---|---|
| 💰 Price | AED and USD, size, AED per sq ft |
| 📉 Discount | % below the building's recent registered (DLD) studio sales per sq ft. **Great** ≥15%, **Good** 10–15%, **Fair** 8–10% (the minimum for a real deal), **Poor** <8% |
| 🏗 Built | completion year and age (flagged if before 2019) |
| 👷 Developer | name and tier: 1 = top names, 2 = established, 3 = weak |
| ⭐ Reviews | resident rating and number of reviews |
| 🕒 Listed | days since posted, plus tenanted or vacant and the rent |
| 💵 Yield | gross / net after service charge. **Great** ≥8% / 6.5%, **Good** ≥7% / 5.5% (the target), **Fair** ≥6% / 4.5%, **Poor** below that |
| 🕌 Mosque | nearest mosque and walking minutes (for info, never filters) |
| ⚠️ Flags | count and list: maintenance complaints, occupancy <90%, unit <350 sq ft, service charge >AED 18/sq ft, hotel apartment, older building, building not in the table. The API doesn't provide permit numbers, so that flag is off (`flag_missing_permit` in `config.json`). |

Only Great, Good and Fair deals get a card, plus listings with no sales data on file yet,
marked unverified. You can change this in `config.json` → `notify`.

## Setup
1. **Create a Telegram bot:** message @BotFather, send `/newbot` and copy the token.
2. **Get your chat ID:** send your bot any message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.
3. **Get a RapidAPI key:** sign up at rapidapi.com, open the
   [UAE Real Estate API](https://rapidapi.com/happyendpoint/api/uae-real-estate-api),
   subscribe to the free **Basic** plan, and copy your `X-RapidAPI-Key`.
4. **Add the repository secrets** (Settings → Secrets and variables → Actions):
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `RAPIDAPI_KEY`.
5. **Set workflow permissions to read and write** (Settings → Actions → General → Workflow
   permissions). The workflow commits `deal_state.json` after each run; without write access,
   the same listings get sent again.
6. **Test:** Actions → *Studio Deals Telegram Notifier* → Run workflow. Choose **probe** first:
   it prints the API host, path and one raw listing in the run log, without sending anything.
   Then run it again with **send**. Or run it locally:
   ```
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env              # fill in your keys
   python notifier.py test           # offline, sample listings, prints cards
   python notifier.py probe          # checks the API key, prints one raw listing
   python notifier.py send --dry-run # live data, prints cards, sends nothing
   python notifier.py send           # live data, sends to Telegram
   ```

## Files
| File | What it is |
|---|---|
| `notifier.py` | API client, scoring and Telegram sender |
| `config.json` | API host, areas, price cap, 20-day rule, bucket thresholds, notification options |
| `buildings.json` | building table: sales comps, rent, service charge, developer tier, reviews, occupancy, mosque |
| `deal_state.json` | listings already sent and their last price; listings unseen for 60 days are forgotten |
| `sample_listings.json` | test data for `python notifier.py test` |

## Keeping `buildings.json` current
A weekly Claude scheduled task refreshes the building table on the *Studio building table*
page. When it changes, you get a phone notification. Copy the JSON from that page into
`buildings.json` and commit it.

## When something goes wrong
The bot sends a 🚨 message to Telegram instead of going quiet. Common causes:
- **`RAPIDAPI_KEY secret is missing` / HTTP 401 or 403:** the key is wrong, or you haven't subscribed to the plan.
- **HTTP 429:** the monthly quota is used up. Run once a day instead, or upgrade the plan.
- **HTTP 403 "not subscribed" or a host error:** check `api.host` in `config.json` against the
  `x-rapidapi-host` shown in RapidAPI's code snippet for the search endpoint.
- **0 listings, or listings without dates:** the API's response format changed. Run the workflow
  with **probe** and check the raw listing in the log.
