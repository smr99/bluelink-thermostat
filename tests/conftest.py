import os
import socket
import sys

import pytest

# Ensure the root directory is on sys.path so 'custom_components' can be imported.
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from homeassistant import auth, bootstrap, config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.bluelink_thermostat import BluelinkClient, coordinator, writer
from custom_components.bluelink_thermostat.const import DOMAIN
from tests.simulator import PASSWORD, Simulator

# Time runs this much faster in the write tests: 10 s takes 1 s.
SCALE = 0.1


@pytest.fixture
def sim(monkeypatch):
    simulator = Simulator(scale=SCALE)
    simulator.start()
    monkeypatch.setattr(BluelinkClient, "BASE_URL", simulator.url)
    monkeypatch.setattr(writer, "CONFIRM_POLL_INTERVAL", writer.CONFIRM_POLL_INTERVAL * SCALE)
    monkeypatch.setattr(writer, "RESEND_INTERVAL", writer.RESEND_INTERVAL * SCALE)
    monkeypatch.setattr(writer, "GIVE_UP_AFTER", writer.GIVE_UP_AFTER * SCALE)
    monkeypatch.setattr(writer, "FIRST_REPLY_WAIT", writer.FIRST_REPLY_WAIT * SCALE)
    # Most tests don't wait for this. See test_brief_drops.py.
    monkeypatch.setattr(coordinator, "OFFLINE_GRACE", 0)
    yield simulator
    simulator.stop()


@pytest.fixture
async def hass(tmp_path):
    """A real, minimal Home Assistant core."""
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await loader.async_get_custom_components(hass)
    assert await bootstrap.async_load_base_functionality(hass)
    # The calendar component needs the web server, which needs this.
    hass.auth = await auth.auth_manager_from_config(hass, [], [])
    for component in ("homeassistant", "persistent_notification"):
        assert await async_setup_component(hass, component, {})
    # Its own port, so that tests can run at the same time.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    http = {"http": {"server_host": ["127.0.0.1"], "server_port": port}}
    assert await async_setup_component(hass, "http", http)
    await hass.async_start()
    yield hass
    await hass.async_stop(force=True)


@pytest.fixture
async def entry(hass, sim):
    """A loaded config entry, created through the login form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_USER},
        data={"username": "Me@example.com", "password": PASSWORD},
    )
    assert result["type"] == "create_entry", result
    await hass.async_block_till_done()
    return result["result"]
