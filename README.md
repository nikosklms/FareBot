<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/logo-dark.svg">
    <img src="assets/brand/logo-light.svg" width="480" alt="FareBot">
  </picture>
</p>

---

A Telegram bot that watches flight prices for you (Google Flights by default, or Ignav, Duffel, Kiwi, SerpApi, or SearchApi). Search a route, track it until it drops under your budget, or scan a whole region for the best deals from your airport.

<p align="center">
  <img src="assets/price-alert.jpg" width="420" alt="A FareBot price drop alert on an iPhone lock screen: SKG to London, 2 to 15 November">
</p>

<p align="center">
  <img src="assets/demo.gif" width="320" alt="Running /explore from Budapest to Europe: the wizard, a live progress bar, the biggest discounts (€17 to Venice, 83% off), then that flight opened on Google Flights at the same price">
</p>

## What it does

- **`/search`** finds the cheapest flights for a date or a date range and flags fares well below their usual price.
- **`/track`** checks a route every 6, 12 or 24 hours and messages you when it drops under your budget.
- **`/explore`** searches every destination in a region (Europe, Asia, the Greek islands and more) and ranks them by price or by discount.
- **`/digest`** runs an explore search every week and sends you the results at a time you pick.
- **`/mytracks`** lists your trackers and digests. You can edit, pause, share or delete them.

FareBot is meant to be self-hosted for yourself and a few friends. Anyone else who messages it sends you an access request, which you approve or deny with one tap. As the admin you also get `/users` to manage people and `/stats` for usage; by default everyone else can have 3 active trackers and digests and search up to 180 days at a time (see [Admin tools](#admin-tools)). It doesn't need an API key: it reads the same data the Google Flights website shows, using [fast-flights](https://github.com/AWeirdDev/flights) — or you can plug in an API key for Ignav, Duffel, Kiwi, SerpApi, or SearchApi (see [Flight providers](#flight-providers)).

## Setup

Get a bot token from [@BotFather](https://t.me/BotFather) and your user ID from [@userinfobot](https://t.me/userinfobot), then:

```bash
git clone https://github.com/nikosklms/FareBot.git && cd FareBot
cp .env.example .env    # add your token, user ID and timezone
docker compose up -d --build
```

The database is kept in `./data`, and `docker compose logs -f` shows the log. Without Docker, on Python 3.10+:

```bash
pip install -r requirements.txt
python main.py
```

| Variable | Meaning |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Token from @BotFather. |
| `ALLOWED_USERS` | Comma-separated Telegram user IDs with access. The first one is the admin. Changes apply without a restart. |
| `TIMEZONE` | Your [tz database](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) name for digest times, e.g. `Europe/Athens`. Required with Docker. |
| `FAREBOT_DB_PATH` | Optional. SQLite file, `farebot.db` by default. |
| `FLIGHT_PROVIDER` | Optional. `google` by default; see [Flight providers](#flight-providers). |

## Flight providers

Google Flights (`google`, via `fast-flights`) is the default and needs no key. If Google's `/sgsync` verification checks get in the way, you can switch `FLIGHT_PROVIDER` in `.env` to a flight API instead:

| `FLIGHT_PROVIDER` | Required `.env` variables | Notes |
| --- | --- | --- |
| `google` *(default)* | None | Direct Google Flights scraper (no API key). |
| `ignav` | `IGNAV_API_KEY` | Best for `/explore` and digests: one request returns the lowest price of each day for up to 31 days. Optional `IGNAV_MARKET` (`GR` by default) must be a country that pays in EUR. No typical-price baseline, so no discounts. |
| `duffel` | `DUFFEL_API_KEY` | Duffel API v2. The account must bill in EUR: prices in another currency are refused. Searches beyond [1,500 per booking](https://duffel.com/pricing) cost extra, and FareBot never books. |
| `kiwi` | `KIWI_API_KEY` | Kiwi Tequila v2, for existing partners (new ones are by invitation). A tracker's date range is one request; no typical-price baseline. |
| `serpapi` | `SERPAPI_API_KEY` | Google Flights data with typical price ranges. |
| `searchapi` | `SEARCHAPI_API_KEY` | Google Flights data with typical price ranges. |

**Watch your quota.** `/explore` and digests send one search per destination per day: Europe for 30 days is about 1,080, while SerpApi's free plan has 250 a month. So with an API provider, each `/search`, `/explore`, digest or tracker check sends at most `API_MAX_SEARCHES` searches (100 by default). Longer windows are checked on fewer, evenly spread days, and the results of `/search`, `/explore` and digests say so. An explore always checks at least one day per destination. Trackers and digests repeat, so count those too: a 30-day tracker checked every 6 hours is 120 searches a day.

Ignav needs far fewer: Europe for 30 days is about 36 requests, plus one for each deal shown, to find its airline, stops and exact price. A 30-day tracker check is at most 6. Ignav skips whole months instead of single days: with the default limit Europe is fully covered up to 62 days, and beyond that the results name the dates left out. `API_MAX_SEARCHES=400` covers any window. Only a `/search` over a date range still sends one per day. New accounts get [1,000 free requests once](https://ignav.com/pricing), then pay per request.

API providers reuse the same cache, slot scheduler and `Retry-After` backoff, and skip the daily health check so they never spend quota on it. A city with several airports is one request, not one per airport.

## Admin tools

As the admin you can change limits and manage everyone's trackers and digests from the chat.

- **`/limits`** sets how many active trackers and digests people can have (1–20) and how many days ahead they can search (30–330), for everyone or for one person. The defaults are 3 and 180 days. Tap a number or type one. Lowering a limit doesn't pause anything people already have. A digest covers at most 60 days for everyone, you included: it runs every week, and a few long ones at the same hour would get the bot blocked by Google (`DIGEST_MAX_DAYS` in `config.py`).
- **Anyone's trackers and digests**: open a person in `/limits`, or send `/mytracks ID`, to pause, resume, edit or delete theirs. Their limits don't apply to you, and they get a message when you change something.
- **Shortcuts** take the ID shown in `/users`: `/limits ID active 5 days 90`, `/limits everyone days 120`, `/limits ID reset`.

## Shortcuts

Every command walks you through its options with buttons, or takes them in one line:

```text
/search ATH LON 2026-09-01..2026-09-15 direct
/track ATH LON 2026-09-01 150 direct
/explore ATH europe 30 100 10 direct # origin, region, days ahead, budget (0 = any), results
/explore ATH europe 2026-09-01..2026-09-15 # or dates instead of days ahead
/digest ATH europe 30 80 Sunday@15:00 10 direct
```

## How it works

Each search is one request to Google Flights for one route and one day, so a single `/explore` can send hundreds. The bot runs 5 at a time, which comes to about 430 searches a minute without being rate-limited (measured with `tools/benchmark.py`). Long searches run in the background with a progress bar and a Stop button, so the bot keeps answering meanwhile. Repeated searches come from a cache (see [Caching](#caching)). If Google rate-limits the bot, every request pauses for a minute instead of retrying straight away, and the pause doubles (up to 15 minutes) while the blocks continue.

Trackers and digests are scheduled jobs that are reloaded from SQLite on startup.

| Path | Contents |
| --- | --- |
| `bot/handlers/` | One module per command. The wizards share steps from `bot/wizard.py`. |
| `bot/formatting.py` | Message text. |
| `daemon/scheduler.py` | Tracker checks, weekly digests and nightly cleanup. |
| `database/` | SQLite access, models and migrations. |
| `providers/` | Google Flights scraper, optional flight API providers, result cache and request scheduler. |
| `services/` | Deal ranking, airport data, airport name search and progress estimates. |

## Caching

Results are kept for 15 minutes and shared between users, so when two people search the same route and day, or an `/explore` overlaps a tracker, Google is asked once. Prices on Google Flights change a few times a day at most, so a 15-minute-old result is still the price you'd see on the website.

- An identical search that's already running is shared too: the second one waits for the first instead of sending its own request.
- Failed searches aren't cached, and neither are partial ones (e.g. a city where one of its airports couldn't be searched), so the next search tries again.
- A search is only stopped when nobody else is waiting for it, so pressing Stop doesn't cancel someone else's results.
- The cache lives in memory, holds up to 8,000 results (about 100 MB at most) and starts empty after a restart.

## Scheduling

The bot sends 5 requests at a time, and when several jobs compete for them, [`providers/slots.py`](providers/slots.py) uses a **hybrid of shortest-remaining-time-first and round-robin**:

- `/search` and `/explore` go before digests and tracker checks.
- 4 of every 5 slots go to the job with the fewest searches left; the 5th rotates through the rest, so no job stalls.
- A search shared by two jobs runs at the more urgent job's pace (priority inheritance).

In simulations this cut the average wait by about a third against first come, first served. Progress bars follow the same schedule, so their countdowns account for the other jobs.

## Development

```bash
pip install -r requirements-dev.txt
pytest                      # drives the real bot through a fake Telegram API, no token or network needed
pytest -m live              # also runs real Google Flights searches
ruff check .
python -m tools.benchmark   # searches per minute, request times and memory against Google Flights
```

## Limitations

- Google Flights has no public API. If Google changes its page format, searches come back empty until the parser is updated. To catch that early, the bot searches a busy route (and a second if needed) every day at 09:00 (retrying hourly, up to 3 times, if Google can't be reached) and messages the admin if it can't read the results, and once more when it can again. After a restart while it's broken, it checks again within 5 minutes, so you know right away if a fix worked.
- Google limits how fast you can search, so trackers check every 6 hours at most.
- One-way flights only.
- FareBot isn't affiliated with Google. Use it for personal projects.

## License

[MIT](LICENSE)
