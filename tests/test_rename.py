"""Tests for renaming a light (changing its entity ID) through the entity registry."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.light import LightEntity
from homeassistant.components.light.const import DATA_COMPONENT, ColorMode
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.fado import autoconfigure
from custom_components.fado.const import DOMAIN, EVENT_CONFIG_UPDATED, UNCONFIGURED_ISSUE_ID
from custom_components.fado.coordinator import FadeCoordinator
from custom_components.fado.notifications import _notify_unconfigured_lights
from tests.ha_harness import MockConfigEntry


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


class SlowToMoveLight(FakeLight):
    """A light that takes a while to come back under a new entity ID.

    Newer versions of Home Assistant remove and re-add a light on a rename only if its
    class defines a hook like this one, so patching the hook onto FakeLight is not enough.
    """

    async def async_will_remove_from_hass(self) -> None:
        """Take a while to let go of the old entity ID."""
        await asyncio.sleep(0.5)


@pytest.fixture
async def coordinator(hass: HomeAssistant, init_integration: MockConfigEntry) -> FadeCoordinator:
    """Set up Fado with two real lights, light.one and light.two."""
    assert await async_setup_component(hass, "light", {})
    await hass.data[DATA_COMPONENT].async_add_entities([FakeLight("one"), FakeLight("two")])
    await hass.async_block_till_done()
    return hass.data[DOMAIN]


@pytest.fixture
def delay_tests() -> Generator[list[asyncio.Future[int]]]:
    """Stub the measuring phases; each delay test waits for its future, listed here."""
    started: list[asyncio.Future[int]] = []

    async def measure_delay(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        started.append(asyncio.get_running_loop().create_future())
        return {"min_delay_ms": await started[-1]}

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
        yield started


async def _autoconfigure(
    hass: HomeAssistant, entity_id: str, delay_tests: list[asyncio.Future[int]]
) -> asyncio.Task[dict[str, Any]]:
    """Start autoconfiguring a light and wait until its delay test is running."""
    already_started = len(delay_tests)
    task = hass.async_create_task(autoconfigure.async_autoconfigure_light(hass, entity_id))
    async with asyncio.timeout(5):
        while len(delay_tests) == already_started:
            await asyncio.sleep(0)
    return task


async def _result_soon(calibration: asyncio.Task[dict[str, Any]]) -> dict[str, Any]:
    """Return the result of an autoconfigure that has to end by itself within 2 seconds.

    asyncio.timeout would cancel it, which can make it end normally and hide the failure.
    """
    done, _ = await asyncio.wait({calibration}, timeout=2)
    assert done, "autoconfigure is still running"
    return calibration.result()


def _finish(delay_test: asyncio.Future[int], min_delay_ms: int) -> None:
    """Let a delay test return, unless it was stopped."""
    if not delay_test.done():
        delay_test.set_result(min_delay_ms)


async def _wait_for_state(hass: HomeAssistant, entity_id: str) -> None:
    async with asyncio.timeout(5):
        while hass.states.get(entity_id) is None:
            await asyncio.sleep(0)


def _brightness(hass: HomeAssistant, entity_id: str) -> int | None:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.attributes["brightness"]


def _rename(hass: HomeAssistant, old: str, new: str) -> None:
    er.async_get(hass).async_update_entity(old, new_entity_id=new)


async def _call(hass: HomeAssistant, service: str, entity_id: str, **data: Any) -> None:
    await _call_without_waiting(hass, service, entity_id, **data)
    await hass.async_block_till_done()


async def _call_without_waiting(
    hass: HomeAssistant, service: str, entity_id: str, **data: Any
) -> None:
    """Call a light service while a test is parked, which would block _call."""
    await hass.services.async_call(
        "light", service, {"entity_id": entity_id, **data}, blocking=True
    )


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


async def test_replacement_light_keeps_its_own_autoconfigure(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """A stopped run leaves alone the run of the light that took over its old ID."""
    first = await _autoconfigure(hass, "light.one", delay_tests)
    _rename(hass, "light.one", "light.renamed")
    _rename(hass, "light.two", "light.one")
    await _wait_for_state(hass, "light.one")
    second = await _autoconfigure(hass, "light.one", delay_tests)

    _finish(delay_tests[0], 111)
    assert (await first)["error"] == "Cancelled"
    assert "min_delay_ms" not in coordinator.get_light_config("light.one")
    assert coordinator.is_autoconfiguring("light.one")

    _finish(delay_tests[1], 222)
    assert (await second)["min_delay_ms"] == 222
    assert coordinator.get_light_config("light.one")["min_delay_ms"] == 222


async def test_rename_stops_the_minimum_brightness_test(
    hass: HomeAssistant, coordinator: FadeCoordinator
) -> None:
    """The running test ends at once and sends nothing more to the old ID."""
    coordinator.data["light.one"] = {"native_transitions": "disable"}
    calls: list[str] = []

    @callback
    def record(event: Event) -> None:
        calls.append(event.data["service_data"]["entity_id"])

    with patch.object(FakeLight, "async_turn_on", AsyncMock()) as turn_on:
        calibration = hass.async_create_task(
            autoconfigure.async_autoconfigure_light(hass, "light.one")
        )
        async with asyncio.timeout(5):
            while not turn_on.called:
                await asyncio.sleep(0.01)

        _rename(hass, "light.one", "light.renamed")
        hass.bus.async_listen(EVENT_CALL_SERVICE, record)
        result = await _result_soon(calibration)

    assert result["error"] == "Cancelled"
    assert calls == ["light.renamed"]


async def test_deleting_a_light_abandons_its_autoconfigure(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """Nothing is stored for the deleted light, and its ID's next owner is not touched."""
    await _call(hass, "turn_on", "light.two", brightness=90)
    calibration = await _autoconfigure(hass, "light.one", delay_tests)

    er.async_get(hass).async_remove("light.one")
    _rename(hass, "light.two", "light.one")
    await _wait_for_state(hass, "light.one")
    _finish(delay_tests[0], 111)
    result = await calibration
    await hass.async_block_till_done()

    assert result["error"] == "Cancelled"
    assert "min_delay_ms" not in coordinator.get_light_config("light.one")
    assert _brightness(hass, "light.one") == 90


async def test_deleting_a_light_during_autoconfigure_stores_nothing(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """A light deleted while it is measured leaves no settings behind."""
    calibration = await _autoconfigure(hass, "light.one", delay_tests)

    er.async_get(hass).async_remove("light.one")
    _finish(delay_tests[0], 111)
    await calibration
    await hass.async_block_till_done()

    assert "light.one" not in coordinator.data


async def test_second_autoconfigure_is_refused_while_the_first_runs(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """Only one autoconfigure runs on a light at a time."""
    first = await _autoconfigure(hass, "light.one", delay_tests)

    async with asyncio.timeout(2):
        second = await autoconfigure.async_autoconfigure_light(hass, "light.one")

    assert second["error"] == "Already being autoconfigured"
    _finish(delay_tests[0], 111)
    assert (await first)["min_delay_ms"] == 111


async def test_autoconfigure_under_the_new_id_waits_for_the_restore(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """A renamed light can be autoconfigured again only once it has been put back."""
    restoring = asyncio.Event()
    finish_restore = asyncio.Event()

    async def restore(*_args: Any) -> None:
        restoring.set()
        await finish_restore.wait()

    with patch.object(autoconfigure, "_async_restore_light_state", restore):
        first = await _autoconfigure(hass, "light.one", delay_tests)
        _rename(hass, "light.one", "light.renamed")
        _finish(delay_tests[0], 111)
        async with asyncio.timeout(5):
            await restoring.wait()
        await _wait_for_state(hass, "light.renamed")

        async with asyncio.timeout(2):
            refused = await autoconfigure.async_autoconfigure_light(hass, "light.renamed")
        assert refused["error"] == "Already being autoconfigured"
        # Fades are allowed again from here on
        assert coordinator._expand_light_groups(["light.renamed"]) == ["light.renamed"]

        finish_restore.set()
        await first
        again = await _autoconfigure(hass, "light.renamed", delay_tests)
        _finish(delay_tests[1], 222)
        assert (await again)["min_delay_ms"] == 222


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_light_can_be_autoconfigured_again_after_a_failed_restore(
    hass: HomeAssistant,
    coordinator: FadeCoordinator,
    delay_tests: list[asyncio.Future[int]],
    failure: type[BaseException],
) -> None:
    """A restore that fails or is cancelled does not leave the light marked as busy."""
    with patch.object(
        autoconfigure, "_async_restore_light_state", AsyncMock(side_effect=failure)
    ) as restore:
        for attempt in range(2):
            calibration = await _autoconfigure(hass, "light.one", delay_tests)
            _finish(delay_tests[attempt], 111)
            assert (await calibration)["min_delay_ms"] == 111
    assert restore.await_count == 2


async def test_cancelled_autoconfigure_stops_measuring(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """Cancelling, as shutdown does, reaches the running test and is passed on."""
    calibration = await _autoconfigure(hass, "light.one", delay_tests)

    calibration.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calibration

    assert delay_tests[0].cancelled()
    assert "min_delay_ms" not in coordinator.get_light_config("light.one")


async def test_shutdown_right_after_a_rename_is_passed_on(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """Cancelling a run that a rename has just stopped still cancels it."""
    calibration = await _autoconfigure(hass, "light.one", delay_tests)

    _rename(hass, "light.one", "light.renamed")
    calibration.cancel()

    with pytest.raises(asyncio.CancelledError):
        await calibration


async def test_rename_during_the_final_save_keeps_the_results_together(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """All measured values end up under the new ID when the rename lands on the save."""
    calibration = await _autoconfigure(hass, "light.one", delay_tests)

    async def rename_once(_data: dict[str, Any]) -> None:
        save.side_effect = None
        _rename(hass, "light.one", "light.renamed")

    save = AsyncMock(side_effect=rename_once)
    with patch.object(coordinator.store, "async_save", save):
        _finish(delay_tests[0], 150)
        await calibration
    await hass.async_block_till_done()

    assert "light.one" not in coordinator.data
    config = coordinator.get_light_config("light.renamed")
    assert config["min_delay_ms"] == 150
    assert config["native_transitions"] is True
    assert config["min_brightness"] == 3


async def test_renamed_light_is_restored_once_it_is_back(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """The restore waits for a light that is slow to come back under its new ID."""
    await hass.data[DATA_COMPONENT].async_add_entities([SlowToMoveLight("slow")])
    calibration = await _autoconfigure(hass, "light.slow", delay_tests)
    await _call_without_waiting(hass, "turn_on", "light.slow", brightness=255)

    _rename(hass, "light.slow", "light.renamed")
    _finish(delay_tests[0], 111)
    await calibration
    await hass.async_block_till_done()

    assert _brightness(hass, "light.renamed") == 200


async def test_turn_on_after_autoconfiguring_an_off_light_restores_its_brightness(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """The level left by the tests is not taken for a brightness the user chose."""
    await _call(hass, "turn_on", "light.one", brightness=180)
    await _call(hass, "turn_off", "light.one")
    calibration = await _autoconfigure(hass, "light.one", delay_tests)
    await _call_without_waiting(hass, "turn_on", "light.one", brightness=255)
    _finish(delay_tests[0], 150)
    await calibration
    await hass.async_block_till_done()

    await _call(hass, "turn_on", "light.one")

    assert _brightness(hass, "light.one") == 180
    assert coordinator.get_orig_brightness("light.one") == 180


async def test_deleting_a_fading_light_spares_the_light_that_takes_its_id(
    hass: HomeAssistant, coordinator: FadeCoordinator
) -> None:
    """Settings moved to a freed ID while the old fade is stopping are kept."""
    coordinator.data["light.two"] = {"min_delay_ms": 222}
    await _start_fade(hass, coordinator, "light.one")

    er.async_get(hass).async_remove("light.one")
    _rename(hass, "light.two", "light.one")
    await hass.async_block_till_done()

    assert coordinator.data == {"light.one": {"min_delay_ms": 222}}


@pytest.mark.parametrize("settings", [None, {"min_delay_ms": 300}])
async def test_renamed_light_does_not_inherit_leftovers(
    hass: HomeAssistant, coordinator: FadeCoordinator, settings: dict[str, Any] | None
) -> None:
    """What an earlier light left under the new ID is dropped."""
    if settings is not None:
        coordinator.data["light.one"] = dict(settings)
    coordinator.data["light.renamed"] = {"exclude": True, "min_brightness": 9}
    leftover = coordinator.get_or_create_entity("light.renamed")
    leftover.previous_brightness = 77
    leftover_fade = asyncio.create_task(asyncio.sleep(1))
    leftover.active_task = leftover_fade
    old_run = coordinator.add_autoconfiguring_light("light.renamed")

    _rename(hass, "light.one", "light.renamed")
    await hass.async_block_till_done()

    assert coordinator.get_light_config("light.renamed") == (settings or {})
    assert coordinator.get_entity("light.renamed") is None
    assert leftover_fade.cancelled()
    assert old_run.stopped
    assert not coordinator.is_autoconfiguring("light.renamed")
    coordinator.store.async_save.assert_awaited_once()  # type: ignore[attr-defined]


async def test_renaming_and_disabling_at_once_clears_the_unconfigured_issue(
    hass: HomeAssistant, coordinator: FadeCoordinator
) -> None:
    """A light disabled by the same update that renames it no longer needs configuring."""
    coordinator.data["light.two"] = {"exclude": True}
    await _notify_unconfigured_lights(hass)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, UNCONFIGURED_ISSUE_ID) is not None
    updates: list[Event] = []
    hass.bus.async_listen(EVENT_CONFIG_UPDATED, updates.append)

    er.async_get(hass).async_update_entity(
        "light.one",
        new_entity_id="light.renamed",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    await hass.async_block_till_done()

    assert issues.async_get_issue(DOMAIN, UNCONFIGURED_ISSUE_ID) is None
    assert len(updates) == 1


async def test_rename_in_the_first_step_of_measuring_stops_it(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """The measuring can be stopped from its very first step."""

    async def rename_and_wait(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        _rename(hass, "light.one", "light.renamed")
        await asyncio.sleep(3)
        return {"supports_native_transitions": True}

    with patch.object(autoconfigure, "_async_test_native_transitions", rename_and_wait):
        result = await _result_soon(
            hass.async_create_task(autoconfigure.async_autoconfigure_light(hass, "light.one"))
        )

    assert result["error"] == "Cancelled"


async def test_autoconfigure_ends_when_the_renamed_light_does_not_come_back(
    hass: HomeAssistant, coordinator: FadeCoordinator, delay_tests: list[asyncio.Future[int]]
) -> None:
    """A light that is renamed and disabled at once is not waited for indefinitely."""
    calibration = await _autoconfigure(hass, "light.one", delay_tests)

    with patch.object(autoconfigure, "RENAME_TIMEOUT_S", 0.2):
        er.async_get(hass).async_update_entity(
            "light.one",
            new_entity_id="light.renamed",
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        result = await _result_soon(calibration)

    assert result["error"] == "Cancelled"


async def test_removing_a_run_leaves_a_newer_one(coordinator: FadeCoordinator) -> None:
    """A run is removed only if it is the one registered for the light."""
    old = coordinator.add_autoconfiguring_light("light.one")
    coordinator.add_autoconfiguring_light("light.one")

    coordinator.remove_autoconfiguring_light(old)

    assert coordinator.is_autoconfiguring("light.one")
