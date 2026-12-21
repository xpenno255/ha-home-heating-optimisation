# Commissioning checklist

For switching on control for the first time, or again after a large change. Installing HHO leaves every controller in shadow. If you came from the separate integrations, keep them installed and disabled until you are satisfied.

## Before selecting an active mode

- Save the current control report, current configuration and ownership/rollback state. Confirm each selected room sensor, schedule, room survey mapping and radiator limits. Check boiler CH/DHW bounds and the appliance's actual maximum-flow setting.
- Review `home_heating_optimisation.get_control_report`: ownership must be ready, with no legacy conflicts or room activation blockers. Check that old controller entries remain disabled. Inspect other automatic writers and any externally scheduled calls; static automation inspection cannot discover every external client.
- Check incoming temperature/demand reports are fresh. Compare shadow predictions during real demand and a schedule transition, including the selected separate room sensors and unavailable-sensor fallback. Resolve unexplained differences before activating.
- Identify consumers of the old OT/BFC output entities. Dashboards and automations do not automatically migrate to the new output IDs.
- Configure gateway monitoring (Options > Gateway monitoring) with each RAMSES gateway's online entity, then confirm every `sensor.home_heating_optimisation_gateway_<slug>` reads `online` first. A repairs issue or notification from it describes the online entity only; check the gateway link and ramses_cc diagnostics rather than assuming a command failed (see [RF schedule recovery](radio-schedule-recovery.md)).

## First active hours

1. Record a baseline with actual room air, target, selected boiler flow, actual supply/return, demand, burner activity, outdoor temperature and resolved DHW state.
2. Activate one function at a time without simultaneously retuning it. Start with one room while someone can watch it; verify service result, subsequent matching thermostat readback and physical response. A successful service call alone is not confirmation.
3. Verify schedule handback and a manual thermostat override. Check the temporary correction ends correctly and the manual hold remains respected.
4. Switch the boiler to auto separately. Compare requested/effective/sent/confirmed setpoints and actual supply temperature. Verify the configured and appliance limits hold. Observe a genuine DHW charge and return to space heating, including charge progress/timeout diagnostics.
5. Observe a sustained heating period for recovery, overshoot and cycling. Compare measured room air separately from estimated operative comfort. Recheck after a normal HA restart only while someone can supervise the restored mode.

Stop for unexpected targets, repeated unconfirmed commands, competing writers, stale critical inputs, failure to respect manual control, or poor DHW/room response. Select shadow to stop further consolidated writes. Shadow does not itself undo an already issued temporary thermostat override; check the device/schedule state.

## Rollback

`home_heating_optimisation.rollback_controls` (administrators, `confirm: true`) stops consolidated control and restores only the legacy entries disabled by handover. It retains their existing settings; if those were shadow, rollback restores shadow, not automatic heating optimisation. The device system's underlying scheduled heating remains separate. Check actual device modes and targets after rollback.

Record times, enabled functions, observations, failures and any chosen tuning changes in the private commissioning record. Do not claim energy savings without metered energy and suitable weather/DHW context.

## DHW target schedule

Before enabling, note the water heater's current setpoint, overrun and differential and check no automation, script or other client changes them (on/off or boost automations are fine). Enable with one weekday and watch the first session: the target should rise at window start, the parameters other than setpoint should be unchanged, and the normal target should be back after the session (allow about a minute for HA to show each change). Check the sensor's outcome. If `recovery_pending` appears or a repair is raised, set the normal target on the controller yourself and confirm it has been read back. Disabling stops new sessions but does not undo an intentionally applied normal target. See [Control configuration](control-configuration.md#dhw-target-schedule) for behaviour and limits.
