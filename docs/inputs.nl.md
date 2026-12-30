---
description: "Wat HomeBatteryAssist nodig heeft als invoer: netmeter, batterijen, prijzen (DynTarNL afname-, markt- en terugleverprijzen, tarief), PV-voorspelling, weer en historie."
---

# Invoer: wat HomeBatteryAssist nodig heeft {#inputs-what-homebatteryassist-needs}

HomeBatteryAssist leest metingen, prijzen en zon-/weervoorspellingen uit andere integraties en voorspelt daarmee zelf het huisverbruik. Deze pagina zet alle invoer op één plek: waarvoor ze dient, of ze nodig is, waar ze vandaan komt en wat er gebeurt zonder.

## In één oogopslag {#at-a-glance}

| Invoer | Nodig voor | Verplicht? | Gebruikelijke bron |
|---|---|---|---|
| [Netmeter](#grid-meter) | alles (huisverbruik, fasebeveiliging) | **ja** | HomeWizard P1, SMA Home Manager, je eigen sensoren |
| [Batterijen](#batteries) | batterijplannen, tellers, plancontrole | voor plannen | Omnibattery, Marstek Modbus, eigen sensoren, of een virtuele batterij |
| [Afnameprijs](#prices) | arbitrage, kosten en besparing | voor arbitrage | [DynTarNL](#dyntarnl), Nord Pool, EnergyZero, … |
| [Terugleverprijs](#export-price) | waarde van teruggeleverde energie | aanbevolen | de prijsbron, sensoren, of afnameprijs × factor |
| [Marktprijs](#prices) | alleen voor het tarief *markt + kosten* of de terugleverprijs *marktprijs* | soms | de prijsbron |
| [Prijsverlenging](#price-extension) | verder vooruit plannen | optioneel | EpexPredictor, stroomprijsprognose.nl |
| [PV-voorspelling](#pv-forecast) | zon in de plannen, nachtreserve | met zonnepanelen | Forecast.Solar, Solcast |
| [PV-meting](#pv-measurement) | huisverbruik, de PV-correctie leren | met zonnepanelen | sensor van de omvormer of een kWh-meter |
| [Uitgesloten apparaten / verwarming](#excluded-devices-and-heating) | een zuiver verbruiksprofiel | optioneel | laadpaal, sensoren van een warmtepomp |
| [Weer](#weather) | het temperatuureffect op het verbruik | optioneel | weerentiteit, KNMI, Weerlive, Open-Meteo |
| [Historie](#history) | goede voorspellingen vanaf dag één | optioneel (eenmalig) | de statistieken van Home Assistant |

## Netmeter {#grid-meter}

**Verplicht.** Het vermogen per fase (W, + afname / − teruglevering): van een rechtstreeks uitgelezen meter (HomeWizard P1, SMA Home Manager, Shelly, IAMMETER), via de sensoren van zijn integratie, of je eigen sensoren (één sensor met teken, of afname en teruglevering apart). Optioneel per fase: **stroom** (A) en **spanning** (V), en een arbeidsfactor als de meter die stuurt; daarmee werkt de fasebeveiliging op de echte stroom (zie [Stroom per fase](measuring.md#current-per-phase)). Zonder netwaarde is het huisverbruik onbekend, doen de virtuele batterijen niets en gaan aangestuurde batterijen terug naar hun eigen sturing.

## Batterijen {#batteries}

Per batterij van **haar eigen integratie**, of van een [directe verbinding](drivers.md#direct-battery-drivers) met de batterij (dan zijn haar sensoren optioneel): **laadniveau** (%) en **vermogen** (W, met het teken: + laden of + ontladen, in te stellen in het batterijformulier). Capaciteit, maximaal laad-/ontlaadvermogen, min/max laadniveau en rendement worden ingevuld bij een herkende batterij en kunnen worden aangepast. Zonder batterijen meet en voorspelt HomeBatteryAssist wel, maar maakt het geen batterijplan; een [virtuele batterij](measuring.md#virtual-batteries) heeft helemaal geen integratie nodig.

## Prijzen {#prices}

Een prijsbron geeft tot drie soorten prijzen (rollen), allemaal **per kWh**:

- **afname**: wat een kWh van het net kost, **all-in** (marktprijs + opslag van de leverancier + energiebelasting + btw). Dit gebruiken de plannen.
- **markt**: de kale marktprijs (EPEX). Alleen nodig voor het tarief *Marktprijs + opslag + energiebelasting, plus btw* en voor de terugleverprijs *kale marktprijs*.
- **teruglevering**: wat een teruggeleverde kWh oplevert op jouw contract.

Gepubliceerde en voorspelde (geschatte) prijzen worden allebei gebruikt; schattingen zijn als zodanig gemarkeerd. Arbitrage handelt op een geschatte prijs alleen als dat minstens de *marge voor geschatte prijzen* (standaard 0,02 per kWh) meer oplevert dan handelen bij een gepubliceerde prijs; kosten en besparing gebruiken de prijzen zelf. Het venster van de plannen eindigt waar de prijzen eindigen, en bij het **eerste gat** erin. Ontbreekt de prijs voor het eerste stuk (bijvoorbeeld een bloktarief dat het niet dekt), dan volgen de batterijen nul op de meter tot de eerste prijs en begint het plan daar. Zonder prijzen plant arbitrage nul op de meter en worden kosten en besparing niet getoond.

Eenheden worden omgerekend naar de hoofdvaluta per kWh (ct/kWh, EUR/MWh, öre/kWh, …); een bron zonder eenheid geldt als per kWh.

### DynTarNL (aanbevolen voor Nederland) {#dyntarnl}

[DynTarNL](https://github.com/mvanrijnen/ha-dyntarNL) geeft alle drie de rollen plus een voorspelling van ongeveer 7 dagen. HomeBatteryAssist vindt de sensoren zelf (per DynTarNL-item):

| DynTarNL-sensor (unique id eindigt op) | Attribuut | Gebruikt als |
|---|---|---|
| `_electricity_forecast_total_avg_24h` | `prices` (`[tijd, all-in prijs, "p"/"f"]`: gepubliceerd, dan voorspeld) | **afname** |
| | `forecast_market` | markt (voorspeld deel; incl. btw, gebruikt zonder) |
| | `forecast_export` (DynTarNL ≥ 1.2.0, voorspellingen aan) | teruglevering (voorspeld deel) |
| `_electricity_market_market_current` | `prices` (gepubliceerde marktprijzen, incl. btw; gebruikt zonder, via `vat_percentage`) | **markt** |
| | `purchase_fee` | teruglevering t/m 2026 bij DynTarNL < 1.2.0 (markt − inkoopvergoeding) |
| `_electricity_feedin_compensation_now` (DynTarNL ≥ 1.2.0) | `prices` (gepubliceerde terugleverprijzen, kunnen negatief zijn) | teruglevering t/m 2026 |
| `_electricity_sell_table` (DynTarNL ≥ 1.3.0) | `rows` (verkoopprijs per slot, gepubliceerd en voorspeld, kan negatief zijn) | **teruglevering** vanaf 2027 |

Instellingen met DynTarNL:

1. **Prijsbron**: *DynTarNL: ⟨jouw item⟩*.
2. **Tarief**: *Zoals de prijsbron en de terugleverinstellingen ze geven*. De afnameprijzen van DynTarNL zijn al all-in, dus een ander tarief zou de kosten dubbel tellen.
3. **Terugleverprijs**: *Terugleverprijs van de prijsbron of sensor(en)*, zonder terugleverprijs-sensoren. Vanaf 1 januari 2027 is dat de verkoopprijs van DynTarNL: de kale marktprijs zonder btw min de verkoopvergoeding van je leverancier, gelijk aan wat je contract betaalt. Gebruik DynTarNL ≥ 1.3.0 met de voorspellingen aan en vul daar de verkoopvergoeding in; een slot zonder verkoopprijs telt tegen de afnameprijs x *Vergoeding teruglevering*. Tot en met 2026 (salderen, waar HomeBatteryAssist niet op rekent) is het zoals voorheen de marktprijs min de inkoopvergoeding. Zonder de verkooptabel (oudere DynTarNL) wordt die berekening ook vanaf 2027 gebruikt, met een waarschuwing in het logboek: ze is dan te hoog.
4. **Extra prijsvoorspelling**: niet nodig; DynTarNL reikt al ongeveer 7 dagen vooruit.
5. **Planningshorizon** (1–7 dagen): de plannen reiken nooit verder dan de prijzen.

### Andere prijsbronnen {#other-price-sources}

- **Nord Pool, EnergyZero, easyEnergy** (niet getest) geven de **kale marktprijs**. Kies het tarief *Marktprijs + opslag + energiebelasting, plus btw* en vul de opslag van je leverancier, de energiebelasting (beide per kWh, excl. btw) en de btw in. Anders ziet arbitrage een rondje laden en ontladen als te goedkoop.
- **Prijssensor**: elke sensor met een prijslijst in zijn attributen (`prices`, `prices_today`/`prices_tomorrow`, `raw_today`/`raw_tomorrow`, `today`/`tomorrow`, …; voor marktprijzen `forecast_market`, `prices_market`, …). Elk item heeft een begin (`start`, `from`, `time`, …) en een prijs nodig; een item zonder einde loopt tot het volgende.
- **Bloktarief** (niet getest): voor een contract met **vaste prijzen per tijdsblok** (dag/nacht, piekuren, goedkope uren op vaste tijden) — geen prijssensor nodig. Kies *Bloktarief* als prijsbron en schrijf de blokken in de instelling *Bloktarief*, één regel per blok: optioneel de dagen (`ma-vr`, `za,zo`; Engels `mon`–`sun` kan ook), een tijdsblok (`23:00-07:00`, over middernacht mag; `00:00-24:00` = de hele dag) en de prijs per kWh (alles inbegrepen, punt of komma). Een regel met alleen een prijs is de prijs op alle andere tijden; een latere regel wint waar ze overlappen; `#` begint een opmerking. Voorbeeld:

  ```text
  0,30
  23:00-07:00 0,22
  ma-vr 17:00-21:00 0,40
  ```

  De prijzen liggen vast, dus ze tellen als gepubliceerd voor de hele planningshorizon; tijd die geen regel dekt heeft geen prijs (de plannen eindigen daar). De terugleverprijs volgt de terugleverinstellingen.

**Een bron die even wegvalt** (de integratie herlaadt, geen internet): de laatste prijzen blijven in gebruik, zo ver als ze reiken en hoogstens 24 uur, zodat het plan doorloopt. Hetzelfde geldt voor de PV-voorspelling.

### Prijsverlenging {#price-extension}

Optioneel: een tweede bron die verder vooruit reikt, gebruikt **na** de laatste prijs van de prijsbron en altijd als geschat geteld (EpexPredictor, stroomprijsprognose.nl, of een andere driver). Een bron met alleen marktprijzen wordt eerst op het niveau van je afnameprijzen gebracht (gekalibreerd op de overlap).

### Terugleverprijs {#export-price}

Wat teruggeleverde energie oplevert. Er wordt uitgegaan van **geen salderen** (dat stopt in Nederland op 1 januari 2027): een teruggeleverde kWh levert alleen de terugleverprijs op. De instelling *Terugleverprijs* heeft drie keuzes:

- **Terugleverprijs van de prijsbron of sensor(en)**: zonder *terugleverprijs-sensoren* van de prijsbron als die een terugleverprijs heeft (DynTarNL: vanaf 2027 de verkoopprijs, daarvoor markt − inkoopvergoeding; aanbevolen op een dynamisch contract); met die sensoren van die sensoren (bij overlappende perioden wint de eerste).
- **Kale marktprijs (EPEX)** (standaard als de prijsbron geen eigen terugleverprijs heeft): van de prijsbron, of van de gekozen sensoren. Zonder btw en zonder vergoeding van je leverancier, dus op een dynamisch contract iets hoger dan wat je echt krijgt.
- **Inkoopprijs x factor** (factor *Vergoeding teruglevering*, standaard 0,25; 1,0 = salderen). De factor geldt ook waar de gekozen bron geen prijs geeft.

## PV-voorspelling {#pv-forecast}

Van elke integratie die de **zonnevoorspelling van het Energie-dashboard** ondersteunt (Forecast.Solar, Solcast, …). Meerdere (bijvoorbeeld één per dakvlak) worden opgeteld. Per uur in Wh. Ze wordt gebruikt in de plannen, voor de nachtreserve (nacht = buiten het eerste tot het laatste zonne-uur van een dag), en ze begrenst het planningsvenster. Ze wordt gecorrigeerd met wat je panelen echt deden (geleerd), met een vaste marge, beide, of niet ([PV-correctie](forecasting.md#pv-correction)). Zonder PV-voorspelling is er geen nachtreserve (wanneer de zon opkomt is dan onbekend) en rekenen de plannen met geen zon.

## PV-meting {#pv-measurement}

Per PV-bron (een sub-item): een vermogenssensor van de omvormer of een kWh-meter op zijn lijn. Nodig voor het huisverbruik (`huis = net + PV − uitgesloten − batterijen`) en om de PV-correctie te leren. Zonder, met zonnepanelen, is het huisverbruik in de zon te laag. Een sensor die een half uur lang hetzelfde vermogen toont zonder nieuwe waarde (langer als hij altijd traag meldt) is **bevroren**, bijvoorbeeld omdat de integratie van de omvormer hangt: *Waarom* meldt het en hij telt niet meer mee (huisverbruik een half uur onbekend, daarna, en 's nachts meteen, 0 W zonnestroom). Een uitgesloten apparaat is na een uur bevroren; het huisverbruik is dan onbekend tot er weer een waarde komt.

## Uitgesloten apparaten en verwarming {#excluded-devices-and-heating}

Optionele sub-items. **Uitgesloten apparaten** (een laadpaal, een groot verbruik dat je zelf plant) blijven buiten het huisverbruik en de voorspelling, en de batterijen ontladen er nooit voor. **Verwarming/koeling**-zones (warmtepomp, airco) blijven deel van het huis, maar worden apart vastgelegd voor het temperatuureffect.

## Weer {#weather}

Optioneel. Een **voorspelling van de buitentemperatuur** (weerentiteit, KNMI, Weerlive met een gratis API-sleutel, of Open-Meteo), eventueel met een buitentemperatuursensor. Daarmee leert de verbruiksvoorspelling hoeveel W per graad het huis gebruikt voor verwarming of koeling. Zonder heeft de temperatuur geen effect.

## Historie {#history}

Optioneel, eenmalig: de actie **Verbruikshistorie importeren** vult de historie (tot 28 dagen) uit de statistieken van Home Assistant van de sensoren hierboven. Dan zijn de voorspellingen vanaf dag één goed. Een periode zonder statistieken van het net, een batterij of een uitgesloten apparaat wordt overgeslagen. Een batterij die alleen direct wordt uitgelezen heeft geen statistieken van haar vermogen: geef de sensoren op die het eerder maten (*Oudere vermogensensoren batterij*) of neem een kant-en-klare verbruikssensor over, anders wordt de import geweigerd. Zonder import leert HomeBatteryAssist vanaf het moment van installeren.
