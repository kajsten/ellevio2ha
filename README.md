# Ellevio elnätsavgift för Home Assistant

Custom integration som räknar ut din elnätskostnad hos Ellevio i realtid utifrån
en energisensor (mätarställning i kWh), till exempel från **SlimmeLezer** (HAN-porten)
eller **Tibber Pulse**.

## Så räknar Ellevio

Ellevio har sedan 1 juni 2026 en fast avgift (beroende på säkring) och en rörlig
överföringsavgift. Energiskatten debiteras på nätfakturan.

```
elnätsavgift/mån = fast avgift + överföringsavgift × kWh + energiskatt × 1,25 × kWh
```

Integrationen har en **inbyggd prislista med giltighetsdatum** (`prices.py`) och byter
automatiskt priser vid månadsskiftet:

| Gäller från | 16 A | 20 A | 25 A | 35 A | 50 A | 63 A | Överföring |
|---|---|---|---|---|---|---|---|
| 2026-06-01 | 450 | 590 | 740 | 1 130 | 1 730 | 2 480 | 26,0 öre |
| 2027-01-01 | 472 | 619 | 776 | 1 185 | 1 814 | 2 601 | 27,2 öre |

Fast avgift i kr/mån, alla priser inkl. moms. Energiskatt (exkl. moms): 36,0 öre (2026),
36,2 öre (januari 2027), 36,0 öre från februari 2027 (föreslaget).

Vill du ange egna priser stänger du av **Följ Ellevios prislista automatiskt** i inställningarna.
När Ellevio aviserar nya priser läggs de in i `prices.py` och släpps som en ny version.

## Installation

**Manuellt:** kopiera mappen `custom_components/ellevio_natavgift` till
`/config/custom_components/` och starta om Home Assistant.

**HACS:** lägg repot som *Custom repository* (typ *Integration*) när det ligger på GitHub.

Lägg sedan till via *Inställningar → Enheter och tjänster → Lägg till integration →
Ellevio elnätsavgift*.

## Välja källa

| Källa | Sensor att välja | Kommentar |
|---|---|---|
| SlimmeLezer / ESPHome DSMR | `Energy Consumed` (aktiv energi uttag, kWh) | Bäst – mätarens egen ställning, uppdateras ofta |
| Tibber Pulse | `Accumulated consumption` | Nollställs vid midnatt; hanteras automatiskt |
| Flera tariffregister | Välj båda (t.ex. tariff 1 + 2) | Summeras |

Tibber-integrationen *utan* Pulse ger bara timstatistik i efterhand (inte en sensor),
och fungerar därför inte som källa.

## Sensorer

| Sensor | Beskrivning |
|---|---|
| Elnätskostnad denna månad | Fast avgift + överföring + energiskatt hittills (attribut visar uppdelning och föregående månad) |
| Prognos elnätskostnad | Extrapolerad kostnad för hela månaden (visas efter 12 h) |
| Förbrukning denna månad | kWh sedan månadens start |
| Rörligt nätpris | kr/kWh inkl. moms och energiskatt |
| Timmedeleffekt (prognos)* | Uppskattad medeleffekt för pågående timme |
| Effekttopp snitt* | Snitt av 3 högsta timmar på olika dygn, natt 22–06 till hälften |
| Simulerad effektavgift* | Vad den gamla effektavgiften (81,25 kr/kW) hade kostat |

\* Om "Simulera effektavgift" är påslaget.

## Elområde och spotpris

I inställningarna väljer du **elområde (SE1–SE4)** och kan även välja en **spotprissensor**:

- **Tibber:** välj `Electricity price` (inkl. moms). Låt "Spotpriset är exkl. moms" vara avslaget.
- **Nord Pool (core-integrationen):** välj `Current price` (exkl. moms) och slå på "Spotpriset är exkl. moms".
- **Nordpool (HACS):** momsen framgår av entitets-id:t – `sensor.nordpool_kwh_se3_sek_3_10_025`
  slutar på `_025` = inkl. 25 % moms, så rutan ska vara avslagen.
- **Tomt:** integrationen letar efter en Nord Pool-sensor för valt elområde (core eller HACS)
  och ställer in momsen automatiskt. Sensorn måste finnas när integrationen startar.

Inställningsflödet stoppar felaktiga val: fel enhet på spotsensorn, momsruta som inte stämmer med
en Nord Pool-sensor, och Tibbers månads-/dygnssensorer som energikälla (de uppdateras i efterhand
utan Pulse).

Med spotpris får du tre extra sensorer:

| Sensor | Beskrivning |
|---|---|
| Totalt elpris | Spotpris + nätpris + energiskatt, kr/kWh inkl. moms – passar Energipanelen |
| Spotkostnad denna månad | Förbrukning × spotpris vid förbrukningstillfället |
| Total elkostnad denna månad | Elnät + spot |

Elområdet påverkar **inte** Ellevios nätpris (samma prislista i hela nätet).
Elhandlarens påslag och månadsavgift ingår inte i spotkostnaden.

## Elhandelskostnad från Tibber (eller annan elhandlare)

Spotpriset ger bara spotkostnaden och kräver prishistorik för hela månaden. Har du Tibber kan du i
stället ange två sensorer i inställningarna:

| Fält | Tibber-sensor |
|---|---|
| Elhandlarens månadskostnad | `sensor.<hem>_monthly_cost` |
| Elhandlarens månadsförbrukning | `sensor.<hem>_monthly_net_consumption` |

Tibbers värden uppdateras i efterhand (fungerar utan Pulse). Integrationen räknar:

```
elhandelskostnad = Tibbers månadskostnad
                 + (SlimmeLezers kWh − Tibbers kWh) × Tibbers snittpris denna månad
```

Den exakta delen kommer från Tibber (inkl. påslag och moms) och bara de senaste timmarna uppskattas.
Sensorn **Elhandelskostnad denna månad** visar uppdelningen i attributen, och
**Total elkostnad denna månad** använder den i stället för spotkostnaden. Vid månadsskiftet, innan
Tibber hunnit uppdatera, värderas förbrukningen med spotpriset (om en spotsensor är vald).

## Energiskatt i norra Sverige

Bor du i en kommun med reducerad energiskatt kan du kryssa i
**"Reducerad energiskatt i norra Sverige (−9,6 öre/kWh)"**, så dras avdraget av automatiskt
(36,0 − 9,6 = 26,4 öre exkl. moms).

## Om energisensorn slutar uppdateras

Har källan inte rapporterat på två timmar skapas en varning under *Inställningar → Reparationer*,
och sensorn *Förbrukning denna månad* får attributet `källa_inaktuell: true`. Varningen försvinner
av sig själv när källan rapporterar igen.

## Omstarter

Månadens avslutade timmar återskapas från Home Assistants långtidsstatistik vid start
(källsensorn måste ha `state_class: total_increasing`, vilket både SlimmeLezer och Tibber
har). Energi som förbrukats medan HA var nere räknas in i månaden men inte i någon
effekttopp.

## Begränsningar

- Beräknat värde – Ellevios faktura bygger på elmätarens timvärden och kan skilja några kronor.
- Fast avgift räknas för hela månaden (ingen dagsproportionering vid flytt).
- Ingen ersättning för inmatning/solceller ingår.
- Spotkostnad bakåt i tiden hämtas från långtidsstatistik, och annars från tillståndshistoriken
  (normalt 10 dagar i recordern). Äldre timmar utan pris visas i attributet `kwh_utan_spotpris`.
