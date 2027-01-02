# Room control: what can change a room's target

Each controlled room has a mode (`shadow` or `active`). In `shadow` the room's target is
worked out and shown but nothing is sent. In `active` HHO writes the zone target to Evohome
as a temporary override, so the room returns to its Evohome schedule by itself if HHO stops.
A target set by hand is respected for the room's manual hold time.

The target sent to a zone is made of:

- the air temperature that gives the scheduled comfort temperature in that room, from the
  house survey, the weather and the boiler flow (limits: `trust_k`, `cap_up`, `cap_down`);
- the occupancy offsets and the away setback;
- the [RealFeel boost](#realfeel-boost), if it is on;
- the usual difference between the room's sensor and its thermostat (**sensor match** switch);
- overdrive, heat spreading or predictive maintenance: a lift while the room is short of
  heat, described in [warm-up flow boost](control-configuration.md#warm-up-flow-boost).

## Evohome away and off

The Evohome controller's system mode decides whether the integration acts. While it is
`away` or `off` (`heat_off`) every part that writes to the heating stands down and Evohome
uses its own away or off behaviour: set it from the app, the controller or an automation
(the holiday automation sets Away). Back in Auto, control resumes after five minutes.
A controller that cannot be read changes nothing. Eco, day off and custom are not handled.
The rooms card shows "Paused" while this applies, and the daily scorecard counts the hours
(`passive_hours`).

## At-home mode

For a bank holiday or a day off: a weekday heated like a Saturday. Each room has a **Control at
home enabled** switch, off by default. Turn it on for the rooms that should take part, then use
`input_boolean.at_home_mode` (a helper you create) on the day.

- **Turned on before 18:00** it covers that day. **From 18:00** it covers the next day as well,
  so the morning's warm-up already aims for it.
- It turns itself off at the midnight that ends its last day. Turn it off and on again to start
  afresh. A restart does not end it.
- Saturday's times and temperatures both apply. Saturday and Sunday keep their own.
- Evohome's own schedule is not changed. HHO sends the target as it always does, so outside its
  operating window, or if it stops, the room is on its weekday schedule.
- A dial turned to exactly the weekday's temperature is taken for the schedule, not for a hand.
- It needs the room's weekly schedule from RAMSES RF. Without it the room keeps its weekday.

## Away setback

Options: **Away setback**, off until enabled. While every chosen person is away, each room's
target comes down in two steps, and goes back up the moment someone is home. If someone
leaves a chosen work zone the setback lifts early, so the house can recover before they
arrive. It returns when they have gone back to work or nobody arrives in time. A person whose
location is unknown counts as at home. After a short gap in someone's location the absence
carries on where it was. Visitor mode suppresses the setback, and it never exceeds 2 K.

## RealFeel boost

Options: **RealFeel boost**, off until a sensor is chosen. Each room applies a share of the
correction its cold walls and windows ask for (`trust_k`). While the weather service's "feels
like" temperature is below the outdoor temperature, this raises that share, so the room is a
little warmer on a windy day than on a calm one with the same temperature outside.

- Each room has a number, **Control RealFeel points**: the percentage points added for each
  degree of difference. 0, the default, leaves the room out. With 5 points, a room at 40 % goes
  to 55 % when it feels 3 °C colder than it is.
- **Most percentage points to add** limits it for the whole house (30 at first). No room applies
  more than its whole correction, and `cap_up` still holds.
- In mild weather the correction itself is small, and so is what this adds. With sun on the
  glass and no cold to make up for, it adds nothing.
- The difference is the average of the last hour, and the targets follow it in steps, so gusts do
  not move them. If the sensor goes quiet the last average stands for 3 hours, then nothing is
  added. The average survives a restart.
- If the weather service has a second figure for the shade, choose that one: HHO already allows
  for sun on the windows.
- A warm-up aims for the raised target. Outside its operating window a room keeps its scheduled
  temperature.

The room state shows `realfeel_gap_k`, `realfeel_share` and `realfeel_k` (what it adds to the
target), and the control report has a `realfeel` section.

## Room sensor watch

Options: **Room sensor watch**. When a room's own air sensor is unavailable, or silent for
longer than the set time, the thermostat's reading stands in, corrected by the usual
difference between the two. A repair notice and an optional notification tell you when a room
has run on the stand-in for a while and when a battery is low. The rooms card shows it too.

## When a room cannot be controlled

After three failed checks in a row a room is shown as `failed` (**Not controlled** on the
card) with a repair notice. Nothing is sent to it, so it goes back to its Evohome schedule
when the last override ends. The other rooms carry on, and the notice clears by itself.

## Predictive maintenance

Turn on **Predictive maintenance enabled** for individual rooms where the temperature tends to drift down during an occupied period. It starts off and requires an overdrive limit. Both predictive features pause, and the room says so, when the room checks are set further apart than five minutes. A room with an occupancy sensor must be occupied. A room without one, or with occupancy control switched off, goes by the house: someone must be home, or visitor mode on. The normal operating window and manual controls still apply.

The controller checks for a sustained fall over 20 to 30 minutes. It can act up to 0.1 K above the air goal if the temperature falls in two steps of at least 0.1 K each and the current low was also observed two to five minutes ago. At or just below goal it can also act when the forecast shows a fall to 0.2 K below goal within 20 minutes.

The zone can receive a 0.3 K lift, capped by the overdrive limit. The largest of this lift, regular overdrive and active heat spreading wins. A rebound, a gap in sensor evidence, a change of air goal or an approaching switchpoint ends the forecast. The room state shows `maintenance_push_k` and its reason identifies when the forecast sets the command. The air goal and boiler settings stay unchanged.

## Predictive braking

Each room has a separate **Predictive braking enabled** switch, off by default. It uses the same occupancy, sensor freshness and operating window checks as predictive maintenance. Either switch can work independently. Braking requires an overdrive limit and pauses during preheat and within 20 minutes of the next schedule change.

Within 0.3 K of the air goal on the way up, two sustained rises of at least 0.1 K across three sampling periods can trigger braking. If the 20-minute projection reaches the goal, HHO removes positive boosts, including active heat spreading. At or above goal, a projected overshoot of at least 0.3 K can lower the zone command by up to 0.3 K below its base, subject to the overdrive limit. A stronger existing reduction still wins.

The cap can bridge a forecast gap for up to six minutes while the temperature holds or rises. The normal write threshold and manual overrides still apply. Look for `predictive braking` in the decision reason and `brake_cap_k` in the journal. Braking leaves the learned hold, air goal and boiler settings unchanged.

## Shadow observations

The existing predictive maintenance switch for each room also enables a comparison with
an earlier request for heat. The comparison has no actuator path. It leaves existing
heating, preheat, hot water, override and learning decisions unchanged.

- The room control state carries `cycle_shadow` once the room has enough continuous
  cooling history and there is an estimate of the next boiler call. A null value means
  there is no eligible forecast. The estimate uses recent pauses and looks for at least
  three stops aligned with a 10 or 20 minute cycle. Timing is learned again on restart.
- During a pause or the last six minutes of a likely call, the forecast projects two
  observed cooling steps to the next call plus four minutes for heat delivery, capped
  at 20 minutes. A room within 0.2 K of its goal can qualify if the air is forecast
  to reach or fall below the goal. The proposed lift is limited to 0.3 K and the room
  limit. The journal records `cycle_maintenance` when the alternative passes the
  room policy and would produce an additional or higher command.
- Compare occupied time below the scheduled operative target, depth of dips, recovery
  and overshoot around these events. The forecast records the air goal, projected air
  temperature, current estimated operative temperature and comfort goal. A shadow
  request alone cannot establish that a room would have warmed up.

The boiler mode sensor and `get_control_report` expose `circulation`, including source
availability and the last completed incident. The observer looks for a single RAMSES
working schema with distinct appliance, heating and hot water relay IDs, matching
binary sensors ending in `_active`. It uses the configured burner power, current flow
and flow setpoint. Missing or ambiguous observations limit the available diagnostics.

The `circulation` journal records heating burns with both valve relays reporting off
for at least 20 seconds while firing, or flow reaching 80 degrees Celsius. It follows
residual heat for up to 90 seconds after firing ends, stopping at the next burn.
These are observation thresholds. A relay state cannot establish physical valve
position or water flow. No incident suppresses a comfort recommendation or changes
a setting. Use `get_journal` with either event kind to review completed events.
