# Studio Deals Telegram Notifier

Sends a Telegram card for each below-market studio for sale in Arjan, JVC and JVT, Dubai.
It runs on GitHub Actions once a day (09:17 Dubai time), so your laptop doesn't need to be on.

Listings come from the **UAE Real Estate API on RapidAPI**
([uae-real-estate-api by Happy Endpoint](https://rapidapi.com/happyendpoint/api/uae-real-estate-api)),
because the property sites block GitHub's servers. It uses Property Finder data by default
(`"platform": "propertyfinder"` in `config.json`; `"other"` switches to the alternative source).
The free Basic plan is small (about 200 requests a month; check your plan on RapidAPI). Each daily run makes one search per area (3 requests), plus about 6 a week for sales and rent data, so roughly 120 a month. The bot pauses itself at 180 (`api.monthly_budget`) or when the plan has 10 or fewer left, and warns you when fewer than 40 remain.

Each run:
1. **Hard filters:** drops off-plan units, listings older than **20 days**, and anything over
   AED 500K. Buildings completed before 2016 are dropped too.
2. **Scores** every remaining listing against registered (DLD) sales and rents for its building.
   Once a week the bot pulls the last year of studio sales and rent contracts for each area from
   the API's transactions endpoint (about 6 requests) and caches them in `deal_state.json`.
   `buildings.json`, the curated building table, adds completion year, developer, reviews,
   occupancy and mosque, and supplies comps where the API has none.
3. **Sends one card** per new listing that is a real deal (at least 8% below recent sales).
   A listing is sent again only if its price drops.
   - **A card goes out only when its key figures are worked out:** recent registered sales
     (for the discount), the building's completion year, and a yield (rent from the listing,
     from registered rent contracts, or from `buildings.json`). A listing missing any of these
     is held back, not sent, and retried every run, so its card goes out once the data is filled
     in. The summary line and `deal_state.json` (`_meta.held_buildings`) list exactly what's
     missing per building. Change the list in `config.json` → `notify.require`.
   - Reviews, occupancy and developer appear on a card only when known; there's no
     "unverified" line.
   - **Pre-2019 buildings** only get a card when the discount is Good or Great (10%+).
   - Yield uses the building's real service charge when known, otherwise an estimate of
     AED 15/sq ft (`default_service_charge_psf`), and the card says so.

## What's on a card
| Line | Meaning |
|---|---|
| 💰 Price | AED and USD, size, AED per sq ft |
| 📉 Discount | % below the building's recent registered (DLD) studio sales per sq ft. **Great** ≥15%, **Good** 10–15%, **Fair** 8–10% (the minimum for a real deal), 🔵 **At market** 0–8% below (sent, labelled as not a discount); above recent sales is filtered out |
| 🏗 Built | completion year and age (flagged if before 2019) |
| 👷 Developer | name and tier: 1 = top names, 2 = established, 3 = weak |
| ⭐ Reviews | resident rating and number of reviews |
| 🕒 Listed | days since posted, plus tenanted or vacant and the rent |
| 💵 Yield | gross / net after service charge. **Great** ≥8% / 6.5%, **Good** ≥7% / 5.5% (the target), **Fair** ≥6% / 4.5%, **Poor** below that |
| 🕌 Mosque | nearest mosque and walking minutes (for info, never filters) |
| ⚠️ Flags | count and list: maintenance complaints, occupancy <90%, unit <350 sq ft, service charge >AED 18/sq ft, hotel apartment, older building, building not in the table. The API doesn't provide permit numbers, so that flag is off (`flag_missing_permit` in `config.json`). |

Great, Good, Fair and At-market listings get a card (real deals first); listings above recent sales don't. Set `notify.min_discount_bucket` to `fair` to get real deals only. To also get cards for listings with no sales data,
set `notify.include_unverified` to `true` in `config.json`.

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
- **Everything held back as "no sales data":** the transactions data isn't being read. The
  **probe** log also prints one raw sale and rent record; share it so the parsing can be adjusted.

## Official DLD data (recommended, monthly)
Download from [dubailand.gov.ae → Open Data → Real Estate Data](https://dubailand.gov.ae/en/open-data/real-estate-data)
(each tab has a captcha and a **Download as CSV** button):
- **Transactions:** last 12 months, Sales. Gives each building's median studio sale price per
  sq ft, and spots buildings handed over recently.
- **Rents:** last 6–12 months, Residential, the same three districts. Gives each building's
  typical studio rent from registered contracts (studios are recognised by size, since DLD
  usually leaves bedrooms blank), which the yield uses.
- **Project:** Status = Finished, From Date = 2019-01-01, To Date = today. DLD lists areas by
  district name: Arjan = **Al Barsha South Third**, JVC = **Al Barsha South Fourth**,
  JVT = **Al Barsha South Fifth** (one at a time, or leave Area empty for all of Dubai).
  Gives each project's developer and official completion date, so cards show the build year
  and developer tier for new buildings.

Then run, on your Mac (no setup needed):
```
python3 dld_import.py ~/Downloads/transactions-*.csv ~/Downloads/rents-*.csv ~/Downloads/projects-*.csv
git add dld_comps.json && git commit -m "DLD data" && git push
```
`dld_comps.json` is small; the CSVs stay out of the repo (`*.csv` is in `.gitignore`).
The bot uses DLD figures first, then the API's transactions data, then `buildings.json`.
