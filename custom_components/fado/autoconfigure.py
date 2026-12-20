"""Autoconfigure feature for measuring optimal light delay."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ATTR_SUPPORTED_COLOR_MODES
from homeassistant.components.light.const import DOMAIN as LIGHT_DOMAIN
from homeassistant.components.light.const import ColorMode
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import (
    AUTOCONFIGURE_ITERATIONS,
    AUTOCONFIGURE_TIMEOUT_S,
    DEFAULT_MIN_STEP_DELAY_MS,
    DOMAIN,
    NATIVE_TRANSITION_MS,
    RENAME_TIMEOUT_S,
)
from .coordinator import AutoconfigureRun, FadeCoordinator
from .websocket_api import async_save_light_config

_LOGGER = logging.getLogger(__name__)


def _is_dimmable(hass: HomeAssistant, entity_id: str) -> bool:
    """Check if a light supports brightness control (dimming)."""
    state = hass.states.get(entity_id)
    if state is None:
        return True  # Assume dimmable if state unknown
    modes = set(state.attributes.get(ATTR_SUPPORTED_COLOR_MODES, []))
    dimmable_modes = {
        ColorMode.BRIGHTNESS,
        ColorMode.HS,
        ColorMode.RGB,
        ColorMode.RGBW,
        ColorMode.RGBWW,
        ColorMode.XY,
        ColorMode.COLOR_TEMP,
    }
    return bool(modes & dimmable_modes)


async def _async_turn_on(
    hass: HomeAssistant,
    entity_id: str,
    brightness: int | None = None,
    transition: float | None = None,
) -> None:
    """Turn on a light with optional brightness and transition."""
    data: dict[str, Any] = {ATTR_ENTITY_ID: entity_id}
    if brightness is not None:
        data[ATTR_BRIGHTNESS] = brightness
    if transition is not None:
        data["transition"] = transition
    await hass.services.async_call(LIGHT_DOMAIN, SERVICE_TURN_ON, data, blocking=True)


async def _async_turn_off(hass: HomeAssistant, entity_id: str) -> None:
    """Turn off a light."""
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


async def async_autoconfigure_light(
    hass: HomeAssistant,
    entity_id: str,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Run full autoconfiguration for a light.

    This is the main entry point that:
    1. Captures original state
    2. Runs native transitions test
    3. Runs min brightness test
    4. Runs delay test (with transitions if supported)
    5. Saves results to storage
    6. Restores original state

    Stops without saving if the light is renamed or deleted while it runs.

    Args:
        hass: Home Assistant instance
        entity_id: The light entity ID to test
        cancel_event: Optional event to signal cancellation

    Returns:
        {
            "entity_id": entity_id,
            "min_delay_ms": int (or None if error),
            "min_brightness": int (or None if error),
            "native_transitions": bool (or None if error),
            "error": str (only if the tests failed, were cancelled or could not start),
        }
    """
    coordinator: FadeCoordinator = hass.data[DOMAIN]
    if coordinator.has_autoconfigure_run(entity_id):
        return {"entity_id": entity_id, "error": "Already being autoconfigured"}

    # Capture original state
    original_state = hass.states.get(entity_id)
    if original_state is None:
        return {"entity_id": entity_id, "error": "Entity not found"}

    original_on = original_state.state == STATE_ON
    original_brightness = original_state.attributes.get(ATTR_BRIGHTNESS)

    result: dict[str, Any] = {}

    # Mark light as autoconfiguring (in-memory only, not persisted to storage)
    run = coordinator.add_autoconfiguring_light(entity_id)

    try:
        # A task of its own, so that a rename or delete can stop it at any point.
        # Not started eagerly: run.task has to be set by the time it runs.
        run.task = hass.async_create_task(
            _async_measure(hass, entity_id, cancel_event),
            f"fado_autoconfigure_measure_{entity_id}",
            eager_start=False,
        )
        try:
            result = await run.task
        except asyncio.CancelledError:
            # Shutdown cancels this task too; a rename or delete only the measuring
            this_task = asyncio.current_task()
            if not run.stopped or (this_task and this_task.cancelling()):
                raise

        # No await between this check and the save, or a rename could slip in
        if run.stopped or _is_cancelled(cancel_event):
            return {"entity_id": entity_id, "error": "Cancelled"}

        # Save all results in one call, so a rename can't land between them
        await async_save_light_config(
            hass,
            entity_id,
            min_delay_ms=result.get("min_delay_ms"),
            native_transitions=result.get("native_transitions"),
            min_brightness=result.get("min_brightness"),
        )

    finally:
        # Best-effort restore of original state (may fail during shutdown)
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await _async_wait_until_present(hass, run)
            if run.entity_id is not None:
                run.restoring = True
                await _async_restore_light_state(
                    hass, run.entity_id, original_on, original_brightness
                )
        coordinator.remove_autoconfiguring_light(run)

    return result


def _is_cancelled(cancel_event: asyncio.Event | None) -> bool:
    """Check if the user cancelled."""
    return cancel_event is not None and cancel_event.is_set()


async def _async_measure(
    hass: HomeAssistant, entity_id: str, cancel_event: asyncio.Event | None
) -> dict[str, Any]:
    """Run the tests that suit the light.

    Internal function - does not capture/restore state or save to storage.
    The results are incomplete if cancel_event is set.
    """
    coordinator: FadeCoordinator = hass.data[DOMAIN]
    result: dict[str, Any] = {"entity_id": entity_id}

    if _is_dimmable(hass, entity_id):
        # Run native transitions test (skip if user disabled)
        stored_native = coordinator.get_light_config(entity_id).get("native_transitions")
        if stored_native == "disable":
            result["native_transitions"] = "disable"
        else:
            transition_result = await _async_test_native_transitions(
                hass, entity_id, cancel_event=cancel_event
            )
            if "error" not in transition_result:
                result["native_transitions"] = transition_result["supports_native_transitions"]

        if _is_cancelled(cancel_event):
            return result

        # Run min brightness test
        min_brightness_result = await _async_test_min_brightness(
            hass, entity_id, cancel_event=cancel_event
        )
        if "error" not in min_brightness_result:
            result["min_brightness"] = min_brightness_result["min_brightness"]

        if _is_cancelled(cancel_event):
            return result

        # Run delay test with native transitions enabled if supported
        use_transitions = result.get("native_transitions") is True
        delay_result = await _async_test_light_delay(
            hass,
            entity_id,
            use_native_transitions=use_transitions,
            cancel_event=cancel_event,
        )
    else:
        # On/off-only lights: skip brightness and transition tests
        result["native_transitions"] = False
        result["min_brightness"] = 1
        delay_result = await _async_test_onoff_delay(hass, entity_id, cancel_event=cancel_event)

    if "error" in delay_result:
        result["error"] = delay_result["error"]
    else:
        result["min_delay_ms"] = delay_result["min_delay_ms"]

    return result


async def _async_wait_until_present(hass: HomeAssistant, run: AutoconfigureRun) -> None:
    """Wait for a light that Home Assistant is still moving to its new entity ID.

    Until then it has no state and ignores service calls.
    """
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(RENAME_TIMEOUT_S):
            while run.entity_id is not None and hass.states.get(run.entity_id) is None:
                await asyncio.sleep(0.1)


async def _async_restore_light_state(
    hass: HomeAssistant,
    entity_id: str,
    original_on: bool,
    original_brightness: int | None,
) -> None:
    """Restore a light to its original state."""
    try:
        if original_on:
            await _async_turn_on(hass, entity_id, brightness=original_brightness)
        else:
            await _async_turn_off(hass, entity_id)
    except HomeAssistantError:
        _LOGGER.warning("%s: Failed to restore original state", entity_id)


async def _async_set_standard_state(hass: HomeAssistant, entity_id: str) -> None:
    """Set light to standard test state (on at brightness 255).

    Waits for state to settle before returning.
    """
    state_changed_event = asyncio.Event()

    @callback
    def _on_state_changed(event: Event[EventStateChangedData]) -> None:
        """Handle state changed events for the test light."""
        new_state = event.data.get("new_state")
        if new_state and new_state.entity_id == entity_id:
            state_changed_event.set()

    unsub = hass.bus.async_listen("state_changed", _on_state_changed)

    try:
        await _async_turn_on(hass, entity_id, brightness=255)
        # Wait for state change or short timeout (light may already be at 255)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(state_changed_event.wait(), timeout=2.0)
        # Let state settle
        await asyncio.sleep(0.5)
    finally:
        unsub()


async def _async_test_light_delay(
    hass: HomeAssistant,
    entity_id: str,
    use_native_transitions: bool = False,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Test a light to determine optimal minimum delay between commands.

    Internal function - does not capture/restore state or save to storage.
    Use async_autoconfigure_light for the full workflow.

    Args:
        hass: Home Assistant instance
        entity_id: The light entity ID to test
        use_native_transitions: If True, include transition parameter in commands

    Returns:
        On success: {"entity_id": entity_id, "min_delay_ms": result}
        On failure: {"entity_id": entity_id, "error": "..."}
    """
    await _async_set_standard_state(hass, entity_id)

    timings: list[float] = []
    state_changed_event = asyncio.Event()
    retry_count = 0

    @callback
    def _on_state_changed(event: Event[EventStateChangedData]) -> None:
        """Handle state changed events for the test light."""
        new_state = event.data.get("new_state")
        if new_state and new_state.entity_id == entity_id:
            state_changed_event.set()

    # Set up state change listener
    unsub = hass.bus.async_listen("state_changed", _on_state_changed)

    try:
        transition = NATIVE_TRANSITION_MS / 1000 if use_native_transitions else None

        for i in range(1, AUTOCONFIGURE_ITERATIONS + 1):
            if cancel_event is not None and cancel_event.is_set():
                break

            # Alternate brightness: 10 for odd iterations, 255 for even
            target_brightness = 10 if i % 2 == 1 else 255
            start_time = time.monotonic()

            # Try up to 2 times (initial + one retry)
            for attempt in range(2):
                state_changed_event.clear()
                start_time = time.monotonic()

                await _async_turn_on(
                    hass, entity_id, brightness=target_brightness, transition=transition
                )

                try:
                    await asyncio.wait_for(
                        state_changed_event.wait(),
                        timeout=AUTOCONFIGURE_TIMEOUT_S,
                    )
                    break  # Success, exit retry loop
                except TimeoutError:
                    if attempt == 0 and retry_count == 0:
                        retry_count += 1
                        _LOGGER.warning(
                            "%s: Timeout on iteration %d, retrying",
                            entity_id,
                            i,
                        )
                        continue  # Retry once
                    return {"entity_id": entity_id, "error": "Timeout after retry"}

            elapsed_ms = (time.monotonic() - start_time) * 1000
            timings.append(elapsed_ms)

    finally:
        unsub()

    if not timings:
        return {"entity_id": entity_id, "error": "No timing data collected"}

    sorted_timings = sorted(timings)
    p90_index = int(math.ceil(0.9 * len(sorted_timings))) - 1
    p90_value = sorted_timings[p90_index]

    # Round up to nearest 10ms
    result = math.ceil(p90_value / 10) * 10

    # Enforce global minimum delay
    coordinator_obj: FadeCoordinator | None = hass.data.get(DOMAIN)
    global_min = coordinator_obj.min_step_delay_ms if coordinator_obj else DEFAULT_MIN_STEP_DELAY_MS
    if result < global_min:
        result = global_min

    _LOGGER.info("%s: Measured min_delay_ms=%d (p90=%.1f)", entity_id, result, p90_value)

    return {"entity_id": entity_id, "min_delay_ms": result}


async def _async_test_onoff_delay(
    hass: HomeAssistant,
    entity_id: str,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Test an on/off-only light to determine optimal minimum delay.

    Uses turn_on/turn_off toggles instead of brightness changes.

    Args:
        hass: Home Assistant instance
        entity_id: The light entity ID to test

    Returns:
        On success: {"entity_id": entity_id, "min_delay_ms": result}
        On failure: {"entity_id": entity_id, "error": "..."}
    """
    # Start with light on
    await _async_turn_on(hass, entity_id)
    await asyncio.sleep(0.5)

    timings: list[float] = []
    state_changed_event = asyncio.Event()
    retry_count = 0

    @callback
    def _on_state_changed(event: Event[EventStateChangedData]) -> None:
        """Handle state changed events for the test light."""
        new_state = event.data.get("new_state")
        if new_state and new_state.entity_id == entity_id:
            state_changed_event.set()

    unsub = hass.bus.async_listen("state_changed", _on_state_changed)

    try:
        for i in range(1, AUTOCONFIGURE_ITERATIONS + 1):
            if cancel_event is not None and cancel_event.is_set():
                break

            start_time = time.monotonic()
            for attempt in range(2):
                state_changed_event.clear()
                start_time = time.monotonic()

                # Alternate: turn off on odd iterations, turn on on even
                if i % 2 == 1:
                    await _async_turn_off(hass, entity_id)
                else:
                    await _async_turn_on(hass, entity_id)

                try:
                    await asyncio.wait_for(
                        state_changed_event.wait(),
                        timeout=AUTOCONFIGURE_TIMEOUT_S,
                    )
                    break  # Success
                except TimeoutError:
                    if attempt == 0 and retry_count == 0:
                        retry_count += 1
                        _LOGGER.warning(
                            "%s: Timeout on iteration %d, retrying",
                            entity_id,
                            i,
                        )
                        continue
                    return {"entity_id": entity_id, "error": "Timeout after retry"}

            elapsed_ms = (time.monotonic() - start_time) * 1000
            timings.append(elapsed_ms)

    finally:
        unsub()

    if not timings:
        return {"entity_id": entity_id, "error": "No timing data collected"}

    sorted_timings = sorted(timings)
    p90_index = int(math.ceil(0.9 * len(sorted_timings))) - 1
    p90_value = sorted_timings[p90_index]

    result = math.ceil(p90_value / 10) * 10

    coordinator_obj: FadeCoordinator | None = hass.data.get(DOMAIN)
    global_min = coordinator_obj.min_step_delay_ms if coordinator_obj else DEFAULT_MIN_STEP_DELAY_MS
    if result < global_min:
        result = global_min

    _LOGGER.info("%s: Measured on/off min_delay_ms=%d (p90=%.1f)", entity_id, result, p90_value)

    return {"entity_id": entity_id, "min_delay_ms": result}


async def _async_test_min_brightness(
    hass: HomeAssistant,
    entity_id: str,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Test to find the minimum brightness value that keeps the light on.

    Some lights use a 1-100 scale internally while Home Assistant uses 1-255.
    Setting brightness=1 may be interpreted as brightness=0 (off). This test
    finds the minimum brightness value that actually turns the light on.

    Internal function - does not capture/restore state.
    Use async_autoconfigure_light for the full workflow.

    Args:
        hass: Home Assistant instance
        entity_id: The light entity ID to test

    Returns:
        On success: {"entity_id": entity_id, "min_brightness": int}
        On failure: {"entity_id": entity_id, "error": "..."}
    """
    # Start with light off
    await _async_turn_off(hass, entity_id)
    await asyncio.sleep(0.5)  # Allow state to settle

    off_state = hass.states.get(entity_id)
    _LOGGER.debug(
        "%s: Min brightness test start: state=%s, brightness=%s",
        entity_id,
        off_state.state if off_state else None,
        off_state.attributes.get(ATTR_BRIGHTNESS) if off_state else None,
    )

    state_changed_event = asyncio.Event()

    @callback
    def _on_state_changed(event: Event[EventStateChangedData]) -> None:
        """Handle state changed events for the test light."""
        new_state = event.data.get("new_state")
        if new_state and new_state.entity_id == entity_id:
            state_changed_event.set()

    unsub = hass.bus.async_listen("state_changed", _on_state_changed)

    try:
        for brightness_value in range(1, 256):
            if cancel_event is not None and cancel_event.is_set():
                break

            state_changed_event.clear()

            _LOGGER.debug(
                "%s: Min brightness test: sending turn_on brightness=%d",
                entity_id,
                brightness_value,
            )
            await _async_turn_on(hass, entity_id, brightness=brightness_value)

            # Wait for state change with timeout
            try:
                await asyncio.wait_for(
                    state_changed_event.wait(),
                    timeout=AUTOCONFIGURE_TIMEOUT_S,
                )
            except TimeoutError:
                _LOGGER.debug(
                    "%s: Timeout waiting for state change at brightness %d, trying next",
                    entity_id,
                    brightness_value,
                )
                continue

            # Log immediate state after state change
            immediate_state = hass.states.get(entity_id)
            _LOGGER.debug(
                "%s: After state change: state=%s, brightness=%s",
                entity_id,
                immediate_state.state if immediate_state else None,
                immediate_state.attributes.get(ATTR_BRIGHTNESS) if immediate_state else None,
            )

            # Let state settle (some lights briefly report ON then revert)
            await asyncio.sleep(0.5)

            # Check if light is on with valid brightness
            state = hass.states.get(entity_id)
            _LOGGER.debug(
                "%s: After settle: state=%s, brightness=%s",
                entity_id,
                state.state if state else None,
                state.attributes.get(ATTR_BRIGHTNESS) if state else None,
            )
            if (
                state is not None
                and state.state == STATE_ON
                and (state.attributes.get(ATTR_BRIGHTNESS) or 0) > 0
            ):
                _LOGGER.info(
                    "%s: Minimum brightness detected as %d",
                    entity_id,
                    brightness_value,
                )
                return {"entity_id": entity_id, "min_brightness": brightness_value}

            # Light didn't turn on, turn it off and try next value
            _LOGGER.debug(
                "%s: Brightness %d did not turn on, trying next",
                entity_id,
                brightness_value,
            )
            await _async_turn_off(hass, entity_id)
            await asyncio.sleep(0.1)  # Brief pause before next attempt

    finally:
        unsub()

    # If we get here, no brightness value worked (shouldn't happen normally)
    _LOGGER.warning("%s: Could not find minimum brightness", entity_id)
    return {"entity_id": entity_id, "min_brightness": 1}  # Default fallback


async def _async_test_native_transitions(
    hass: HomeAssistant,
    entity_id: str,
    transition_s: float = 2.0,
    cancel_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Test if a light supports native transitions.

    Internal function - does not capture/restore state.
    Use async_autoconfigure_light for the full workflow.

    Args:
        hass: Home Assistant instance
        entity_id: The light entity ID to test
        transition_s: Transition time in seconds to test with

    Returns:
        On success: {"entity_id": entity_id, "supports_native_transitions": bool, ...}
        On failure: {"entity_id": entity_id, "error": "..."}
    """
    await _async_set_standard_state(hass, entity_id)

    # Target brightness 10 (light starts at 255 from standard state)
    target_brightness = 10

    state_changed_event = asyncio.Event()

    @callback
    def _on_state_changed(event: Event[EventStateChangedData]) -> None:
        """Handle state changed events for the test light."""
        new_state = event.data.get("new_state")
        if new_state and new_state.entity_id == entity_id:
            state_changed_event.set()

    unsub = hass.bus.async_listen("state_changed", _on_state_changed)

    try:
        if cancel_event is not None and cancel_event.is_set():
            return {"entity_id": entity_id, "error": "Cancelled"}

        # Send command with transition (light already at 255)
        start_time = time.monotonic()
        await _async_turn_on(hass, entity_id, brightness=target_brightness, transition=transition_s)

        # Wait for state change with generous timeout
        timeout = transition_s + 5.0
        try:
            await asyncio.wait_for(state_changed_event.wait(), timeout=timeout)
        except TimeoutError:
            _LOGGER.warning("%s: No state change received within %.1fs", entity_id, timeout)
            return {"entity_id": entity_id, "error": "Timeout waiting for state change"}

        response_time_ms = (time.monotonic() - start_time) * 1000
        transition_time_ms = transition_s * 1000

        # If response time is within 80% of transition time, consider it native
        supports_native = response_time_ms > (transition_time_ms * 0.8)

        _LOGGER.info(
            "%s: Native transitions=%s (response %.0fms, transition %.0fms)",
            entity_id,
            supports_native,
            response_time_ms,
            transition_time_ms,
        )

        return {
            "entity_id": entity_id,
            "supports_native_transitions": supports_native,
            "response_time_ms": round(response_time_ms, 1),
            "transition_time_ms": transition_time_ms,
        }

    finally:
        unsub()
