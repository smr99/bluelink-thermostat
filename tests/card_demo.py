"""Shows the schedule card against the simulated thermostat, for manual testing.

Run from the project folder, then open http://localhost:8098:

    .venv/bin/python -m tests.card_demo [port]

The integration is real, but the page is a stand-in for a dashboard. Time runs
10 times as fast, and an edit has to last 20 s (2 s here) to be confirmed. The
simulator can be changed while it runs, for example:

    curl localhost:8098/sim -d '{"plan": ["drop"]}'
    curl localhost:8098/sim -d '{"state": {"Status_04": "1"}, "online": false}'
    curl localhost:8098/sim -d '{"fail_writes": 404}'

To start with a thermostat in Fahrenheit, or one with whole degrees Celsius, add
fahrenheit or whole after the port.
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from aiohttp import web

from homeassistant import auth, bootstrap, config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.json import json_dumps
from homeassistant.setup import async_setup_component

from custom_components.bluelink_thermostat import BluelinkClient, card, writer
from custom_components.bluelink_thermostat.const import DOMAIN
from tests.simulator import (
    FAHRENHEIT_STATE, PASSWORD, WHOLE_CELSIUS_STATE, WHOLE_DEGREE_SERIAL, Simulator)

SCALE = 0.1

PAGE = """<!DOCTYPE html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Schedule card demo</title>
<style>
  :root { color-scheme: light dark; }
  body { margin: 0; padding: 12px; font-family: sans-serif; background: light-dark(#f0f0f0, #111);
    --primary-text-color: light-dark(#212121, #e1e1e1); --secondary-text-color: light-dark(#616161, #9b9b9b);
    --card-background-color: light-dark(#fff, #1c1c1c); --secondary-background-color: light-dark(#eee, #2c2c2c);
    --divider-color: light-dark(#ddd, #444); --primary-color: #0277bd; }
  main { max-width: 500px; margin: auto; background: var(--card-background-color); border-radius: 12px; }
</style>
<main></main>
<home-assistant></home-assistant>
<script type="module">
  import "/card.js";
  const card = document.createElement("bluelink-schedule-card");
  let configured = false;
  const app = document.querySelector("home-assistant");
  app.addEventListener("hass-notification", (event) => (app.textContent = event.detail.message));
  async function refresh() {
    const data = await (await fetch("/state")).json();
    card.hass = { ...data, async callService(domain, service, serviceData, target) {
      const response = await fetch("/service", { method: "POST",
        body: JSON.stringify({ domain, service, data: { ...serviceData, ...target } }) });
      if (!response.ok) throw await response.json();
      await refresh();
    } };
    if (!configured) {
      configured = true;
      card.setConfig(card.constructor.getStubConfig(data));
      document.querySelector("main").append(card);
    }
  }
  await refresh();
  setInterval(refresh, 300);
</script></html>"""


async def main(port, kind=None):
    sim = Simulator(scale=SCALE)
    if kind == "fahrenheit":
        sim.state.update(FAHRENHEIT_STATE)
    elif kind == "whole":
        sim.state.update(WHOLE_CELSIUS_STATE)
        sim.serial = WHOLE_DEGREE_SERIAL
    sim.start()
    BluelinkClient.BASE_URL = sim.url
    for name in ("CONFIRM_POLL_INTERVAL", "RESEND_INTERVAL", "GIVE_UP_AFTER", "FIRST_REPLY_WAIT"):
        setattr(writer, name, getattr(writer, name) * SCALE)
    writer.HOLD_FOR, writer.HOLD_POLL_INTERVAL, writer.HOLD_GIVE_UP_AFTER = 2, 0.3, 60

    with tempfile.TemporaryDirectory() as folder:
        # Custom integrations are looked up in the configuration folder.
        (Path(folder) / "custom_components").symlink_to(Path(__file__).parents[1] / "custom_components")
        hass = HomeAssistant(folder)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await loader.async_get_custom_components(hass)
        assert await bootstrap.async_load_base_functionality(hass)
        hass.auth = await auth.auth_manager_from_config(hass, [], [])
        for component in ("homeassistant", "persistent_notification"):
            assert await async_setup_component(hass, component, {})
        await hass.config.async_set_time_zone("America/Winnipeg")
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER},
            data={"username": "me@example.com", "password": PASSWORD})
        await hass.async_block_till_done()
        coordinator = result["result"].runtime_data

        async def state(request):
            entities = {e.entity_id: {"device_id": e.device_id}
                        for e in er.async_get(hass).entities.values()}
            return web.Response(content_type="application/json", text=json_dumps({
                "states": {s.entity_id: s.as_dict() for s in hass.states.async_all()},
                "entities": entities,
                "config": {"time_zone": hass.config.time_zone, "unit_system": {"temperature": "°C"}},
                "locale": {"language": "en", "time_format": "24"},
            }))

        async def service(request):
            body = json.loads(await request.text())
            try:
                await hass.services.async_call(body["domain"], body["service"], body["data"], blocking=True)
            except HomeAssistantError as err:
                return web.json_response(
                    {"message": str(err), "translation_key": err.translation_key}, status=400)
            return web.Response()

        async def control(request):
            body = json.loads(await request.text())
            sim.plan = body.get("plan", sim.plan)
            if "plan" in body:
                sim.writes.clear()  # Start from the beginning of the plan
            sim.online = body.get("online", sim.online)
            sim.fail_writes = body.get("fail_writes", sim.fail_writes)
            sim.state.update(body.get("state", {}))
            await coordinator.async_refresh()
            return web.json_response({"writes": [body for _, body in sim.writes]})

        app = web.Application()
        app.add_routes([
            web.get("/", lambda _: _page()), web.get("/card.js", lambda _: _card()),
            web.get("/state", state), web.post("/service", service), web.post("/sim", control),
        ])

        async def _page():
            return web.Response(text=PAGE, content_type="text/html")

        async def _card():
            return web.FileResponse(card.CARD_PATH, headers={"Cache-Control": "no-store"})

        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        print(f"Open http://localhost:{port}", flush=True)
        try:
            while True:
                await asyncio.sleep(0.8)
                sim.report()
        finally:
            await runner.cleanup()
            await hass.async_stop(force=True)
            sim.stop()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 8098, *sys.argv[2:3]))
