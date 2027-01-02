"""Constants and defaults for room control."""

from __future__ import annotations

DOMAIN = "home_heating_optimisation"

# Supervision bounds (seconds). A wedged actuator service must never hold a
# control cycle, and a wedged cycle must never stop the coordinator scheduling.
ACTUATOR_CALL_TIMEOUT = 30.0
CYCLE_TIMEOUT = 120.0

# Config keys
CONF_NAME = "name"
CONF_PRIMARY_CLIMATE = "primary_climate"
CONF_BACKUP_CLIMATE = "backup_climate"
CONF_WEATHER_ENTITY = "weather_entity"
CONF_OUTDOOR_TEMP_SENSOR = "outdoor_temp_sensor"
CONF_OVERRIDE_DURATION = "override_duration"
CONF_RUN_INTERVAL = "run_interval"

# Occupancy offsets (optional, per-room)
CONF_OCCUPANCY_SENSOR = "occupancy_sensor"
CONF_UNOCCUPIED_DURATION = "unoccupied_duration"
CONF_WEEKDAY_MORNING_OFFSET = "weekday_morning_offset"
CONF_WEEKDAY_AFTERNOON_OFFSET = "weekday_afternoon_offset"
CONF_WEEKDAY_EVENING_OFFSET = "weekday_evening_offset"
CONF_WEEKEND_MORNING_OFFSET = "weekend_morning_offset"
CONF_WEEKEND_AFTERNOON_OFFSET = "weekend_afternoon_offset"
CONF_WEEKEND_EVENING_OFFSET = "weekend_evening_offset"

# Time window restriction (optional, per-room)
CONF_TIME_WINDOW_ENABLED = "time_window_enabled"
CONF_TIME_WINDOW_START = "time_window_start"
CONF_TIME_WINDOW_END = "time_window_end"

# Effective comfort-policy actuator bounds. Legacy min/max_setpoint keys are not used.
CONF_ZONE_SETPOINT_MIN = "zone_setpoint_min"
CONF_ZONE_SETPOINT_MAX = "zone_setpoint_max"
DEFAULT_ZONE_SETPOINT_MIN = 5.0
DEFAULT_ZONE_SETPOINT_MAX = 35.0

# Hardcoded global entities
ENTITY_AT_HOME_MODE = "input_boolean.at_home_mode"
ENTITY_HOLIDAY_MODE = "input_boolean.holiday_mode"
# The Evohome controller (ramses_cc): its system mode says whether the heating is away or off.
ENTITY_EVOHOME_CONTROLLER = "climate.controller"

# Defaults
DEFAULT_OVERRIDE_DURATION = 60
DEFAULT_RUN_INTERVAL = 5

# Occupancy defaults
DEFAULT_UNOCCUPIED_DURATION = 5  # minutes
DEFAULT_WEEKDAY_MORNING_OFFSET = -0.5
DEFAULT_WEEKDAY_AFTERNOON_OFFSET = -0.5
DEFAULT_WEEKDAY_EVENING_OFFSET = -0.5
DEFAULT_WEEKEND_MORNING_OFFSET = -0.5
DEFAULT_WEEKEND_AFTERNOON_OFFSET = -0.5
DEFAULT_WEEKEND_EVENING_OFFSET = -0.5

# Time window defaults
DEFAULT_TIME_WINDOW_ENABLED = False
DEFAULT_TIME_WINDOW_START = "06:30:00"
DEFAULT_TIME_WINDOW_END = "22:30:00"

# Window/door override (optional, per-room)
CONF_WINDOW_SETPOINT = "window_setpoint"
CONF_WINDOW_DELAY = "window_delay"
CONF_WINDOW_OPEN_DELAY = "window_open_delay"

DEFAULT_WINDOW_SETPOINT = 10.0  # °C — frost/setback setpoint
DEFAULT_WINDOW_DELAY = 15  # minutes — re-enable delay after close
DEFAULT_WINDOW_OPEN_DELAY = 5  # minutes — must be open this long before override activates

# Time period boundaries (minutes from midnight)
MORNING_START = 390  # 06:30
MORNING_END = 720  # 12:00
AFTERNOON_END = 990  # 16:30
EVENING_END = 1320  # 22:00

# ---------------------------------------------------------------------------
# v2 configuration keys (design note §10)
# ---------------------------------------------------------------------------
CONF_HOUSE_DIR = "house_dir"  # hub: optional override of the survey directory
DEFAULT_HOUSE_DIR = "house"  # bundled: custom_components/ot_thermostat_control/house/
CONF_ROOM_FILE = "room_file"  # room: override of <house_dir>/rooms/<area>.yaml
CONF_ROOM_ID = "room_id"  # room: survey room id (defaults from name)
CONF_MODE = "mode"  # room: shadow | active
MODE_SHADOW = "shadow"
MODE_ACTIVE = "active"
DEFAULT_MODE = MODE_SHADOW
CONF_TRUST_K = "trust_k"
DEFAULT_TRUST_K = 0.8
# Percentage points added to trust_k per °C that "feels like" is below outdoor; 0 = none.
CONF_REALFEEL_POINTS = "realfeel_points"
DEFAULT_REALFEEL_POINTS = 0.0
CONF_CAP_UP = "cap_up"
CONF_CAP_DOWN = "cap_down"
DEFAULT_CAP = 1.5
# Per-room overdrive limit (K); 0 uses the warm-up settings' limit.
CONF_OVERDRIVE_LIMIT = "overdrive_limit"
DEFAULT_OVERDRIVE_LIMIT = 0.0
# A room's own strength for the push while it is under target; 0 = the house-wide one.
CONF_OVERDRIVE_STRENGTH = "overdrive_strength"
DEFAULT_OVERDRIVE_STRENGTH = 0.0
CONF_MANUAL_HOLD = "manual_hold_minutes"
DEFAULT_MANUAL_HOLD = 120
CONF_PREHEAT_RELEASE = "preheat_release_minutes"
DEFAULT_PREHEAT_RELEASE = 60
CONF_ASYMMETRY_ENABLED = "asymmetry_enabled"
CONF_IRRADIANCE_SENSOR = "irradiance_sensor"
CONF_FLOW_TEMP_ENTITY = "flow_temp_entity"
CONF_DHW_ACTIVE_ENTITY = "dhw_active_entity"
CONF_MANUAL_FLOW_TEMP = "manual_flow_temp"
DEFAULT_MANUAL_FLOW_TEMP = 50.0
CONF_ADAPTIVE_ENABLED = "adaptive_enabled"
CONF_GROUND_TEMP = "ground_temp"
DEFAULT_GROUND_TEMP = 10.0
THERMOSTAT_STEP = 0.1  # ramses accepts 0.1 °C setpoints (v1 wrote 0.1 steps for months)
OUTDOOR_CACHE_MAX_AGE_H = 6  # how long a cached outdoor temperature may stand in for a dead source
