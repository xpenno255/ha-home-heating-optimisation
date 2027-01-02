# Gentle heating

Conventionally Evohome's call starts and stops the boiler, so radiators swing between hot and
cold. Gentle heating keeps the call and the pump on and steers only the flame: long burns at the
boiler's lowest power, then pauses in which the pump evens out the warm water.

It is off by default. Turned on in the options, it gets a mode of its own, **Gentle heating mode**:

| Mode | What it does |
|---|---|
| Shadow | Works out what it would do and sends nothing |
| Active | Runs the boiler's flow target and power limit, and opens and closes the radiators |

Active needs the boiler control in *auto*, the rooms it may use in *active*, the boiler's pump and
its power limit (a number that lapses by itself, such as EMS-ESP's `selburnpow`).

## What it does

- **Burn**: lowest power, until the water has warmed through a band. Radiators join until enough
  is open for a long burn. See also [Cold weather](#cold-weather).
  The flame waits, for five minutes at the most, until a radiator reads open and any hot water left
  standing in the pipes has gone: lit sooner, the boiler stops within a minute.
- **Pause**: a flow target far below the water puts out the flame; the pump keeps running.
- **Warm-up after the night**: one long, hot burn that has eased off before the rooms are due. See
  [The warm-up from cold](#the-warm-up-from-cold).
- **Hot water**: the radiators are turned down, by night too, so all the heat goes into the cylinder.
  Normal control has the boiler, at more power if you allow it. See [Hot water](#hot-water).
- **Night**: normal control has the boiler and the rooms, until the rooms must begin to warm. Or
  gentle heating holds them, if you let it: see [The night](#the-night).

A room's comfort target stays what it was. Overdrive, heat spreading, predictive maintenance and
the planned pre-heat stand aside while gentle heating is steering, and learn nothing from it: it
learns its own warm-ups. A
thermostat turned by hand and an open window still win; a room set by hand still gets heat.

## The warm-up from cold

After hours without heating the boiler gets all the power you allow until the water is hot, then as
much as keeps it there. It does not stop on the way, because stops cost time. The water to the
radiators never goes over 67 °C, and is held under a ceiling (the mean of flow and return, 60 °C at
most) that comes down:

- as the main rooms get within 0.7 °C of their targets, counting the heat already on its way, down to
  the water that will [hold them](#the-water-that-holds-the-rooms) in this weather and no lower;
- over the 40 minutes before they are due: 10 minutes before, it is down to 52 °C even if they are
  still short, so the radiators are not hot when you get up;
- when the return passes 52 °C, so the boiler keeps condensing. At 54 °C only the least power is left.

Ordinary burns and pauses take over once the main rooms are within 0.1 °C, or when even the least
power is more than the radiators take. The hot part comes back if clearly more radiator opens after
that: a small room may start well before the big one. If a main room is still short at its scheduled time, the
gentler end of the warm-up goes on until it is within 0.2 °C, for 2 hours at the most. It also ends
when the target comes down or the room's heating hours are over. Other rooms get 45 minutes, and
never make the water hotter.

| Option | What it changes |
|---|---|
| Highest power, for a warm-up from cold | 60 % by default. More warms the house sooner. Above the normal limit it also needs the boiler's stored power limit, see [Hot water](#hot-water) |
| Water to ease the radiators down to | 44 °C by default. Used only while the outdoor temperature is not known: then the water comes down to this by the clock, from 1.25 °C short |
| Minutes before the rooms are due | 10 by default |

These three apply at once, without a reload. On the sensor `warm_up_power` is `on` during the hot
part, and afterwards says why it ended: `rooms_there` or `more_than_radiators_take`.

## The water that holds the rooms

A room at its target loses heat in proportion to how much colder it is outside, so the water that
just holds it there depends on the weather: for a room at 20 °C about 40 °C (the mean of flow and
return) at 5 °C outside, and 45 °C at 0 °C. Gentle heating works it out for the main room with the biggest
radiator that is warming up, or for the bigger main room otherwise. A warm-up eases down to it, and
the burns after it go on from there. Without it the water could only follow a shortfall, and in the
cold a room would settle a few tenths under its target.

One figure per room is learnt from hours after dark in which the room stayed level with its
radiator open. `holding_water` on the sensor shows the result for now.

## Cold weather

When it is cold one burn can last all day, and lowest power may not hold the main rooms. So within a
burn the water follows them. While one is 0.25 °C or more under its target (averaged over 5 minutes),
the water gets 1 °C warmer every 5 minutes, to a level that depends on how short the room is and never
over the usual highest. From 0.1 °C it does so only up to the water that holds the rooms. Once the flame has been on for 10 minutes the boiler may give up to 10 points more
(41 % where the lowest is 31 %), only as much as the water needs. Lowest power is back once the room
is within 0.1 °C on average, and the water cools a degree at a time once the rooms are over their targets.

A main room counts only while its radiator is open. Rooms with an open window, or that HHO does not
run at the moment, do not count.

### Deep cold

In very cold weather the usual highest water may not be enough. The switch **Gentle heating deep cold**
(`switch.home_heating_optimisation_gentle_heating_deep_cold`), off by default, lets it go further
while a main room is 0.5 °C or more under its target: up to 3 °C warmer water, and up to 50 % power
where the lowest is 31 %. The usual limits are passed first, and it goes back to them as the room
recovers. It works at once, without a restart, and is remembered. The radiators are hot for longer, so
turn it on only when a main room stays short for hours. The boiler's stored power limit must allow the
extra power.

On the sensor `deep_cold` is `off`, `ready` (allowed, not needed now) or `in_use`.

## The night

By default normal control has the night: short burns, and rooms that can sink some tenths under their night
temperature, which the morning then has to make up for. The switch **Gentle heating at night**
(`switch.home_heating_optimisation_gentle_heating_nights`), off by default, keeps gentle heating on
around the clock. It applies to the night hours and to every room outside its operating window:

- such a room is held at its **scheduled temperature as it is**, without the comfort correction and
  the top-up it has by day, since nobody sits there to feel a cold wall;
- the circulation room closes at its own night temperature, like the others;
- the morning's warm-up is still the hot one, and hot water still comes first;
- a thermostat turned by hand and an open window count as they do by day. So a room with a window left
  open at night is set to the window temperature until it is shut;
- from ten minutes before hot water is due until it is heard to begin (or for 10 to 25 minutes, if it
  does not), normal control has the boiler, so the cylinder is heated even if its valve is heard late;
- if gentle heating has to let go, normal control has the house, as by day.

It works at once and is remembered. It costs some gas, because the rooms are warmer at night: on a simulated house
2 % of the day's gas at 9 °C outside, 4 % at 5 °C, 6 % at 1 °C and 9 % at -3 °C. On the sensor
`nights` is `held` or `normal_control`.

## When a warm-up starts

Each room learns how many minutes it needs for each degree, once for a start from cold and once for
the day. The time allowed is that pace times the climb, plus a few minutes for the radiator to get
hot and a margin of 20 minutes. It starts earlier when:

- **it is colder outside**: from cold about 5 % longer for each degree below 8 °C (half as long again
  at 0 °C), by day 2 %;
- **more rooms are below their target**: they share the boiler's low power, so the water is cooler.
  1 % longer for each kW of radiator open above 12;
- **hot water is due by day**: that time is not heating time, and is added.

After the night it is the other way round: a warm-up waits until a hot water charge that falls
inside it is over, even if that leaves less time than it would have had.

Together these are limited to between 30 % less and 120 % more from cold, and 15 % less and 40 % more by
day. How much the weather matters differs from room to room, so a past warm-up counts for more the
nearer its weather was to today's. In
weather more than 3 °C colder, or with clearly more radiators open, than a room has warmed up in
twice before, it is never allowed less time than the first cautious rule gave (30 minutes and
60 minutes for each degree from cold, 40 and 140 by day, lengthened for the weather and the load).
It never starts more than four hours ahead.

It learns from every warm-up in *active* that it saw from the start. Not from one with a window
open, a room set by hand, a lowered target, lost readings, hot water in the middle of it or another
heat source, such as an oven.
After a late one, the next in similar weather (within 4 °C) starts earlier at once; a mild morning after
a late cold one does not. The first guess comes from the room's warm-ups
under normal control.

On the sensor, each room's `warm_up` shows the next start and what it was worked out from, and
`last_warm_up` what was expected and what it took. The journal keeps each one: `warmup_ended`, and
`warmup_due` with how far short the room was when the rise came.

## Hot water

Evohome begins and ends each run, by its cylinder sensor. A run is the boiler heating the cylinder:
a boost that is still on afterwards does not count, and if water used during it makes Evohome heat
the cylinder again, that is a new run.

- **Radiators off.** Every radiator that would call is turned down until the run is over, a room
  that is warming up included. A cold room too: one warm radiator would keep the extra
  power below from the whole run. They come back after 75 minutes (2 hours for a target
  of 55 °C or more) even if the cylinder is not hot yet, and warm-ups then begin beside it. If
  Home Assistant stops, they come back by themselves within the hour.
- **The start is not missed.** The valve's "on" can be heard 12 minutes late. A run is also taken to
  have begun a minute after the boiler was called with hot water on in Evohome, the cylinder well
  under its target and the radiators' valve shut. That is dropped if the valve is still not heard
  after 25 minutes.
- **Sooner back to the rooms.** The valve's "off" can be heard 17 minutes late. The rooms may start
  once the boiler has been off for a minute with the cylinder read within 1 °C of its target, or at
  all of a target of 55 °C or more: at once if it was read at all of its target, otherwise three
  minutes later. This never touches the cylinder's own control.
- **A higher target must be known early.** The cylinder sensor asks for the target every 4 hours and
  reports often only near the one it was told. See the window of the
  [DHW target schedule](control-configuration.md#dhw-target-schedule).
- **More power**, off by default. Set *Highest power for hot water* above the normal limit. The
  boiler then gets the higher flow temperature, and full power until the return is 10 °C under
  its limit, easing off to the least power just past it. Once little of the extra power is left,
  the rest of the run may go to a warmer return: set *The same for the end of a run* above the first
  limit (55 and 70 °C, say). That condenses while the water is cool and does not dawdle after. Only with every radiator shut, every
  reading known, the time limit not passed and no flow set by hand. It goes back to normal power for
  the rest of a run if the water gets far too hot or the boiler stops three times by itself.
  **The boiler may hold it down** with a limit of its own, kept in its memory (`burnmaxpower` with
  EMS-ESP). Choose that number under *The boiler's stored power limit* and it is raised when the
  extra power begins, for hot water or for a warm-up from cold, and put back when that is over, a fault or a hand on the boiler ends it, or
  HHO stops. What it was is saved first, so it is also put back after a crash; until Home Assistant
  is running again it stays raised. A warm-up that follows hot water takes the raised limit over, so it is
  not written twice. A run raises it twice at the most, and five minutes without a use
  for it put it back. A value you set yourself meanwhile is left alone, unless it is the raised one. If it
  cannot be put back within ten minutes a repair says so, and it is tried on. Leave it empty and it
  is never touched.
  Its power, flow temperature and return limits can be changed during a run and apply at once; any
  other option reloads HHO, which ends a raised target.
- **How long it takes** is worked out from how cold the cylinder is and learnt from recent runs. It
  is used only to plan warm-ups.

`observed.cylinder_run` on the sensor shows the run, and `last_hot_water` how the last one went.

## When it lets go

Normal control takes over by itself, and gentle heating comes back by itself, when a reading is
missing for two minutes, Evohome is away or off, or the boiler control is not in auto.

On a fault (the flame does not stop or does not light, the power limit is ignored, the pump stops,
burns are repeatedly short, the water is far too hot) it goes back to normal control, raises a
repair and a notification, and **stays off** until Active is chosen again.

The radiator valve's "on" is sometimes heard late, or not at all. That alone is no fault: behind a
shut valve the water reaches its target within a minute or two. After three minutes of flame with
the flow well under its target, or at the warm-up's highest target without the flame going out, the
valve counts as open for that burn and the pause after it. If the boiler stops itself in a warm-up,
the valve must be proven open again. While a reading is missing a warm-up asks for the least power. A
hot water run that starts then gets no extra power until every radiator reads shut.

If Home Assistant stops, the flow target and the power limit lapse within a few minutes, as they
do under normal control.

## Setting it up

Options: **Gentle heating**.

| Rooms | What they do |
|---|---|
| Main | Decide how warm the water is and whether more power is needed. Topped up, with shorter pauses |
| Comfort | Topped up, with shorter pauses, but never make the water hotter. For an office with a small radiator |
| Circulation | Stays open longest, so the pump keeps running. Never starts a burn |
| All others | Heated to their target |

*Topped up* means that a room its own radiator has warmed is held near that peak for two hours,
at most 0.4 °C over its target, and then let go. A room can be only one of these.

Also give the boiler's pump, its power limit, a flow sensor on the pipe if there is one, and the
night hours.

## Reading the sensor

`sensor.home_heating_optimisation_gentle_heating`:

| State | Meaning |
|---|---|
| `burn` | The flame is on |
| `pause` | The flame is out and the pump running |
| `idle` | No room needs heat |
| `hot_water` | The cylinder is being heated |
| `rest` | Night, but for hot water: normal control has the house. Not with the night switch on |
| `waiting` | Active, but it may not run: see `waiting_for` |
| `no_readings` | Something it needs is missing: see `missing` |
| `stood_down` | Evohome is set to away or off |
| `fault` | It has just stopped itself: see `last_fault` |

Its attributes give the flow target and power limit, what each room is told and, under `observed`,
what the heating is doing. `waiting_for_radiators` is true while a burn has begun but its flame is
held back until a radiator is open. Changes of phase, commands and faults are kept in the
[journal](intervention-journal.md) as `gentle`.

In shadow the temperatures are real, but the boiler is imagined to obey. It shows **when** gentle
heating would start and stop and **which** rooms it would open, not how warm the rooms would then
have been or how much gas it would have used.
