#! /usr/bin/env python
# -*- coding: utf-8 -*-
"""
Tyne and Wear Metro - Indigo plugin
Live departure times for a chosen Metro station / platform.

Data source: the community Tyne and Wear Metro API proxy
(https://metro.hopperelec.co.uk/api/), which relays the same Nexus real-time
feed used by the Pop app. Nexus' own endpoint now requires an app bearer
token, so the proxy is the practical route. It refreshes upstream every ~10 s,
so our polling never touches Nexus directly.

MIT License - Durosity
"""

import time
import datetime

import indigo  # noqa
import requests

from stations import STATIONS

DEFAULT_API = "https://metro.hopperelec.co.uk/api/v1"
MAX_TRAINS = 5
MIN_POLL = 20
MAX_BACKOFF = 900          # seconds
FAILS_BEFORE_ERROR = 3     # consecutive failures tolerated quietly (proxy blips)
TICK_INTERVAL = 15         # local countdown refresh between polls
STALE_FEED_SECS = 180      # proxy heartbeat older than this = stale
NETWORK_CHECK_CACHE = 60   # seconds to reuse a network-wide train count
FEED_DOWN_STATUS = "Live data unavailable"
DEPARTED_GRACE = 90        # drop a train this long after its predicted time

# Trim the response down to what we actually use
PROPS = ",".join([
    "lastHeartbeat",
    "dueTimes.trn",
    "dueTimes.platform",
    "dueTimes.time",
    "dueTimes.status.timesAPI.plannedDestinations",
    "dueTimes.status.timesAPI.lastEvent",
    "dueTimes.status.geoAPI.destination",
    "dueTimes.status.geoAPI.lastSeen",
])


class Plugin(indigo.PluginBase):

    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs, **kwargs):
        super().__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs, **kwargs)
        self.debug = pluginPrefs.get("showDebugInfo", False)
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": f"Indigo-TWMetro/{pluginVersion} (+https://github.com/durosity/Indigo-TWMetro)",
            "Accept": "application/json",
        })
        self.runtime = {}   # dev.id -> runtime dict
        self._network_check = (0, None)   # (timestamp, train count) shared by all devices

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def startup(self):
        self.logger.debug("Tyne and Wear Metro plugin starting")

    def shutdown(self):
        self.session.close()

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        if not userCancelled:
            self.debug = valuesDict.get("showDebugInfo", False)
            self.logger.info(f"Debug logging {'enabled' if self.debug else 'disabled'}")

    def deviceStartComm(self, dev):
        dev.stateListOrDisplayStateIdChanged()
        self.runtime[dev.id] = {
            "next_poll": 0,
            "next_tick": 0,
            "active_until": 0,
            "was_active": None,
            "trains": [],
            "heartbeat": None,
            "fail": 0,
            "error_logged": False,
            "feed_down": False,   # True while the network-wide feed is empty or unreachable
            "fired": {},          # trigger.id -> set(trn)
        }
        p = dev.pluginProps
        self.updateStates(dev, [
            {"key": "stationName", "value": self._station_name(p.get("station", ""))},
            {"key": "platformDescription", "value": self._platform_desc(p.get("station", ""), p.get("platform", "all"))},
        ])
        self.logger.debug(f"{dev.name}: started")

    def deviceStopComm(self, dev):
        self.runtime.pop(dev.id, None)

    def runConcurrentThread(self):
        try:
            while True:
                now = time.time()
                for dev_id, rt in list(self.runtime.items()):
                    try:
                        dev = indigo.devices[dev_id]
                    except KeyError:
                        continue
                    if not dev.enabled:
                        continue
                    active = self._is_active(dev, rt, now)
                    if active != rt["was_active"]:
                        self._active_changed(dev, rt, active)
                    if active and now >= rt["next_poll"]:
                        self._poll(dev, rt)
                    elif active and now >= rt["next_tick"]:
                        self._publish(dev, rt)
                self.sleep(1)
        except self.StopThread:
            pass

    # ------------------------------------------------------------------
    # Config UI
    # ------------------------------------------------------------------
    def stationList(self, filter="", valuesDict=None, typeId="", targetId=0):
        return [(code, name) for code, (name, _) in sorted(STATIONS.items(), key=lambda x: x[1][0])]

    def platformList(self, filter="", valuesDict=None, typeId="", targetId=0):
        code = (valuesDict or {}).get("station", "")
        items = [("all", "All platforms")]
        if code in STATIONS:
            for num, helper in sorted(STATIONS[code][1].items()):
                items.append((str(num), f"Platform {num} - {helper}"))
        return items

    def stationChanged(self, valuesDict, typeId="", devId=0):
        valuesDict["platform"] = "all"
        return valuesDict

    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        errors = indigo.Dict()
        code = valuesDict.get("station", "")
        plat = valuesDict.get("platform", "all")
        if code not in STATIONS:
            errors["station"] = "Choose a station."
        elif plat != "all" and int(plat) not in STATIONS[code][1]:
            errors["platform"] = "That platform isn't valid for this station."

        try:
            if int(valuesDict.get("pollInterval", 30)) < MIN_POLL:
                errors["pollInterval"] = f"Minimum is {MIN_POLL} seconds."
        except ValueError:
            errors["pollInterval"] = "Enter a whole number of seconds."

        if valuesDict.get("updateMode") == "always":
            for f in ("activeStart", "activeEnd"):
                if self._parse_hhmm(valuesDict.get(f, "")) is None:
                    errors[f] = "Use 24-hour HH:MM, e.g. 05:30."

        if errors:
            return False, valuesDict, errors

        valuesDict["address"] = code if plat == "all" else f"{code} P{plat}"
        return True, valuesDict

    # ------------------------------------------------------------------
    # Activity window
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_hhmm(text):
        try:
            h, m = text.strip().split(":")
            h, m = int(h), int(m)
            if 0 <= h < 24 and 0 <= m < 60:
                return h * 60 + m
        except (ValueError, AttributeError):
            pass
        return None

    def _is_active(self, dev, rt, now):
        p = dev.pluginProps
        if p.get("updateMode", "always") == "onDemand":
            return now < rt["active_until"]
        if now < rt["active_until"]:       # manual start overrides hours
            return True
        start = self._parse_hhmm(p.get("activeStart", "00:00")) or 0
        end = self._parse_hhmm(p.get("activeEnd", "00:00")) or 0
        if start == end:
            return True
        t = datetime.datetime.now()
        cur = t.hour * 60 + t.minute
        if start < end:
            return start <= cur < end
        return cur >= start or cur < end   # window crosses midnight

    def _active_changed(self, dev, rt, active):
        rt["was_active"] = active
        until = ""
        if rt["active_until"] > time.time():
            until = datetime.datetime.fromtimestamp(rt["active_until"]).strftime("%H:%M")
        if active:
            rt["next_poll"] = 0
            self.updateStates(dev, [
                {"key": "liveUpdatesActive", "value": True},
                {"key": "activeUntil", "value": until},
            ])
            self.logger.debug(f"{dev.name}: live updates active")
        else:
            rt["trains"] = []
            rt["fired"] = {}
            idle = "Idle" if dev.pluginProps.get("updateMode") == "onDemand" else "Outside active hours"
            self._publish(dev, rt, status_override=idle)
            self.updateStates(dev, [
                {"key": "liveUpdatesActive", "value": False},
                {"key": "activeUntil", "value": ""},
            ])
            self.logger.debug(f"{dev.name}: live updates stopped ({idle})")

    # ------------------------------------------------------------------
    # Fetching
    # ------------------------------------------------------------------
    def _poll(self, dev, rt):
        p = dev.pluginProps
        code = p.get("station", "")
        plat = p.get("platform", "all")
        base = self.pluginPrefs.get("apiBaseUrl", DEFAULT_API).rstrip("/") or DEFAULT_API
        url = f"{base}/due-times/station/{code}" if plat == "all" else f"{base}/due-times/platform/{code};{plat}"
        interval = max(MIN_POLL, int(p.get("pollInterval", 30) or 30))

        try:
            self.logger.debug(f"{dev.name}: GET {url}")
            resp = self.session.get(url, params={"props": PROPS}, timeout=15)
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            rt["fail"] += 1
            reason = self._short_error(exc)
            if rt["fail"] < FAILS_BEFORE_ERROR:
                # Likely a momentary blip: retry soon and keep counting down the last data
                rt["next_poll"] = time.time() + MIN_POLL
                self.logger.debug(f"{dev.name}: fetch failed ({reason}), retry {rt['fail']} in {MIN_POLL}s")
                return
            backoff = min(interval * (2 ** (rt["fail"] - FAILS_BEFORE_ERROR + 1)), MAX_BACKOFF)
            rt["next_poll"] = time.time() + backoff
            if not rt["error_logged"]:
                self.logger.error(f"{dev.name}: couldn't fetch Metro times after {rt['fail']} attempts "
                                  f"({reason}). Retrying every {backoff // 60:.0f}+ min until it recovers.")
                rt["error_logged"] = True
                self._set_feed_down(dev, rt, True, log=False)
            else:
                self.logger.debug(f"{dev.name}: fetch failed again ({reason}); next try in {backoff}s")
            self._publish(dev, rt, status_override="Connection error")
            dev.setErrorStateOnServer("unavailable")
            return

        if rt["error_logged"]:
            self.logger.info(f"{dev.name}: connection to Metro data restored")
            rt["feed_down"] = False   # re-evaluated below without a duplicate log line
        rt["fail"] = 0
        rt["error_logged"] = False
        rt["next_poll"] = time.time() + interval
        dev.setErrorStateOnServer(None)

        hb = data.get("lastHeartbeat") or {}
        rt["heartbeat"] = hb.get("endedAt")
        raw = data.get("dueTimes") or []

        # An empty station could be quiet, or Nexus could have switched the whole
        # feed off (common during major disruption). Check the network to tell apart.
        if not raw:
            network_trains = self._network_train_count(base)
            self._set_feed_down(dev, rt, network_trains == 0)
        else:
            self._set_feed_down(dev, rt, False)

        rt["trains"] = self._parse_trains(raw, code, plat, p.get("destinationFilter", ""))
        self._publish(dev, rt)

    @staticmethod
    def _short_error(exc):
        """One-line reason without the long request URL."""
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            return f"proxy returned HTTP {exc.response.status_code}"
        if isinstance(exc, requests.Timeout):
            return "request timed out"
        if isinstance(exc, requests.ConnectionError):
            return "couldn't connect to proxy"
        if isinstance(exc, ValueError):
            return "invalid response from proxy"
        return str(exc)

    def _network_train_count(self, base):
        """Number of trains the feed knows about network-wide, or None if unknown.
        Cached briefly so several devices polling together make one request."""
        stamp, count = self._network_check
        if time.time() - stamp < NETWORK_CHECK_CACHE:
            return count
        try:
            resp = self.session.get(f"{base}/trains", params={"props": "trains.keys,lastHeartbeat"}, timeout=15)
            resp.raise_for_status()
            trains = resp.json().get("trains")
            count = len(trains) if trains is not None else None
        except (requests.RequestException, ValueError) as exc:
            self.logger.debug(f"Network train check failed: {exc}")
            count = None   # unknown: don't claim the feed is down
        self._network_check = (time.time(), count)
        self.logger.debug(f"Network-wide train count: {count}")
        return count

    def _set_feed_down(self, dev, rt, down, log=True):
        """Track feed-down transitions; log and fire the trigger only on change."""
        if down == rt["feed_down"]:
            return
        rt["feed_down"] = down
        if down:
            if log:
                self.logger.warning(f"{dev.name}: no trains anywhere on the network - "
                                    f"Nexus live data appears to be switched off")
            self._fire_unavailable(dev)
        elif log:
            self.logger.info(f"{dev.name}: Nexus live data is back")

    def _parse_trains(self, items, code, plat, dest_filter):
        trains = []
        flt = dest_filter.strip().lower()
        for item in items:
            t = item.get("time") or {}
            pred = t.get("actualPredictedTime")
            if pred is None:
                continue
            status = item.get("status") or {}
            geo = status.get("geoAPI") or {}
            times = status.get("timesAPI") or {}
            dest = geo.get("destination") or self._dest_from_plan(times.get("plannedDestinations") or [], pred)
            if flt and flt not in (dest or "").lower():
                continue
            trains.append({
                "trn": str(item.get("trn", "")),
                "platform": str(item.get("platform", plat if plat != "all" else "")),
                "dest": dest or "Unknown",
                "pred": pred / 1000.0,
                "sched": (t.get("actualScheduledTime") or 0) / 1000.0 or None,
                "server_due": t.get("dueIn", 0),
                "fetched": time.time(),
                "last_seen": self._last_seen(times.get("lastEvent"), geo.get("lastSeen")),
            })
        trains.sort(key=lambda x: x["pred"])
        return trains

    @staticmethod
    def _dest_from_plan(plan, pred_ms):
        """Destination applying at our stop: last planned leg that starts at/before our predicted time."""
        best = None
        for leg in plan:
            start = (leg.get("from") or {}).get("time") or 0
            if start <= pred_ms + 60000 or best is None:
                best = leg.get("name")
        return best

    @staticmethod
    def _last_seen(event, geo_seen):
        ev = event or {}
        loc = ev.get("location") or {}
        if ev.get("type") and loc.get("station"):
            kind = ev["type"].capitalize()
            return f"{kind} {loc['station']} P{loc.get('platformNumber', '?')}"
        g = geo_seen or {}
        if g.get("type") and g.get("station"):
            return f"{g['type'].capitalize()} {g['station']} P{g.get('platformNumber', '?')}"
        return ""

    # ------------------------------------------------------------------
    # Publishing states (also used for the local countdown tick)
    # ------------------------------------------------------------------
    def _publish(self, dev, rt, status_override=None):
        now = time.time()
        rt["next_tick"] = now + TICK_INTERVAL
        n_show = min(MAX_TRAINS, int(dev.pluginProps.get("numTrains", 3) or 3))

        # Drop trains that have long gone
        rt["trains"] = [t for t in rt["trains"] if now - t["pred"] < DEPARTED_GRACE]
        trains = rt["trains"][:n_show]

        states = []
        summary_bits = []
        for i in range(1, MAX_TRAINS + 1):
            if i <= len(trains):
                t = trains[i - 1]
                due = self._live_due(t, now)
                text = self._due_text(due)
                delay = round((t["pred"] - t["sched"]) / 60) if t["sched"] else 0
                states += [
                    {"key": f"next{i}Destination", "value": t["dest"]},
                    {"key": f"next{i}DueIn", "value": due},
                    {"key": f"next{i}DueText", "value": text},
                    {"key": f"next{i}Time", "value": self._hhmm(t["pred"])},
                    {"key": f"next{i}Scheduled", "value": self._hhmm(t["sched"]) if t["sched"] else ""},
                    {"key": f"next{i}DelayMins", "value": max(0, delay)},
                    {"key": f"next{i}Platform", "value": t["platform"]},
                    {"key": f"next{i}LastSeen", "value": t["last_seen"]},
                    {"key": f"next{i}Train", "value": t["trn"]},
                ]
                summary_bits.append(f"{text} {t['dest']}")
            else:
                states += [
                    {"key": f"next{i}Destination", "value": ""},
                    {"key": f"next{i}DueIn", "value": -1},
                    {"key": f"next{i}DueText", "value": ""},
                    {"key": f"next{i}Time", "value": ""},
                    {"key": f"next{i}Scheduled", "value": ""},
                    {"key": f"next{i}DelayMins", "value": 0},
                    {"key": f"next{i}Platform", "value": ""},
                    {"key": f"next{i}LastSeen", "value": ""},
                    {"key": f"next{i}Train", "value": ""},
                ]

        if status_override:
            status = status_override
        elif rt["feed_down"]:
            status = FEED_DOWN_STATUS
        elif rt["heartbeat"] and now - rt["heartbeat"] / 1000.0 > STALE_FEED_SECS:
            status = "Stale"
        elif not trains:
            status = "No trains"
        else:
            status = "Live"

        summary = ", ".join(summary_bits) if summary_bits else status
        states += [
            {"key": "status", "value": status},
            {"key": "summary", "value": summary},
            {"key": "trainCount", "value": len(trains)},
        ]
        if status_override is None:
            states.append({"key": "lastUpdate", "value": datetime.datetime.now().strftime("%H:%M:%S")})

        # Sensor value = minutes to next train (-1 when none) for HomeKit / triggers
        if trains:
            due1 = self._live_due(trains[0], now)
            states.append({"key": "sensorValue", "value": due1,
                           "uiValue": f"{self._due_text(due1)} {trains[0]['dest']}"})
            dev.updateStateImageOnServer(indigo.kStateImageSel.SensorOn)
        else:
            states.append({"key": "sensorValue", "value": -1, "uiValue": status})
            dev.updateStateImageOnServer(indigo.kStateImageSel.SensorOff)

        self.updateStates(dev, states)
        self._check_due_triggers(dev, rt, now)

    @staticmethod
    def _live_due(t, now):
        """Keep the server's Arrived/Delayed codes; otherwise count down from the predicted time."""
        if t["server_due"] in (-1, -2) and now - t["fetched"] < 120:
            return t["server_due"]
        return max(0, round((t["pred"] - now) / 60))

    @staticmethod
    def _due_text(due):
        return {-2: "Delayed", -1: "Arrived", 0: "Due"}.get(due, f"{due} min")

    @staticmethod
    def _hhmm(ts):
        return datetime.datetime.fromtimestamp(ts).strftime("%H:%M") if ts else ""

    def updateStates(self, dev, states):
        # Only push what changed to keep the event log and DB quiet
        changed = [s for s in states
                   if dev.states.get(s["key"]) != s["value"]
                   or ("uiValue" in s and dev.states.get(f"{s['key']}.ui") != s["uiValue"])]
        if changed:
            dev.updateStatesOnServer(changed)

    # ------------------------------------------------------------------
    # Triggers
    # ------------------------------------------------------------------
    def _check_due_triggers(self, dev, rt, now):
        current = {t["trn"] for t in rt["trains"]}
        for trig in indigo.triggers.iter("self.trainDue"):
            if not trig.enabled or int(trig.pluginProps.get("deviceId", 0) or 0) != dev.id:
                continue
            try:
                within = int(trig.pluginProps.get("minutes", 5))
            except ValueError:
                continue
            flt = trig.pluginProps.get("destinationFilter", "").strip().lower()
            fired = rt["fired"].setdefault(trig.id, set())
            fired &= current   # forget trains that have gone
            for t in rt["trains"]:
                if t["trn"] in fired or (flt and flt not in t["dest"].lower()):
                    continue
                due = self._live_due(t, now)
                if 0 <= due <= within or due == -1:
                    fired.add(t["trn"])
                    self.logger.debug(f"{dev.name}: firing '{trig.name}' for train {t['trn']} to {t['dest']}")
                    indigo.trigger.execute(trig)
                    break   # one fire per evaluation

    def _fire_unavailable(self, dev):
        for trig in indigo.triggers.iter("self.feedUnavailable"):
            if trig.enabled and int(trig.pluginProps.get("deviceId", 0) or 0) == dev.id:
                indigo.trigger.execute(trig)

    # ------------------------------------------------------------------
    # Actions & menu
    # ------------------------------------------------------------------
    def actionStartLive(self, action, dev):
        rt = self.runtime.get(dev.id)
        if rt is None:
            return
        try:
            mins = max(1, int(action.props.get("minutes", 15)))
        except ValueError:
            mins = 15
        rt["active_until"] = time.time() + mins * 60
        rt["next_poll"] = 0
        rt["was_active"] = None   # re-announce so activeUntil is refreshed
        self.logger.info(f"{dev.name}: live updates on for {mins} min")

    def actionStopLive(self, action, dev):
        rt = self.runtime.get(dev.id)
        if rt is None:
            return
        rt["active_until"] = 0
        self.logger.info(f"{dev.name}: live updates stopped")

    def actionRefresh(self, action, dev):
        rt = self.runtime.get(dev.id)
        if rt is not None:
            self._poll(dev, rt)

    def actionControlUniversal(self, action, dev):
        if action.deviceAction == indigo.kUniversalAction.RequestStatus:
            self.actionRefresh(action, dev)

    def menuRefreshAll(self):
        for dev_id, rt in list(self.runtime.items()):
            rt["next_poll"] = 0
        self.logger.info("Refreshing all Metro devices")

    def menuToggleDebug(self):
        self.debug = not self.debug
        self.pluginPrefs["showDebugInfo"] = self.debug
        self.logger.info(f"Debug logging {'enabled' if self.debug else 'disabled'}")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _station_name(code):
        return STATIONS.get(code, ("", {}))[0]

    @staticmethod
    def _platform_desc(code, plat):
        if plat == "all" or code not in STATIONS:
            return "All platforms"
        helper = STATIONS[code][1].get(int(plat), "")
        return f"Platform {plat} - {helper}" if helper else f"Platform {plat}"
