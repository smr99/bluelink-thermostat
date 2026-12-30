"""Loading the schedule card into dashboards."""

import json
import shutil
import subprocess

import pytest

from homeassistant.components import frontend

from custom_components.bluelink_thermostat import card


async def test_card_is_served_and_loaded(hass, sim, monkeypatch):
    # The frontend itself isn't a development requirement, so only pretend.
    urls = set()
    monkeypatch.setitem(hass.data, frontend.DATA_EXTRA_MODULE_URL, urls)
    hass.config.components.add("frontend")
    await card.async_setup_card(hass)
    [url] = urls
    manifest = json.loads((card.CARD_PATH.parents[1] / "manifest.json").read_text())
    assert url == f"{card.CARD_URL}?v={manifest['version']}"
    assert card.CARD_URL in {r.canonical for r in hass.http.app.router.resources()}
    assert card.CARD_PATH.is_file()


async def test_works_without_a_frontend(hass, entry):
    assert "frontend" not in hass.config.components
    assert hass.services.has_service("bluelink_thermostat", "set_schedule")


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node.js")
def test_card_is_valid_javascript(tmp_path):
    copy = tmp_path / "card.mjs"
    copy.write_text(card.CARD_PATH.read_text())
    subprocess.run(["node", "--check", copy], check=True)
