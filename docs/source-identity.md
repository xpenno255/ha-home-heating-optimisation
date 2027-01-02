# Source entities: quality, units and renames

## Quality and units

Each source-derived sensor includes `quality`, `source_entity` and
`source_reported_at` attributes. Quality is `ok`, `not_configured`, `missing`,
`unavailable`, `stale` or `invalid`. Bad inputs publish unknown values.

- Temperature sensors must report °C, °F or K. Calculations use °C; HA can display
  temperature entities in the user's preferred units.
- Separate demand sensors use 0–100 with `%`, or a unitless fraction from 0–1.
- Climate `heat_demand` is treated as a fraction from 0–1.
- For a RAMSES zone both are replaced by the position of its most open radiator valve; see
  [radiator valves](#radiator-valves).
- Nonfinite values, unsupported units and out-of-range demand are rejected.

| Input | Maximum time since HA last received a report |
| --- | --- |
| Room air / demand | 30 minutes |
| Outdoor temperature | 120 minutes |
| Actual flow / return | 10 minutes |
| Activity signals | 5 minutes |
| Commanded targets / flow setpoint | No age expiry while available |

The integration updates on source state changes and checks expiry every 30 seconds.
Identical repeated reports count as fresh. An unchanged reading is published again at most
every five minutes, so `source_reported_at` can be that much behind; a source that goes
silent still shows `stale` at once. Sources need periodic reporting to remain
known under these limits; HA report time does not prove a new physical measurement.
Climate attributes share the climate entity's report timestamp, so individual
attribute freshness cannot be established independently.

Download diagnostics returns quality/count information without room names, entity
IDs or temperature history. Source provenance remains visible locally on sensors.

## Radiator valves

RAMSES RF (`ramses_cc`) changed what it publishes as a zone's heat demand. Up to 0.61.7 it is the
position of the zone's most open radiator valve. From 0.61.8 it is converted to the figure on the
Evohome screen: a valve that is open 30 % or less reads 0, one that is open 54 % reads 18 %.

HHO needs the position, so it reads the radiator valves' own demand sensors and takes the most open
one. They read the same in either version, so there is nothing to set and updating RAMSES RF does
not change what HHO sees. This goes for the thermostat's `heat_demand` and for the zone's demand
sensor, wherever they are configured.

- Which valves belong to a zone comes from the controller's status entity in RAMSES RF.
- Every valve's heat demand sensor must be there and enabled. If one is missing, the zone's own
  figure is used, and after ten minutes the log says so.
- The control report lists the sensors in use for each room as `valve_sensors`; an empty list means
  the zone's own figure.
- With underfloor heating, electric zones or another integration, the zone's own figure is used.
- Historical analytics that has to be rebuilt from Recorder uses the zone's figure as it was
  recorded, converted or not.

## Renamed entities

Home Assistant keeps an entity's registry identity when its entity ID is
renamed, but configuration entries still contain the old ID. HHO listens for
the `entity_registry_updated` event and carries an exact rename through the
configured source fields in each HHO entry.

Every options section that holds entity IDs is covered: the observation mappings, the house,
boiler and room controls, MQTT telemetry bindings, gateways, energy meters,
the scorecard's globe, the away setback's people and zones, the RealFeel sensor, both hot water sections, the
boiler aids and the pre-heat predictor. A renamed energy meter keeps its stored readings.
A test fails when a new option holds an entity that is not covered.

Disabled entries are updated too while the listener is registered in this HA process. Renames that occur before HHO has ever been set up in that process are not replayed.
The update is idempotent: only an actual old-to-new registry rename changes an
entry, and an already-updated entry is left alone.

The rewrite follows explicit entity fields. It changes exact entity ID values
and list members only; names, free text, templates, MQTT topics and fields,
controller seeds, stored history, modes and settings are preserved. Historical analytics starts a new era when its configuration changes, and a rename is such a change; old samples are not rewritten. The imported
`control.observer_before` snapshot is intentionally excluded because it is the
rollback copy of the old observer configuration.

Survey YAML remains read-only. Entity IDs written directly in survey files are
not migrated by this listener; review those files separately if a survey
consumer uses such a reference.
