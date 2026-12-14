# sunshinezone: Hourly Price Battery Sync

sunshinezone sends hourly electricity prices to a Tesla Powerwall as the site's rate plan. The Powerwall then plans its discharge and its solar export against the real price of each hour. The first price sources cover ComEd Hourly Pricing in northern Illinois. The service runs as one small container and has no Python dependencies outside the standard library.

## What the service does

Every hour, the service builds a rate plan with one time-of-use period per clock hour and sends the plan to Tesla through the Fleet API. The service skips the send when the plan matches the last plan sent.

The plan always covers the next 24 hours. The hours still ahead today carry today's day-ahead prices. The hours already past carry tomorrow's prices once the market publishes them, and today's prices until then. Each hourly push moves the window forward one hour, so the Powerwall sees tomorrow morning's prices on the evening before.

Each hour gets a buy price and a sell price:

- **Buy price:** the hourly supply price plus `supply_adjustment_cents` and `retail_adder_cents`. Together, the two values hold the per-kWh charges your bill adds on top of supply.
- **Sell price:** the credit for exported energy, set by `sell_mode`. The sell price never exceeds the buy price, because Tesla requires buy to be at least sell.

Tesla rounds a negative price up to zero, and the service does the same before the send.

## What the service changes on the Powerwall

The service sends the rate plan. With `reserve.enabled = true`, the service also sets the backup reserve, as described under "Set the backup reserve from the weather". Grid charging, the operation mode, and storm mode stay as you set them in the Tesla app. A Powerwall with grid charging turned off still charges from solar only.

## Price sources

| Source | Data | Key |
| --- | --- | --- |
| `pjm` | Day-ahead hourly locational marginal prices (LMPs) for one PJM pricing node, from the PJM Data Miner 2 API. The default node is the ComEd zone. | `PJM_API_KEY`, free with a PJM account |
| `comed` | The day-ahead series that the ComEd Hourly Pricing website loads for its day-ahead page. ComEd publishes the next day's prices at about 4:30 p.m. Central. | None |

The `comed` feed is not part of the ComEd documented API, whose terms allow access only by the documented means. Use `pjm` for an installation you share.

Both sources follow the PJM market day, which runs on Eastern time. In the Central zone, the hour from 11 p.m. to midnight arrives with the next day's prices. Until a source publishes an hour, the plan leaves the hour out, and the period of the hour before covers the gap. Each sync fetches an incomplete day again and adds the hour once the source publishes the hour.

To use `pjm`, get a key for the Data Miner 2 API:

1. Create an account in PJM Account Manager at https://accountmanager.pjm.com. Without a PJM member company, choose `PJM Public` as the only tool.
2. Email PJM to request Data Miner 2 API access for the account. The PJM Data Miner 2 API guide gives the address and the statement to include.
3. After PJM grants access, sign in to PJM Account Manager, open the `My Tools` menu, and select `Data Miner 2`. The link signs you in to the API portal.
4. On the portal, open `Profile` and copy the primary key of the Data Miner 2 subscription.

The bootstrap script asks for the primary key and saves the key in `.env` as `PJM_API_KEY`.

ComEd bills Hourly Pricing customers on real-time prices, and both sources give day-ahead prices. Day-ahead prices are the forecast that the market publishes the day before. The hourly price is the supply portion of the bill only. Capacity, delivery, and the other charges on the bill are not in the hourly price.

The plan shows the best hours to buy and to sell, not the exact amount on the bill. The billed supply price runs a few percent above the PJM price for the ComEd zone. The gap applies to the kWh you buy and to the kWh you export. ComEd's own hourly prices come closer to the bill. The gap stays close to a fixed percentage, so every hour moves by about the same share. The order of the hours from cheapest to most expensive stays the same.

## Set up

You need a host that runs Docker and a domain that points at a web server with a certificate from a public certificate authority (CA). Setup has six steps. The scripts and the `setup` command do steps 2, 4, and 6. Steps 1, 3, and 5 need the Tesla app portal, your web server, and your bill.

### 1. Create the Tesla Fleet API app

Sign in to the Tesla app portal at `https://developer.tesla.com` with your Tesla account and create an application with these values:

| Field | Value |
| --- | --- |
| Name | Any name. The Tesla sign-in page shows this name. |
| Allowed origin | `https://<your domain>` |
| Redirect URI | `https://<your domain>/callback` |
| Scopes | `energy_device_data` and `energy_cmds`, the two energy product scopes |

The portal checks the domain when you save the app. The portal rejects a domain without a valid certificate, and a domain that contains the word "tesla".

Add a payment method in the billing settings of the app. Tesla disables an app that has no payment method or that passes its billing limit. Tesla bills the energy calls by usage and gives each account a monthly discount. An hourly sync sends at most 24 plans a day. Check the current prices on the portal and set a billing limit.

Copy the client ID and the client secret for step 2.

### 2. Run the bootstrap script

Run these commands on the Docker host:

```bash
git clone https://github.com/danetrata/sunshinezone.git
cd sunshinezone
scripts/bootstrap.sh
```

The script asks for the client ID, the client secret, a PJM key, and your domain. Leave the PJM key empty to read prices from the ComEd feed. The script then does this work:

- writes the secrets to `.env` with mode 600
- writes `config.toml` with your domain, the redirect URI, and the price source
- creates a P-256 key pair in `keys/`, with the private key at mode 600
- builds the image and makes uid 65532, which runs the container, the owner of the `data` folder
- prints the values for the Tesla app and a Caddy site block for step 3

The script skips each piece of work that is already done and never overwrites a file. After a fix, run the script again. To answer the prompts in advance, set `SUNSHINEZONE_DOMAIN`, `TESLA_CLIENT_ID`, `TESLA_CLIENT_SECRET`, or `PJM_API_KEY` in the environment.

Keep a backup of `keys/private-key.pem`. The service never reads the private key, but Tesla reads the public key when you register the domain in step 4.

### 3. Serve the public key

The Fleet API reads the public key from `https://<your domain>/.well-known/appspecific/com.tesla.3p.public-key.pem`.

For Caddy, add the site block from step 2 and reload Caddy. To print the block again, run this command:

```bash
scripts/caddy-snippet.sh <your domain> keys/public-key.pem
```

The block serves the key and a short page at `/callback`, and the block refuses every other path. Any other web server can serve the contents of `keys/public-key.pem` at the key address. Never put `keys/private-key.pem` on the web server.

### 4. Run the setup command

```bash
docker compose run --rm sunshinezone setup
```

The command works through six steps and stops at the first problem:

1. Checks the config and the secrets.
2. Fetches the public key from your domain and checks that the key uses the P-256 curve.
3. Registers the domain with the Fleet API region.
4. Prints a Tesla sign-in link. Open the link, sign in, and approve the scopes.
5. Lists the energy sites on the account and picks the site.
6. Saves the current rate plan to `data/backups/`, then prints a new plan without a send.

At step 4, the browser opens your `/callback` page after the sign-in. Copy the full address from the address bar and paste the address at the prompt. At step 5, set `tesla.energy_site_id` in `config.toml` when the account has more than one site.

After a fix, run the command again. The command skips the registration and the sign-in when both are done. Pass `--login` to sign in again, or `--register` to register again.

### 5. Set the per-kWh charges from your bill

The hourly price covers supply only. The bill adds per-kWh charges to each kWh you buy, and can add a credit to each kWh you export. One supply charge changes every month and applies to both. Put the three numbers in `config.toml`, in cents:

```toml
[prices]
retail_adder_cents = 0.0       # the sum of the per-kWh rates on the bill
sell_adder_cents = 0.0         # the flat credit for each exported kWh
supply_adjustment_cents = 0.0  # the monthly adjustment on each kWh bought and exported
```

Without the adders, the buy price equals the sell price in every hour. The Powerwall then has no reason to power the home from solar before the Powerwall exports.

A ComEd Hourly Pricing bill prints each rate in dollars per kWh, so a rate of 0.01075 is 1.075 cents. Sort the charge lines into six groups:

| Group | Bill lines | What to do |
| --- | --- | --- |
| Per-kWh charges | `Transmission Services Charge`, `Misc Procurement Components Chg`, `Distribution Facility Charge`, `IL Electricity Distribution Charge`, and each rider billed as kWh times a rate, such as `Energy Efficiency Programs`. The `Carbon-Free Energy Resource Adj` rate is negative. | Add the rates and convert the sum to cents for `retail_adder_cents`. |
| Per-kWh taxes | `State Tax` and `Municipal Tax`. The bill prints only the dollar amount of each tax. | Divide each tax by the kWh delivered and add the results to `retail_adder_cents`. Leave the taxes out of `sell_adder_cents`, because the taxes apply to the kWh you buy. |
| Hourly supply | `Electricity Supply Charge` | Leave this line out, because the service fetches the hourly price. |
| Monthly supply adjustment | `Purchased Electricity Adjustment`. The bill prints only the dollar amount, and the amount can be negative. | Divide the amount by the kWh delivered and convert the result to cents for `supply_adjustment_cents`. |
| Export credits | `Net Metering Credit - Hourly Pricing` and `Net Metering Credit - Supply` | The first line pays the hourly price. The rate on the second line, in cents, includes the monthly adjustment. Subtract `supply_adjustment_cents` from that rate to get `sell_adder_cents`. |
| Other charges | `Customer Charge`, `Standard Metering Charge`, `Capacity Charge` (billed per kW), and `Franchise Cost` (a percentage of other charges) | Leave these out, because the hour of use does not change them. |

On each per-kWh line, the kWh times the rate equals the dollar amount, so you can check each rate. ComEd changes the rates from time to time. Check the adders again when a bill shows new rates. Update `supply_adjustment_cents` from each new bill.

Take the adders from your own bill, not from another household's bill. The hourly price is the same across the ComEd zone. The state tax is the same across Illinois, at 0.330 cents per kWh for the first 2,000 kWh of a month. The municipal tax and the franchise cost depend on the town, and the delivery rates depend on the rate class, such as single-family or multi-family. A bill from another utility has its own lines and rates.

The service reads `config.toml` when the container starts. After you change the file, run `docker compose restart` so the next sync uses the new values.

### 6. Send the first plan and start the service

```bash
docker compose run --rm sunshinezone plan
docker compose run --rm sunshinezone push
docker compose run --rm sunshinezone tariff
docker compose up -d
docker compose logs -f
```

The `plan` command prints the next 24 hours without a send. The `push` command sends the plan, and `tariff` reads the plan back from Tesla. When `data/backups/` is empty, `push` first saves the plan that Tesla holds. Then `docker compose up -d` starts the hourly sync.

## Set the backup reserve from the weather

The service can set the backup reserve from the Open-Meteo forecast for today and the next seven days. Open-Meteo needs no key. The service sends Open-Meteo the latitude and longitude rounded to two decimals, about 1 km.

The service reads cloud cover and rain over the daylight hours only, so night cloud and night rain do not count. For each day, the service also compares the forecast solar with the solar of a clear sky at the same hours. The sun percent is that comparison. A cloudless day reads about 100%.

The service sorts each day into one of three outlooks:

- **Overcast or wet:** the sun percent is under 50%, with 70% or more mean daylight cloud cover or 1 mm or more of daylight rain. Snow of 0.5 cm or more also makes a day overcast or wet, because snow covers the panels. A day with missing daylight values also counts as overcast or wet.
- **Clear:** the mean daylight cloud cover is under 30%.
- **Partly cloudy:** every other day. A day under thin high cloud that still gets half the clear-sky solar is partly cloudy.

A run is two or more overcast or wet days in a row. The service holds the run reserve, 100% by default, when one of these conditions is true:

- A run starts today, tomorrow, or the day after.
- Four or more of the next seven days are overcast or wet, in a row or not.

At 100%, the Powerwall stops Self-Powered and Savings use and keeps the charge for an outage. When neither condition is true and today is overcast or wet, the service holds the overcast reserve, 80% by default.

In all other cases the reserve follows today's outlook, with 20% for a clear day and 35% for a partly cloudy day.

With `reserve.panel_watts_per_wm2` set, the service also compares the panels with the forecast at each hourly sync. The service reads the mean solar power of the last full hour from Tesla. The service multiplies the forecast sun for that hour by `panel_watts_per_wm2` to get the expected output.

When the panels make less than `panel_low_pct` of the expected output, the service counts today as overcast or wet, whatever the forecast says. Snow on the panels and an overcast that the forecast missed both cause such a shortfall. The service judges only an hour whose forecast sun reaches `panel_min_wm2`, so dawn and dusk never count. When the Tesla read fails, the forecast alone sets the reserve.

To find `panel_watts_per_wm2`, divide the solar power of a few clear midday hours by the forecast sun of the same hours.

Tesla accepts a reserve from 0% to 80%, or exactly 100%. Tesla cuts any value between to 80%, so the service refuses a configured value between 80 and 100.

The seven-day lookahead keeps charge in the battery before a cloudy run starts, because the panels cannot refill the battery during the run. With grid charging turned off, a higher reserve stops the discharge but adds no charge.

The service raises the reserve at any hourly sync. The service lowers the reserve once a day at most, from `reserve.lower_from_hour` on, so the reserve does not move with each forecast update. Before the first change, the service saves the site settings that Tesla holds into `data/reserve-backups/`. While `reserve.enabled` is true, the service replaces a reserve you set in the Tesla app at the next sync.

After each set, the service reads the reserve back from Tesla. When Tesla still holds another value, the service sends the set once more. After two failed sets, the next sync tries again.

Check the choice without a send:

```bash
docker compose run --rm sunshinezone reserve
```

To turn the reserve on, set `reserve.enabled`, `reserve.latitude`, and `reserve.longitude` in `config.toml`, then restart the container.

## Go back to a saved rate plan

```bash
docker compose stop
docker compose run --rm sunshinezone restore
docker compose run --rm sunshinezone restore /data/backups/<file>.json
```

The first `restore` lists the saved plans, and the second `restore` sends the named plan to Tesla. Stop the container first, because the hourly sync replaces the plan at its next run. Run `docker compose start` to resume the hourly sync.

## Remove the app's access

Remove the app from the list of third-party apps in your Tesla account, then delete `data/tokens.json`. Without the tokens, the service can make no call for your account.

## How sunshinezone reaches the Powerwall

sunshinezone never connects to the Powerwall or to the Gateway on your network. The service calls the Tesla Fleet API, and Tesla's cloud sends the rate plan to the Powerwall. A plan change in the Tesla app takes the same path.

- **Registration:** the `register` step gets a token for the app with the OAuth client credentials grant. The step then calls `POST /api/1/partner_accounts` with your domain, and Tesla reads the public key from the domain.
- **Sign-in:** the `login` step uses the OAuth authorization code flow. The redirect carries a one-time code, and the service trades the code for an access token and a refresh token.
- **Renewal:** the `offline_access` scope grants the refresh token. The service renews the access token with the refresh token, so no second sign-in is needed.
- **Calls:** the sync calls `GET /api/1/products` to find the site and `POST /api/1/energy_sites/<id>/time_of_use_settings` to send the plan. The `tariff` and `backup` commands call `GET /api/1/energy_sites/<id>/tariff_rate`.

Energy site calls need no Vehicle Command Protocol signature, so the service never signs a call with the private key. When Tesla's cloud or your internet connection is down, the Powerwall keeps the last plan that Tesla sent.

## Configure

The bootstrap script writes `config.toml` and `.env` from the two example files. The table lists every key in `config.toml`.

| Key | Purpose | Options |
| --- | --- | --- |
| `timezone` | The local zone of the plan's clock hours | An IANA zone name. Default `America/Chicago`. |
| `prices.source` | Where the day-ahead prices come from | `pjm` (default) or `comed` |
| `prices.pjm_pnode_id` | The PJM pricing node | Default `33092371`, the ComEd zone |
| `prices.retail_adder_cents` | Per-kWh charges on top of supply, in cents | A number. Default `0.0`. |
| `prices.sell_mode` | The credit for exported solar | `supply` (default) credits the supply price plus `sell_adder_cents`, `retail` credits the buy price, and `zero` credits nothing |
| `prices.sell_adder_cents` | Per-kWh export credit on top of the hourly price, in cents, used with `sell_mode = "supply"` | A number. Default `0.0`. |
| `prices.supply_adjustment_cents` | Monthly supply adjustment on each kWh bought and exported, in cents | A number, negative in some months. Default `0.0`. |
| `tesla.region` | The Fleet API region | `na` (default), `eu`, or `cn` |
| `tesla.domain` | The domain that serves the public key | A host name |
| `tesla.redirect_uri` | The redirect URI on the Tesla app | A URL |
| `tesla.energy_site_id` | The site that receives the plan | Needed only when the account has more than one energy site |
| `schedule.run_minute` | The minute past each hour when the sync runs | Default `2` |
| `schedule.retry_minutes` | The wait after a failure and while tomorrow's prices are due | Default `15` |
| `reserve.enabled` | Whether the service sets the backup reserve from the weather | `true` or `false` (default) |
| `reserve.latitude`, `reserve.longitude` | The site location for the forecast | Numbers in degrees. Needed when `enabled` is true. |
| `reserve.clear_percent`, `reserve.partly_percent`, `reserve.dark_percent` | The reserve for each outlook | Defaults `20`, `35`, and `80`. Each value is at least the one before. |
| `reserve.streak_percent` | The reserve for a run of overcast or wet days | Default `100`. At least `dark_percent`. Each percent is 0 to 80, or 100. |
| `reserve.clear_below_cloud_pct`, `reserve.dark_from_cloud_pct` | The daylight cloud cover limits of the outlooks | Defaults `30` and `70` |
| `reserve.dark_below_sun_pct` | The sun percent under which a cloudy or rainy day is overcast or wet | Default `50` |
| `reserve.rain_mm`, `reserve.snow_cm` | The daylight rain and the daily snow that make a day wet | Defaults `1.0` and `0.5` |
| `reserve.horizon_days` | The days after today that the lookahead reads | `7` (default) to `15` |
| `reserve.streak_days`, `reserve.lead_days` | A run of this many overcast or wet days, starting within `lead_days` of today, selects `streak_percent` | Defaults `2` and `2` |
| `reserve.week_dark_days` | The count of overcast or wet days in the horizon that selects `streak_percent` | Default `4` |
| `reserve.panel_watts_per_wm2` | The panel output per W/m2 of forecast sun, which turns on the panel check | Default `0`, which turns the check off |
| `reserve.panel_min_wm2` | The least forecast sun of an hour that the panel check judges | Default `100` |
| `reserve.panel_low_pct` | The percent of the expected output under which the panels count today as overcast or wet | Default `25`. The value is above 0 and below 100. |
| `status.publish_battery` | Whether each hourly sync writes the battery, price and forecast files to `data/public` for a web page | `true` or `false` (default) |
| `reserve.lower_from_hour` | The local hour from which the service can lower the reserve | Default `6` |
| `conditions.station` | The airport whose reports give the current conditions on the web page, which turns on `conditions.json` | An ICAO code such as `"KMDW"`. Unset by default. |
| `conditions.nearby` | The airports for the nearby observations, each with the name the page shows | Pairs such as `[["KMKE", "Milwaukee"]]`. Empty by default. |
| `graphs.publish` | Whether the hourly sync writes yesterday's 5-minute energy graphs to `data/public/graphs.json` | `true` or `false` (default) |

The environment holds the secrets: `TESLA_CLIENT_ID`, `TESLA_CLIENT_SECRET`, and `PJM_API_KEY`. Each secret can also come from a file named in `<NAME>_FILE`, which suits Docker secrets.

## Commands

| Command | What the command does |
| --- | --- |
| `prices [--source pjm\|comed] [--tomorrow]` | Prints one day of day-ahead prices |
| `compare [--tomorrow]` | Prints the ComEd and PJM day-ahead prices side by side |
| `plan [--json]` | Builds the rate plan and prints the plan without a send |
| `push [--force]` | Builds the rate plan and sends the plan once. `--force` sends an unchanged plan. |
| `run` | Syncs every hour until stopped. The container runs this command by default. |
| `login` | Signs in to Tesla and saves the tokens |
| `register` | Registers the app domain with the Fleet API region |
| `sites` | Lists the energy sites on the Tesla account |
| `tariff` | Prints the rate plan that Tesla holds for the site |
| `setup [--login] [--register]` | Runs the setup checks, the registration, and the sign-in, then saves the current plan and prints a new plan |
| `check-domain [--key FILE]` | Checks that `tesla.domain` serves a P-256 public key, and that the key matches `FILE` when given |
| `backup` | Saves the rate plan that Tesla holds into `data/backups/` |
| `restore [FILE]` | Sends a saved rate plan back to Tesla, or lists the saved plans when `FILE` is left out |
| `battery [--publish]` | Prints the Powerwall charge and reserve. `--publish` also writes `data/public/battery.json`. |
| `conditions` | Prints the conditions file that the hourly sync writes for the web page |
| `graphs [--day YYYY-MM-DD]` | Prints the graphs file for one day, yesterday by default, and writes nothing |
| `reserve [--push]` | Prints the outlook for each day and the reserve the service chooses. `--push` sends the reserve to Tesla. |

## Files the service keeps

The service writes these files to the data folder:

- **`tokens.json`:** the Tesla access and refresh tokens, with mode 0600. Tesla refresh tokens are single use, so the service saves each new token before the service uses the new token.
- **`state.json`:** the cached day-ahead prices for the last three days, a digest of the last plan sent, and the registered domain.
- **`backups/`:** the rate plans saved by `setup`, `backup`, and the first `push`, one JSON file each.
- **`public/`:** the files for a web page, written when `status.publish_battery` is true. The folder holds no tokens, so a web server can mount the folder read-only.
  - `battery.json` holds the charge, the reserve, the battery power, the grid power, and the reading time.
  - `prices.json` holds the buy and sell price in cents per kWh for each hour from now until the published prices end.
  - `forecast.json` holds each day's kind, daylight cloud, solar percent, rain, snow, and high and low in °F, with the reserve and its reason.
  - `conditions.json` holds the latest airport report, the nearby airport reports, the next four National Weather Service forecast periods, and the sunrise, sunset, and moon phases. The service writes the file when `status.publish_battery` is true and `conditions.station`, `reserve.latitude`, and `reserve.longitude` are set. The service leaves out a part whose source fails that hour.
  - `graphs.json` holds yesterday's energy flows in kW at 5-minute steps and the charge level at 15-minute steps. The file also holds the day totals in kWh and the hourly buy and sell prices. The service writes the file once a day after 01:00 when `graphs.publish` is true. While a file named `graphs.off` exists in the data folder, the service writes no graphs and removes `graphs.json`.
- **`reserve-backups/`:** the site settings that Tesla held before the first reserve change.

Delete `tokens.json` and run `login` again to switch Tesla accounts.

## Develop

```bash
pipenv install --dev
pipenv run pytest
```

The tests in `tests/` use saved samples of the ComEd day-ahead feed and of an Open-Meteo forecast.

## Add a price source

A price source is a class with a `name` attribute and a `fetch_day(day)` method. The method returns `PricePoint` objects for the hours of the local day, or `None` before the source publishes that day. The service maps the points onto clock hours and handles the daylight saving time changes. Register the source in `make_source` in `service.py`.

## License

MIT. See `LICENSE`.
