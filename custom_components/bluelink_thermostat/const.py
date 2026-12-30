"""Constants for the BlueLink thermostat integration."""

from datetime import timedelta
import logging

DOMAIN = "bluelink_thermostat"
LOGGER = logging.getLogger(__package__)

# As often as Braeburn's own app.
SCAN_INTERVAL = timedelta(seconds=15)

# How long a thermostat can be offline before it is shown as unavailable, in seconds.
# Seen live: its connection drops for about 15 seconds, once or twice an hour.
OFFLINE_GRACE = 60

# Wait after being rate limited, when the service doesn't say how long, and the
# longest that it can ask for. In seconds.
RATE_LIMIT_WAIT = 60
RATE_LIMIT_MAX_WAIT = 3600

# How a setting change is sent and confirmed, in seconds. Seen live: an idle
# thermostat checks in about every 3 minutes, and a change only reaches it if
# sent within about 12 seconds of that. So keep resending for longer than one
# check-in cycle.
CONFIRM_POLL_INTERVAL = 2
RESEND_INTERVAL = 10
GIVE_UP_AFTER = 240

# How long an action waits to hear whether BlueLink refuses its change, in seconds. It
# usually takes 7 seconds to accept one, as it waits for the thermostat first.
FIRST_REPLY_WAIT = 3

# Schedule edits also have to last. Seen live: one that had shown for at least
# 45 seconds was undone within the next 3 minutes. So keep checking, less often,
# for longer than that, and send the edit again if it is undone.
HOLD_FOR = 240
HOLD_POLL_INTERVAL = 15
# Limit on the whole process, in case an edit keeps being undone.
HOLD_GIVE_UP_AFTER = 900

PRESET_SCHEDULE = "schedule"
PRESET_HOLD = "hold"
PRESET_OVERRIDE = "override"
