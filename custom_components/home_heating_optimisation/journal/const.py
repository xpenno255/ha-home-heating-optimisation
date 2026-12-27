"""Journal schema, bounds and allowlists."""

SCHEMA_VERSION = 1
STORE_NAME = "journal"
# Everyday controller traffic has its own cap, so that however much of it there is the rarer
# kinds (pre-heats, overrides, hot water and the like) keep their full thirty days.
ROUTINE_KINDS = ("decision", "readback", "command_requested", "command_sent", "command_result")
MAX_EVENTS = 32_000  # routine kinds
MAX_RARE_EVENTS = 12_000  # all the others together
RETENTION_SECONDS = 30 * 86400
SAVE_DELAY_SECONDS = 30
# A failed save is retried with doubling delays from SAVE_DELAY_SECONDS up to this
# cap, and retries stop after this many consecutive failures until the next record.
SAVE_BACKOFF_MAX_SECONDS = 8 * 60
MAX_SAVE_FAILURES = 10
QUERY_MAX_EVENTS = 2000
# "standard" skips routine repeats (unchanged boiler re-asserts, repeated blocked
# attempts); "debug" records every event and fills MAX_EVENTS in a few days.
LEVELS = ("standard", "debug")
DEFAULT_LEVEL = "standard"
QUERY_MAX_HOURS = 720
QUERY_DEFAULT_HOURS = 24

KINDS = (
    "decision",
    "command_requested",
    "command_sent",
    "command_result",
    "readback",
    "manual_override",
    "schedule_change",
    "mode_change",
    "handover",
    "rollback",
    "adjustment_note",
    "gateway",
    "energy",
    "trial",
    "migration",
    "dhw_schedule",
    "dhw_cutoff",
    "optimum",
    "warmup_boost",
    "preheat",
    "dhw_anticycle",
    "sensor_watch",
    "cycle_maintenance",
    "circulation",
    "gentle",
)
# The advisor's, last in v0.41.0: no longer recorded, but stored ones can still be asked for.
RETIRED_KINDS = ("recommendation", "advisor_report", "advisor_followup")
ORIGINS = ("controller", "user", "service", "source", "unknown")
UNKNOWN = "unknown"
# Free text and raw evidence never leave private storage unless explicitly requested.
PRIVATE_KEYS = ("private_note", "note", "question", "evidence", "report_text", "raw")
