# Architecture

This page explains how the integration sensors and statistics are generated from the Ecotricity APIs and websites. For the details of each API endpoints, see [api.md](api.md).

## Components

```mermaid
flowchart TB

    subgraph Ecotricity
        OB["Onboarding site<br/>(public)"]
        PT["Customer portal<br/>(login)"]
    end

    subgraph api["ecotricity_nz/api/ (no Home Assistant imports)"]
        AT["attestation.py<br/>token manager"]
        OC["OnboardingClient"]
        PC["PortalClient"]
        TF["timeframes.py<br/>chart reader"]
        PA["parsers.py<br/>models.py"]
    end

    subgraph ha["Home Assistant integration"]
        CF["config_flow.py"]
        PCO["PricingCoordinator<br/>weekly fetch, local daily"]
        PS[("store.py<br/>saved pricing")]
        CCO["ConsumptionCoordinator<br/>daily, rechecks until new data"]
        TA["tariff.py"]
        CO["costs.py<br/>hourly costs"]
        ST["statistics.py"]
        SE["sensor.py"]
        IM["image.py<br/>TOU chart"]
        DG["diagnostics.py"]
        SV["services.py<br/>refresh action"]
        WS["websocket_api.py<br/>bill layout"]
        CA["card.py<br/>serves the card"]
    end

    CARD["Bill card<br/>(frontend/, in the browser)"]

    REC[("Recorder<br/>long-term statistics")]
    EN["Energy dashboard"]

    OB -- "ICP, plans" --> OC
    OB -- "chart PNGs" --> OC
    AT --- OC
    PT -- "half-hourly readings" --> PC
    OC --> PA
    PC --> PA
    OC --> TF

    CF --> OC
    CF --> PC
    OC --> PCO
    PCO <--> PS
    TF --> PCO
    TA --> PCO
    PC -- "half-hourly readings" --> CCO
    CCO --> ST --> REC --> EN
    PCO -- "a past day's prices" --> CCO
    CO --> CCO
    PCO --> SE
    PCO --> IM
    OB -. "chart PNG, fetched by HA" .-> IM
    CCO --> SE
    SE -- "current price" --> EN
    PCO --> DG
    CCO --> DG
    SV -. "refresh now" .-> PCO
    SV -. "refresh now" .-> CCO
    PCO -- "plan, ICP" --> WS
    WS -- "lines, statistic IDs" --> CARD
    REC -- "each statistic's change" --> CARD
    CA -. "serves" .-> CARD
```

The `custom_components/ecotricity_nz/api/` package is a small client library. It knows nothing about Home Assistant, which keeps it testable on its own and lets it move to PyPI later, as the Home Assistant guidelines prefer.

Everything above it follows the standard integration pattern: a config entry, two `DataUpdateCoordinator`s held in `entry.runtime_data`, and a sensor platform reading from them. The `ecotricity_nz.refresh` action, registered in `async_setup` so it exists even when no entry is loaded, makes both coordinators of an entry fetch straight away, whatever their schedule, and raises `HomeAssistantError` if either fetch fails.

## Setting up an entry

The config flow asks for the ICP number and, optionally, a portal login.

It checks the ICP straight away by fetching its details and plans, and checks the login by signing in. Then it asks which plan the ICP is on, listing the plans by their website names. Neither Ecotricity site reliably says which plan a customer is on, so this is always the user's choice, and it can be changed later in the options.

When the entry loads:

1. The pricing coordinator does its first refresh. It loads the saved pricing (see below) and works out today from it, with no requests, so a restart works without an internet connection. A fetch that's due is left for after startup (`async_fetch_deferred`), since downloading every chart can take a while. Only without saved pricing for the chosen plan (a new entry, or another plan chosen in the options) does setup fetch straight away. If that fetch fails, setup is retried later (`ConfigEntryNotReady`). Home Assistant retries setup within minutes and ignores `retry_after`, so the failures are saved in `.storage/ecotricity_nz.<entry_id>.backoff`, with the ICP and plan they were for, and each retry for that ICP and plan fails without a request until the usual backoff has passed. That keeps the attestation failures counting towards their repair issue too. A plan chosen since then hasn't failed yet, so it's fetched straight away, and the file is deleted once a fetch works or setup no longer needs one.
2. The sensors are created.
3. Once Home Assistant has started (`async_at_started`, straight away when an entry is added or reloaded later), one background task runs any fetch left for later, then, if there's a portal login, the consumption coordinator's first refresh. A first run can backfill years of history, so neither holds up setup or startup, and pricing goes first so the import prices usage with what it fetched.

## Pricing

```mermaid
flowchart TD
    A["Fetch ICP details"] --> B["Fetch plans for the ICP"]
    B --> F{"Chosen plan still listed?"}
    F -- yes --> Q["Use the chosen plan"]
    F -- no --> S["Use the site's default plan;<br/>repair issue asks for a new choice"]
    Q & S --> P["Network rates of the ICP's<br/>price category (billed_plan)"]
    P --> G["Today's rates<br/>(tariff.py)"]
    G --> H{"More than one possible price<br/>in a direction?"}
    H -- no --> I["Same price all day"]
    H -- yes --> J["Weekday and weekend chart legends<br/>for the season, saved at the last fetch"]
    J -- "no chart, and Ecotricity and the network<br/>each have one rate in that direction" --> I
    J --> K["Explain each window's price as one supplier<br/>and one network rate"]
    K -- explained --> L["48 half-hour prices<br/>per day type"]
    K -- "not explained, one rate each,<br/>and no sign of the price varying" --> I
    K -- "not explained" --> M["Current price unavailable;<br/>repair issue after 3 fetches"]
    L --> N["Periods: Ecotricity's, the network's,<br/>or both when they don't line up"]
```

The pricing coordinator keeps fetching separate from working out prices. A fetch downloads the ICP details, plans (with their seasons and rates), plan names, and the chart readings for every published season. Seasons that have ended are only downloaded until they've been read once, to price past usage for the cost statistics (see [Costs](#costs)). `store.py` saves all of it to `.storage/ecotricity_nz.<entry_id>.pricing`. Each day's prices and windows are worked out from that saved copy with no requests: rates and seasons carry their own dates, and `DaySlots` covers weekdays and weekends. So once a season's pricing has been fetched, everything keeps working through restarts and without an internet connection, into the next season too if Ecotricity had published it.

The coordinator has one timer for the time of day, at every half-hour (`async_start_half_hour_updates`). It updates the half-hourly sensors, such as the current price and period, which register with `async_add_half_hour_listener`. At NZ midnight it works out the new day from the saved pricing first and updates every entity instead, so no sensor shows yesterday's pricing. Neither is a coordinator refresh, and neither fetches. Separately, it checks once a day (`PRICING_CHECK_INTERVAL`), counted from when the entry loaded, so installs don't all fetch at midnight on the 1st. A check only fetches when `_fetch_reason` gives a reason:

- Nothing is saved yet, or the refresh action asked for it.
- A different plan was chosen in the options, since only the chosen plan's charts are downloaded. A new plan's charts are all downloaded in the same fetch, one after another with no delay between them, up to two per season (16 requests at most so far).
- A week has passed since the last fetch, to pick up rate changes and newly published seasons.
- Once a day at most: on the 1st of the month (seasons start on the 1st), on the last day of a season, while no published season covers today or tomorrow, while today's time-of-use windows can't be worked out, and, up to three times after the fetch that found it (`PRICING_MISSING_CHART_RETRIES`), while a side's one network rate is taken to apply all day, today or in a later season, because its charts are missing or don't match its rates (`PricingData.missing_charts`). The count is saved in the snapshot (`PricingSnapshot.missing_chart_fetches`), so a restart doesn't reset it. It starts again once the charts match, and when a fetch finds a gap the last one didn't (`PricingSnapshot.chart_gaps`), such as a later season's missing chart that now prices today. A gap is its side and season (`PlanSlots.gaps`), not why the chart can't be used, so a chart that goes from missing to not matching its rates carries on counting.

A reason stays true until a fetch succeeds. After a failure, the check interval backs off: 1 hour, then 2, 4 and 8 hours, staying at 8 hours (`PRICING_RETRY_INTERVAL` to `PRICING_RETRY_MAX_INTERVAL`). A short outage is recovered from at the first retry, an hour later, but a long one, or a broken attestation check, costs only a few requests a day. Once a fetch works, or a check finds nothing due, it goes back to daily. While the saved copy is in use, a failed fetch is logged once and doesn't make anything unavailable. The **Last pricing update** sensor shows when pricing was last fetched.

Nothing here is specific to one network. Network codes, price categories, plan codes, charge buckets, seasons and time-of-use windows all come from the services for the ICP being set up. Test fixtures keep real network codes and price categories, which are public, but always use synthetic ICPs and exclude customer-specific details.

`api/timeframes.py` reads each chart's legend: every window and its exact price (see [api.md](api.md#timeframe-charts-time-of-use-hours)). `tariff.py` then explains each price as one of Ecotricity's rates plus one of the network's, plus anytime rates and levies (`explain`), following the rules in [api.md](api.md#how-prices-are-made-up). A price no combination explains rejects the chart rather than being guessed. Each half-hour (`Slot`) keeps its exact price, the two rates' buckets, and the parts it was built from (supplier charge, network charge and levies), so the price sensors can show a breakdown that matches the plan.

Each side (import and export) then gets its periods (`plan_alignment`, across today's season and every later one with readable charts):

- If the price only depends on Ecotricity's period, that's the period. Where Ecotricity has one rate all day and the price depends on the network's period (the battery plans' import), the network's.
- Otherwise the side is split. The period sensor shows the overall period, the one whose own price is nearest the half-hour's price (`price_side`), and a supplier and a network period sensor show each one's own periods.

The plan's periods are worked out over every season, not only today's, so sensors don't come and go with the seasons. Upcoming seasons count once their charts are read. A season that has ended keeps its periods from its rates (its charts, if they were downloaded, are only used for costs) for as long as the plan still lists it, so a winter-only peak's price sensor isn't removed in October. Each plan is published with the network rates of the price category it needs, which may not be the ICP's (a low-user plan listed for a standard-user ICP, say), and the network bills the ICP's registered category. So the coordinator prices the plan with that category's network rates, from another plan in the list that has them (`billed_plan`), keeping the plan's own as `chart_network_rates`. Its charts are explained with those, as they're drawn with them, and each half-hour's network parts are then swapped for the billed rates of the same bucket (`rebill`). Everything else, daily charges and cost statistics included, uses the billed rates. A repair issue says when the plan is for another category (see [api.md](api.md#network-price-categories)). Plans list export rates whatever the ICP's registers, so for an ICP with no export (`EG`) register the coordinator prices the plan without its per-kWh export rates (`without_export`): it has no export periods or sensors, and its export charts are never checked. Whenever a refresh turns up a period that has no price sensor yet (because a new season added a shoulder rate, or a different plan was chosen in the options), or a side becomes split, the sensor platform adds the sensors. When the plan no longer has a period, or a side lines up again, they're removed from the entity registry, so only the plan's own prices and periods are listed. Until every season's charts can be read, nothing is removed, and the price and split period sensors already in the registry (from before a restart, say) are still provided. The period sensors' options follow the same periods.

The current price, current period and next period change sensors (each for import and export) are updated by the coordinator's half-hour timer, so they change when the window does rather than at the next poll. The next period change is the next change of period or price, so it also catches a price change within one period on a split side, and looks no further than the next season change, because a new season can bring new windows.

The time-of-use chart image entity points Home Assistant at Ecotricity's chart for today's day type and season; Home Assistant downloads and caches it. When no published season covers today, the chart's dates are unknown, so the entity has no image URL rather than a broken one.

## Consumption

```mermaid
sequenceDiagram
    participant C as ConsumptionCoordinator
    participant P as PortalClient
    participant R as Recorder

    Note over P: after each login, open consumptionDetails once<br/>so the portal sets up its analysis state
    C->>P: get indicator (analysis/initData)
    P-->>C: data range, last import time
    C->>R: last imported import/export hour
    R-->>C: hour and running sum (or nothing on first run)
    Note over C: resume = hour after the last one,<br/>or the start of the portal's data,<br/>rounded back to NZ midnight
    loop 31-day chunks, midnight to midnight, up to the end of the data
        C->>P: half-hourly readings (analysis/valueRequest)
        P-->>C: import, export, carbon
        C->>C: sum hours, stopping at a recent gap
        C->>R: add hourly statistics after the last hour
        C->>C: price each half-hour from the saved pricing
        C->>R: add hourly cost statistics after their last hour
        Note over C: pause 2s between chunks
    end
    C-->>C: totals for the last complete day
```

Portal data arrives a day or two late, so recording it as sensor state would put every reading at the wrong time. Instead the readings become external statistics (`ecotricity_nz:<icp>_energy_imported`, `_energy_exported` and `_carbon_savings`), which carry their own timestamps and plug straight into the Energy dashboard.

The last imported hour of each statistic is its checkpoint, and each sync continues from the earliest of them, so a statistic added later catches up on the full history. Only the series the portal says it holds are tracked, so an ICP with no export never forces a full re-read. If the portal lists a series but returns no readings for it, the coordinator remembers how far it has read that series, so it's read in full once per Home Assistant start rather than on every sync. If a series without a statistic does have readings, but only in recent hours still missing a half-hour, it's only remembered as read up to the last seven days, so those hours are read again once the portal fills them in. Requests always start and end at NZ midnight, even when resuming partway through a day, and hours already imported are skipped. Midnight never falls inside a daylight saving change, so every response starts with an hour whose occurrence is known, and no hour is split between two chunks. Each chunk is written as soon as it's fetched, so an interrupted backfill carries on from where it stopped on the next run. Because the checkpoint never moves backwards, the import stops at the first hour that's missing or short of a half-hour, and later hours wait until the portal fills it in. That keeps the running sum complete. A gap more than seven days older than the portal's latest data is treated as settled and imported as it stands, so a reading the portal never supplies can't hold up everything after it.

The portal takes in new meter data once a day. The time appears consistent for an ICP, but isn't published and may differ between ICPs, so each entry learns its own (`schedule.py`). Every `analysis/initData` call gives the portal's `lastImportDate`, and each new value is saved in `.storage/ecotricity_nz.<entry_id>.import_schedule`, keeping those within 30 days of the newest, up to 30 (`CONSUMPTION_SCHEDULE_WINDOW`, `CONSUMPTION_SCHEDULE_SAMPLES`). Their usual time of day is the median of their NZ times (`usual_time`), with the circle of the day cut at the widest gap between them so times either side of midnight stay together; a median rather than an average, so one late day doesn't move it. The next check (`next_check`) is 10 minutes after the usual time (`CONSUMPTION_CHECK_DELAY`), plus an offset of up to 10 minutes picked at random once per entry and saved with the times, so installs that learn the same time don't all ask the portal at once. It's on the day nearest a day after the latest import, so it doesn't move until the portal imports again: once it has passed, the import is late, and the portal is checked every 30 minutes for 4 hours (`CONSUMPTION_LATE_RECHECK_INTERVAL`, `CONSUMPTION_LATE_PERIOD`), then every 3 hours (`CONSUMPTION_RECHECK_INTERVAL`). Each refresh sets `update_interval` to the time until the next check (`check_interval`), so the schedule follows the time of day, not when Home Assistant started, and the refresh action, `retry_after` and the import at startup don't move it. A check that finds nothing new means later checks only call `analysis/initData`, returning the previous summary while the portal's data range is unchanged, and a full import runs as soon as it moves. A full import still runs once a day, in case the portal has filled in an earlier gap. Without a `lastImportDate` to learn from, the coordinator imports every 24 hours from when the entry loads, and every 3 hours after an import that adds no new hours. The diagnostics show the saved times, the usual time, the offset and the next check.

The coordinator always fetches the last complete day, even when it's already imported, to fill the "latest day" sensors.

### Costs

The same readings are priced into hourly cost statistics, one per part of the bill (`costs.py`). For each half-hour, the function `PricingCoordinator.cost_pricer` returns gives the day's half-hours (`DaySlots`, from `season_slots`, the same way today is priced) and daily charges, worked out from the saved pricing with no requests. Every day of a season with the same rates has the same half-hours, so each side's charts are explained once for them rather than once a day. Each half-hour's usage is multiplied by every part of its slot's price: Ecotricity's rate (times the ICP's consumption loss factor for import, as bills charge it, and its generation loss factor for export, assumed to work the same way), the network's rate and each levy for import, and Ecotricity's and the network's rate for export, signed as published. Each daily charge item is split evenly over the hours of its NZ day, which has 23 or 25 hours when daylight saving starts or ends, and goes with the import hours. Each of Ecotricity's and the network's rates is a bill line with its kWh (see below), each levy is a line too, `ecotricity_nz:<icp>_line_import_<levy>` (`_line_import_ea_levy`), with its kWh in `..._energy` like the other lines (it's charged on all the usage, but only the costed hours' usage counts), and each daily charge item `_daily_charge_<item>` (`_daily_charge_metering`), named by the same keys as the price sensors' attributes (`component_key`, `daily_charge_key`). All exclude GST, and together they're the bill before GST. The only totals stored are the two the Energy dashboard needs, with GST: `_total_electricity_cost` (usage, levies, daily charges and GST) and `_total_electricity_compensation` (every export amount with the sign flipped, as the Energy dashboard counts money received as positive and takes it off the cost, and its GST in the hours export carried GST: `export_carries_gst`, every hour before 1 January 2027, and after it only for a GST-registered customer). Nothing else that can be added up from these is stored, such as a side's supplier or network cost, its GST or the net bill: each would be another row every hour for numbers the bill card works out from the lines. Every key the plan's rates can give (`cost_keys`) gets a value in each priced hour, zero where it doesn't apply, so a part charged only in some seasons doesn't fall behind the others as a checkpoint.

Most of those values are zero for much of the day, so every cost statistic but the total cost is sparse (`Series.sparse`): `async_import_hours` writes no row for an hour that adds nothing, unless the next hour adds something or it's the last hour of the import. The recorder works out a change over a range (`statistic_during_period`, which the bill card and the statistic card use) from the first row at or after the hour before the range, so the zero row before each run of non-zero hours is what keeps a range that starts in a gap right, and the last row keeps each statistic's last hour the checkpoint. The total cost stays dense, as its hours are the ones priced (see `bill_days` below).

Only days a published season covers can be priced: rates without dates of their own apply to every day, so the seasons say which days the saved pricing is for. An hour whose day can't be priced is left out, like a missing reading, so a recent one holds the cost statistics back and one over seven days old is skipped. Every cost statistic is its own checkpoint, and each sync carries on from the one furthest behind, so a part that stopped early catches up without the others being written twice. A cost statistic with no hours yet starts at the first day the saved pricing can price its side (`async_earliest_priced_day`, which explains each season's charts in the executor), rather than at the start of the portal's data, when its side has no costs yet (the first run, or after upgrading). A side the saved pricing can't price on any day, such as export whose charts can't be explained, doesn't hold the others back, so each sync doesn't read the whole pricing year again; it starts once a fetch gives pricing that can price it. On a side that already has costs, a new one (a part only a newly chosen plan has, or a renamed levy or daily charge item) starts after the side's latest costed hour instead, so hours already costed with another plan aren't costed again. That hour is saved whenever a side's statistics change (`.storage/ecotricity_nz.<entry_id>.costs`), and none of the plan's statistics carries on from before it, so a plan chosen again doesn't cost the hours another plan costed while it wasn't chosen. A side with statistics but no costed hours (export, when the old plan had no export rates) takes the latest hour costed on any side instead, so the new plan doesn't cost its earlier hours either. Such a statistic gets a row, with nothing added, at that hour, as the recorder works out a range's change from the first row at or after the hour before it. Plans list the whole pricing year's seasons, so to price the year's earlier seasons the pricing coordinator downloads their charts once each and keeps them while the plan lists them. These charts never count as missing or unreadable for today's pricing, so they raise no fetch, retry or repair issue.

Each part of the import and export cost is also split into bill lines, one per rate of Ecotricity's or the network's: `line_<side>_<supplier|network>_<code>` in NZD and `..._energy` in kWh, keyed by `line_key` in `tariff.py` from the rate's bucket. A price part (`PriceComponent`) carries its rate's bucket, so a half-hour's usage goes on the line of the rate that actually charged it, even where Ecotricity's and the network's periods differ, and anytime rates (which aren't in the slot's buckets) get their own line. `cost_keys` lists every line the plan's rates give, from the same function, and like the parts, every line gets a value in each priced hour. Daily charges are already one statistic each, so they're used as their own lines, and each levy is one line with its own kWh.

### Bill card

The bill card is a Lit web component in `frontend/`, bundled by esbuild into `custom_components/ecotricity_nz/frontend/` and served by `card.py` from `/ecotricity_nz/ecotricity-bill-card.js`, which loads it on every dashboard (`add_extra_js_url`). The URL carries a hash of the file, so an update gets a new URL, and browsers revalidate it rather than caching it.

Home Assistant loads extra modules alongside its own app, sometimes before it. The app installs a scoped custom element registry polyfill that replaces `window.customElements`, and anything defined in the native registry before then can't be found ("Custom element not found"). So the bundle's entry (`frontend/src/index.ts`) waits until the app has defined `<home-assistant>`, then imports the card, whose Lit classes esbuild evaluates only then.

```mermaid
sequenceDiagram
    participant D as Energy date picker
    participant C as Bill card
    participant W as ecotricity_nz/bill
    participant R as Recorder
    C->>W: which lines, and their statistics?
    W-->>C: sections, what each line is, statistic IDs, loss factor
    C->>W: ecotricity_nz/bill_days for the range
    W-->>C: days of daily charges imported
    D-->>C: range (subscribed through collection_key)
    loop every statistic
        C->>R: recorder/statistic_during_period (change)
        R-->>C: change over the range
    end
    Note over C: works out each line's quantity, rate and amount, and the total (bill.ts)
```

Without a `collection_key`, the range is the billing period so far, from New Zealand midnight on `billing_period_start_day` (`billingPeriodStart` in `bill.ts`, whatever the browser's time zone, as statistics and daily charges run on NZ days), and the card reads it again every hour, so it picks up new imports and rolls into the next period. When `ecotricity_nz/bill` fails (pricing not fetched yet, or no ICP given with more than one set up), the card waits a minute before asking again, as Home Assistant sets `hass` on every state change. The card finds the date picker's collection on the websocket connection (`hass.connection["_" + collection_key]`, where the frontend keeps it), subscribes to it, and reads every statistic again when the range changes or the collection refreshes. Leaving the page stops the subscription, and the dashboard re-attaches cards when its view changes, so a card that's re-attached subscribes again. Options that change what's fetched (`icp`, `config_entry_id`, `collection_key`, `billing_period_start_day`) make the card fetch again; the others only change how the fetched values are shown, so the bill is worked out as it's drawn and the editor doesn't refetch on every change. The card's visual editor (`editor.ts`, loaded only when it's opened) is an `ha-form`, like the built-in cards' editors, and lists the ICPs set up from `ecotricity_nz/icps`. The bill commands take an optional `icp` (any case) or `config_entry_id`, and with neither use the only loaded entry, so a card only names its ICP when more than one is set up. The layout comes from `websocket_api.py`, which builds it from the saved plan (`bill_lines`) with no requests, so the card knows nothing about plans. Plans word the same rate differently from network to network ("Uncontrolled - Off Peak", "Off Peak Usage"), so each line is described by what it is: a daily charge by who charges it (network, metering or supplier), a levy by its key, and usage by side and period (the period sensors' keys, from `bucket_period`). The card names it from those, consistently: "Daily Charges - Ecotricity", "Import - Off-peak Usage", "Electricity Authority (EA) Levy", with the same period names as the period sensors. Only something it has no name for falls back to the integration's period name (`bucket_name`) or the plan's description. The energy section is headed "[Ecotricity]" and the network section with the network's name. The card asks for whole hours (`wholeHours` in `bill.ts`): the recorder reads any part of an hour at either end of a range from 5-minute statistics, which external statistics don't have, and the date picker ends a day at 23:59:59.999, so its last hour would count as nothing. A rate is the line's amount over its kWh (plus losses, for Ecotricity's import and export, from `loss_factor` and `export_loss_factor`; a factor of 1 shows none) or the days charged. Daily charges are only spread over hours whose usage is priced, so a range reaching past the latest import has fewer days of them than it spans; `ecotricity_nz/bill_days` counts them from the total cost's hours with `charged_days` in `costs.py`, which gives each hour its share of its NZ day (23 to 25 hours), exactly as `hourly_costs` spreads the charges. So every rate on the card matches its sensor. Like a bill, lines exclude GST the command sends `gst_rate`, and the card adds the total excluding GST (export credits taken off), the GST, and the total including it. The command also sends `untaxed_export`, the ranges whose export was costed without GST: from 1 January 2027, the hours costed while the customer wasn't GST registered. Costed hours keep their GST when the setting changes, so these come from the setting each hour was costed with, not the setting now: before it costs export, the consumption coordinator saves the setting in `CostStore` whenever it differs from the last one saved, from the hour after the compensation statistic's latest costed hour (`ExportGstStart`). Hours before the first saved setting carried GST, as export always did before the setting existed. For the parts of the range in those ranges (`untaxedExportRanges` in `bill.ts`), the card asks for the compensation statistic's change on its own, as it has no GST to take off there, so GST is charged on the net total where export carried it and on the charges alone where it didn't. The lines are the current plan's, but a range can reach back to hours another plan costed, whose lines it doesn't list. So the total comes from the two Energy dashboard statistics the command names in `totals`, which every plan's hours go into, taken back to excluding GST, and whatever the lines don't add up to (more than half a cent) is an **Earlier Plans** line under Other Charges. Without either total's statistics in the range, it's the lines added up. A layout reply that arrives after the options changed what's fetched is dropped, and the layout asked for again, so the card never shows one ICP's lines with another's days.

## Signing in to the onboarding site

```mermaid
sequenceDiagram
    participant O as OnboardingClient
    participant T as Token manager
    participant S as Onboarding site

    O->>T: get token
    alt cached token valid (expiry - 90s, under 45 calls)
        T-->>O: token
    else
        T->>S: GET RESTATTEST/challenge
        S-->>T: cid, sig, container width, item widths
        T->>T: find first wrapped item, SHA-256 of "cid|index"
        T->>S: POST RESTATTEST/token
        S-->>T: token, expires
        T-->>O: token
    end
    O->>S: GET ICP or plans with X-Onboarding-Token
    alt 403
        O->>T: invalidate, get fresh token
        O->>S: retry once with X-Onboarding-Attestation-Retry
    end
    S-->>O: JSON
```

## Errors and recovery

| What goes wrong                      | What happens                                                                                                                                                                                                                                                                                                                                             |
| ------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Onboarding site unreachable          | The saved pricing carries on. The fetch is tried again after 1 hour, then 2, 4 and 8 hours, staying at 8 hours, and the daily check resumes once a fetch works or nothing is due. With nothing saved yet, `UpdateFailed` with the same `retry_after`, and at setup the entry retries. Setup for another plan retries too. Either way, setup retries make no request until the same backoff has passed.                                                                    |
| Attestation rejected                 | As above, and after three failures in a row a repair issue says the site has probably changed. Only a 403, or a challenge or token in JSON the integration can't make sense of, counts. Any other error status from the attestation endpoints, or a reply that isn't JSON at all (such as a maintenance page), is treated as the site being unreachable. |
| Chart unreadable or prices don't fit | Current price and period sensors go unavailable; everything else keeps working. Each period's price sensor is priced from the rates where they settle it (`rate_periods`), and no price sensor is removed until the charts can be read. Import and export are explained separately, so a mismatch on one side leaves the other working. A later season whose charts can't be read, or whose prices the rates don't explain, is left out and downloaded again at each fetch until they can, and no sensor is removed in the meantime (`PlanPeriods.complete`). A missing chart, or one whose prices don't match, on a side where Ecotricity and the network each have one rate isn't an error unless the chart shows the price varying with some of the plan's prices: that rate is taken to apply all day, today and in later seasons (which then still count towards `PlanPeriods.complete`), and the chart is fetched daily up to three more times, then at the usual times. Repair issue after three fetches in a row with the problem.                                         |
| Portal login rejected                | The client tries once more after 10 seconds (`LOGIN_RETRY_DELAY`), as the portal has briefly rejected correct logins. If it's rejected again, the import fails with `UpdateFailed` and retries after 30 minutes. The portal has refused correct logins for minutes at a time, so only once rejections have gone on for three hours (`LOGIN_REJECTED_GRACE`, counted from the first since the entry loaded, and reset by a login that works) does `ConfigEntryAuthFailed` start the reauthentication flow. |
| Portal unreachable                   | Includes the portal still refusing the session straight after a successful login. The consumption import (including the first backfill) retries after 30 minutes; pricing doesn't use the portal.                                                                                                                                                        |
| Chosen plan no longer listed         | The site's default plan is used, and a repair issue asks for a new choice in the options.                                                                                                                                                                                                                                                                |

## Data and privacy

The config entry stores the ICP, and the portal account number and password if given. The pricing coordinator saves what it fetches from the onboarding site in `.storage/ecotricity_nz.<entry_id>.pricing`, which is deleted with the entry. That includes the ICP number and meter serial numbers, which sensors show. The address and region aren't used by any entity, so they aren't parsed from the registry response at all. The consumption coordinator saves where each side's cost statistics start for the chosen plan in `.storage/ecotricity_nz.<entry_id>.costs` (statistic keys and an hour, nothing personal), and the portal's recent import times and the entry's check offset in `.storage/ecotricity_nz.<entry_id>.import_schedule` (times only, nothing personal), both also deleted with the entry. While setup waits to fetch again after a failure, the pricing coordinator saves the ICP, the chosen plan's ID and the failures in `.storage/ecotricity_nz.<entry_id>.backoff`, deleted once a fetch works and with the entry. Apart from those, only the statistics are persisted.

Diagnostics redact the ICP, account number, password, meter serial numbers and portal indicator ID.

Prices are kept in cents excluding GST throughout, and converted to NZD only when a sensor reports its state or an hour's cost statistics are worked out (`costs.py`). GST (15%) is always added to import prices and daily charges, and to export prices on the days export carries GST (`export_carries_gst`): every day before 1 January 2027, and after it only for a customer who is GST registered (the `gst_registered` option, offered in setup and the options for ICPs with an export register; see `docs/api.md`, "GST"). The version 3 migration starts every entry as not registered and raises a persistent `gst_registration` repair notice, deleted by saving the options, removing the entry, or by the coordinator for an ICP without export. The time-of-use chart image is always the GST-inclusive chart. Every price keeps its sign, so an export credit is negative and a cost positive, in sensor states and their breakdowns.
