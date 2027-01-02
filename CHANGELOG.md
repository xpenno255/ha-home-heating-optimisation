# Changelog

Remaining commissioning and roadmap work is tracked in the [GitHub backlog index (#12)](https://github.com/xpenno255/ha-home-heating-optimisation/issues/12). Every 0.6.x release is a commissioning prerelease: software validation is complete, physical commissioning is not.

## 0.48.0 - RealFeel boost

- **A little warmer on raw, windy days.** While the weather service's "feels like" temperature is below the outdoor temperature, a room applies more of its comfort correction: so many percentage points for each degree, up to a maximum. On a calm day nothing is added. See [RealFeel boost](docs/room-control.md#realfeel-boost).
- Two things turn it on: the sensor, in the new **RealFeel boost** options, and each room's new number **Control RealFeel points**. Both start off. 5 points is a fair first try.
- Warm-ups aim for the raised target. Nights, and rooms outside their operating window, keep their scheduled temperature.
- Nothing is added when the sensor has not been heard for 3 hours, and nothing is ever taken away.
- With it off, nothing changes.

## 0.47.0 - warm-ups that know the weather, and nights

For a house whose Living room reached its target two and a half hours late on a freezing morning.

- **The morning warm-up eases off by the rooms, not by the clock.** The water used to be let down to 44 °C by ten minutes before the rooms were due, however short they still were. It now stays hot until they are nearly there, and then comes down to the water that holds them in that day's weather. See [the water that holds the rooms](docs/gentle-heating.md#the-water-that-holds-the-rooms).
- **The start allows for the cold.** A start from cold is given about 5 % more time for each degree below 8 °C instead of 2 %. Each room's past warm-ups count for more the nearer their weather was to today's, so a late cold morning makes the next cold morning start earlier, not a mild one. What was learnt before is kept and worked out again.
- **No more settling a few tenths short in the cold.** After a warm-up, and all day, the water goes up to what holds the main rooms in this weather, from a shortfall of 0.1 °C. One figure per main room is learnt for it.
- **Gentle heating at night**, a new switch that is off by default. On, gentle heating also runs at night and for rooms outside their operating window, and holds them at their scheduled temperature without the comfort correction. Longer burns and steadier rooms, for some more gas. See [the night](docs/gentle-heating.md#the-night).
- **A small room that starts first no longer ends the hot warm-up for the big one.**
- **An open window during a warm-up before a room's operating window** made HHO send the window temperature and the schedule in turn, every few seconds. It now sends the window temperature once and keeps it, and a thermostat turned by hand in that time is left alone.
- **No false "boiler did not light".** With hot water left by a warm-up and one small radiator open, the boiler rightly stays off for a while. That ended gentle heating after 15 minutes; it now gets 45, if the zone valve and a radiator are known to be open.
- Tested against a simulated house fitted to twelve nights, not yet on a real morning.

## 0.46.0 - at-home mode

- **A weekday heated like a Saturday**, for a bank holiday or a day off. Turn on `input_boolean.at_home_mode` and the rooms chosen for it follow Saturday's times and temperatures. Each room has a new switch, **Control at home enabled**, off by default. See [at-home mode](docs/room-control.md#at-home-mode).
- Turned on before 18:00 it covers that day; from 18:00 it covers the next day too, morning warm-up included. It turns itself off at the midnight that ends its last day, and is remembered after a restart.
- Evohome keeps its own weekly schedule. A zone that goes back to it for a moment is not taken for a target set by hand.
- With the new switches off, nothing changes.

## 0.45.2 - ready for RAMSES RF 0.61.8 and later

- **Radiator valves are read directly.** From 0.61.8, RAMSES RF converts a zone's heat demand to the figure on the Evohome screen: a valve that is open 30 % or less reads 0. HHO would have taken open radiators for shut ones. It now reads each zone's radiator valves themselves and takes the most open one, which is the same in every version. There is nothing to set. See [radiator valves](docs/source-identity.md#radiator-valves).
- The control report lists the sensors used for each room as `valve_sensors`. If a valve's sensor is missing or disabled, the zone's own figure is used and the log says so.
- With RAMSES RF 0.61.7, nothing changes.

## 0.45.1 - no more very short burns

Gentle heating sometimes lit the boiler for a minute or less: about 1 burn in 25 in a real house. Three causes, all fixed.

- **The flame waits for the radiators.** Valves open a minute or two after they are told to, and the boiler lights within seconds. A burn now holds the flame back until one reads open, for five minutes at the most. Most burns have one open already and wait for nothing. The sensor shows `waiting_for_radiators`.
- **Hot water left standing in the pipes**, after a cylinder run for instance, is given time to go first. Lit into it, the boiler stopped at once and then kept itself off for minutes. The least length of a burn now counts from the flame, not from the decision to light it.
- **At a scheduled rise** the rooms' new targets arrive some seconds after the time itself. In between, every warm room was shut for ten minutes, just as a burn began.
- Short flames are also counted when Evohome's call for heat is not heard, so the boiler cannot go on cycling unnoticed.
- With gentle heating off, nothing changes.

## 0.45.0 - a switch for deep cold

- **Gentle heating deep cold**, a switch that is off by default. On, it lets gentle heating go over its usual highest water temperature (by up to 3 °C) and power (50 % where the lowest is 31 %) while a main room is 0.5 °C or more short of its target, and back again as the room recovers. It works at once and is remembered after a restart. The gentle heating sensor shows whether it is `off`, `ready` or `in_use`. See [deep cold](docs/gentle-heating.md#deep-cold).
- Tested in simulation, not yet in a real house. With the switch off, nothing changes.

## 0.44.0 - gentle heating holds the rooms in cold weather

- **Warmer water while a main room is short.** In cold weather one gentle burn can last all day, and the water temperature was only adjusted between burns. It now follows the main rooms' shortfall within a burn, a degree every 5 minutes, and comes down again once the rooms are over their targets.
- **Quicker, measured extra power.** The boiler may still give up to 10 points over its lowest power, now once the flame has been on for 10 minutes instead of after half an hour or more for each step, and only as much as the water needs. The highest water temperature and power are the same as before.
- A top-up no longer counts as a reason for more power, and nor does a main room whose radiator is closed.
- Tested in simulation, not yet on a cold day in a real house. With gentle heating off, nothing changes.

## 0.43.0 - gentle heating

- **Gentle heating**, off by default: long burns at the boiler's lowest power and pauses in which the pump keeps warm water moving, so radiators stay evenly warm. After the night it warms up in one long, hot burn that keeps the boiler condensing and has eased off before the rooms are due, so the radiators are not hot when you get up. Its power and how far it eases off can be set. A main room still short at its scheduled time goes on warming gently for up to 2 hours. Turned on in the options, it has a mode of its own: *shadow* shows what it would do, *active* runs the boiler and the rooms. See [gentle heating](docs/gentle-heating.md).
- **Warm-ups are learnt.** Each room learns how long it needs, and starts earlier when it is colder outside, and when more rooms are below their target. After the night it waits for the hot water to finish. The sensor shows what was expected and what it took.
- **Hot water runs have the boiler to themselves.** Radiators are turned down for the run, at night and in cold rooms too, and come back after 75 minutes at the latest (2 hours for a high target). Rooms start again as soon as the boiler has finished, instead of waiting for the valve's late "off". Warm-ups are planned round how long the cylinder will really take.
- **More power for hot water**, off by default: a higher power limit and flow temperature while the return is cool, easing off as it warms. The end of a run can have a warmer return, so it does not dawdle. The hotter flow target comes and goes with it at once, without the usual ten-minute wait between changes. A power limit stored in the boiler can be raised for the run; it is saved first and always put back, after a restart too.
- Normal control still heats the cylinder and holds the night temperatures. It takes over by itself when a reading is missing, Evohome is away or off, or something goes wrong. After a fault gentle heating stays off, with a notification, until you choose Active again. A radiator valve that is not heard to open is judged by the water before it counts as shut.
- With gentle heating off, nothing changes.

## 0.42.1 - no gap in heating between two rises close together

- In the hour before a scheduled rise, a room was handed back to its schedule even when it was still too cold. It now keeps being heated until it is within 0.1 °C of its target, or until its next warm-up starts. A room already handed back is picked up again only when it is at least 0.3 °C short.
- This applies only where HHO runs the warm-ups. Changes made by hand, open windows, holiday mode and Evohome being away or off still come first.

## 0.42.0 - the AI advisor is gone

The AI advisor is gone: its reports, questions, recommendations, notifications, nine actions, three sensors and options page. Heating control is unchanged.

- Nothing needs doing when you upgrade. Saved reports stay on disk, and old advisor entries in the journal can still be read.
- Automations or dashboards that use the advisor's actions or sensors need those parts removed.

## 0.41.0 - safer when something fails, warm-ups learnt from the right target, far less writing to disk

This release follows an independent review of the whole integration. There are no new settings to fill in, and settings, learnt values and history carry over.

### Rooms

- **Braking near the goal.** A warm room whose air is climbing gives up its push before it reaches the goal, so the radiator's stored heat does less overshooting. Each room has its own **Predictive braking enabled** switch, off by default.
- Small movements of the goal (0.1 °C, from the comfort offset) no longer restart predictive maintenance or braking. Both also work in a room with no occupancy sensor of its own, using whether anyone is home, and the room report says when its checks are too far apart for them.
- A room sensor that dies while the room is warming or cooling no longer leaves the room too warm or too cold. Learning of the gap between the two sensors stops after 30 minutes without a sign of life, and the stand-in uses the last gap known to be sound.
- A sensor that has gone quiet (30 minutes to 3 hours) no longer holds up a window setback or handing the room back to its schedule. When a write is held up, the journal says why. If the sensor is still quiet when the window closes, the room goes back to its schedule.
- A command that timed out but reached the controller anyway is recognised as HHO's own, not taken for someone turning the dial. A command that shows no effect is sent once more.
- An early pre-heat takes the away setback into account, and a phone losing its location for less than 10 minutes no longer resets the away timer.
- When the cloud schedule has not updated for over an hour, the controller's own schedule is used, for the next warm-up as well.
- A room whose checks fail three times running shows `failed` and raises a repair, instead of quietly standing still.
- Heat spreading no longer builds up while a room is braking.

### Warm-ups

- **Warm-up pace is learnt from the room's own goal.** It was learnt from the zone setpoint, which includes HHO's pushes and, in a room with its own sensor, is in the thermostat's terms. That made some rooms look faster than they are. Fragments of warm-ups after a restart are no longer counted.
- Leads already learnt are handed over to the new pace across four arrivals, once a room has four warm-ups measured the new way. Start times change gradually.
- A pre-heat with at least 30 minutes of useful heating before a hot water charge starts on time and carries on, instead of waiting for the charge to end.
- One room's bad data no longer stops planning or learning for the others.

### Boiler and hot water

- **The weekly 60 °C session** can start late if at least 45 minutes remain, repeats a raise that was not confirmed, and raises a repair if it did not complete.
- Putting the hot water target back to normal is retried until it is confirmed.
- If the outdoor temperature or the maximum flow goes missing, the flow is held and then worked out from a cautious assumption, instead of being left to the boiler dial. A repair is raised after an hour.
- A flow target set by hand lasts for the whole hold period, and `hold` really holds. A target or maximum below the heating minimum is respected as "off".
- A minimum burn period is put back promptly after a restart.
- Daily energy totals keep what was used across gaps of up to an hour.
- Removed: the unused hot water return-ceiling option.

### Starting, stopping and safety

- **Heating control starts even when MQTT is late or down.** Before, the whole integration failed to load. MQTT is retried every 10 seconds.
- Deleting the old integrations HHO replaced no longer blocks control.
- Renamed entities are followed in every settings section, and a renamed meter keeps its history. Renaming a room is passed on to its controller.
- **Services that hand over, roll back, import or migrate now need an administrator and `confirm: true`.** `set_preheat_lead`, `reload_house_model` and the text of household notes need an administrator. Automations that run by themselves are not affected by the administrator check. Check any script of your own that calls them.
- The errors about an "unknown job listener" at shutdown are gone.

### Storage and reports

- **The journal and heating history are kept in daily files that are only added to.** Each save rewrote the whole file, which on the author's system was estimated at about 26 GB a day. Rare events (pre-heats, overrides, hot water) keep their full 30 days however busy the rest is.
- HHO adds far less to the Home Assistant database: about 60 % less in a simulated day.
- The scorecard shows the heating gas expected for the day's weather, and splits comfort into "not short" and "over". Days with gaps in the data no longer give a misleading gas figure.
- The card says when a room is not controlled or its controller is not running, and no longer goes stale in a quiet house.
- Removed: the per-room analytics sensors (the figures are still in `get_report`) and the room and hot water trials. A trial that is running is put back to normal first.

### Going back

0.40.1 can be reinstalled and starts from its own journal and history files, which are left as they were at the update. It will not have the journal events and history recorded in between; settings and learnt values stay.

## 0.40.1 - a door closed overnight no longer sets a room back the next morning

- **Fix: doors and windows are followed around the clock.** A room outside its operating window, or switched off, on holiday or stood down, now still records an outside door or window opening and closing. Until now those checks stopped before the contact was looked at, so a door that closed overnight was only noticed when the room next started, and the close delay (15 minutes at the window setpoint) began then.
- A door left open overnight sets the room back as soon as its pre-heat or operating window starts, without waiting another open delay. A door shut shortly before the start keeps only what is left of its close delay. Short openings still change nothing, and nothing changes inside the operating window.
- Why: on 18 Dec the Kitchen bifold was open 19:20-22:40 and the Kitchen's window closed at 22:30. When its pre-heat began at 05:22 the next morning the Kitchen went to 10 °C until 05:38, 16 minutes taken from the warm-up.

## 0.40.0 - cycle-aware room forecasts and circulation monitoring in shadow mode

- Rooms with predictive maintenance enabled now record a shadow forecast using the observed timing of boiler calls. It compares the existing decision with an earlier comfort request and records the estimated operative temperature alongside the air goal.
- A separate circulation diagnostic records sustained mismatches between burner power and valve relay states, and high flow temperatures during heating or shortly after shutdown. Both additions are observation only.

## 0.39.1 - earlier predictive room maintenance

- Rooms with predictive maintenance enabled can respond up to 0.1 K above the air goal after two cooling steps of at least 0.1 K each and a repeated low reading. The 0.3 K maximum lift, normal forecast, occupancy checks and boiler settings are unchanged.

## 0.39.0 - predictive room maintenance and preheat recovery

- Each room has a **Predictive maintenance enabled** switch, off by default. During an occupied comfort period, a sustained fall over 20 to 30 minutes can raise the zone target by up to 0.3 K before the air falls 0.2 K below its goal. The forecast uses fresh readings from the room sensor. It respects the room's overdrive limit and leaves the learned hold and boiler settings unchanged.

- Preheating can start up to ten minutes earlier when the boiler regularly stops firing near the scheduled rise. The planner looks at the longest pause in the final half hour at the same local time over the previous seven days. It needs at least three days with recorded heating burns covering or bracketing that window. It excludes hot-water charges and gaps over 45 minutes. The median pause only adds time beyond the existing margin, delay and learned extra lead. A learned reduction in lead takes priority.
- Room checks now record brief arrivals between planning cycles. If the room slips below tolerance before the scheduled rise, heating assistance resumes until the reading is 0.1 K inside the band or reaches the goal. A brief arrival followed by a dip cannot teach a later start. The preheat sensor shows the additional minutes, first arrival, and whether the room slipped below tolerance or is recovering.

## 0.38.0 - preheat goal changes, residual warming and history

- A running warm-up follows schedule edits and air goal changes of at least 0.3 K. It keeps its start time, resets the arrival and peak, and records the original goal. A changed goal teaches nothing about the start time. A moved or cancelled rise releases the old plan.
- Rooms get no allowance for residual warming until the model has three observations. This also applies to previously stored fits with too few observations. After three observations the median still applies.
- Scheduled rises and recoveries from setbacks have separate lists of up to twelve per room each day. Each attempt tracks the air goal it started with. A superseding target marks an open attempt as changed, so a lower goal cannot make it appear successful. Completed historical days keep their original data.
- Equivalent Recorder and live samples within one second are combined during backfill. Active history holds up to 70,000 observations and the journal holds up to 32,000 events. Archive limits are unchanged.

## 0.37.0 - sensor watch: a room sensor that goes silent hands over to the thermostat, and you are told

- **A silent sensor is no longer believed.** A room is controlled from the air sensor chosen for it. Until now the thermostat's own reading stood in only when that sensor was *unavailable*. A sensor whose battery has died usually keeps its last value in Home Assistant, often for hours, and the room was held to a frozen number. Now a sensor that has given no sign of life for 3 hours (no change in its temperature or in another of its measurements such as humidity, and no radio contact time) is treated the same way, and is taken back the moment it reports again. The limit is yours to set, and the watch can be switched off: new options step **Room sensor watch**.
- **The stand-in reading is corrected.** The thermostat's sensor and the room's own differ by a steady amount (a valve head by the radiator against a sensor on a shelf: up to 0.9 K here). The room already keeps that difference, the sensor gap. While the thermostat stands in, the gap is added to its reading and is itself left alone, so the room is held where it was held before its sensor stopped. This applies to an unavailable sensor too, including the minutes after a restart. With no gap on record the thermostat's reading is used as it is, as before.
- **You are told.** One repairs issue, a notification and an event (`home_heating_optimisation_room_sensor_silent`) once a room has run on the stand-in reading for 30 minutes; taken back, with `..._room_sensor_recovered`, when the sensor has been back for two minutes. Short drop-outs, as after a restart, pass without one.
- **Low batteries.** The battery level entity on the sensor's own device is read: at or under 20 % raises its own repairs issue, notification and event (`..._room_sensor_battery_low`), taken back once the level is 5 points above the line again. 0 turns it off.
- **Seen where you look.** The rooms card shows a line on the room ("Room sensor unavailable · using the thermostat", "Room sensor battery 18%"), the control report has a `sensors` block with each room's sensor, when it was last heard, its battery and any alert, each room's data carries `air_sensor`, `air_heard_at`, `air_standin` and `air_standin_reason`, and the journal has a new kind, `sensor_watch`.
- Why three hours: over 22 Nov - 6 Dec the longest any room sensor here went without one of its measurements changing was 23 minutes (the three Govee H5075), 79 minutes (the four Sonoff SNZB-02P) and 98 minutes (an Evohome sensor, at night).
- Not changed: while a room runs on a stand-in reading the pre-heat planner still does not plan from it, so that room gets no pre-heat until its sensor is back; and the push is still frozen for the first 30 minutes of a stand-in.
- After a restart of Home Assistant every sensor counts as heard at the restart, so a sensor that died before it is caught three hours after, not at once.

## 0.36.2 - a warm-up that arrives early no longer learns to start even earlier

- **Fix: the arrival learning looks at when the room arrived, not only at the switchpoint.** After each warm-up the learning adjusts that room's extra lead for that time of day. It judged only the temperature at the switchpoint, so a room that was within tolerance of its goal 40 minutes early and then sat 0.3 K under it was scored "short, start earlier". Starting earlier cannot close that gap, so the lead grew until it met its 60-minute limit. Now:
  - a room that arrived before the switchpoint and is short again at it (`sagged`) teaches nothing: that is the room not being held, which no start time cures;
  - a room that never arrived before the switchpoint (`late`) still learns to start earlier, as before;
  - a room on its goal at the switchpoint that got there more than 10 minutes before it (`early`) takes back learnt lead, the minutes beyond those 10. This only ever undoes extra lead: it never moves a start to later than the model's own plan, so mild days cannot make a room late in a cold spell. An overshoot at the switchpoint (`over`) still can, as before.
- **One line for "arrived".** A room counted as arrived within the comfort tolerance (0.3 K) of its goal but was held to 0.2 K at the switchpoint. Both now use the comfort tolerance.
- **The shortfall is turned into minutes at the model's pace, without the learnt lead in it.** The planned climb includes the learnt lead, so the same 0.3 K shortfall counted for more minutes the longer the lead had already grown (24 minutes instead of about 6 for the Living room on 4 Dec).
- **A room exactly on the line is on the line.** `20.6 - 20.4` is `0.2000000000000028` in floating point and was treated as outside 0.2 K; the shortfall is now rounded before it is compared.
- The journal's `scored` event carries `lead_lesson` (`late`, `over`, `early`, `on_time`, `sagged`, `unusable`) beside `lead_error_minutes`.
- Why: between 26 Nov and 4 Dec the Living room's 16:00 lead went 24 (set by hand) → 34.9 → 41.4 → 48.3 → 60.0 while the room arrived 32, 5 and 52 minutes early; the Spare room's 07:00 lead went 11.2 → 55.2 while it arrived 42 to 52 minutes early for a 0.5 K rise. Replayed over the 40 warm-ups scored on 1-6 Dec, every increase that followed an early arrival becomes a take-back or nothing; the six warm-ups that really were late still add lead, 1 to 6 minutes each.
- Not fixed here: the Living room sitting about 0.3 K under its goal between the end of the warm-up push and the switchpoint. That is a holding question, not a timing one.
- Leads already learnt are not changed by the update; set them with `set_preheat_lead`.

## 0.36.1 - a door or window opened for a moment no longer sets a room back

- **Fix: the close delay now only follows a setback that started.** A room goes to its window setpoint once an outside door or window has been open for the open delay (5 minutes), and stays there for the close delay (15 minutes) after it shuts. Until now the close delay started whenever the contact was seen open by a room check and then closed, however short the opening: a door opened for a few seconds put the room at 10 °C for 15 minutes. Now an opening shorter than the open delay changes nothing; the room carries on as before. The same applies in shadow, where the room's reason and `would_write` no longer report a setback after a short opening.
- Why: on 2 Dec at 07:26 the Kitchen bifold was open for 3 seconds and the Kitchen went to 10 °C until 07:42. Over 18 Nov - 2 Dec all 100 bifold openings were under 5 minutes, yet the Kitchen sat at 10 °C 15 times (about 3.5 hours), every time after an opening of 2-90 seconds that a room check happened to catch.
- The room keeps a new memory flag, `window_override_engaged`, so a restart during an opening does not lose it.

## 0.36.0 - the integration stands down while the Evohome controller is in away or off

- **The controller's system mode is the switch.** While `climate.controller` reports `away` or `heat_off` (set by the app, the controller or an automation such as the holiday one), nothing here writes to the heating: the rooms, the boiler flow setpoint, the warm-up boost and catch-up, the pre-heat planner, the heat-spreading lift and the hot water schedule all stand down, and Evohome runs on its own defaults. Set it back to Auto and everything resumes. No new setting: change the mode on the controller.
- **Going passive is immediate, resuming waits 5 minutes.** The holiday automation resets the mode to Auto for a minute before it sets Away; that flicker must not start a burst of writes. A controller that cannot be read (unavailable, unknown) changes nothing, so a radio drop-out neither starts nor ends a stand-down. The stand-down is also saved: after a restart on holiday, before the controller has reported its mode again, nothing is written.
- **What each part does.** A room goes to state `off` with the reason "Evohome controller is in away mode", releases an override of its own once (a zone's away setpoint is not taken for somebody turning the dial), and is outside its window for the overdrive, warm-up and catch-up. The boiler runs as in shadow whatever its mode select says (the select itself is not changed), so the boiler's own flow temperature applies; its trims and timers start afresh on the way in and out, as for a change of the select. A lowered minimum burn period is still put back. A pre-heat that had begun is marked interrupted and teaches nothing; no new one is planned. Hot water raises and stops nothing new, but a raised target is still restored and a hot water stop of ours may still be handed back early. Trials refuse to start and stop themselves.
- **Seen where you look.** The rooms card shows "Paused · Evohome away" (or off) along the top, the control overview carries `paused`, the control report a `system_mode` block, the daily scorecard `passive_hours`, and each change is journalled as a `mode_change` event for scope `system`.
- **Not handled yet:** eco, day off and custom. They leave the integration running as before.
- Not touched: the existing `input_boolean.holiday_mode` still makes the room policy hands-off as it did, and its automations still set and reset Away.

## 0.35.0 - a room can be pushed harder when it is under target, and a warm-up's start can be set by hand

- **A room's own overdrive strength.** Each room has a new number, "control overdrive strength" (0 to 3; 0 uses the house-wide strength in the warm-up settings). When set, it replaces the house-wide strength for the push **while the room is under its target only**: the easing-off above target is unchanged, and so is the limit. The hold is still fed by the house-wide push, so a stronger push does not also fill the hold faster. With 2.0 a room 0.3 K short is told 1.0 K more than its target instead of 0.5 K.
- **Set a warm-up's lead by hand.** New service `set_preheat_lead` (`room_id`, `time` of the switchpoint, `minutes` from -30 to 60) sets the extra lead the arrival learning keeps for that room at that time of day. The learning carries on from the value set: a room that then arrives over its goal starts later again. The journal records it as a `preheat` event `lead_set`.
- Why: over the evenings of 23-26 Nov the Living room was at least 0.2 K under its target for 689 minutes. For half of them Evohome was not calling the boiler, with the Living room valve at 73-85 %; Evohome's call follows the most-open valve steeply (a 36 % call at 60-80 % open, 62 % at 80-99 %), and the valve only reached fully open from 0.55 K short. That is the lingering sag the stronger push is for. But 44-79 % of the shortfall built up while the room was 0.45 K or more short, mostly between 16:00 and 18:00, when the boiler was already called 71-95 % of the time and the push was at its limit: more push does nothing there, an earlier start does. The learning had moved the 16:00 start 9.4 minutes in two days.
- A review of the first proposal (double the house-wide strength) found it would also have doubled how fast the hold builds, the mechanism that made the Living room swing on 21 Nov; hence the separate feed.

## 0.34.4 - the rooms card says "above · cooling", and two columns on narrower phones

- Rooms card: the grey chip for a room cooling to a lowered target now reads "0.9° above · cooling" instead of "0.9° to cool", and the one for heat spreading "0.4° above · spreading". "To cool" was read as "too cool", as if the room were cold.
- Two columns now start at a card width of 300 px (was 340 px). The dashboard that prompted 0.34.2's change gives the card a little under 340 px on the phone it is viewed on, so it still showed one room per row.
- Card only: no restart is needed for it, a reload of the dashboard is enough.

## 0.34.3 - a cooling mark is not ended by a room's start-up readings

- Rooms card: while a room is still starting up after a restart (state `no_data`), its readings neither end a cooling mark nor start one.
- Why: on the restart into 0.34.2 the Study's first cycle read 17.7 against a target of 17.6, a start-up value, before its real 18.3 against 17.7 a minute later. That looked like a room that had cooled, so its mark was dropped and the tile read "0.6° above" in orange.

## 0.34.2 - arrival learning learns when it should, and only from readings it can trust

- **Hot water no longer cancels nearly every lesson.** In 0.33.0 a pre-heat taught nothing whenever any hot-water wait was recorded, and a start latched on the control cycle after its planned minute records a wait of 0.1-0.7 minutes. Sixteen of the 21 starts journalled on 18-21 Nov carried such a wait; the three really held by hot water waited 2.3, 7.3 and 16.1 minutes. A start now counts as held back only when a hot water charge was running when it was due (`dhw_held`, recorded at the time) or it began more than 2 minutes late.
- **The temperature at the switchpoint is captured, not sampled.** The arrival is the room reading whose value changed nearest the switchpoint, taken from a bounded window around it, and each pre-heat is finalised once, 15 minutes after its switchpoint. Back-to-back switchpoints in one room are finished and scored independently.
- **Each pre-heat is learnt from exactly once.** Scored pre-heats are remembered over a restart (`scored_keys`), starts and hot-water holds are saved at once, and a pre-heat that was running across a restart before its arrival was captured is marked `interrupted`: reported, but not learnt from.
- **Warm-up events are deduplicated** before the 60-event limit is applied, on load and on merge; a store that shrinks is refitted.
- **A pre-heat needs a current room reading to begin.** A reading counts as current when there is physical evidence from the sensor's device within 45 minutes: the value changed, another measurement on the same device changed (humidity, temperature, pressure, illuminance, CO2), or the device reports when it was last heard on the radio. A state merely written again, and anything stamped at or before a restart, does not count. Without one the pre-heat waits (journal `waiting`), and is reported `not_started` if nothing arrives before the switchpoint. Rooms publish `air_evidence_at` and `air_evidence`; the room control path is unchanged.
- Within 0.2 K of the goal now counts as on time (was 0.1 K).
- Why: the planner added in 0.33.0 hardly ever learnt, and when it did it could learn from a stale reading or from the same morning twice.
- **Rooms card: two rooms side by side on a phone.** The card now shows two columns from a width of 340 px (was 430 px), with less padding and slightly smaller figures in the narrowest tiles. Measured on the live dashboard, a sections view gives the card 500 px on a wide window (two columns before and after), 336 px on a 1024 px window and about 396 px on a phone, where it showed one room per row. `columns: 1` in the card's settings keeps the single column.

## 0.34.1 - a cooling mark is not lost while a room sensor is silent

- Rooms card: a room marked as cooling to a lowered target keeps the mark through a cycle without a room reading. Only a reading within 0.15 K of the target, the target going back up or a pre-heat ends it.
- Why: on the restart into 0.34.0 the Bedroom, whose room sensor is a Zigbee one that is heard a little after Home Assistant starts, lost its mark on the first cycle and read "0.8° above" in orange for the rest of the away spell, while the seven other warm rooms correctly read "to cool".

## 0.34.0 - the rooms card tells cooling and spreading from an overshoot; back at work brings the away setback back

- **Rooms card: over the target is not always an overshoot.** A room is shown orange ("above") only when the heating put it there. Two other cases are now grey:
  - *Cooling.* When a room's comfort target is lowered by 0.25 K or more (a schedule step down, the away setback) while the room is warmer than the new target, the tile reads "2.2° to cool" until the room is within 0.15 K of it, the target goes back up, or a pre-heat takes the room over. The tooltip says whether the schedule or the away setback lowered it. The marks are kept over a restart.
  - *Spreading.* A room over its target while heat spreading holds its valve open reads "0.4° spreading".
- The Evohome line now shows the heat-spreading lift ("spreading +0.6") whenever it stands in for the overdrive in the target sent to Evohome; before, it showed the overdrive that was not being applied, so the line did not add up.
- The summary counts cooling and spreading rooms separately, and the top line shows "Away −1.0°" while the away setback is on ("Away heading home" while it is lifted for someone who left work).
- The overview sensor's rooms carry `spread`, `cooling` (`away`, `schedule` or none), `comfort` (the comfort target) and `away`; `house` carries `away_status` and `away_setback`.
- Why: the card compares the room with the target HHO is aiming at, which is right, but on 24 Nov the Living room read "2.2° above" at 23:00 and "1.2° above" at midnight only because the schedule had dropped from 20.0 to 18.0 at 22:30; in the same way every room turned further "above" whenever the away setback lowered the targets. Neither is the heating overshooting.
- **Away setback: back at work brings it back.** When the setback has lifted because someone left a work zone, it now returns once everyone who left has been back in a work zone for five minutes, at the depth it had reached (the clock for the deeper stage never stopped). Leaving again lifts it again. Until now the lift ran its full `resume_minutes` (90) whatever happened. A lift already running when this version starts keeps the old rule. The report's `away` block has `back_at_work_since`.
- Why: a walk out of the office at lunchtime heated an empty house at full target for an hour and a half. Such short exits turned out to be common. Five minutes rather than at once because a phone can cross the edge of a zone twice within a few minutes.

## 0.33.0 - a room's say over the flow temperature follows its radiator, and starts learn from arrivals

- **Say over the flow temperature.** The whole house shares one flow temperature, so a room now has a say over it in proportion to its radiator: full say from `flow_say_full_kw` (warm-up options, default 4 kW; 0 gives every room full say), less in proportion below that. This applies to three things: the demand correction is now driven by the most-open valve with each valve counted by its say (boiler data `weighted_demand`) instead of the plain most-open valve; a pre-heating room's lag behind its plan asks for flow by its say; and a room in catch-up raises the flow by its say.
- Why: on 24 Nov at 3.5 C outside the weather curve asked for 54.8 C and the target was 63 C, because the demand correction was at its +8 K maximum: the Spare Room (2.0 kW) is told about 3.5 K above its target to overcome its valve-head sensor, so its valve sits at 80-100 % all day and it was the most-open valve. One small radiator kept the whole house's water 8 K hotter, including an hour-long burn at 63-64 C from 07:19 while the Kitchen and Living room were already on target; they then overshot by 0.8-0.9 K.
- **Starts learn from arrivals.** Each pre-heat now records the room's temperature at the switchpoint. A room that was short starts earlier next time at that time of day, and one over its goal starts later: the shortfall is turned into minutes at the pace the plan climbed at, and a share of it (`arrival_gain` in the pre-heat options, default 0.5; 0 turns it off) goes into the next start, at most 20 minutes per arrival and between 30 minutes later and 60 minutes earlier in all. Within 0.1 K counts as on time; a start held back by hot water teaches nothing. The plan's line stretches or shrinks with the start. Pre-heat events carry `switch_temperature`, `lead_error_minutes` and `lead_bias_minutes`.
- Why: the planner did not learn from its own results. On 24 Nov the Living room was exactly on target at 07:00 and the Kitchen 0.3 K short, while the Utility and the Spare Room reached theirs 46-51 minutes late.

## 0.32.2 - spreading yields to a room that needs the heat

- While rooms at least 0.3 K short of the target they are being driven to (their pre-heat goal while pre-heating) add up to 3 kW of radiator or more, nothing is steered: every room is back on its ordinary overdrive and the flow floor is off. Spreading resumes, from nothing, once the rooms still 0.15 K short add up to less than that. One small room that is always a little short does not stop it. Report block `spread` has `yielding` and `yielding_to`; the journal records `spread_yielding`; the scorecard's `spread_hours` no longer counts time spent yielding.
- Why: the boiler's running time is Evohome's to give, so heat steered into rooms already on target is heat a short room does not get. On the evening of 23 Nov, the first with valve steering, the Living room sat 0.2-0.6 K under for nearly four hours after its 16:00 step, pushed with its valve at 69-100 %, while the Study, Max's room, the Hall, the Bedroom and the Utility ran 0.2-0.4 K warm; the burner fired for the same 40 % of the time as the evening before.

## 0.32.1 - the lead room is a radiator that can take the heat

- The lead is now the biggest radiator among the rooms within 0.15 K of the coolest against target, and the present lead gives way only to a radiator half as big again. In 0.32.0 it was simply the coolest room: on its first run it chose Max's room (1.8 kW, a valve that opens 13 points per degree) because it was a tenth cooler than the Living room (7.5 kW), which could never have earned the boiler its running time.

## 0.32.0 - valve steering

- While heat spreading is engaged, each room taking part is now *steered* to a valve opening: its told target is raised or lowered 0.3 K at a time, at most every 10 minutes, until the valve reports the opening wanted (more than 10 points under: one step up; more than 15 over: one step back). Every room taking part is steered to a common share (`spread_valve_pct`, default 40 %). When Evohome's boiler call is more than 5 points under the boiler-time floor, one *lead* room (the coolest against its target, the bigger radiator on a tie) is steered further, to the opening that earns that much boiler time (68 % for a 35 % call, never more than 85 %).
- A steer only adds to the told target, at most `spread_steer_max_k` (default 1.0 K), and stands in for the room's overdrive. A room that stops taking part (more than `spread_max_k` over target, short, pre-heating) loses its steer at once.
- This replaces 0.31.0's single house-wide level. Spreading also no longer lets go because enough capacity is open, since that is now its own doing; it lets go when the call ends and the boiler call is not under the floor, or when the house runs 0.4 K warm.
- The flow floor (`spread_flow_c`) now applies only while less than `spread_capacity_kw` is open, which is when a burn stops at a low flow target; once the valves have opened the weather curve sets the flow again. Spreading is now engaged for most of a heating spell, and holding 60 C throughout would have overridden the curve in mild weather.
- Report block `spread` now lists, per room taking part, its valve opening, the opening wanted and its steer, and names the lead; the journal records engaging, letting go and each change of lead.
- Why: a valve cannot be set directly, and the same push opens valves very unevenly. Told 1 K above its own sensor (13-20 Nov), the Living room and Kitchen valves open about 31-32 points further, the Study 20, the Bedroom 17, Max's room 13 and the Hall 6, each with a scatter of 6-19 points; told 0.5 K above, the Kitchen valve was anywhere from 45 to 79 %. With spreading engaged on 23 Nov the small rooms still sat at 12-20 %. About half the burner's starts (33-46 of 81-88 a day) are burns the boiler ends itself for lack of water flow.

## 0.31.2 - the stale-sensor check is limited to the thermostats it was meant for

- The check from 0.31.1 now applies only where a room's air sensor is the zone's own thermostat (their usual gap is 0.2 K or less). A room with a separate sensor is left alone: on the first restart with 0.31.1 the Hall and Spare Room sensors, which were right, were replaced by an estimate half a degree out, because their gap to the valve-head sensor moves by that much.
- A reading counts as fresh only once its value has changed since the start (or after 25 minutes), not when its report time changes: the radio integration writes the same cached value more than once while it starts, and that ended the check early for the Living room. The tolerance is 0.2 K (was 0.3), so the Kitchen's 0.3 K error of 22 Nov would be caught as well.

## 0.31.1 - a stale room sensor after a restart is no longer believed

- After a start, a room sensor that has not been heard from again is checked against the thermostat's own zone temperature plus the usual gap between the two. If they differ by more than 0.3 K, that estimate is used as the room's air temperature and the source says so (`... (not heard from since the start)`, with a line in `fallbacks`); the overdrive is frozen meanwhile, as for any fallback reading. The sensor is believed again as soon as it reports, or after 25 minutes. Only for rooms whose usual gap is known.
- Why: after a Home Assistant restart the radio integration can bring a wall thermostat's sensor back with a cached reading tens of minutes old, and it stays there until the thermostat next transmits (about every 19 minutes), while the zone's own temperature is right within a minute. On 22 Nov the Living room came back as 20.1 C when it was 21.1 C, was pushed a full degree for five minutes, and peaked at 21.5 C.

## 0.31.0 - a boiler-time floor, and spreading lifts every room together

- **Boiler-time floor** (`spread_floor_pct`, default 35, 0 = off): the share of time Evohome should be calling the boiler at 5 C outside while rooms are on target, scaled with the weather (nothing at 15.5 C, at most 60). Spreading now also engages when Evohome's call is more than 5 points under the floor.
- **One level for the whole house.** While spreading is engaged every room at, or up to `spread_max_k` over, its target is told its target plus a common *level* in place of its overdrive. At level 0 that only stops heat being taken off rooms that are slightly warm. The level rises 0.1 K every 10 minutes while the boiler call is under the floor, falls when the call is 15 points over it or the house is running 0.3 K warm (rooms weighted by radiator size), and never exceeds `spread_max_k`. This replaces 0.30.0's per-room lift to just above the room's own temperature, which would have walked each room up to the cap.
- **Flow floor** (`spread_flow_c`, default 60, 0 = off): while spreading is engaged and acting, the flow target is kept at least this high (boiler data `spread_flow_floor`), unless the return is within 5 K of its ceiling.
- Report block `spread` now has `level_k`, `boiler_floor`, `boiler_call`, `house_warmth_k` and the rooms taking part; one journal event `spread` per engage or level change, `spread_released` on letting go.
- Why: Evohome calls the boiler according to the single most-open valve (13-20 Nov: 40-59 % open, called 18 % of the time; 60-79 %, 37 %; 80-99 %, 67 %; correlation 0.87, against 0.31 for the number of rooms open). With rooms on target the valves sit near 50 %, so the call collapses to a few one-minute burns an hour. While a room was being pushed the flow target was rarely the limit (flow averaged 45 C against a 60 C target; 82 % of burns ended with Evohome's call), except when it had been let fall to 50-56 C.

## 0.30.0 - heat spreading (off by default; shadow mode to watch it first)

- New **heat spreading** in the warm-up options (`spread_mode` off / shadow / active, `spread_capacity_kw` 8, `spread_max_k` 0.5, `spread_exclude`). While Evohome is calling the boiler and less than 8 kW of radiator capacity is open (each room's valve opening times its rated output), rooms that are at, or only a little over, their target are lifted: their zone target is set 0.2 K above the room's own temperature, at most 0.5 K above its target, so the valve half-opens. A lift replaces the overdrive when it is the larger and never adds to a push. A room more than 0.8 K over target, a room that is short, a pre-heating room and an excluded room are left alone.
- It lets go when the call ends, or once 12 kW is open, and holds each state for 20 minutes because valves take minutes to move. `shadow` works everything out and reports it without changing any target.
- Reporting: control report block `spread` (engaged, open capacity, the lift per room), room data `spread_k` / `spread_mode`, reason `spreading heat +0.4`, journal events `spread_engaged` / `spread_released`, and scorecard `spread_hours` / `spread_rooms`.
- Why: of 725 heating burns on 12-21 Nov, those starting with under 4 kW open lasted a median 0.8 minutes (71 % under 2 minutes); with 8 kW or more open, 4.5 minutes (6 %). Half the house's radiator capacity is shut most of the day in rooms sitting 0.2-0.4 K over target, and overdrive was closing them further by taking heat off any room over target. On 22 Nov the Living room and Kitchen reached target together, the boiler ran six one-minute burns in an hour, and both rooms sagged 0.3-0.5 K.

## 0.29.1 - the overdrive hold no longer adds to a push

- The hold is now a floor, not an addition: at or a little below target a room gets the larger of its push and its hold, never their sum, and above target the hold fades to nothing at 0.2 K over. It is at most 0.3 K (was 0.5), builds only while the room is within 0.25 K below its target (was 0.5 K either side) and three times as slowly (a 0.3 K push for an hour adds 0.1 K); any time over target shrinks it.
- The hold is kept while a room is outside its operating window (overnight) instead of being dropped; it takes hours to learn and describes the room, not the hour.
- Why: on 21 Nov, the first evening of 0.28.0, the Living room's pushes came out about twice as large for the same shortfall (+0.6 K at 0.2 K short, where it had been +0.3), because the hold built up during ordinary recoveries and was then added on top. The room peaked 0.8 K over target (0.1-0.5 on the eight evenings before) and its evening range was 1.2 K (0.4-0.9 before). The hold reached its 0.5 K ceiling in six rooms within a day.

## 0.29.0 - away setback

- New options section **Away setback** (off until enabled). While every chosen person is away from home, each room's target comes down: nothing for the first 30 minutes, then 0.5 K, then 1.0 K once the house has been empty for 2 hours. It ends the moment anyone is home. A person whose location is unknown or unavailable counts as at home.
- If someone leaves one of the chosen work zones the setback lifts at once, so the house starts recovering before they arrive; it returns if nobody is home 90 minutes later. Phones send too few location fixes on the way home for anything finer.
- Visitor mode suppresses it. It applies only inside a room's operating window, and to a pre-heat target as well as the current one. The times and amounts are settings; a setback can never exceed 2 K.
- Room data has `away_setback_k` and `away_status`, the reason shows `away -0.5`, the control report has an `away` block (`home`, `waiting`, `away`, `deep`, `heading_home`, `visitor`, `off`), and the daily scorecard has `away_hours` and `away_setback_k`. The end of a setback is a rise in the room's target, so the scorecard's arrivals record how long each room took to recover. The away clock is kept across a restart.

## 0.28.0 - a steadier push, and the mapping no longer drops the globe setting

- **Steadier overdrive.** Part of a room's push is now remembered as a *hold* (room data `overdrive_hold_k`, shown in the reason as `hold +0.2`). It builds while a room within 0.5 K of its target keeps needing a push (a 0.3 K push for an hour adds 0.2 K), shrinks while the room sits over target, is capped at 0.5 K and at the room's overdrive limit, and stays on when the room is on target. It is kept through a pre-heat and a restart and dropped outside the room's operating window. Why: every evening of 13-20 Nov the Living room swung 0.5-0.9 K over about two hours. The push came off entirely at target, Evohome closed the valve part-way, the room sagged for an hour or two, and the push came back at +0.7.
- **Mapping.** Saving the observation mapping now keeps the scorecard section. Before, it dropped the black globe sensor and its room, so the scorecard stopped recording globe figures until the section was saved again (found on 21 Nov).

## 0.27.0 - fixes from the 13-20 Nov review

- **Sun.** The comfort model now credits at most 0.5 K of mean radiant temperature rise to sun through the glazing (`solar_cap_k`, was 2.0). `model_version` is now `steady_state_ot_v4`. Why: on the bright days of 13, 14 and 16 Nov the Living room model was at the old cap and cut the window correction from about 0.6 K to 0.3 K, while the black globe by the windows showed the room needed 0.6 K; the room felt 0.1-0.3 K under target. With the new cap the same conditions give about 0.6 K.
- **Catch-up over a restart.** The catch-up clocks (which rooms have been short, since when, and which are being pushed) are saved and carried over a restart when saved within 30 minutes of it. For 10 minutes after a start a room that has no readings yet keeps its clock. Before, every restart started the 20-minute wait again.

## 0.26.2 - a Home Assistant restart no longer sets the heating back

- **Rooms.** Each room's overdrive is saved and carried over a restart (when the room last ran within 30 minutes). It is frozen, not recalculated, while the room is still starting up and while the air reading is a fallback from the thermostat's own sensor because the room sensor has not reported; a room sensor missing for more than 30 minutes is then accepted as before.
- **Boiler.** For the first 3 minutes after a start, a flow target written within the 15 minutes before it is kept instead of the newly computed one (`fallbacks` says so while it applies).
- Why: on 15 Nov Home Assistant was restarted five times. After each one the first room cycle read the air temperature from the radiator valve head (the room sensor was not back yet), which reads 1-2 K warm, so overdrive snapped to -0.5 and the raise then waited its 10-minute period: the Study and Spare Room, both short of target, were told target minus 0.5 for several minutes three times in two hours. On the boiler side the first cycle saw no demand yet, wrote the bare curve value (61 -> 52 C) and the 10-minute minimum hold kept it there.
- Not covered: catch-up's 20-minute timers still start again after a restart.

## 0.26.1 - the write step no longer holds back a raise a room needs

- While a room is at or below its air target (or is pre-heating), any raise of its zone target is sent to Evohome at once. The write step (default 0.3 K) still holds back lowerings, and raises while the room is over target.
- Why: on 13 Nov, at 1 C outside, the Kitchen slipped from on target to 0.3 K under between 20:15 and 21:40. Overdrive stepped up as it fell (+0.1, +0.3, +0.5) but each raise reached Evohome about 0.2 K short: it was told 19.8 when 20.0 was wanted and 20.0 when 20.2 was wanted. Over the evening a raise of about 0.2 K was being held back in roughly 30 % of the minutes. Holding back a raise leaves Evohome aiming low, so the room sags further before the push lands; 0.23.0 only considered late trims after an overshoot.

## 0.26.0 - scorecard: black globe, morning arrival and applied correction

- **Black globe.** New options step **Daily scorecard: black globe** (`scorecard.globe_entity`, `scorecard.globe_room`). When a globe thermometer stands in a controlled room, each row carries a `globe` block for the night (23-06), morning (06-09), daytime (09-16) and evening (16-23): how far the globe read below the room's air (`air_minus_globe_k`), the correction the comfort model applied (`applied_k`), the correction the globe implies (`needed_k`, 0.8 of the gap) and the felt temperature against the comfort target (`felt_vs_target_k`), with the outdoor mean. A globe silent for 30 minutes is not counted.
- **Morning arrival.** Each room gets `arrivals`: for every rise of 0.3 K or more in its scheduled target (up to four a day), the time, the size of the rise, how far under its air target the room was at that moment, and the minutes until it was within 0.3 K (empty when it took over three hours).
- **Applied correction.** Each room gets `applied_correction_k`, the day's mean comfort-model correction while in normal control.
- Why: Home Assistant keeps the globe and air temperatures long term but not the correction the controller applied or the targets, and nothing recorded how late a room arrived. On 12 Nov (2.9 C at 06:00) the Study was still 1.0 K under at 07:05, and that evening the globe read 1.0 K below the Living room air against 0.55-0.65 K on milder evenings.
- Evidence only; nothing here changes control. A part-day stored by an earlier version is kept.

## 0.25.0 - scorecard takes the day's gas from the supplier's meter

- New optional setting under **Metered energy evidence**: **Supplier's gas meter, running total** (`energy.billing_meter`), for example the Octopus "current total consumption" sensor. When that meter reported for at least 90 % of a day, the scorecard takes the day's gas from it (`gas_source: meter`) and uses the boiler's own counter only to split it between heating and hot water. Otherwise it falls back to the boiler counter (`gas_source: boiler_counter`).
- Each row now also carries both raw figures (`gas_meter_kwh`, `gas_counter_kwh`), the meter's coverage of the day and their ratio (`counter_to_meter`). A meter reading that arrives after more than two hours of silence is left out, so a feed coming back after an outage does not land on one day.
- Why: on 9 and 11 Nov the boiler's counter (EMS-ESP estimate, increases only) read 9 % above the Octopus meter (92.4 against 84.9 kWh, and 85.4 against 78.6). The same counter also steps backwards on some gateway dropouts, losing up to 10 kWh in a day, which is why the scorecard has only ever counted its increases.
- A part-day stored by 0.24.0 is kept across the update.

## 0.24.0 - daily scorecard

- New **daily scorecard**: one row per local day, kept for up to 1100 days in the integration's own storage. Each row has outdoor and indoor mean temperature, degree-days (base 15.5 °C), gas split into heating and hot water, heating gas per degree-day, burner starts / short burns (under 90 s) / mean burn, the share of heating firing time with the return below 55 °C, Evohome writes, and for each room the time on target (within 0.3 K), time more than 0.5 K short, and degree-hours short and over.
- Comfort is measured against each room's air target before overdrive or sensor matching, and only while the room is in normal control: pre-heat, a manual hold, an open window and time outside the room's window are left out (hold and window time is reported as `held_minutes`).
- Gas comes from the first configured `fuel_input` meter and is split with the boiler controller's own hot water detection. Gas that arrives across a gap in sampling is counted in the total but not called hot water (`gas_unsplit_kwh`). `coverage` is the share of the day that was sampled.
- Read it with the service `home_heating_optimisation.get_scorecard` (`days`, default 30; today's part-day is returned separately) or the sensor `sensor.home_heating_optimisation_daily_scorecard` (state: yesterday's heating kWh per degree-day; attributes: yesterday's headline figures, today so far and the last 14 days, the lists unrecorded).
- Why: every change so far was judged from one or two days of hand-pulled history, and Home Assistant keeps only 14 days of it.

## 0.23.0 - fewer Evohome writes, lighter boiler logging, hot water pause skips one session

- New warm-up setting **Smallest change sent to Evohome** (`room_write_step`, 0.1-0.5 K, default 0.3). A room's zone target is only re-sent once it differs from the last value sent by at least this much; 0.1 is the old behaviour. A held-back value still goes out at the usual refresh before the override expires, and the room's reason says "change below the 0.3 K write step, not sent". Applies on update without re-saving the settings.
- Why: on 9 Nov Study and Utility each had 109 zone target changes in the day and the Spare Room 102, about two thirds of them 0.1 K nudges. Replaying that day with a 0.3 K step leaves 24-30 per room.
- Boiler sensors no longer publish on every return or burner-power reading, only once per control cycle (each minute) and on burner starts and stops. The two main boiler sensors were storing their full attributes about 284 times an hour each.
- Hot water schedule: when someone else has changed the cylinder target, that session is skipped and the schedule shows `paused` for the rest of that day only (new `paused_day` attribute). The next session runs if the target is back at the normal value. Before, it stayed paused until the settings were re-saved. A refused normal-target write (after enabling or changing the normal target) still waits for the settings to change.

## 0.22.1 - HHO's own older writes are not "set by hand"

- A zone reading equal to any of HHO's own writes from the last 60 min (the life of its Evohome override) now counts as HHO's, not a manual change. Was 15 min. Up to 16 recent writes are remembered (was 8).
- Why: 3-5 Nov showed about 7 false "set by hand" holds in 48 h, each freezing the room for about an hour. Every one was the zone reporting an older HHO write: a late broadcast of a 47-min-old value (Bedroom), a newer write that never landed so the zone stayed on the previous one (Bedroom), and Evohome's open-window function putting back a 54-min-old write (Hall).

## 0.22.0 - per-room overdrive limit

- New per-room number **`<room> control overdrive limit`** (0-3 K, 0.1 steps, default 0 = use the Overdrive limit in the warm-up settings). When set, it replaces the house-wide limit for that room's overdrive and its pre-heat push.
- Why: on 2 Nov the Spare Room (target 19.5) sat at 18.3-18.6 by its room sensor for three hours with the full +1.0 overdrive. Its Evohome sensor, in the radiator valve head, read 20.0-20.6 while heating (1.4-2 K above the room; about 1 K below it when idle), so Evohome kept the valve 40-60 % open against a 20.6 target.

## 0.21.1 - rooms card: tap a tile to open its thermostat

- Tapping (or Enter on) a room tile opens that room's Evohome thermostat (its primary climate entity, the RAMSES one) in Home Assistant's more-info dialog; the hot water tile opens the hot water heater. `more_info: false` turns this off.
- The rooms overview sensor carries each room's `climate` entity and the hot water `entity`.

## 0.21.0 - rooms card: room order and hot water

- Card option `order`: a list of room names in display order (others follow in their usual order), e.g. to match the Evohome controller.
- Hot water tile at the end of the card (hide with `hot_water: false`): cylinder temperature against target with "ready" (within Evohome's 5 °C differential) or how far below, a cylinder bar from 20 °C to the target, Charging / On / Off, the next Evohome schedule change, and any override or visitor mode.
- The rooms overview sensor gains an unrecorded `hot_water` attribute (cylinder and target from the hot water settings, schedule state from the Evohome cloud entity, charging from the boiler).

## 0.20.1 - rooms card polish

- Columns follow the card's own width (container queries: 3 / 2 / 1), not the browser window, so the card works in a sections column (~500 px) and on a phone; `columns` still overrides. The target no longer disappears and nothing truncates.
- Rooms within `tolerance` (new option, default 0.15 °C) of target count as on target: green chip, no coloured edge; header counts use the same rule.
- Shorter tiles, labels on one line and numbers on one baseline, bars aligned with the text, the empty cell after an odd room count blends in, quieter valve rows for idle rooms at 0 %, flatter pre-heat styling, better contrast in light theme.
- Header shows when the data last updated, in a warning tone after 10 minutes. Rooms still waiting for data after a restart show dashes and neutral styling. Tooltips explain the difference chip, the bar, "Evohome told" and the overdrive chip.
- Reviewed and refined over three rounds with GPT-6 Astra against renders of the live data in light and dark themes at 360, 492 and 900 px.

## 0.20.0 - rooms card

- New dashboard card `custom:hho-rooms-card`, served by the integration and loaded on every dashboard automatically (no resource to add). One tile per room: room temperature and target as a labelled pair with the difference ("0.3° below", "on target"), a bar showing how far off it is (blue cold, orange too warm), the target sent to Evohome with its overdrive (or pre-heat push), valve demand, heating/idle or manual hold, window open and outside hours, and planned or running pre-heat. Along the top: rooms below / on / above target, outside, flow and its target, return, burner and hot water charging. Options: `title`, `columns`.
- New sensor `sensor.home_heating_optimisation_rooms_overview` behind it: state is the number of rooms calling for heat; `rooms` and `house` attributes carry the figures and are excluded from the recorder.
- `frontend` and `http` added to the manifest's after-dependencies.

## 0.19.2 - a late echo of our own write is not a hand on the dial

- Each room remembers the targets it wrote in the last 15 minutes (`recent_writes`, kept across restarts). A zone reporting one of them is a late or out-of-order echo, not a manual change, so it no longer starts a 2-hour manual hold. Values older than that, or anything during a standing manual hold, are judged as before.
- Why: on 1 Nov the Utility room was written 15.9 at 12:58 (confirmed), then a controller broadcast still carrying the earlier 15.7 arrived at 13:01 and was taken as a hand change, holding the room until 15:02. Overdrive writes targets more often, so this became more likely.

## 0.19.1 - overdrive cuts back at once; rooms checked every minute

- Overdrive now only waits for its update period when it would **raise** a room's zone target. Any lowering, whether the push shrinking as the room catches up, the room crossing over target or going further over, is applied at the next room check, so the valve starts closing straight away.
- New option **Room check interval** in **Warm-up flow boost** (`room_check_minutes`, 1-10, default 1): how often each room's control runs (was a fixed 5 minutes). Evohome is still only written when a target changes.
- Why: in 0.19.0 a room rising past target went from 0 to a negative overdrive only after the 10-minute period, and every change waited for the 5-minute room cycle.

## 0.19.0 - overdrive follows every room, all the time

- **Overdrive is now continuous and per room.** The target HHO writes to a room's zone is raised in proportion to how far the room (by its own sensor) is below its air target, so Evohome opens the valve harder instead of letting the room sit a few tenths short. At strength 1: 0.1 K short adds 0.1, 0.2 adds 0.3, 0.3 adds 0.5, 0.5 adds 0.8, 0.6 adds 1.0, capped by `catchup_overdrive_k` (now labelled "Overdrive limit"). Over target it takes off one for one, at most 0.5 K. Nothing accumulates: it follows the room and is gone once the room is on target. Only inside the room's window and not during pre-heat (which keeps its own push).
- New options in **Warm-up flow boost**: `overdrive_strength` (0.25-3, default 1) scales the table; `overdrive_period_min` (1-30, default 10) is the most often a room's overdrive may change, so sensor flicker does not cause a stream of Evohome writes. Easing back towards the normal target is immediate.
- Replaces the catch-up-only overdrive: catch-up keeps its flow push and burn lock but no longer moves zone targets. Room data `catchup_overdrive_k` becomes `overdrive_k` (continuous) and `preheat_push_k`; reasons read "overdrive +N" / "pre-heat push +N"; `decision` journal events carry both.
- Why: on 1 Nov (5-6 C outside) the Kitchen sat 0.2-0.3 K and the Living Room up to 0.6 K below target for two hours with their valves 30-50 % open and the boiler making 1-3 minute burns. Below 0.3 K catch-up never started, and above it it waited 20 minutes.

## 0.18.0 - pre-heat push, catch-up straight after a short pre-heat, hotter catch-up flow

- **Pre-heat push:** while an active pre-heat room is behind its plan, the target written to its zone is raised by its shortfall to the goal, capped by `catchup_overdrive_k` (the same setting as the catch-up overdrive) and stopping within 0.3 K. Evohome then keeps the valve open instead of closing it as the room nears the goal. The room's reason gains "pre-heat push +N".
- **Hand-over:** a room the pre-heat leaves at least 0.3 K short, still calling inside its window, is pushed by catch-up as soon as the pre-heat stops driving the flow, without the usual 20 minutes below target first.
- **Catch-up flow cap 60 -> 65 C** (`CATCHUP_MAX_FLOW`); the return guard still fades the uplift as the return nears `return_ceiling`.
- Why: on 1 Nov (4-5 C outside) the Kitchen pre-heat started at 06:00 and never reached its goal. From 06:35 Evohome closed its valve from 86 % to 39 % while it was still 0.5-1 K short, the burner fell to 50-second burns and the flow averaged about 40 C; the pre-heat ended and catch-up only pushed at 07:34. Afterwards burns stopped at the 54-59 C catch-up flow with the return at 30-35 C.

## 0.17.2 - catch-up overdrive follows the shortfall and stops early

- The overdrive added to a pushed room's zone target is now the room's shortfall, capped at `catchup_overdrive_k`, instead of the full setting; it stops once the room is within 0.3 K (the catch-up flow push still runs to 0.1 K). A room 0.3 K short gets +0.3, one 1 K short gets the full setting.
- Why: on 31 Oct, after the boiler pump was set to proportional high, catch-up burns ran 4-8 minutes instead of about one. Living Room was 0.3 K short at 15:45 and got +1 K (valve 91 %); Kitchen the same at 16:05. The overdrive ended at 0.1 K short but the hot radiators carried on: Living Room peaked 0.8 K over, Kitchen 0.4 K, and the Hall between them 1.5 K.

## 0.17.1 - a hot water charge pauses catch-up instead of resetting it

- During a hot water charge the catch-up tracks are held rather than cleared, so a room already being pushed stays pushed: its overdrive carries on, and once the charge ends the flow uplift and shorter burn lock come back at once instead of after a fresh 20 minutes below target.
- Why: on 31 Oct the first live overdrive (Living Room, 09:47) had lifted its valve from 31 % to 83 % open within three minutes when a hot water charge started at 09:50 and cleared it.

## 0.17.0 - catch-up overdrive: push the stuck room's thermostat, not just the flow

- New option `catchup_overdrive_k` in **Warm-up flow boost** (`warmup_boost`, 0.2-2 K, empty = off). While catch-up is active and pushing a room, the target HHO writes to that room's zone is raised by this much, so its thermostat opens the radiator valve further and Evohome calls the boiler for longer. The room is still judged against its normal air target, so the push, and the overdrive, end once it is within 0.1 K. Applied on top of sensor matching; manual holds, open windows and pre-heat still take precedence. Shadow catch-up never overdrives.
- Room data `catchup_overdrive_k`; the room's reason gains "catch-up overdrive +N"; `decision` journal events carry `catchup_overdrive_k`.
- Why: on 31 Oct, after the pre-heat, rooms slid 0.4-0.7 K below target. Evohome's heating call was only 11-20 % (the zone valve open about 1-2 minutes in 10) and each burn lasted 40-60 s, because so little water moved that the flow reached its target almost at once. A shorter burn lock (0.16.0) cannot help when the call itself is that short.

## 0.16.0 - shorter burn lock while a room catches up

- New option `catchup_minutes` in **Boiler during hot water charges** (`dhw_boiler`, 0-15 minutes, empty = off): while catch-up is active and pushing (`warmup_boost.catchup_mode` active, catch-up uplift above zero), the boiler's minimum burn period entity (`anticycle_entity`) is lowered to this value, and put back 2 minutes after the catch-up ends. Uses the hot water anti-cycle override's remembered normal value, pending-restore flag, confirmation and retry. It is only ever lowered, never raised above the normal value; a hot water charge takes its own value, and the two switch without a restore in between. Works without the hot water override being enabled.
- `dhw_anticycle_state` gains `catchup`; `dhw_anticycle` journal `set` events carry `reason` (`dhw` or `catchup`).
- Why: on 29 Oct (13-14 C outside) the Living Room sat 0.4-0.5 K below target all afternoon while catch-up was raising the flow. From 12:00 to 17:00 the boiler fired for only 16 minutes: 1-minute burns exactly every 20 minutes, because it reached its flow target within a minute at its lowest output and the 15-minute burn period then blocked every other Evohome call (28 Oct: 47 minutes, 26 Oct: 74 minutes).

## 0.15.0 - sensor matching: write the zone target in the zone sensor's terms

- New per-room switch **`<room> control sensor match enabled`** (off by default, kept across restarts). HHO's air target is in the room sensor's terms, but Evohome drives the valve from its own zone sensor. With matching on, the target written to the zone is the air target less the gap between the two sensors, so the zone sensor aims at what the room sensor should then read.
- The gap (`air_temp - zone_temp`) is filtered with a 2-hour time constant and kept across restarts; the offset is capped at +/-1.5 K and set in 0.1 K steps. Rooms whose air sensor is the zone's own reading have no gap. Pre-heat targets are matched the same way. The boiler side, pre-heat tracking and catch-up still judge rooms in room-sensor terms.
- Room data has `zone_temp`, `sensor_gap_k`, `sensor_match` and `sensor_offset_k`; `decision` journal events carry `sensor_offset_k`. The Evohome display shows the matched target, not the room-sensor one.
- Why: on 28-29 Oct the Hall's Evohome sensor (the HR92 low by the front door) read 0.5 K below the room's H5075 while heating, so the valve stayed at 60-75 % all day with the room about 0.5 K over target. The Bedroom (+0.8 K) and Utility (+0.7 K) show the same pattern; the Spare Room's runs the other way (-0.3 K).

## 0.14.0 - catch-up: a room stuck below target raises the flow

- New option **Catch-up for a room stuck below target** (`warmup_boost.catchup_mode`, off / shadow / active, default off; in the warm-up boost options, independent of the boost mode).
- Outside a planned pre-heat, a room inside its operating window, calling for heat and at least 0.3 K below its air target for 20 minutes, without warming at 0.2 K an hour or more over that time, is pushed. The uplift follows the pushed room furthest behind: nothing at 0.1 K short, the whole way to 60 C (or the maximum flow, if lower) at 0.8 K, rising at most 1 K a minute. A pushed room stays pushed until it is within 0.1 K, so the recovery the push causes does not end it. The radiator fullness cap, the overshoot trim and the return guard apply as for the other boosts; never during hot water.
- In `active` the catch-up replaces a smaller house-demand boost; in `shadow` it is only published. Boiler data and the `warmup_boost` report have `catchup_mode`, `catchup_room`, `catchup_shortfall_k`, `catchup_need`, `catchup_uplift` and `catchup_flow`; the `warmup_boost` journal records `catchup_started` and `catchup_ended`.
- `Controls.warmup_rooms()` rows now carry whether each room is inside its operating window.
- Why: on 28 Oct at 20:35 the Living Room was 0.4 K below its 19.7 C air target (feels-like about 18.5 against 19.0). Evohome asked for only 23-28 %, the house demand was 0.16, so the flow stayed at its 50 C floor; the burner cycled, the flow averaged 37-39 C and an IR camera showed the K3 radiators at 28 C on top.

## 0.13.1 - hot water cutoff acts on a quiet sensor's last reading from the charge

- The DHW cutoff can now stop a charge on a reading more than 10 minutes old, provided it was taken during the running charge. While the cylinder charges it only gains heat, so such a reading is a lower bound. Readings from before the charge still never count, and user boosts and overrides are still left alone while they run.
- Why: on 28 Oct the Peloton automation boosted hot water for an hour from 17:51. The cylinder sensor reported 51.8 C at 18:20, then nothing until 60.75 C at 19:19; the controller's own copy had stuck at 46.2 C, so it charged on until about 19:01. When the boost ended at 18:51 the cutoff (51 C) ignored the 31-minute-old 51.8 reading. It would now have stopped the charge at 18:51.

## 0.13.0 - visitor mode for hot water

- New `switch.home_heating_optimisation_visitor_mode` and `datetime.home_heating_optimisation_visitor_mode_until` (present with the DHW target schedule; the switch is unavailable unless the schedule is enabled and configured). While on, the stored hot water target is held at the schedule's higher target (60 C); when switched off, or once the optional end time passes, it goes back to the normal target (50 C) and the end time is cleared. Setting an end time does not switch it on; an end time already past is dropped when it is switched on.
- Uses the DHW schedule's own write and restore path (`ramses_cc.set_dhw_params`, overrun and differential kept, replies observed before anything counts). A target already at 60 C is adopted without a write. A manual DHW boost does not hold the raise back. It runs even while the weekly schedule is paused.
- Weekly session: no session opens while visitor mode is on, and a session already raised when visitor mode starts is kept instead of being restored at the window end. If visitor mode ends inside the window, the weekly session may open for the rest of it.
- Restarts and reloads keep a visitor target raised while visitor mode is on (weekly sessions are still restored on restart). If someone changes the target by hand, visitor mode switches off without pausing the weekly schedule. If the DHW schedule stops being usable, visitor mode switches off and the target is restored.
- DHW schedule sensor: new state `visitor`; attributes gain `visitor` (`on`, `until`, `active`). Journal kind `dhw_schedule`, event `visitor` (`on`, `off`, `until`, `expired`, `external_change`, `rejected`, `unusable`).
- Why: for visitors the target had been set to 60 C by hand, which keeps every daily charge at 60 C until remembered and pauses the Saturday session.

## 0.12.5 - walls follow the outdoor temperature slowly; night-sky cooling

- The comfort model now gives opaque outside walls (and unheated spaces such as the garage) a lagged outdoor temperature: a first-order lag with an 8-hour time constant, shared by all rooms through the hub and kept across restarts. It starts from the running mean. Glazing and roofs still use the live outdoor temperature. Room data has a new `outdoor_opaque` field, and `model_version` is now `steady_state_ot_v3`.
- Why: the model assumed walls reach a new outdoor temperature at once. On 26 Oct a mild spell took the outside from 7 to 15 C. The Living Room correction above its comfort target fell from +0.85 K at 06:00 to +0.25 K at 15:00 (part of that was sun), so the air was held cooler while the 1920s brick was still cold, and the room felt cold from about 16:00. With the walls at the lagged value, the physical correction that evening is about +0.2 K higher in the Living Room and about +0.35 K higher in the Bedroom.
- Night-sky cooling: after sunset an outer face radiates to a sky colder than the air. Each outside surface's effective outdoor temperature is lowered by `F_sky x 4.7 x (T_out - T_sky) / (h_c + 4.7)` (Swinbank clear-sky emissivity, raised towards a cloud base by the weather entity's cloud cover; sky view 0.5 for walls, 1 for flat roofs; same wind film as before). Glazing and roofs take it live; walls take it through the lag above. Off by day (absorbed sunlight on the outer face, also not credited, offsets it) and when cloud cover is unknown. Room data has a new `sky_depression_k` (vertical face).
- Size, from the live survey: about +0.2-0.3 K of physical correction in the Living Room, Study and Bedroom on a clear, calm night; under 0.05 K when overcast or windy.

## 0.12.4 - pre-heat flow holds the plan flow; a warm room no longer cuts a lagging room's boost

- While any room is pre-heating and not yet done, the flow is held at least at the plan flow (`plan_flow`, default 55 C), even when every room is on plan. The extra uplift above it, for rooms behind plan, keeps the fullness cap and the overshoot trim; the return guard applies to both. New boiler data `preheat_floor` (K above the weather curve), also in `warmup_boost` journal events.
- The overshoot trim no longer applies while a pre-heating room is behind its plan. Once none is, it applies again, but never below the plan flow.
- Why: on 26 Oct starts were on plan, but the flow sat at 50-52 C from 05:43 to 06:29 (need is zero while rooms are on plan) and then jumped to 65 C at 06:40 once rooms fell behind. The Hall, whose own sensor reads about 1.2 K warmer than its Evohome sensor, counted as 1 K overshooting and trimmed the boost to zero from 06:12 to 06:32 and again from 07:42; the Kitchen arrived 31 minutes late.

## 0.12.3 - planned pre-heat starts before a room's operating window opens

- A due pre-heat now runs even when the room is outside its operating window. Without a due pre-heat the window still keeps HHO's hands off, as before.
- Why: on 25 Oct, the first live pre-heat morning, the rooms' windows opened at 06:30 (Kitchen 06:00). The Living Room's 05:45 and the Hall's 06:22 planned starts waited until 06:30 and both arrived late; the Kitchen, which started on plan at 06:05, was about 20 minutes late.

## 0.12.2 - hot water anti-cycle override, pre-heat no longer waits for hot water indefinitely

- New option **Boiler during hot water charges** (`dhw_boiler` section, saved on its own, kept when the mapping is saved, never resets a controller). Off until set.
- Anti-cycle override: while a hot water charge runs, the boiler's minimum burn period entity (suggested `number.boiler_burnminperiod`) is set to a lower value (default 5 minutes, range 0-15) and the normal value is put back once DHW has been off for 2 minutes. The normal value is remembered in the boiler store (and re-read whenever it changes outside a charge), with a pending-restore flag, so a restart in the middle of a charge restores it at once when DHW is not running. Starting needs the boiler in `auto` and the write guard; restoring needs only the write guard. Each write is checked against the entity within 2 minutes, retried once, then reported failed (retry again after 10 minutes). Journal kind `dhw_anticycle` (`set`, `restore`, `confirmed`, `warning`, `failed`, `blocked`). Boiler data `dhw_anticycle_state` (disabled / normal / dhw / restoring / failed), `dhw_anticycle_normal` and `dhw_anticycle_value`.
- Why: on Saturday 24 Oct the 60 C DHW session reached only about 57 C. The boiler hit its 70 C flow limit within minutes, stopped, and its own 15-minute minimum burn period (set on 18 Oct) kept it off each time: burns of 5-13 minutes with 15-minute gaps. The previous Saturday, with 10 minutes, reached 60.75 C.
- Pre-heat no longer waits for hot water for ever. A room whose planned start has arrived while DHW is charging waits only until the earlier of the expected end of the charge (median of recent charges, 40 minutes by default) plus 10 minutes, and the latest start that still reaches the goal by the warm-by time at the boost flow. Then it starts anyway. The plan records `dhw_wait_minutes` and `start_reason` (`planned`, `dhw_grace`, `latest_start`), the `started` journal event carries both, and `late_risk_minutes` is raised to the lateness expected from the actual start. Why: on 24 Oct pre-heat waited for the whole DHW session and rooms arrived 60-70 minutes late.
- Optional hot-cylinder DHW flow (`hot_flow`, 70-85 C, off by default; `hot_threshold`, default 48 C): during DHW, once the cylinder reads at least the threshold or a raised DHW session is running, the DHW flow target is this value instead of the normal one, still limited by the DHW maximum flow and the boiler's own limit. `dhw_flow_source` shows `normal` or `hot_cylinder`. Check the coil rating before using it.

## 0.12.1 - radiator fullness reading expires when the burner stays off

- A held radiator-fullness reading is dropped after 15 minutes without firing. On 23 Oct a 20-second burn just after the hot-water charge read 0.61 from the hot system and was held for an hour, which would have capped the planned pre-heat uplift at +2.7 K through the warm-up.

## 0.12.0 - planned morning pre-heat (plan, start the rooms, flow during the warm-up)

- New option **Planned morning pre-heat** (`preheat` section, mode `off` / `shadow` / `active`, default off; saved on its own and kept when the mapping is saved; never resets a controller). Needs the optimum start predictor; `active` is refused without it.
- Each room's next upward switchpoint is its warm-by time. The predictor plans a start per room: dead time plus pace x climb, with the pace scaled by the radiator law from the room's learned median supply to a gentle plan flow (default 55 C, factor kept within 0.5-2), up to a longest lead of 240 minutes (was 180 for this purpose). Fast rooms start late, big rooms early.
- Hot water first: the next scheduled DHW On time is read from the Evohome cloud water heater (`next_sp_from` / `next_sp_state`, the DHW cutoff's cloud entity). A planned start that would overlap the expected charge (median of the last charges HHO saw, 40 minutes until three are known) moves to the charge's end and the plan reports `late_risk_minutes`. A pre-heat never begins while the boiler reports DHW charging; one already under way carries on.
- `active`: at the planned start the room controller writes the next period's air target (new `preheat_setpoint`, same model as `air_setpoint`, which is unchanged) as a normal temporary override. Manual holds and open windows still win; the override is recognised as HHO's own, and at the switchpoint no extra write is needed. If HHO stops, the override lapses within an hour and Evohome switches at the schedule time: late, never cold. `shadow` only adds "pre-heat (shadow)" to the room's reason.
- The boiler's warm-up boost now sees the commanded target while a room is pre-heating. New `Optimum.preheat(room_id, now)` and `Controls.preheat_rooms()` give the boiler side each room's plan, expected trajectory and lag.
- Scoring: a morning HHO raised the zone is no longer scored as Evohome starting early; the start is HHO's write time. New journal kind `preheat` (`planned`, `started`, `arrived`, `scored` with arrival vs warm-by time and overshoot). New sensor `sensor.home_heating_optimisation_preheat` (off / shadow / active) with each room's planned start, warm-by time, goal, `on_plan_k` (actual minus the straight-line plan), late risk and last arrival / overshoot. Plans are kept in the optimum store so a restart mid warm-up carries on.
- Flow during a planned pre-heat (phase B): while pre-heat is `shadow` or `active` and any room is pre-heating, the boiler's uplift above the weather curve is `min(need, fullness cap)` x the existing overshoot trim x the return guard, instead of the house-demand share. Need is how far the worst room is behind its straight-line plan (0.5 K behind asks for the full uplift to the maximum flow; rooms on or ahead of plan, or already within goal minus tolerance minus their learned coast-up, ask for none). The cap uses radiator fullness `(return - room) / (flow - room)`, filtered over about 3 minutes and updated only while the burner fires: full below `fullness_low` (0.45), falling linearly to nothing at `fullness_high` (0.65). The uplift rises at most 1 K a minute (new `rise_k_per_min`) and falls at most the decay rate. With no room pre-heating the house-demand boost behaves as before; never during hot water.
- In pre-heat `shadow` the boiler only publishes `preheat_need`, `fullness_cap`, `preheat_uplift`, `preheat_flow` and `preheat_rooms`, and writes nothing different. `radiator_fullness` is published whenever heating. The `warmup_boost` journal carries need, cap and fullness at start, update and end.
- New coast-up learner: per room, the median extra rise in the 40 minutes after demand ends at a warm-up (needs 3 samples, default 0.3 K), published as `coast_up_k` on the room's optimum sensor.
- Why: Evohome's Optimum Start never started a room early on 13-22 Oct, so rooms arrived 40-90 minutes after their switchpoint. The aim is for a schedule time to mean "warm by then", with HHO doing the warm-up. The flow cap keeps radiators from getting too hot: on 22 Oct the boost held 65 °C until 07:15 and the Hall overshot 1.6 K; replaying that morning, the fullness cap would have eased the uplift to +8 K by 07:00 and +3 K by 07:30. Settings: `plan_flow`, `max_lead_minutes`, `fullness_low`, `fullness_high`.

## 0.11.7 - overshoot trim counts only warming since the boost began

- The warm-up boost trim now uses each room's overshoot added since the boost began (air minus commanded target, less its overshoot when the boost started). A room already over target beforehand no longer holds the boost back; a room that was below target is trimmed exactly as before. Rooms still need heat demand above 0 to count, the factor is still 1 up to 0.3 K and 0 at 0.8 K, and a room first seen mid-boost is baselined then. Outside a boost every room is re-baselined at its current overshoot, so existing overshoot cannot block a start.
- When the trim brings the boost to zero, the baselines are kept for as long as the house is still calling for heat, so the boost cannot restart against a room it has already overheated. They are reset once house demand drops below the start share.
- `boost_overshoot_k` is now the added overshoot, with the driving room's `boost_overshoot_baseline_k` published too and in the `warmup_boost` journal data. Baselines are in memory only: a restart mid-boost re-baselines.
- Why: on 20 Oct the Hall sensor was already 0.7 K above HHO's target (its valve reads about 0.4 K low) before the 06:30 warm-up, so the trim held the boost to +2-6 K until 06:54 instead of +15 K and the Kitchen and Living Room lost about 20 minutes of full boost. The Bedroom, which the boost does overheat, went from -0.2 to +1.3 K.

## 0.11.6 - cycling keeps steady burns, overshoot trim ignores shut valves

- The burn tracker no longer drops long burns. The burner modulation entity only publishes on change, so a steady burn sends nothing for many minutes; a steady value is now a continuation, weighted by its duration. A burn ends only on zero, on unavailable (incomplete), on an HA restart (dropped), or after two hours with no update at all (incomplete).
- Why: on 18-19 Oct the EMS counters showed 75 starts and 234 burner-minutes in 24 h, but the sensor showed 60 starts and 104 firing minutes with every burn short. The 32, 32 and 38 minute burns had been discarded by a five-minute silence rule.
- The warm-up boost overshoot trim now only counts rooms still calling for heat (`heat_demand` above 0). A room above target with its valve shut is not taking the boosted water.
- Why: on 19 Oct at 06:37 the boost was trimmed to 0.54 because Utility was 0.53 K over target, but it had no heat demand.

## 0.11.5 - burner cycling metrics and a cycling-adjusted efficiency

- Burns are now recorded from the burner modulation entity's state changes (not the 60 s cycle): start, length, time-weighted mean modulation and heating or hot water. A burn with a gap over 5 minutes, unavailable readings or one already running at an HA restart is dropped. Seven days are kept in the boiler control store.
- New diagnostics: Burner starts (24 hours) with 24 h and 7 d attributes (heating/DHW starts, firing minutes, mean and median burn length, share of firing time in burns under 5 minutes, starts per firing hour, starts per day), Mean burn length (24 hours), and Cycling-adjusted boiler efficiency (24 hours / 7 days).
- Adjusted efficiency = the rolling firing estimate x fuel burnt / (fuel burnt + starts x 0.02 kWh). Fuel is the profile's nominal input (30 kW) x modulation x time; 0.02 kWh per start is an assumption, stated in the attributes, not a measurement. Unknown without a firing estimate, a completed burn or an efficiency profile. The control report's boiler block carries a `cycling` summary.
- Why: the firing estimate leaves out the first 5 minutes of every burn and any per-start losses (purge, ignition, reheating the boiler's own mass). On 17 Oct after the restart there were 53 burns and 81 firing minutes, nearly all 0.5-2.2 minutes, so the rolling efficiency counted only one hot-water burn. Fewer, longer burns are generally better; this shows cycling and an adjusted figure for judging changes such as the warm-up boost (a hotter flow costs a little firing efficiency but gives longer burns).

## 0.11.4 - rolling boiler efficiency

- The Estimated boiler efficiency sensor keeps its realtime behaviour (unknown when the burner is off) and gains `last_burn_efficiency` and `last_burn_ended_at`, so something useful shows between burns.
- Two new diagnostics, Estimated boiler efficiency (24 hours) and (7 days): the mean of the estimate weighted by burner modulation x time, with heating-only and hot-water-only averages and the firing minutes as attributes. Unknown when the window has no valid firing.
- Samples go into 5-minute buckets (7 days) in the boiler control store, so history survives a restart. Same limits as the estimate: a manufacturer full-load reference from return temperature, not metered. The control report's boiler block carries the new figures.

## 0.11.3 - warm-up boost backs off when a room overshoots

- The boost uplift is now trimmed by the most overheated room: no trim up to 0.3 K above that room's commanded air target, fading linearly to none at 0.8 K. The trim shrinks the target uplift, so the uplift still falls at the normal decay rate. It applies in `shadow` and `active`.
- New `boost_overshoot_k`, `boost_overshoot_room` and `boost_trim` on the boiler control entities, in `warmup_boost` journal events and in the control report (with the peak overshoot today).
- Why: on 17 Oct the boost held +15 K from 06:40 to about 07:15 because the big Kitchen and Living Room radiators kept house demand at 0.5, while Bedroom (+1.7 K), Study (+1.1), Hall (+0.7) and Spare (+0.7) overshot.

## 0.11.2 - a replayed thermostat value after a restart no longer looks like a hand change

- After a restart, a room's first thermostat target that contradicts what HHO last wrote, any standing manual hold and the schedule is no longer acted on at once. The same value has to be reported again at least 5 minutes later before it counts as a hand change. Values that agree reconcile straight away, as before, and the room keeps waiting (no writes) in the meantime.
- Why: on 16 Oct, after the restart onto ramses_cc 0.61.0, RAMSES re-emitted old cached targets (Study 17.4, Utility 16.3, Bedroom 18.4, Studio 18.3) with fresh report times. The real values, HHO's own earlier writes, arrived 18 seconds later. Four rooms went into false manual holds and HHO dropped its record of its own writes.

## 0.11.1 - saving the observation mapping keeps the other settings

- Saving **Configure → Mapping** rebuilt the settings from a fixed list of sections and dropped the DHW target schedule, DHW cutoff, optimum predictor and warm-up flow boost sections, which then fell back to off. All sections owned by other options steps are now kept.
- Why: on 16 Oct changing the return-temperature source through the mapping turned all four features off without warning.

## 0.11.0 - warm-up flow boost from whole-house demand

Optional, off by default. Set **Configure → Warm-up flow boost** to `shadow` to try it without changing anything.

- While several rooms call for heat at once, the boiler flow target can rise above the weather curve towards the maximum flow. The size follows the share of the house's radiator capacity being asked for (each room's `heat_demand` weighted by its installed output): nothing below 15 %, full at 40 % (both settable), rising at once and falling no faster than 1 K per minute.
- Modes: `off`, `shadow` (calculates and records `house_demand`, `room_equivalents`, `warmup_boost` and `boost_flow` on the boiler control entities and in the control report, but the written target is unchanged) and `active` (adds the uplift, capped at the maximum flow, and backs off as the filtered return nears its ceiling). Only in heating mode, never while hot water charges.
- Journalled as `warmup_boost` (`started`, `ended`; `updated` at debug level), with a `warmup_boost` summary in `get_control_report` (minutes in boost today, peak demand share and uplift).
- Why: on 14 Oct the Kitchen, Living Room and Hall took 50–75 minutes to arrive while 181–243 % of a room's demand was calling and the flow target stayed at the 50 °C floor; the existing demand correction only reacts to one zone above 70 % for 20 minutes. Return peaked at 35.5 °C, so there is condensing headroom.
- Saved on its own, so changing it never resets the controllers to shadow.

## 0.10.4 - optimum predictor: keep scoring a warm-up until the room arrives

- A warm-up record was closed 30 minutes after the switchpoint whenever the zone setpoint differed from the schedule. HHO's own commanded target sits above the schedule (14 Oct: 19.5 for a 19.0 step), so every morning record closed before the room arrived and scored no arrival, lateness or model error. Records now close early only when the setpoint falls 0.3 K below the warm-up's target; otherwise 120 minutes after the switchpoint.

## 0.10.3 - optimum predictor: catch stepped warm-ups, steadier dead time

- A warm-up now starts on a target rise of 0.5 K or more within 15 minutes, with the room at least 0.1 K below the arrival line; a further rise in that window raises the goal. On 13 Oct the schedule's 19.0 and HHO's 19.3 a minute later were two small steps, and none of that morning's warm-ups were learned.
- Arrival is judged against the lower of the goal and the current target, so HHO trimming its target mid warm-up no longer turns a real arrival into a miss (12 Oct Kitchen). Warm-ups left with under 0.4 K to climb are dropped.
- The dead time is measured only on climbs of 0.8 K or more. With 0.1 K sensor steps the first rise on a small climb is often the arrival itself (13 Oct Kitchen), which made the delay swallow the whole warm-up. Pace now uses the room's dead time rather than each event's own.
- Scores recorded before 0.10.2 are left out of the rolling figures.

## 0.10.2 - optimum predictor: aim at HHO's commanded target, learn the response delay, fix scoring (commissioning prerelease)

- The goal is now HHO's commanded target (next switchpoint plus the room's model offset, limited to -1 to +2 K), not the bare schedule. Records, journal events and room attributes carry both `schedule_target` and `goal`.
- Warm-up events record a `delay_minutes` (event start to the first reading 0.1 K above the start temperature). Pace is measured after that dead time, and a prediction is `delay + pace x climb`. Stored events without a delay count none.
- Scoring fixed. A room already at its goal when the switchpoint arrives is `not_needed` and left out of the rolling scores. Evohome's start is the switchpoint unless the zone setpoint was raised before it (`evohome_early`); arrival is only searched from that start. Model error compares predicted with actual heating minutes; a lead-0 prediction is judged from when it was made. Boost lateness scales only the pace part.
- Why: on 13 Oct the Kitchen and Living Room stepped 18 to 19 °C at 06:30 while HHO commanded 19.3 / 19.4. The predictor aimed at 19.0, said lead 0, and the rooms took 78 and 85 minutes (about 45 of them dead time) to arrive. Scoring then reported a "reached" time before the switchpoint.

## 0.10.1 - optimum predictor: learn after history loads, show the next warm-up (commissioning prerelease)

- Learning waits until the analytics history has finished loading after a restart. On 12 Oct the first pass ran 20 seconds before the history loaded, so every room showed no events and no prediction for 10 minutes. The status report shows `waiting` (`history loading` / `no history yet`) meanwhile.
- A room's optimum start sensor stays `unknown` until its next warm-up is within the maximum lead (3 h by default). It now also shows `next_warmup`, `next_warmup_from`, `next_warmup_to` and `predicting_from`, found from the RAMSES weekly schedule when the next switchpoint is a step down.

## 0.10.0 - shadow optimum start / stop predictor (commissioning prerelease)

Optional, off by default. Nothing changes until it is enabled in **Configure → Optimum start predictor (shadow)**. Shadow only: it predicts, journals and scores, and never writes to any device (the only service it calls is the read-only `weather.get_forecasts`).

- Learns each room's warm-up pace from what happened: every time the target rose by 0.5 K or more with the room at least 0.5 K short, how many minutes the room took to arrive (events are kept, newest 60 per room, so learning outlasts the 15-day analytics window). The start lead is the recency-weighted median minutes per kelvin times the climb still needed, plus the margin; an outdoor term is used only with 8 or more events and only if it beats the plain median on leave-one-out error. The evening coast rate from demand-off cool-downs gives the stop estimate, and only when the house is actually cooling.
- Why not a physics model: a thermal fit was not identifiable on the live house in mild weather, with 0.1–0.3 K target nudges and a pulsing burner.
- Scores every start against what Evohome's Optimum Start actually did: when Evohome started, when the room arrived, the model's warm-up error, an estimate of how late HHO's own start would have been, and a what-if of a hotter flow (default 65 °C, from the room's usual supply temperature) to show whether boosting would have fixed a late morning. The what-if is never applied.
- Optional hourly weather forecast for the outdoor temperature; falls back to the current outdoor reading, and each prediction records which it used.
- `sensor.home_heating_optimisation_optimum_start` (disabled / needs_analytics / learning / ready, rolling scores), per-room optimum start and stop timestamp sensors, an `optimum` block in `get_control_report`, and `optimum` journal events (`start_predicted`, `start_scored`, `stop_predicted`). The journal kind list in the `get_journal` service now also offers `dhw_schedule` and `dhw_cutoff`.
- Why: on 12 Oct Evohome's Optimum Stop silently dropped the Spare Room to 18 °C and was turned off, and morning warm-ups are slow (Kitchen and Living Room 0.4–1.5 K under target until 08:00–09:00). HHO's own predictor is built in shadow first so it can be scored against Evohome's Optimum Start before anything is activated.

## 0.9.2 - DHW target schedule ignores a stale inactive mode (commissioning prerelease)

- The DHW target schedule no longer ends a higher-target session as `incomplete` while a charge is running. A water heater mode that reads inactive during a charge is treated as stale; schedule-off is judged once demand has stopped.
- Why: on 10 Oct Evohome started the 04:40 charge while the RAMSES water heater still showed the previous day's inactive mode. The session was restored to 50 °C in the same second, so the cutoff stopped the charge at 51.8 °C instead of 60 °C.

## 0.9.1 - DHW cutoff leaves boosts alone after a restart (commissioning prerelease)

- New optional **Evohome cloud water heater** field in **Configure → DHW measured-temperature cutoff** (suggested automatically when exactly one is loaded). While it shows any mode other than `FollowSchedule`, or the schedule has DHW off, the cutoff stays in standby.
- Why: on 4 Oct HA restarted in the middle of a user boost. Afterwards the RAMSES water heater showed `follow_schedule` while the controller stayed in its permanent override, so the cutoff treated the boost as a scheduled charge and held DHW off at 52 °C. The cloud entity kept the real mode throughout.
- If the cloud entity is missing or unavailable, the cutoff falls back to the RAMSES mode check as before.
- Replayed on 26 Sep – 4 Oct history: all 9 scheduled morning charges still stop at 51.2–52.6 °C; all 7 boosts are left alone.

## 0.9.0 - DHW measured-temperature cutoff (commissioning prerelease)

Optional, off by default. Nothing changes until it is enabled in **Configure → DHW measured-temperature cutoff**.

- Stops a stored hot water charge when HA's own cylinder reading reaches the Evohome target plus a margin (default 1 °C). On the live house the controller misses 5–30 % of the cylinder sensor's reports. When it missed the ones just above 50 °C it kept charging until the sensor's next report, about an hour later, and the cylinder reached 61 °C (1–4 Oct). HA's gateways heard 155 of 156 of the same reports.
- Uses `ramses_cc.set_dhw_mode` only: a 60-minute temporary override with DHW off. The controller ends it by itself, so HA stopping can never leave DHW off for longer. While the cylinder is still above the controller's reheat point (target minus differential) the hold is renewed, up to 4 hours; once HA measures it below that point, DHW is handed back to the schedule.
- Acts only while the water heater follows its schedule, a charge is running (demand entity) and the reading is under 10 minutes old. Boosts and manual overrides are left alone. An unconfirmed stop is sent once more, then dropped until that charge ends. The same automation/script guard as the DHW target schedule applies.
- On a higher-target day from the DHW target schedule the cutoff follows that target.
- `sensor.home_heating_optimisation_dhw_cutoff` (watching / holding / unconfirmed / standby) and a `dhw_cutoff` block in `get_control_report`; every stop, renewal and release is journalled as `dhw_cutoff`.
- Replayed against 26 Sep – 4 Oct radio logs: every charge would have stopped at 51.2–52.6 °C, including the four that reached 61 °C.

## 0.8.3 - journal detail level, quiet-sensor freshness, switchpoint timing (commissioning prerelease)

- **Journal detail level.** New **Configure → Journal detail** option. *Standard* (default) no longer records the boiler's unchanged once-a-minute re-assertion or repeats of a room write the guard keeps blocking; target changes, failures, readbacks and manual holds are still recorded. *Debug* keeps everything. On the live house the boiler re-assertion was about 4,300 of 5,600 events a day, so the 20,000-event cap held only about three days; standard keeps about two weeks.
- **Quiet room sensors.** A room air sensor counts as fresh when it, or any other entity on the same device (humidity, battery), reported in the last 30 minutes. Battery sensors that only report on change were blocking writes for hours on steady days (live: Hall, Bedroom and Spare Room blocked roughly half the time). An unavailable sibling is not evidence.
- **Switchpoint grace.** The schedule-change time is now stamped with the control cycle's own clock. It was read a few microseconds later than the cycle time, so in the cycle that first saw a switchpoint the "zone still on the previous value" grace window was negative and every room reaching a switchpoint before its thermostat reported the new value was flagged as set by hand for up to 5 minutes.
- **Version.** The runtime version (device info, journal provenance) now matches the manifest; it had stayed at 0.8.1 in 0.8.2.

## 0.8.2 - only external openings affect room control (commissioning prerelease)

- Internal door contacts no longer change room control. Previously any contact under `sensors.contacts` that was not an opening's `contact_sensor` was treated as an adjacent door and made the room write its plain schedule target (`door_open`), so an open kitchen-to-hall door stopped the kitchen optimising.
- Only contacts attached to external openings (windows and outdoor doors, via `openings.items[].contact_sensor`) count. They drive the existing window override: after the open delay the room drops to the window setpoint (default 10°C) and returns after the close delay.
- The `door_open` room state and the `adjacent_door_open` diagnostic are removed.

## 0.8.1 - DHW schedule allows on/off automations (commissioning prerelease)

- Automations and scripts that only switch DHW on, off or to boost (`water_heater.set_operation_mode`, `ramses_cc.set_dhw_mode`/`reset_dhw_mode`/`set_dhw_boost`, on/off device actions) no longer block the DHW target schedule. Only target writers (`ramses_cc.set_dhw_params`/`reset_dhw_params`, `water_heater.set_temperature`, temperature device actions) block it.
- A boost active at window start still delays the raise until it ends, within the window.

## 0.8.0 - DHW target schedule (commissioning prerelease)

Optional, off by default. Nothing changes until it is enabled in **Configure → DHW target schedule**.

- Normal cylinder target (default 50°C) plus a higher target (default 60°C) in a local-time window (default 04:00–06:00) on selected weekdays (none by default). Evohome keeps its DHW schedule and on/off control; HHO only changes the setpoint via `ramses_cc.set_dhw_params`, always resending the observed overrun and differential. No mode, boost, reset or schedule calls.
- The raise happens once per date at window start, only with handover complete, no competing automation/script writer, no manual DHW override and the normal target in place. Intent is saved before any write; a save failure means no write. Starting mid-window skips that day.
- Normal is restored after observed charging, the measured cylinder temperature reaching the higher target and 10 minutes of continuous off demand, or when Evohome's schedule turns DHW off, or at window end. Outcomes: `complete`, `incomplete`, `no_charge`, `target_not_reached`, `insufficient_evidence`, `interrupted`.
- Any external target change pauses the schedule rather than being overwritten. Unload, reload and restart restore an owned raised target and never re-raise; recovery runs even if the feature was disabled or removed. Unconfirmed restores retry, then raise a `dhw_schedule_restore` repair.
- `sensor.home_heating_optimisation_dhw_schedule` and a `dhw_schedule` block in `get_control_report`. When enabled, the boiler engine reads the cylinder target from the selected water heater and flags it unconfirmed while a change is pending.
- Target scheduling only: not guaranteed thermal disinfection or legionella protection. See `docs/control-configuration.md`.

## 0.7.1 - bounded actuator calls (commissioning prerelease)

Patch for a live incident class: a wedged `ramses_cc` service pipeline left blocking `set_zone_mode` calls awaiting forever, so active room coordinators sat inside their control cycle for hours and the mode-selection service hung behind their refresh. No control decision or confirmation rule changes.

- Every actuator service call (`ramses_cc.set_zone_mode`, `number.set_value`) is bounded at 30 s. A call that does not return is treated as a failed write: `write_status` and the journal `command_result` outcome are `service_timeout`, memory is not advanced, and the existing bounded retry applies on the next cycle.
- Coordinators are self-diagnosing: a control cycle exceeding 120 s is abandoned with an error log and a journal `decision` with `outcome: cycle_timeout`; the last good data is returned with the note `cycle timed out; showing last good data` so scheduling continues and the cycle lock is always released.
- `set_mode` and the startup refresh persist and apply the mode first and wait at most 30 s for the coordinator refresh; a wedged refresh logs a warning and the service still returns.

## 0.7.0 - evidence, advisor workflow, reliability and migration (commissioning prerelease)

Closes the remaining software items of the [handover backlog (#12)](https://github.com/xpenno255/ha-home-heating-optimisation/issues/12). Physical commissioning ([#13](https://github.com/xpenno255/ha-home-heating-optimisation/issues/13) 24-hour review, [#14](https://github.com/xpenno255/ha-home-heating-optimisation/issues/14) boiler/DHW) is still outstanding; nothing here activates control or claims measured savings.

### Reliability
- Gateway monitoring ([#27](https://github.com/xpenno255/ha-home-heating-optimisation/issues/27)): optional list of RAMSES gateway online entities with an unresponsive threshold (default 10 minutes). One repairs issue and one persistent notification per outage, cleared with a recovery notification and flap count; `home_heating_optimisation_gateway_unresponsive` / `_gateway_recovered` events for automations; a diagnostic sensor per gateway and a `gateways` block in `get_control_report`. Startup and reload observe a two-minute minimum grace so a broker's transient offline message never alerts.
- Schedule retrieval diagnostics ([#15](https://github.com/xpenno255/ha-home-heating-optimisation/issues/15)): each room decision sensor now reports `schedule_fetch_status`, `schedule_fetch_failure_class` (`incomplete_fragments`, `transport_timeout`, `parser_error`, `unavailable`, `unknown`), `schedule_fetch_attempts` and `schedule_next_retry_at`. Retry timing and cloud/live/cache precedence are unchanged and now pinned by tests. Findings from the 20 September read-only investigation are in `docs/ramses-reliability-2026-09-20.md`.
- Same-temperature renewals ([#16](https://github.com/xpenno255/ha-home-heating-optimisation/issues/16)): confirmed that ramses_cc exposes no inbound packet provenance, so such renewals stay `matching_readback_unverified`. Added a `readback_hint` attribute for unverified and timed-out outcomes that explains what to check without claiming failed delivery or valve movement. Confirmation rules are unchanged.

### Evidence
- Intervention journal ([#17](https://github.com/xpenno255/ha-home-heating-optimisation/issues/17)): every decision change, command request, service result, readback transition, manual hold, schedule change, mode change, handover, rollback and adjustment note is a versioned event with controller, configuration-era, model and schedule-source provenance. `get_journal` action, `Intervention journal status` sensor, `Enable intervention journal` option (on by default). Bounded to 20,000 events / 30 days; storage faults never affect control.
- Metered energy evidence ([#25](https://github.com/xpenno255/ha-home-heating-optimisation/issues/25)): up to three energy or gas counters recorded as five-minute kWh buckets with reset, rollover, gap and unit handling plus heating/DHW share, outdoor temperature, configuration era and intervention context (90 days). `get_energy_report` action, energy status and per-meter daily kWh sensors. Comparisons return `insufficient` rather than a number when periods are not comparable; kWh per degree hour is labelled association, not causal evidence. Advisor evidence gains an allowlisted `energy` fact.

### Advisor workflow
- Report reader and notifications ([#18](https://github.com/xpenno255/ha-home-heating-optimisation/issues/18)): `get_advisor_report_summary` renders one retained report as Markdown plus structured fields; `Advisor latest report` sensor carries identifiers and counts only. Opt-in notifications to `notify.*` targets or a persistent notification, announced once per report and at most once per task per day on failure.
- Follow-up questions ([#19](https://github.com/xpenno255/ha-home-heating-optimisation/issues/19)): `ask_advisor_followup` asks one bounded question about a retained report, answered from its saved evidence snapshot with cited fact IDs, flagged unsupported claims and named missing data. Requires a dedicated follow-up AI profile; no fallback. Up to 10 conversations of 8 turns, restored across restarts; `get_advisor_followup` returns one conversation.
- Recommendation decisions ([#20](https://github.com/xpenno255/ha-home-heating-optimisation/issues/20)): every stored finding becomes a `proposed` recommendation with a stable ID. `decide_recommendation`, `mark_recommendation_applied`, `evaluate_recommendation` and `get_recommendations` record owner decisions and outcomes; accepting a recommendation changes no heating setting. Association-only follow-up eligibility (7 days, 80% coverage, unchanged configuration era, energy comparability when available).
- Bounded trials ([#21](https://github.com/xpenno255/ha-home-heating-optimisation/issues/21)): `propose_trial`, `approve_trial`, `start_trial`, `stop_trial`, `reject_trial`, `evaluate_trial`, `get_trials`. One allowlisted tuning parameter per trial (room `trust_k`/`cap_up`/`cap_down`, boiler `design_flow`/`design_outdoor`/`return_ceiling`) with bounds, max step, baseline, predeclared criteria, expiry and rollback. Trials run only on a scope already active/auto with ownership ready; they never change modes, DHW protection or issue actuator commands. Supervised every minute and rolled back with readback verification on expiry, comfort or degree-hour breach, manual override, mode change, guard, unload or restart; an unverified rollback raises a `trial_rollback_failed` repairs issue. See `docs/bounded-trials.md`.
- Coordination and learning design ([#22](https://github.com/xpenno255/ha-home-heating-optimisation/issues/22)): `docs/coordination-and-learning-design.md`, design only, nothing implemented.

### Legacy migration
- Identity migration ([#23](https://github.com/xpenno255/ha-home-heating-optimisation/issues/23)): `preview_identity_migration`, `migrate_identities` (`confirm: true`) and `rollback_identity_migration` move compatible legacy OT/BFC output entity IDs onto the consolidated entities through a registry rename so history and long-term statistics follow; revised or estimated metrics are archived. Refused while legacy entries are enabled, before handover, or while any control is active.
- Radiator Analytics import ([#24](https://github.com/xpenno255/ha-home-heating-optimisation/issues/24)): `preview_history_import`, `import_history` (`confirm: true`) and `retire_legacy_store` (`confirm: true`) copy compatible legacy observations and notes into a separate private imported era, keyed by checksum so repeats are skipped; current analysis is unchanged.

## 0.6.4 - estimated boiler efficiency (commissioning prerelease)

- Add an optional **Estimated boiler efficiency (%)** diagnostic for the British Gas 430/i natural-gas profile. Disabled by default; select the profile in the boiler-control options to enable it.
- Estimate from return temperature and manufacturer full-load reference data on a gross-energy basis. It is guidance, not metered efficiency, load-adjusted efficiency, seasonal efficiency or proof of savings.
- Require configured return-temperature, burner-modulation and heating-active sources, fresh readings and an observed uninterrupted burn of at least five minutes; report unknown while off, warming up, outside the 30–60 °C return range or missing reliable data.
- Expose status and model assumptions as sensor attributes. Boiler control, setpoints, energy counters and reported savings are unchanged.

## 0.6.3 - restart ownership reconciliation (commissioning prerelease)

- Preserve room policy ownership, manual holds and window timers until room and hub restoration finish, including decisions that would send no command.
- Reconcile saved ownership/manual history only after a two-minute startup settling interval and a fresh primary thermostat report at or after that interval, with a readable schedule reference.
- Keep rooms awaiting reconciliation in `no_data` with an explicit reason, no actuator commands and a retry every minute; missing or stale inputs keep the room deferred.
- Preserve genuine manual changes, off settings and existing hold deadlines; retain runtime-only command acknowledgements.
- Do not automatically clear previously saved manual holds, which cannot safely be distinguished from genuine user adjustments.

## 0.6.2 — radio fault recovery (commissioning prerelease)

- Exclude state projected during a thermostat service call from command confirmation.
- Recognise a return to an exact previous, still-owned override separately from a new manual adjustment, with a bounded recovery retry.
- Keep same-temperature renewals explicitly unverified when the source cannot prove acknowledgement; an expiry change alone is insufficient.
- Serialize optional radio schedule downloads in the background, skip unavailable zones, and back off repeated failures from five minutes to an hour.
- Refresh the offline cache timestamp after a successful download even when the schedule is unchanged.

## 0.6.1 — controller readiness (commissioning prerelease)

- Configure and edit consolidated controllers independently of legacy integrations, with explicit shadow/ownership safeguards and separate observation/control sensor choices.
- Track requested, sent, pending and confirmed radiator targets using subsequent thermostat readback; distinguish service success, missing echoes and failures.
- Include command timing, schedule source and model-version provenance in sampled controller history.
- Follow source entity registry renames across configured observation/control/MQTT references while retaining room identities and rollback snapshots.
- Validate control continuity through optional Recorder, history-save and AI failures.
- Publish the consolidated controller regression suites using synthetic survey fixtures, with a documented supervised trial and retained legacy rollback.

This includes the previously local 0.6.0 control consolidation below. Physical commissioning remains outstanding; new setups and imports remain in shadow.

## 0.6.0 — consolidated control (local development release)

- Port the existing comfort and boiler engines with their regression suites.
- Import room sensors, tunables, occupancy settings and surveys into independent shadow control.
- Add journalled handover, legacy-writer checks, persistent independent modes and rollback.
- Use actual non-retained EMS-ESP MQTT payload receipt for telemetry freshness.
- Retry missing RAMSES schedules and bound offline schedule-cache use.
- Keep original observation measurements separate from selected comfort-control room air.


## 0.5.2 — consistent advisor report requirements

- Share report limits between prompt instructions, schema field descriptions and local validation, including the 12-reference limit per finding and required follow-up checks.
- Keep provider schemas compatible with Anthropic and local grammar backends; reject out-of-bounds reports locally without trimming content or making automatic retry calls.
- Expose report rejection categories without private response text.
- Clarify the difference between recovery episodes and burner cycles, state changes and physical sensor freshness, and current controller state and historical behaviour.
- Interpret Recorder's naive database timestamps as UTC, keeping restart-gap boundaries correct in non-UTC HA timezones. Rebuild the current history era once and retain the previous era privately.

## 0.5.1 — provider diagnostics and repeatable history sampling

- Align sampling and daily backfill boundaries so overlapping reloads reuse the same sample grid.
- Rebuild the current recording era once while retaining the prior era privately.
- Expose provider error categories without private error text.
- Document the verified local profile output allowance, including Home Assistant prompt overhead.

## 0.5.0 — optional Heating Advisor

- Per-task AI Task profiles for daily summaries, weekly reviews and investigations.
- Extended OpenAI and Anthropic profile checks with tools disabled; provider-owned model/effort settings.
- Bounded evidence, strict report/reference validation and private retention of 20 reports.
- Optional local-time schedules, persisted call limits, timeouts and unload cancellation.
- Separate advisor options, status sensor and run/list report actions.

## 0.4.0 — history retention and survey compatibility

- Separate recorded-state availability from recent-change coverage; retain the previous conservative policy as an option.
- Exclude known Recorder downtime and use conservative expiry for unclean runs.
- Keep room/activity events; sample numeric boiler context every minute and controller intent every five minutes.
- Store controller context separately and compress historical payloads; migrate older stores with a distinct observation era.
- Honour supplied internal-wall/floor survey defaults with explicit provenance.
- Represent unsurveyed neighbours as named references, preserve qualifiers, and expose missing wall shares as advisories.

## 0.3.0 — read-only house survey

- Optional house.yaml and room-file loading with explicit thermostat mappings.
- Thermal/layout context in reports: dimensions, boundaries, neighbours, openings, construction U-values and radiator ratings.
- Preserved confidence labels, survey revision and validation warnings.
- House model status, standalone report and reload actions.
- Address, network, photo and occupancy-routine fields excluded from evidence.
- Survey changes preserve measured history; source files are never written.

## 0.2.0 — historical analytics

- Optional shared history, background Recorder backfill and bounded private storage.
- Coverage-gated comfort/demand metrics, observed recoveries and matched comparisons.
- Daily comparison, adjustment journal and structured report actions.
- Optional OT/boiler decision context, isolated from measured comfort metrics.
- Corrected selected-demand activity, independent expiry and Recorder boundary handling.
- Prior source era retained; corrupt/unsupported history preserved without overwrite.
- Legacy engine parity on 12,061 observations, nine rooms and four window sizes.

This version remains observation-only and makes no AI calls.

## 0.1.0 — observation foundation

- One setup/options flow for room and optional boiler/system sources.
- Shared timestamped observations with unit conversion and explicit source quality.
- Room temperature, commanded target, demand and positive-deficit sensors.
- Actual flow/return, flow-setpoint readback, heating/DHW and input diagnostics.
- Timed source expiry, event updates, unload cleanup and retained room identities.
- Quality-only downloadable diagnostics and deterministic manual-install ZIP.
- Implementation inventory, migration/handover design and future AI-profile architecture.

This development version has no control writes, legacy imports, history analytics
or AI calls. Existing integrations remain the controllers.
