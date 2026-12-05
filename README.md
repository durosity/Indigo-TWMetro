# Tyne and Wear Metro – Indigo Plugin

Live Tyne and Wear Metro departure times for any station or platform in [Indigo](https://www.indigodomo.com).

## Features
- One device per station/platform (or all platforms at a station), picked from menus
- Next 1–5 trains: destination, minutes due, expected and scheduled time, delay, platform and last seen location
- Optional destination filter (e.g. only trains to the Airport)
- Polls during configurable active hours, or on demand via a "Start Live Updates" action (ideal for a leaving-home routine)
- Countdowns tick locally between polls
- Sensor value is minutes to the next train (−1 when none), so it works with HomeKit bridges
- Tells "no trains at this station" apart from "Nexus live data switched off" by checking the whole network
- Rides out brief server hiccups quietly; logs once and backs off during real outages

## Installation
Download the latest `TWMetro.vX.XX.X.indigoPlugin.zip` from [Releases](https://github.com/durosity/Indigo-TWMetro/releases), unzip it and double-click `TWMetro.indigoPlugin`.

Requires Indigo 2023.2 or later. `requests` is installed automatically from `requirements.txt`.

## Setup
Create a new device of type **Metro Station / Platform** and choose:

| Setting | Notes |
|---|---|
| Station | All Metro stations. Monument is split into Platforms 1–2 and 3–4, as Nexus treats them separately. |
| Platform | Each platform shows its direction, or choose All platforms. |
| Only show trains to | Optional partial match, e.g. `Airport`. |
| Trains to show | 1–5. |
| Live updates | **Always** (within active hours, default 05:30–00:30) or **On demand**. |
| Poll interval | Seconds between fetches, minimum 20. |

## Device states
`status` (Live, No trains, Live data unavailable, Connection error, Stale, Idle, Outside active hours), `summary`, `stationName`, `platformDescription`, `trainCount`, `liveUpdatesActive`, `activeUntil`, `lastUpdate`, and for each train 1–5: `nextNDestination`, `nextNDueIn`, `nextNDueText`, `nextNTime`, `nextNScheduled`, `nextNDelayMins`, `nextNPlatform`, `nextNLastSeen`, `nextNTrain`.

## Actions
- **Start Live Updates** – poll for a set number of minutes
- **Stop Live Updates**
- **Refresh Now**

## Triggers
- **Train Due Within** – fires once per train when it's within X minutes, optionally filtered by destination
- **Live Data Unavailable** – fires once per outage, when the feed is empty network-wide or can't be reached

## Data source
Live data comes from the community [Tyne and Wear Metro API proxy](https://metro.hopperelec.co.uk/api/) by hopperelec, which relays the Nexus real-time feed used by the Pop app. This plugin isn't affiliated with Nexus or the proxy's author. Please keep poll intervals sensible.

Nexus sometimes switches its real-time feed off during major disruption; the plugin reports this as **Live data unavailable**.

## Licence
MIT – see [LICENSE](LICENSE).
