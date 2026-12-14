# Korvus Crypto Compass

A crypto setups board at `/crypto`, built like the stock Compass. It ranks the
100 largest coins (stablecoins and wrapped or staked copies left out) on six
fixed checks and keeps a measured report card of how its ranking did afterwards.
It is research, not investment advice, and the page says so.

## The score (0 to 100)

| Check | Weight | What it looks at |
|---|---|---|
| Trend | 25 | Price vs its 20, 50 and 200-day averages, 50-day slope, place in the 1-year range |
| Momentum | 20 | 7, 30 and 90-day returns. Moves that are too fast are marked down |
| Strength vs Bitcoin | 15 | 30 and 90-day return compared with Bitcoin |
| Liquidity | 15 | 24h dollar volume, market cap, volume vs market cap |
| Risk | 10 | 30-day volatility and distance from the 1-year high (calmer scores higher) |
| Positioning | 15 | Hyperliquid perp funding and 24h open interest change |

Tiers: Top rated 75+, Strong 62+, Solid 50+, Mixed 38+, Weak below. A coin
with less than half the checks filled stays "Building". Setup read: Strong
setup needs 62+ and price above its 200-day average. While Bitcoin is under its
own 200-day average, only Top rated coins keep a Strong setup read.

## Report card

At the first pass after midnight UTC the board saves its ranking and prices
(`snaps` table). After 7 and 30 days it compares those prices with the later
saved day and shows the average return of Strong setups, the top 10 by score,
Weak setups, Bitcoin and every coin. Fees and slippage are not included.

## Data (all free, no AI calls)

- CoinGecko public API: markets every 10 minutes, one year of daily prices per
  coin refreshed once a day at a slow pace. An optional free demo key raises
  the rate limit: set `CG_DEMO_KEY` in `.env`.
- Hyperliquid public info API: funding and open interest.
- alternative.me: Crypto Fear & Greed index.
- Korvus news (`korvus.db`): headlines that name a coin, shown in the detail
  drawer only, not scored.

The crawler runs as a thread inside `korvus-compass.service`, so there is no
new service. Data lives in `korvus_crypto.db` (ignored by git).

## Crypto news desk

The news engine now reads five crypto feeds (CoinDesk, Cointelegraph, Decrypt,
The Block, Bitcoin Magazine) and tags crypto stories BTC, ETH, SOL or XRP.
Before, crypto stories had no market words, so the rule read marked them noise
and they never reached the feed.

- The **Crypto** chip on the News feed (next to SEC, Asia, London) shows only
  crypto stories, and each one carries a Crypto badge in the All view too.
- Crypto stories go to the model with a `DESK: crypto` line, so the read covers
  the coin move and any spillover into NQ. No buy or sell calls.
- Promos and price-prediction bait (presales, 100x, airdrops, "best crypto to
  buy") are marked noise without a model call.
- Crypto has its own daily model budget, `KORVUS_CRYPTO_LLM_CAP` (default 30),
  so a busy crypto day can't use up the index desk's calls. Big crypto stories
  (high-impact words) skip that cap.
- The coin drawer on `/crypto` shows Korvus stories tagged with that coin, and
  hides anything marked noise.

## Settings (`.env`, all optional)

- `CRYPTO_ENABLED=0` turns the crawler off.
- `CRYPTO_FREE=1` opens the board to every signed-in member. Default: Operator
  members and the owner only, like the Compass.
- `CRYPTO_UNIVERSE=100` how many coins (20 to 250).
- `CG_DEMO_KEY=` free CoinGecko demo key.
- `KORVUS_CRYPTO_LLM_CAP=30` daily model calls for crypto news (news engine).

## Deploy

```
cd /home/ubuntu/korvus-engine
git pull
source venv/bin/activate
python korvus_crypto.py --once --limit 5     # one live pass, 5 coins of history, prints the board
sudo systemctl restart korvus-engine korvus-compass korvus-server
```

The first full fill of daily history takes about 12 minutes keyless (about 4
with a demo key). Scores appear as coins fill in.

Tests: `python tests/test_crypto.py` and `python tests/test_crypto_news.py`
