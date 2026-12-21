# Home Heating Optimisation

<img src="custom_components/home_heating_optimisation/brand/icon.png" width="96" alt="Home Heating Optimisation">

A Home Assistant integration that runs the heating of a house with Evohome radiator zones
and an EMS-ESP boiler. It sets each room's target so the room *feels* as warm as its schedule
asks, sets the boiler's flow temperature, looks after hot water, and records enough to judge
whether a change helped.

- Rooms are controlled through [RAMSES](https://github.com/ramses-rf/ramses_cc) (Evohome),
  the boiler through [EMS-ESP](https://emsesp.org). HHO works on top of them and the Evohome
  schedules stay in charge: every room target is a temporary override that runs out by itself.
- Everything that acts starts switched off or in **shadow**. In shadow it works out and shows
  what it would do, and sends nothing.
- Each part works alone. You can use it only to observe and measure.

It is written for one house. The [changelog](CHANGELOG.md) says what changed in each release
and why.

## Install

Requires Home Assistant **2026.9.0 or newer**.

With HACS: **HACS → ⋮ → Custom repositories**, add
`https://github.com/xpenno255/ha-home-heating-optimisation` as an **Integration**, install
**Home Heating Optimisation** and restart Home Assistant. By hand: copy
`custom_components/home_heating_optimisation` into your `custom_components` directory and
restart.

Then add **Home Heating Optimisation** under **Settings → Devices & services**, choose the
room thermostats, name the rooms and pick any extra sensors. This only observes. To control
the heating, follow [control configuration](docs/control-configuration.md) and the
[commissioning checklist](docs/commissioning.md). Coming from OT Thermostat Control and
Boiler Flow Control, see [import and handover](docs/control-and-handover.md).

## Options

Under **Settings → Devices & services → Home Heating Optimisation → Configure**:

| Section | What it does |
| --- | --- |
| Room, system and survey mappings | Rooms and sensors to observe, the [house survey](docs/house-survey.md), [historical analytics](docs/historical-analytics.md) and the [journal](docs/intervention-journal.md) |
| Comfort and boiler control | The sensors, actuators and limits used for [control](docs/control-configuration.md). Can only be changed while everything is in shadow |
| Heating Advisor | Optional [AI reviews](docs/heating-advisor.md) of the recorded evidence. Advice only: it cannot change a setting |
| Gateway monitoring | Tells you when a [RAMSES gateway](docs/radio-schedule-recovery.md#gateway-monitoring) goes offline |
| Room sensor watch | Falls back to the thermostat when a [room sensor](docs/room-control.md#room-sensor-watch) goes silent, and tells you |
| Metered energy evidence | [Gas, electricity or heat meters](docs/energy-evidence.md), kept with weather and hot water context |
| Daily scorecard: black globe | An optional globe thermometer, to compare the estimated felt temperature with a measured one |
| DHW target schedule | A [higher hot water target](docs/control-configuration.md#dhw-target-schedule) on chosen days, and visitor mode |
| DHW measured-temperature cutoff | [Stops a hot water charge](docs/control-configuration.md#dhw-measured-temperature-cutoff) that has gone past its target |
| Optimum start predictor | Learns how fast rooms [warm and cool](docs/control-configuration.md#optimum-start-predictor-shadow). Predicts only; the pre-heat uses it |
| Warm-up flow boost | [Hotter flow](docs/control-configuration.md#warm-up-flow-boost) while many rooms call, catch-up, overdrive, and spreading heat over open radiators |
| Planned morning pre-heat | [Starts each room early](docs/control-configuration.md#planned-morning-pre-heat) so it is warm at its scheduled time |
| Away setback | [Lowers the targets](docs/room-control.md#away-setback) while everyone is out |
| Boiler during hot water charges | Two aids for [long hot water charges](docs/control-configuration.md#boiler-during-hot-water-charges) |

Per-room extras (predictive maintenance and braking, sensor match) are switches; see
[room control](docs/room-control.md).

While the Evohome controller itself is set to **Away** or **Off**, all of it stands down. See
[Evohome away and off](docs/room-control.md#evohome-away-and-off).

## Entities

| Group | Entities |
| --- | --- |
| Each room, observed | Air temperature, commanded air target, air target deficit, heat demand |
| System, observed | Outdoor, flow and return temperature, flow setpoint readback, operating state, space heating and DHW active, input availability |
| Each room, controlled | Mode select; `state` sensor with the decision and its reason; comfort and air targets, felt temperature, schedule, offset; switches for enabled, occupancy, sensor match, predictive maintenance and braking; numbers for trust, caps and overdrive |
| Boiler | Mode select; mode sensor with the decision and its reason; flow setpoint, hot water and cycling status; numbers for the design point, return ceiling and DHW delta; switches; a DHW reset button; [estimated efficiency](docs/boiler-efficiency.md), burner starts and burn length |
| Hot water | Target schedule and cutoff status, visitor mode switch and end time |
| Warm-up | Pre-heat, optimum start, and per-room start and stop predictions |
| Evidence | Heating history status, daily comfort comparison, daily scorecard, energy per meter, journal, gateway, house model and advisor status |
| Card | `sensor.home_heating_optimisation_rooms_overview` |

Bad or missing inputs show as unknown, with the cause in the `quality` attribute. See
[source quality and units](docs/source-identity.md). The bulkiest live attributes are not
recorded by Home Assistant's Recorder; readings, targets and reasons are.

## Rooms card

Every room at once: temperature against target, what Evohome was told and why, valve demand
and pre-heat, with the boiler, hot water and away setback. Blue is too cold and orange an
overshoot; grey is a room still cooling to a lowered target or held open to spread heat. It
loads on every dashboard by itself:

```yaml
type: custom:hho-rooms-card
# optional:
# title: Heating
# columns: 3        # otherwise follows the card width: 2 from 300 px, 3 from 760 px
# tolerance: 0.15   # °C either side of target that counts as on target
# order: [Kitchen, Living Room, Hall]   # display order; others follow
# hot_water: false   # hide the hot water tile
# more_info: false   # tapping a tile no longer opens its thermostat
```

The figures are renewed at least every five minutes; the card says **stale** after ten.

## Actions

All are named `home_heating_optimisation.<action>`. Those marked **admin** can only be run by
an administrator, or by an automation or script that runs without a user.

| Action | Use |
| --- | --- |
| `get_report`, `record_adjustment` | [Historical metrics](docs/historical-analytics.md), per room (they are not separate sensors); note a change you made by hand |
| `get_scorecard` | One row per day: weather, gas, time on target, burner starts |
| `get_energy_report` | [Metered days](docs/energy-evidence.md) and whether they can be compared |
| `get_journal` | [What was decided, sent and changed](docs/intervention-journal.md). `include_private` is **admin** |
| `get_control_report` | Everything the controllers currently know and why a room is blocked |
| `get_house_model`, `reload_house_model` (**admin**) | The [house survey](docs/house-survey.md); read its files again |
| `set_preheat_lead` (**admin**) | Set the learnt lead of one room's warm-up for one time of day |
| `run_review`, `get_advisor_reports`, `get_advisor_report_summary`, `ask_advisor_followup`, `get_advisor_followup` | [Advisor](docs/heating-advisor.md) reviews and questions |
| `get_recommendations`, `decide_recommendation`, `mark_recommendation_applied`, `evaluate_recommendation` | Keep track of [advice and what came of it](docs/heating-advisor.md#recommendation-decisions-and-outcomes) |
| `preview_control_import`, `import_controls`\*, `handover_controls`\*, `rollback_controls`\* | [Take over from the old controllers](docs/control-and-handover.md), or give control back |
| `preview_identity_migration`, `migrate_identities`\*, `rollback_identity_migration`\* | [Move old entity IDs](docs/control-and-handover.md#identity-migration) and their history |
| `preview_history_import`, `import_history`\*, `retire_legacy_store`\* | [Import Radiator Analytics history](docs/historical-analytics.md#importing-radiator-analytics-history) |

\* **admin**, and needs `confirm: true`. `rollback_controls` ends HHO's control of the heating.

## More documentation

- [Room control](docs/room-control.md): what can change a room's target
- [Command confirmation](docs/command-confirmation.md): how a sent target is checked
- [Source entities](docs/source-identity.md): quality, units and renamed entities
- [Schedule recovery](docs/radio-schedule-recovery.md): what happens when Evohome's schedules
  cannot be read
- Investigation notes, September 2026: [RAMSES reliability](docs/ramses-reliability-2026-09-20.md),
  [renewal acknowledgement](docs/renewal-acknowledgement-2026-09-20.md)

Before removing the integration, set every room and the boiler to shadow. Room overrides
already sent run out by themselves; check the boiler's own flow temperature setting.

## Development

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements-test.txt
.venv/bin/ruff check custom_components tests scripts
.venv/bin/ruff format --check custom_components tests scripts
.venv/bin/pytest -q
.venv/bin/python scripts/build_release.py
```

GitHub Actions runs the same checks, hassfest and HACS validation on every change, and the
tests once a week on a newer Home Assistant. `build_release.py` makes the ZIP for a manual
installation. The icons come from `assets/icon.svg` with `python scripts/build_icon.py`
(needs `CairoSVG==2.8.2`).
