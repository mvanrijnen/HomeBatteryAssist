---
description: "House consumption, solar (Solcast, Forecast.Solar) and dynamic energy price forecasts for home batteries in Home Assistant, checked afterwards and corrected."
---

# Forecasting

HomeBatteryAssist forecasts consumption itself, but takes prices and PV forecasts from the integrations you already have — and checks every forecast afterwards against what really happened.

## Planning window

Every forecast first determines how far ahead it can calculate: limited by your setting (1–7 days) and by how far the price and PV forecasts reach. Nothing is planned beyond that window (only arbitrage looks up to 36 h further in the PV forecast to value energy the next sun refills anyway; see [Plan modes](planning.md#plan-modes)).

## Consumption

The house consumption per slot is predicted by a **consumption forecaster** [module](modules.md):

- **Weekday and hour profile** (default): the average per weekday and hour from your own history, recent days counting more; every day of the week (Monday … Sunday) has its own profile — no working days / weekend split, since with working from home a Wednesday can differ from a Tuesday; with little history it falls back to the hour of all days, or the overall average.
- **Same time in the last weeks**: the same weekday and time in the last two weeks (every record in the slot counts). The temperature step compares the forecast with the weather of those very weeks.
- **Your own forecaster**, see [Modules](modules.md).

All forecasters run every cycle; the *Accuracy* tab compares them, so you can choose the one that fits your house. Consumption during a **vacation** (setting) is not learned from. An unusual day afterwards (a party, guests, a power cut) can be left out of learning with the action `exclude_consumption_days` (dates within the last 28 days; `include: true` takes them back). You can **adjust** the forecast for a period (e.g. a party) with the action `adjust_forecast`.

**Correct within the day** (setting, on by default): when the house used clearly more or less today than forecast so far, the rest of today counts on that too. Today's finished intervals are compared with what the forecast (from the history before today, corrected as usual) would have said for them; the difference moves the rest of today gradually — nothing before 03:00, fully from 12:00 — and never by more than 30 %. Tomorrow starts from the normal forecast again, and the accuracy keeps learning from the forecast without this shift. A shift of 10 % or more is told in *Why*; diagnostics show it under `intraday_correction`.

**Occasional consumption** (dashboard: button *Occasional consumption* in the top bar; also the action `adjust_forecast` with `energy_kwh`): tell the forecast about consumption it cannot know from the history, per day: an amount of energy (kWh), optionally within a time window (without one: spread over the whole day; a window that ends before it starts runs past midnight). Choose:

- **Extra**: on top of the learned consumption (e.g. guests, a one-off job, charging something big).
- **Part of the expected consumption**: the learned consumption of that day already holds it, it only happens at that time (e.g. the washing machine that runs some time every day, tomorrow at 13:00–15:00). The same energy is taken from the rest of that day, in proportion to its expected consumption, so the day's total stays the same. This needs a time window.

The dialog lists them and adds, changes and removes them; adjustments from the action are listed too and can be removed there. *Why* tells each change. The forecast and the plans are recalculated once when you close the dialog, and only after a change (otherwise at the next regular cycle).

### Outdoor temperature (optional)

A profile follows a sudden cold spell only after days. Houses that heat or cool with electricity (heat pump, electric heating, airco) can let the forecast follow the **weather forecast**:

1. Choose a **weather source** in the settings section *Weather and outdoor temperature*. This turns the temperature step on. The weather source is a [module](modules.md):
   - **Weather entity** — any weather entity with a forecast (Buienradar, Met.no, OpenWeatherMap, KNMI, …), chosen below it.
   - **KNMI integration** ([golles/ha-knmi](https://github.com/golles/ha-knmi)) — its weather entity is found by itself.
   - **Weerlive** — the KNMI data of [weerlive.nl](https://weerlive.nl/delen.php) directly, without an integration. Needs a free API key from weerlive.nl (field *API key*); at most 300 requests a day for private use. HomeBatteryAssist asks every 30 minutes (48 a day); an integration with the same key (e.g. KNMI) counts against the same limit.
   - **Open-Meteo** / **Open-Meteo, KNMI model** — [open-meteo.com](https://open-meteo.com) directly, no key needed for non-commercial use (data CC BY 4.0, *Weather data by Open-Meteo.com*); per hour for 7 days. The KNMI model is HARMONIE for the first days, then ECMWF.
   - Your own module (see [Modules](modules.md)).

   Weerlive and Open-Meteo use the **home location of Home Assistant** (rounded to about 1 km); the field *Place* is only for another place (`latitude,longitude`; Weerlive also takes a place name). The hourly forecast of a weather entity or Weerlive often reaches only 24–48 hours; after it, the daily minimum and maximum are turned into an hourly course (coldest around 05:00, warmest around 15:00), so the forecast reaches as far as the planning.
2. Optional: an **outdoor temperature sensor** — more accurate than the weather source's current temperature, and its history in Home Assistant is used to learn right away instead of after a week. The sensors of a zone (below) are filled in from the history too, so a new zone is learned right away.
3. Optional: add the heat pump or airco as a **heating/cooling** device (with its power sensor). It stays part of the house consumption, but is measured apart, which gives a cleaner signal.
4. Optional, per heating/cooling device: the **room temperature** sensor of the room it heats or cools, and its **own outdoor temperature** sensor (e.g. the outdoor unit of an airco; without it the outdoor temperature of step 1–2 is used). A device with these is a **zone**; several devices (an airco per room) are several zones.

Everything is optional: without a weather source nothing changes.

**What is learned.** Every history interval stores the outdoor temperature (and per zone its power, room and outdoor temperature). From whole days — days instead of hours keep the daily rhythm (cooking, sleeping) out of it — HomeBatteryAssist learns how many W the consumption rises per degree below the **heating point** (heating) and per degree above 22 °C (cooling, a fixed limit); at least 7 days with temperature are needed, and days that hardly differ teach nothing.

- The heating point is the room temperature minus what the house warms itself (people, appliances, sun). Without a room sensor the room is taken as 20 °C; the warming is learned (0–8 °C, 4 °C — so 16 °C outside — unless another value fits the days clearly better).
- With a room sensor, the **desired room temperature** per hour is learned too (e.g. 21 °C during the day, 17 °C at night), recent days counting more (a week ago counts half, so a lower thermostat shows within days). Either per hour for working days together and the weekend, or per day of the week (e.g. 22 °C on the Thursdays and Fridays you work from home): HomeBatteryAssist checks which of the two would have predicted the last week best and uses that one. The forecast assumes it: a cold night costs less than a cold afternoon when the thermostat is lower at night.
- What is fitted: per zone its own power against its own temperatures, the zones added up — once every zone has 7 days. Until then, and without zones, the heating/cooling devices together, or without them the whole house.

**How it is applied.** Per slot the step adds *W per degree × (forecast degrees − the usual degrees at that day of the week and hour, recent days counting more)*: only the difference with the weather the profile already contains. When it is milder than usual, heating/cooling devices measured apart go down in proportion to what they usually use at that hour (half the degrees: half the weather-dependent use), so the step never takes off more than they use. The step comes after the forecaster and before the correction, so the accuracy check covers it. A forecaster [module](modules.md) that handles temperature itself sets `uses_temperature = True` and gets the forecast per slot in `temperatures`. The decision log (*Why*) tells what was learned — W per degree, the heating point and, with a room sensor, the room temperature by day and night (per day of the week when the days differ); the diagnostics have the details per zone.

**Room temperature per day part is a summary.** The forecast always works with the learned room temperature *per hour* (of working days or of that day of the week), day and night alike. The figures *during the day* (07:00–23:00) and *at night* (23:00–07:00) in *Why*, the diagnostics and the dashboard are only the average of those hourly values, and both hide how the temperature changes within that part of the day: a cool morning (18.5 °C) and a warm evening (20.3 °C) give 19.3 °C during the day, and a night that cools from 19.5 to 18.7 °C gives about 19 °C at night — values that fit no single hour; the forecast still uses 18.5 °C at 10:00 and 20.3 °C at 20:00. The heating point shown (the outdoor temperature below which heating starts) is that day average minus the learned warming of the house; per hour it is the room temperature of that hour minus the warming.

## Prices

Which prices are read and which settings to choose (e.g. with DynTarNL): see [Inputs](inputs.md#prices).

From a price source of your choice (*price [drivers](drivers.md)*): [DynTarNL](https://github.com/mvanrijnen/ha-dyntarNL) (tested; Dutch dynamic tariffs with a price forecast for the coming days), Nord Pool, EnergyZero, easyEnergy, ENTSO-e, EPEX Spot, Frank Energie, Zonneplan, a [block tariff](inputs.md#other-price-sources) (fixed prices per time block), or any sensor with prices in its attributes; optionally an extra, longer forecast after it. Estimated (forecast) prices are marked as such. Prices are converted to a price per kWh in the main currency from the source's unit (ct/kWh, EUR/MWh, öre/kWh, ...); a source without a known unit is taken as per kWh. Cents without a currency of their own (c, ct, cent) are hundredths of Home Assistant's currency, and amounts in messages and the panel use that currency.

When a source publishes prices that the plan only had as estimates, and a published price differs at least 0.08 per kWh and a quarter of the price from the estimate the plan used, *Why* says so once: how many periods, the largest difference (estimated and published) and that the plan now uses the published prices. Such a moment explains a sudden change of the plan (e.g. around 13:00 for the next day in the Netherlands).

### Export price and no net metering

Every calculation (plans, comparisons and the realised value of the batteries) assumes there is **no net metering** (in the Netherlands it ends on 1 January 2027). Imported energy costs the import price; exported energy earns only the export price, so charging from solar power costs what that power would have earned, and discharging saves the import price only for energy the house would otherwise have bought.

The export price is the bare market price (EPEX, without VAT and without the supplier's fee), the export price — from the price source when it has one, otherwise from one or more sensors — or import price × factor (default 0.25; 1.0 equals net metering). A new installation offers the price source's export price when it has one, otherwise the bare market price. On a dynamic contract without net metering (the Netherlands from 1 January 2027) the supplier pays the bare market price minus a sales fee (e.g. about € 0.02/kWh); with DynTarNL as price source, *Export price from the price source or sensor(s)* gives exactly that. From DynTarNL 1.3.0 HomeBatteryAssist reads its sell table (published and forecast, per quarter or hour; negative export prices are kept: exporting costs money then) from the first slot without net metering; a slot without a price there counts at the import price × factor. Up to 2026, and with an older DynTarNL, the previous route is used: *export price now* (attribute `prices`) and `forecast_export`, or the market price minus the purchase fee; from 2027 that is too high, so HomeBatteryAssist then warns in the log.

### Tariff

A **tariff** [module](modules.md) turns these prices into what a kWh really costs and earns — for example for a contract with export costs or own surcharges. The built-in tariff *As the price source and export settings give them* uses them as they are. For a source with bare market prices (Nord Pool, EnergyZero, easyEnergy: no energy tax or supplier surcharge) choose the built-in tariff *Market price + surcharge + energy tax, plus VAT* (not tested) and fill in the amounts under *Tariff costs* (per kWh in Home Assistant's currency, e.g. 0.0916; for periods without a market price, such as a longer estimated forecast, the market price is the source's price minus the usual difference between the two, so VAT is never added twice); otherwise arbitrage sees the losses of a round trip too cheaply. The template shows a dynamic contract built from the market price.

## PV

From a **PV forecast source** [module](modules.md): by default any integration that supports the Energy dashboard's solar forecast (e.g. Forecast.Solar, Solcast); several forecasts (e.g. one per roof) are summed. Forecast.Solar labels each amount with the end of its period (19:00 = 18:00-19:00); HomeBatteryAssist puts it in the right hour. Corrected automatically (learned), with a fixed safety margin, both, or not at all.

### PV correction

Every hour the PV forecast is checked against the PV measured afterwards. The automatic correction is a **PV correction** [module](modules.md), chosen in the settings section *Solar forecast*:

- **Per lead time, hour and level** (default): the factor per lead time below, and on top of it what is typical for your installation:
  - **per hour of the day** — e.g. shade in the morning or a roof facing west: the forecast is too high in the morning and too low in the afternoon;
  - **per level** — how much the forecast promises at that hour compared with the most it promised at that hour lately (about a clear sky). Forecasts are often relatively further off on dull days than on sunny ones; *dull*, *mixed* and *sunny* hours each get a factor.

  Both are learned from the last weeks (recent days counting more) and count for less while there are few days; the combined factor stays between 0.3 and 2. Without history it is the same as the original.
- **Per lead time** (the original, always available): one factor per lead time (0–1 h … 5 days+), measured / forecast energy, between 0.5 and 1.5.
- **Your own correction**, see [Modules](modules.md) — e.g. a copy of a built-in one, adapted.

All corrections are calculated every cycle; the *Accuracy* tab compares them with each other and with the uncorrected forecast. The diagnostics show what the chosen one learned (factors per hour and level). A correction set by hand or switched off (action `set_forecast_correction`) is followed as set.

### Unexpected solar surplus or shortage

The correction works afterwards; *Why* also says it while it happens. When clearly more solar power is left over than forecast — the measured surplus (PV − house − excluded devices) is at least 300 W and less than half of it was forecast for this hour (PV forecast, corrected, minus the consumption forecast), for 5 minutes on end — *Why* reports an **unexpected solar surplus**; when at least 300 W was forecast and less than half of it is there, *Why* reports **less solar than forecast**. Each message says how much, what was forecast, and what it means for the batteries. When it has been over for 10 minutes a second message gives the energy left over and how much of it was forecast. Both values are settings (section *Solar forecast*). Needs a measured PV source and a PV forecast. Can also be sent as a notification (kind *Unexpected solar surplus or shortage*). What the batteries do: [Planning: when the sun differs from the forecast](planning.md#when-the-sun-differs-from-the-forecast).

## Accuracy

Every forecast is verified afterwards per lead time (0–1 h … 5 days+): consumption against the measured consumption, PV against the measured PV, estimated prices against the prices published later. Learned corrections are applied automatically, or set by hand (action `set_forecast_correction`). For prices, one wild period (a spike nobody foresaw) does not shift every later estimate: for the learned correction an error counts at most 3x the usual (median) error of its lead time (at least 0.02 per kWh); the error shown in the accuracy table stays the real one.

With heating/cooling devices measured apart and the temperature effect learned, the **heating/cooling part** is also checked on its own: the power the [temperature step](#outdoor-temperature-optional) expected per slot against what the devices really used (row *of which heating/cooling* on the *Accuracy* tab). It is only measured, not used to correct anything.
