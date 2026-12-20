"""Tests for renaming a light (changing its entity ID) through the entity registry."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.light import LightEntity
from homeassistant.components.light.const import DATA_COMPONENT, ColorMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.fado import autoconfigure
from custom_components.fado.const import DOMAIN, UNCONFIGURED_ISSUE_ID
from custom_components.fado.coordinator import FadeCoordinator
from custom_components.fado.notifications import _notify_unconfigured_lights


class FakeLight(LightEntity):
    """A dimmable light that does what it is told."""

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_should_poll = False
    _attr_is_on = True

    def __init__(self, name: str, brightness: int = 200) -> None:
        """Set up a light that is on."""
        self._attr_unique_id = name
        self._attr_name = name
        self._attr_brightness = brightness

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on, at the requested brightness if there is one."""
        self._attr_is_on = True
        self._attr_brightness = kwargs.get("brightness", self._attr_brightness)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off."""
        self._attr_is_on = False
        self.async_write_ha_state()


@pytest.fixture
async def coordinator(hass: HomeAssistant, init_integration: object) -> FadeCoordinator:
    """Set up Fado with two real lights, light.one and light.two."""
    assert await async_setup_component(hass, "light", {})
    await hass.data[DATA_COMPONENT].async_add_entities([FakeLight("one"), FakeLight("two")])
    await hass.async_block_till_done()
    return hass.data[DOMAIN]


def _rename(hass: HomeAssistant, old: str, new: str) -> None:
    er.async_get(hass).async_update_entity(old, new_entity_id=new)


async def _call(hass: HomeAssistant, service: str, entity_id: str, **data: Any) -> None:
    await hass.services.async_call(
        "light", service, {"entity_id": entity_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


async def _start_fade(hass: HomeAssistant, coordinator: FadeCoordinator, entity_id: str) -> None:
    hass.async_create_task(
        hass.services.async_call(
            DOMAIN,
            "fade_lights",
            {"entity_id": entity_id, "brightness_pct": 5, "transition": 30},
            blocking=True,
        )
    )
    async with asyncio.timeout(5):
        while not ((state := coordinator.get_entity(entity_id)) and state.is_fading):
            await asyncio.sleep(0.01)


async def test_settings_follow_the_light(hass: HomeAssistant, coordinator: FadeCoordinator) -> None:
    """Exclusion, calibration and original brightness move to the new entity ID."""
    settings = {
        "min_delay_ms": 300,
        "min_brightness": 12,
        "native_transitions": True,
        "exclude": True,
        "orig_brightness": 180,
    }
    coordinator.data["light.one"] = dict(settings)

    _rename(hass, "light.one", "light.renamed")
    await hass.async_block_till_done()

    assert "light.one" not in coordinator.data
    assert coordinator.data["light.renamed"] == settings


async def test_rename_stops_a_running_fade(
    hass: HomeAssistant, coordinator: FadeCoordinator
) -> None:
    """A fade ends when its light is renamed, and the pre-fade brightness is kept."""
    await _start_fade(hass, coordinator, "light.one")

    _rename(hass, "light.one", "light.renamed")
    await hass.async_block_till_done()

    assert coordinator.get_entity("light.one") is None
    assert "light.one" not in coordinator.data
    assert coordinator.get_orig_brightness("light.renamed") == 200


async def test_swapping_names_during_a_fade_keeps_both_lights_settings(
    hass: HomeAssistant, coordinator: FadeCoordinator
) -> None:
    """Renames that arrive while a fade is being stopped do not overwrite each other."""
    coordinator.data["light.one"] = {"min_delay_ms": 111}
    coordinator.data["light.two"] = {"min_delay_ms": 222}
    await _start_fade(hass, coordinator, "light.one")

    _rename(hass, "light.one", "light.temporary")
    _rename(hass, "light.two", "light.one")
    _rename(hass, "light.temporary", "light.two")
    await hass.async_block_till_done()

    delays = {eid: config.get("min_delay_ms") for eid, config in coordinator.data.items()}
    assert delays == {"light.two": 111, "light.one": 222}


async def test_brightness_chosen_at_turn_on_is_kept_after_rename(
    hass: HomeAssistant, coordinator: FadeCoordinator
) -> None:
    """Renaming a light while it is off does not undo the next chosen brightness."""
    await _call(hass, "turn_on", "light.one", brightness=180)
    await _call(hass, "turn_off", "light.one")

    _rename(hass, "light.one", "light.renamed")
    await hass.async_block_till_done()
    await _call(hass, "turn_on", "light.renamed", brightness=50)

    state = hass.states.get("light.renamed")
    assert state is not None
    assert state.attributes["brightness"] == 50
    assert coordinator.get_orig_brightness("light.renamed") == 50


async def test_unconfigured_issue_survives_rename(
    hass: HomeAssistant, coordinator: FadeCoordinator
) -> None:
    """Renaming the only unconfigured light leaves its Repairs issue in place."""
    coordinator.data["light.two"] = {"exclude": True}
    await _notify_unconfigured_lights(hass)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, UNCONFIGURED_ISSUE_ID) is not None

    _rename(hass, "light.one", "light.renamed")
    await hass.async_block_till_done()

    assert issues.async_get_issue(DOMAIN, UNCONFIGURED_ISSUE_ID) is not None


async def test_rename_abandons_calibration(
    hass: HomeAssistant, coordinator: FadeCoordinator
) -> None:
    """Calibration of a renamed light saves nothing and puts the light back as it was."""
    measuring = asyncio.Event()
    finish = asyncio.Event()

    async def measure_delay(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": "light.one", "brightness": 255}, blocking=True
        )
        measuring.set()
        await finish.wait()
        return {"min_delay_ms": 150}

    with (
        patch.object(
            autoconfigure,
            "_async_test_native_transitions",
            AsyncMock(return_value={"supports_native_transitions": True}),
        ),
        patch.object(
            autoconfigure,
            "_async_test_min_brightness",
            AsyncMock(return_value={"min_brightness": 3}),
        ),
        patch.object(autoconfigure, "_async_test_light_delay", measure_delay),
    ):
        calibration = hass.async_create_task(
            autoconfigure.async_autoconfigure_light(hass, "light.one")
        )
        async with asyncio.timeout(5):
            await measuring.wait()
        _rename(hass, "light.one", "light.renamed")
        finish.set()
        result = await calibration
    await hass.async_block_till_done()

    assert result == {"entity_id": "light.one", "error": "Cancelled"}
    assert "light.one" not in coordinator.data
    assert "min_delay_ms" not in coordinator.get_light_config("light.renamed")
    state = hass.states.get("light.renamed")
    assert state is not None
    assert state.attributes["brightness"] == 200
