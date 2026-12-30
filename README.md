# BlueLink thermostat for Home Assistant

Controls [Braeburn](https://braeburnonline.com/) BlueLink Smart Connect thermostats
through the BlueLink cloud service. These are Wi-Fi thermostats for heating and cooling
systems, including heat pumps, that are normally controlled from Braeburn's mobile app.

It uses the mobile app's private API, worked out by observation, so it may stop working
if that service changes. This project isn't affiliated with Braeburn.

Requires Home Assistant 2026.12 or later.

## Install

1. In the Marketplace (HACS), add `https://github.com/smr99/bluelink-thermostat` as a
   custom repository of the type **Integration**, and download it. Or copy
   `custom_components/bluelink_thermostat` into the `custom_components` folder of your
   Home Assistant configuration yourself.
2. Restart Home Assistant.
3. Go to **Settings > Devices & services > Add integration**, choose
   **BlueLink Thermostat**, and log in with your mobile app account:
   - **Email**: the email address that you log in to the BlueLink Smart Connect app with.
   - **Password**: the password that you log in to the app with.

Home Assistant keeps the password in its own storage and backups, as it does for other
integrations. It is only sent to BlueLink, over HTTPS.

## What you get

Each thermostat has a climate entity, a schedule calendar, sensors, and a diagnostics
download. The climate entity has off, heat and cool modes, a setpoint, fan modes, and
these presets. Some thermostats also have [auto and emergency
heat](#auto-and-emergency-heat), or a [humidity setpoint](#humidity-setpoint).

| Preset | Meaning |
|---|---|
| Schedule | Follow the thermostat's programme |
| Hold | Keep the setpoint until told otherwise |
| Override | Keep the setpoint until the next schedule period starts |

Changing the setpoint while following the schedule also starts an override.

It also shows whether the system is heating, cooling, only running the fan, or idle,
in the `hvac_action` attribute. This is what the thermostat last reported, so it can be
a few minutes behind.

The fan modes are auto, on and circulate. Some thermostats also have **Follow schedule**,
which uses the fan settings in the schedule. That hasn't been tried on a real one.

Turning the climate entity on returns it to the last mode used, or to heat if that
isn't known.

To cancel a hold, choose the Schedule preset.

Thermostats set to Celsius or Fahrenheit both work. Setpoints are in steps of 1 °F, or
0.5 °C or 1 °C depending on the model. Home Assistant converts them if it uses the other
unit. So far this has only been tried on a real thermostat in Celsius with steps of
0.5 °C, so check that the setpoint shown matches yours before changing it.

The **Schedule** calendar shows the thermostat's weekly schedule, with an event
for each period and its setpoint for the current mode. It is read-only and
doesn't show holds or overrides. Event times assume that the thermostat's clock
agrees with Home Assistant's time zone. It can list up to a year at a time.

The sensors are:

- Temperature, and target temperature, which is the setpoint for the current mode and is
  unknown when the thermostat is off. In heat/cool mode, it is the one in use now. Both
  have long-term statistics, so you can graph one against the other. The temperature is
  unknown if the room is too hot or too cold for the thermostat to measure.
- Humidity and outdoor temperature, only if the thermostat has a sensor for them. The
  climate entity shows the humidity too. These haven't been tried on a real one. If the
  outdoor temperature is wrong, please open an issue.
- Battery, which says when the thermostat's batteries need replacing, and Wi-Fi signal.
- Active relays: which of the thermostat's outputs are on, by their terminal names, such
  as `W1, G` for heat and fan.
- Heat pump check, only on heat pumps: a warning from the thermostat. This hasn't been
  tried on a real one.
- Furnace filter, humidifier pads and UV bulbs: the thermostat's own reminders to change
  them. Each only appears once it is turned on in the thermostat's user options, and not
  every model has all three. It shows a problem when the change is due, until you reset it
  at the thermostat. These haven't been tried on a real one.
- The time an override ends, as the thermostat's own clock shows it.
- Online status and when the thermostat last checked in.
- Schedule period: morning, day, evening or night. Its attributes list the
  start time and heat and cool setpoints of every period in the thermostat's
  seven daily programmes. Programmes 1 to 7 are Monday to Sunday. The setpoints are in
  the thermostat's own unit, which `temperature_unit` gives. While an edit
  is in progress they show the requested schedule, `edited_days` lists its days,
  and `edit_status` is `waiting`, `checking` or `failed`.
- Off until you enable them: Wi-Fi network, Wi-Fi firmware version, system type, account
  timezone, geofencing, state version, and firmware update details. They hardly ever
  change, or are only useful for finding faults. To enable one, open it from the
  thermostat's device page, then its settings.

The diagnostics download has everything the thermostat reports, with names,
locations, identifiers and credentials removed. Get it from the menu beside your
account under **BlueLink Thermostat** in **Devices & services**.

### Auto and emergency heat

These haven't been tried on a real thermostat, only against a simulator that follows the
manual and BlueLink's own web app. Please report how they work for you.

- **Heat/cool** is the thermostat's auto mode, with a setpoint for each. You only have it
  if auto changeover is enabled in the thermostat's installer settings. The setpoints then
  have to be a few degrees apart, by an amount that is also set there. In heat or cool
  mode, one that is set too close moves the other. In heat/cool mode, and in the schedule,
  it is refused.
- **Emergency heat** is a switch, only on heat pumps with two or three stages of heat. The
  climate entity shows it as heat. Turning it off returns to the mode used before.

### Humidity setpoint

This hasn't been tried on a real thermostat either, only against a simulator that follows
BlueLink's own web app. Please report how it works for you.

You only have it if the thermostat has a humidity sensor, and has humidifying or
dehumidifying enabled in its installer settings. In the climate entity's dialog, the
droplet below the dial switches the dial to humidity. You can also [add it to the
Thermostat card](#mode-preset-and-fan-on-the-thermostat-card), or use the
`climate.set_humidity` action. The visual automation editor only offers 30 to 99% for
that action, so use YAML for lower values.

Home Assistant only has room for one humidity setpoint. If the thermostat uses both, the
mode decides which one it is:

| Mode | Setpoint | Range |
|---|---|---|
| Heat, emergency heat | Humidify | 10 to 50% |
| Cool | Dehumidify | 40 to 80% |
| Heat/cool | Humidify while the thermostat is on heat, dehumidify while it is on cool | As above |
| Off | None, so it can't be changed | |

The two have to be at least 10% apart. One that is set too close moves the other, as in
BlueLink's web app. If the thermostat only uses one of them, you have that one in every
mode, even off.

## Mode, preset and fan on the Thermostat card

Home Assistant's own Thermostat card shows only the setpoint and temperature at
first. To add the mode, preset and fan controls, edit the card, open **Features**, and
use **Add feature** to add the climate HVAC, preset and fan modes. Or choose **Show
code editor** and add this below the `type` and `entity` lines:

    features:
      - type: climate-hvac-modes
        style: dropdown
      - type: climate-preset-modes
        style: dropdown
      - type: climate-fan-modes
        style: dropdown

They appear below the dial. `style: icons` shows buttons instead, but the presets are
easier to tell apart by name.

If the thermostat has a [humidity setpoint](#humidity-setpoint), add **Target humidity**
for a slider, or this in the code editor:

      - type: target-humidity

## Editing the schedule

### Dashboard card

The **BlueLink schedule** card shows the week, with the current period outlined.
Click a period to change it, and choose which days to use the new values on. Add it
from the card picker, or in YAML:

    type: custom:bluelink-schedule-card
    entity: sensor.hallway_schedule_period

The card finds the thermostat's climate entity by itself, and saves edits through
it. If it can't find it, or picks the wrong one, add it in YAML. It must belong to
the same thermostat as the sensor:

    climate: climate.hallway

The card comes with the integration, so there is no resource to add. If it doesn't
appear after an update, reload the page.

### Action

The **BlueLink Thermostat: Set schedule** action changes one period on the days
you choose. Give any of the start time, heat setpoint and cool setpoint; the rest
stay the same. For example:

    action: bluelink_thermostat.set_schedule
    target:
      entity_id: climate.hallway
    data:
      days: [mon, tue, wed, thu, fri]
      period: night
      start_time: "22:10"
      heat: 17

Use `heat` and `cool` for the setpoints, in the thermostat's own unit even if Home
Assistant uses the other one. A setpoint in the wrong unit is refused, because it is
outside the thermostat's limits. Start times are in steps of 10 minutes, and periods must
stay in order. If a period has its own fan setting, that is kept.

Before version 0.10.0, `heat` and `cool` were called `heat_c` and `cool_c`, here and in the
sensor's attributes.

To avoid overwriting a change made elsewhere, `based_on` can hold the `program_`
attributes that the edit started from. The edit is refused if they have changed.

## Changes can take a while, or fail

An idle thermostat only checks in with the cloud about every 3 minutes, and
misses changes that weren't sent close to that moment. After a change, Home
Assistant shows the requested value and checks the thermostat every 2 seconds.
It resends every 10 seconds, and as soon as the thermostat checks in, so most
changes should apply within about 3 minutes. After 4 minutes it gives up: the
real value returns and a notification appears. These times are in
`custom_components/bluelink_thermostat/const.py`.

Schedule edits take at least 4 minutes longer to confirm, because the cloud can
show one that the thermostat never received, and then drop it about 3 minutes
later. If that happens the edit is sent again, for up to 15 minutes in all. An
edit stops if the same days are changed elsewhere meanwhile.

If BlueLink no longer accepts the password, changes stop at once and Home Assistant asks
you to log in again. It doesn't keep trying, as that could get the account locked.

When nothing is changing, thermostats are polled every 15 seconds.

To see each attempt, and when a thermostat goes offline and comes back, turn on debug
logging for the integration.

### When an action fails

Any action that changes something waits up to 3 seconds for BlueLink's answer. It fails if
BlueLink refuses the change, is getting too many requests, or no longer accepts the
password. The change isn't sent again, and the real value returns. An automation stops at
an action that fails, unless that step has `continue_on_error: true`.

An action doesn't fail if BlueLink can't be reached, or hasn't answered after 3 seconds.
That is on purpose. BlueLink is sometimes offline for a short time, and it usually takes
about 7 seconds to answer, as it waits for the thermostat. So Home Assistant goes on
sending the change, as above, and a notification appears if it never applies.

While a thermostat is unavailable, Home Assistant skips actions on it without an error.

### When a thermostat goes offline

A thermostat's connection to BlueLink can drop for a few seconds, even several times an
hour. So it only becomes unavailable after 60 seconds offline. Until then its last values
stay on show, and changes are still sent. The Connectivity sensor shows every drop at once.

## Removing it

1. Remove any **BlueLink schedule** card from your dashboards.
2. Go to **Settings > Devices & services** and choose **BlueLink Thermostat**. In the menu
   beside your account, choose **Delete**. This also deletes its entities and the saved
   password, although older backups still have them.
3. In the Marketplace (HACS), choose **Remove** in the integration's menu. If you copied the
   files yourself, delete the `custom_components/bluelink_thermostat` folder instead.
4. Restart Home Assistant.

The thermostat keeps its settings and schedule, including any hold. Your BlueLink account
isn't affected.

## Development

    python3 -m venv .venv
    .venv/bin/pip install -r requirements-dev.txt

`dev-app.py` is a desktop tool for exploring the API with a real account. Run it
with `.venv/bin/python dev-app.py`. It needs `BLUELINK_USERNAME` (your email address) and
`BLUELINK_PASSWORD`, which can be set via environment variables or stored in a `.env` file.
Don't share its log, `dev-app.log`: it has a login token and private details.

### Automated Tests

    .venv/bin/python -m pytest -n auto

`tests/simulator.py` imitates the cloud and a thermostat that ignores some
changes. No test contacts the real service.

`python -m tests.card_demo` shows the schedule card against the simulator, at
http://localhost:8098.

## Credits

Learned the basic API from Mason Ohnx's Homebridge bluelink smart connect
https://github.com/ohnx/homebridge-bluelink-smart-connect

Learned how system activity is reported from Jahdai Cintron's Braeburn BlueLink integration
https://github.com/jahdaic/Braeburn-BlueLink-HA

## Licence

[MIT](LICENSE)
