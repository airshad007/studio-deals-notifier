# Studio Deals Telegram Notifier

Sends a Telegram card for each below-market studio for sale in Arjan, JVC and JVT, Dubai.
It runs on GitHub Actions twice a day, so your laptop doesn't need to be on.

Listings come from Bayut. Each run:
1. **Hard filters:** drops off-plan units, listings older than 60 days, and anything over AED 500K.
   Buildings completed before 2016 are dropped too.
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
| ⚠️ Flags | count and list: no permit number, maintenance complaints, occupancy <90%, unit <350 sq ft, service charge >AED 18/sq ft, hotel apartment, older building, building not in the table |

Only Great, Good and Fair deals get a card, plus listings with no sales data on file yet,
marked unverified. You can change this in `config.json` → `notify`.

## Setup
1. **Create a Telegram bot:** message @BotFather, send `/newbot` and copy the token.
2. **Get your chat ID:** send your bot any message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.
3. **Push to GitHub and add the repository secrets** (Settings → Secrets and variables → Actions):
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. `SCRAPER_PROXY` is optional.
4. **Set workflow permissions to read and write** (Settings → Actions → General → Workflow
   permissions). The workflow commits `deal_state.json` after each run; without write access,
   the same listings get sent again.
5. **Test:** Actions → *Studio Deals Telegram Notifier* → Run workflow. Or run it locally:
   ```
   pip install -r requirements.txt
   cp .env.example .env          # fill in your token and chat id
   python notifier.py test       # offline, sample listings, prints cards
   python notifier.py send --dry-run   # live scrape, prints cards, sends nothing
   python notifier.py send       # live scrape, sends to Telegram
   ```

## Files
| File | What it is |
|---|---|
| `notifier.py` | the scraper, scoring and Telegram sender |
| `config.json` | areas, price cap, 60-day rule, bucket thresholds, notification options |
| `buildings.json` | building table: sales comps, rent, service charge, developer tier, reviews, occupancy, mosque |
| `deal_state.json` | listings already sent and their last price; listings unseen for 60 days are forgotten |
| `sample_listings.json` | test data for `python notifier.py test` |

## Keeping `buildings.json` current
A weekly Claude scheduled task refreshes the building table on the *Studio building table*
page. When it changes, you get a phone notification. Copy the JSON from that page into
`buildings.json` and commit it.

## Known risk
Bayut may block GitHub's servers or change its page layout. If a run can't read any listings,
the bot sends a 🚨 message to Telegram instead of going quiet. If that keeps happening,
add a scraping proxy URL as the `SCRAPER_PROXY` secret.
