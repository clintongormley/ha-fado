"""FadeCoordinator for the Fado integration.

Centralises all fade-related state and logic that was previously spread across
module-level global dictionaries and functions in __init__.py.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_SUPPORTED_COLOR_MODES,
)
from homeassistant.components.light import (
    ATTR_COLOR_TEMP_KELVIN as HA_ATTR_COLOR_TEMP_KELVIN,
)
from homeassistant.components.light import (
    ATTR_HS_COLOR as HA_ATTR_HS_COLOR,
)
from homeassistant.components.light.const import DOMAIN as LIGHT_DOMAIN
from homeassistant.components.light.const import ColorMode
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    ServiceCall,
    State,
    callback,
)
from homeassistant.helpers.service import remove_entity_service_fields
from homeassistant.helpers.storage import Store

from .const import (
    DOMAIN,
    EVENT_CONFIG_UPDATED,
    NATIVE_TRANSITION_MS,
)
from .entity_fade_state import EntityFadeState
from .expected_state import ExpectedState, ExpectedValues
from .fade_change import FadeChange, FadeStep
from .fade_params import FadeParams
from .ha_compat import extract_excluded_entity_ids, extract_referenced_entity_ids

_LOGGER = logging.getLogger(__name__)


@dataclass(eq=False)
class AutoconfigureRun:
    """One autoconfigure of one light.

    Attributes:
        entity_id: The light's current entity ID, or None once it is deleted.
        task: The measuring, without the final save and restore.
        stopped: True once the light has been renamed or deleted.
        restoring: True while the light is being put back as it was.
    """

    entity_id: str | None
    task: asyncio.Task[dict[str, Any]] | None = None
    stopped: bool = False
    restoring: bool = False

    def stop(self) -> None:
        """Stop measuring."""
        self.stopped = True
        if self.task is not None:
            self.task.cancel()


# =============================================================================
# FadeCoordinator
# =============================================================================


class FadeCoordinator:
    """Coordinate all fade operations for the Fado integration.

    Stored as ``hass.data[DOMAIN]``. Owns per-entity fade state, persistent
    storage, and all fade/restore/notification logic.
    """

    # --------------------------------------------------------------------- #
    # Initialisation & lifecycle
    # --------------------------------------------------------------------- #

    def __init__(
        self,
        hass: HomeAssistant,
        store: Store[dict[str, int]],
        min_step_delay_ms: int,
    ) -> None:
        self.hass = hass
        self.store = store
        self.data: dict[str, Any] = {}
        self.min_step_delay_ms = min_step_delay_ms
        self._entities: dict[str, EntityFadeState] = {}
        self._autoconfiguring_lights: dict[str, AutoconfigureRun] = {}
        self._autoconfigure_tasks: set[asyncio.Task[None]] = set()

    async def async_load(self) -> None:
        """Load persistent data from store."""
        self.data = await self.store.async_load() or {}

    async def async_prune_stale_storage(self) -> None:
        """Remove storage entries for entities that no longer exist or aren't lights.

        Should be called after HA has fully started (all entities registered).
        """
        from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

        registry = er.async_get(self.hass)
        light_prefix = f"{LIGHT_DOMAIN}."
        stale = [
            eid
            for eid in self.data
            if not eid.startswith(light_prefix)
            or (not registry.async_get(eid) and self.hass.states.get(eid) is None)
        ]
        if stale:
            for eid in stale:
                del self.data[eid]
            await self.store.async_save(self.data)
            _LOGGER.info("Pruned %d stale storage entries: %s", len(stale), stale)

    # --------------------------------------------------------------------- #
    # Service handler: fade_lights
    # --------------------------------------------------------------------- #

    async def handle_fade_lights(self, call: ServiceCall) -> None:
        """Handle the fade_lights service call."""
        # Remove target fields (entity_id, device_id, area_id, etc.) from service data
        # before parsing fade parameters - these are handled separately via target resolution
        service_data = remove_entity_service_fields(call)
        fade_params = FadeParams.from_service_data(service_data)

        if not fade_params.has_target() and not fade_params.has_from_target():
            _LOGGER.debug("No fade parameters specified, nothing to do")
            return

        entity_ids = self._resolve_fade_targets(call, fade_params)
        if not entity_ids:
            return

        tasks = [
            asyncio.create_task(self._fade_light(entity_id, fade_params, self.min_step_delay_ms))
            for entity_id in entity_ids
        ]
        await asyncio.gather(*tasks, return_exceptions=True)

    def resolve_target_entity_ids(self, call: ServiceCall) -> list[str]:
        """Resolve service call targets to a list of light entity IDs."""
        selected = extract_referenced_entity_ids(self.hass, call)
        all_ids = selected.referenced | selected.indirectly_referenced
        light_prefix = f"{LIGHT_DOMAIN}."
        return [eid for eid in all_ids if eid.startswith(light_prefix)]

    def _resolve_fade_targets(self, call: ServiceCall, fade_params: FadeParams) -> list[str]:
        """Resolve, expand, and filter targets for a fade_lights service call.

        Returns entity IDs that are available and support the requested fade parameters.
        """
        selected = extract_referenced_entity_ids(self.hass, call)
        all_entity_ids = selected.referenced | selected.indirectly_referenced

        expanded_entities = self._expand_light_groups(
            list(all_entity_ids), excluded=extract_excluded_entity_ids(self.hass, call)
        )

        result = []
        for entity_id in expanded_entities:
            state = self.hass.states.get(entity_id)
            if not state or state.state == "unavailable":
                _LOGGER.debug("%s: Skipping - entity unavailable", entity_id)
                continue
            if fade_params.only_if is not None and state.state != fade_params.only_if:
                _LOGGER.debug(
                    "%s: Skipping - state %s does not match only_if=%s",
                    entity_id,
                    state.state,
                    fade_params.only_if,
                )
                continue
            if not _can_apply_fade_params(state, fade_params):
                _LOGGER.info(
                    "%s: Skipping - light cannot apply any requested fade parameters",
                    entity_id,
                )
                continue
            result.append(entity_id)
        return result

    def _expand_light_groups(
        self, entity_ids: list[str], excluded: AbstractSet[str] = frozenset()
    ) -> list[str]:
        """Expand light groups to individual light entities.

        Light groups have an entity_id attribute containing member lights.
        Expands iteratively (not recursively) and deduplicates results.
        Lights with exclude=True in their config are filtered out.

        Entities in ``excluded`` are skipped when reached, before checking whether
        they are groups. Skipping during the walk rather than subtracting afterwards
        means an excluded light group hides only the lights reachable solely through
        it.

        Example:
            Input: ["light.living_room_group", "light.bedroom"]
            If light.living_room_group contains [light.lamp, light.ceiling]
            Output: ["light.lamp", "light.ceiling", "light.bedroom"]
        """
        pending = list(entity_ids)
        result: set[str] = set()
        light_prefix = f"{LIGHT_DOMAIN}."

        while pending:
            entity_id = pending.pop()
            if entity_id in excluded:
                _LOGGER.debug("%s: Excluded by the target", entity_id)
                continue

            state = self.hass.states.get(entity_id)

            if state is None:
                _LOGGER.warning("%s: Entity not found, skipping", entity_id)
                continue

            # Check if this is a group (has entity_id attribute with member lights)
            if ATTR_ENTITY_ID in state.attributes:
                group_members = state.attributes[ATTR_ENTITY_ID]
                if isinstance(group_members, str):
                    group_members = [group_members]
                # Filter to lights only (groups can technically contain non-lights)
                pending.extend(m for m in group_members if m.startswith(light_prefix))
            elif entity_id.startswith(light_prefix):
                result.add(entity_id)

        # Filter out lights excluded in their config and autoconfiguring lights
        final_result = []
        for eid in result:
            if self.get_light_config(eid).get("exclude", False):
                _LOGGER.debug("%s: Excluded from fade", eid)
            elif self.is_autoconfiguring(eid):
                _LOGGER.debug("%s: Excluded from fade (autoconfiguring)", eid)
            else:
                final_result.append(eid)
        return final_result

    # --------------------------------------------------------------------- #
    # State change handler
    # --------------------------------------------------------------------- #

    @callback
    def handle_state_change(self, event: Event[EventStateChangedData]) -> None:
        """Handle light state changes - detects manual intervention and tracks brightness."""
        new_state: State | None = event.data.get("new_state")
        old_state: State | None = event.data.get("old_state")

        if not self._should_process_state_change(new_state):
            return

        # Type narrowing: new_state is guaranteed non-None after _should_process_state_change
        assert new_state is not None

        entity_id = new_state.entity_id

        # Track brightness on any on→off transition so we can detect
        # whether the user changed brightness when turning the light back on
        if old_state is not None and old_state.state == STATE_ON and new_state.state == STATE_OFF:
            old_brightness = old_state.attributes.get(ATTR_BRIGHTNESS)
            if old_brightness is not None:
                entity = self.get_or_create_entity(entity_id)
                entity.previous_brightness = int(old_brightness)

        # Check if this is an expected state change (from our service calls)
        if self._match_and_remove_expected(entity_id, old_state, new_state):
            return

        # During fade or restore: if we get here, state didn't match expected - manual intervention
        if self._handle_manual_intervention(entity_id, old_state, new_state):
            return

        # Normal state handling (no active fade)
        if _is_off_to_on_transition(old_state, new_state):
            self._handle_off_to_on(entity_id, new_state)
            return

        if _is_brightness_change(old_state, new_state):
            new_brightness = new_state.attributes.get(ATTR_BRIGHTNESS)
            if new_brightness is not None:
                _LOGGER.debug(
                    "%s: Storing new brightness as original: %s", entity_id, new_brightness
                )
                self.store_orig_brightness(entity_id, new_brightness)

    def _should_process_state_change(self, new_state: State | None) -> bool:
        """Check if this state change should be processed."""
        if not new_state:
            return False
        if new_state.domain != LIGHT_DOMAIN:
            return False
        # Ignore group helpers (lights that contain other lights)
        if new_state.attributes.get(ATTR_ENTITY_ID) is not None:
            return False
        # Skip excluded or autoconfiguring lights
        entity_id = new_state.entity_id
        if self.get_light_config(entity_id).get("exclude", False):
            return False
        return not self.is_autoconfiguring(entity_id)

    # --------------------------------------------------------------------- #
    # Fade execution
    # --------------------------------------------------------------------- #

    async def _fade_light(
        self,
        entity_id: str,
        fade_params: FadeParams,
        min_step_delay_ms: int,
    ) -> None:
        """Fade a single light to the specified brightness and/or color.

        This is the entry point for fading a single light. It handles:
        - Cancelling any existing fade for the same entity
        - Setting up tracking state
        - Delegating to _execute_fade for the actual work
        - Cleaning up tracking state when done (success, cancel, or error)
        """
        # Get per-light delay config
        light_config = self.get_light_config(entity_id)
        delay_ms = light_config.get("min_delay_ms") or min_step_delay_ms

        # Cancel any existing fade for this entity - only one fade per light at a time
        entity = self.get_or_create_entity(entity_id)
        await entity.cancel_and_wait()

        entity.start_fade(asyncio.current_task())
        assert entity.cancel_event is not None  # set by start_fade
        cancel_event = entity.cancel_event

        try:
            await self._execute_fade(entity_id, fade_params, delay_ms, cancel_event)
        except asyncio.CancelledError:
            pass  # Normal cancellation, not an error
        finally:
            # Clean up tracking state regardless of how the fade ended.
            # Note: expected_state is NOT cleared here - values persist
            # for event matching and are pruned when next fade starts.
            await entity.finish_fade()

    async def _execute_fade(
        self,
        entity_id: str,
        fade_params: FadeParams,
        min_step_delay_ms: int,
        cancel_event: asyncio.Event,
    ) -> None:
        """Execute the fade operation using FadeChange iterator pattern."""
        state = self.hass.states.get(entity_id)
        if not state:
            _LOGGER.warning("%s: Entity not found", entity_id)
            return

        stored_brightness = self._update_and_get_stored_brightness(entity_id, state)

        # Get per-light minimum brightness from config (detected by autoconfigure)
        light_config = self.get_light_config(entity_id)
        min_brightness = light_config.get("min_brightness") or 1

        # Resolve fade parameters into a configured FadeChange
        fade = FadeChange.resolve(
            fade_params, state.attributes, min_step_delay_ms, stored_brightness, min_brightness
        )

        if fade is None:
            _LOGGER.debug("%s: Nothing to fade", entity_id)
            return

        # A prior native fade that was cancelled (rather than completing normally)
        # leaves moving-anchor state on the persisted ExpectedState. Reset it before
        # the from-step so the discrete jump is point-matched; _run_fade_loop
        # re-enables the anchor for native fades.
        entity = self.get_entity(entity_id)
        if entity is not None and entity.expected_state is not None:
            entity.expected_state.clear_moving_anchor()

        # Phase 1: Apply from step if present (sets starting state immediately)
        await self._apply_from_step(entity_id, fade)

        # Phase 2: Execute fade steps (if there's an actual fade to do)
        if fade.has_fade:
            native_transitions = light_config.get("native_transitions") is True
            self._log_fade_start(entity_id, fade, native_transitions)
            await self._run_fade_loop(entity_id, fade, cancel_event, native_transitions)

        await self._finalize_fade(entity_id, fade, cancel_event)

    async def _apply_from_step(self, entity_id: str, fade: FadeChange) -> None:
        """Apply the from step if present (sets starting state immediately).

        Waits for the resulting state event to flush so the discrete jump to the
        fade-start value is fully point-matched before the fade loop enables
        moving-anchor matching. Otherwise the late from-step event (old state far
        outside the anchor window) would be misread as manual intervention.
        """
        if fade.from_step is None:
            return
        _LOGGER.debug("%s: Applying from step: %s", entity_id, fade.from_step)
        await self._track_and_apply_step(entity_id, fade.from_step)
        entity = self.get_or_create_entity(entity_id)
        # Wait for the discrete from-step to settle (point-matched) before the fade
        # loop enables moving-anchor mode, so its late state event isn't misread as
        # manual intervention. Bounded by wait_for_expected_state_flush's ~5s timeout
        # (degrades gracefully: on timeout the fade simply proceeds).
        await entity.wait_for_expected_state_flush()

    async def _run_fade_loop(
        self,
        entity_id: str,
        fade: FadeChange,
        cancel_event: asyncio.Event,
        native_transitions: bool,
    ) -> None:
        """Iterate through fade steps, applying each with expected state tracking."""
        self._configure_moving_anchor(entity_id, fade, native_transitions)
        delay_ms = fade.delay_ms()
        prev_step: FadeStep | None = None

        while fade.has_next():
            step_start = time.monotonic()

            if cancel_event.is_set():
                return

            step = fade.next_step()
            await self._track_and_apply_step(
                entity_id,
                step,
                prev_step=prev_step,
                use_transition=native_transitions,
            )
            prev_step = step

            if cancel_event.is_set():
                return

            # Sleep remaining time (skip after last step)
            if fade.has_next():
                await _sleep_remaining_step_time(step_start, delay_ms)

    async def _finalize_fade(
        self,
        entity_id: str,
        fade: FadeChange,
        cancel_event: asyncio.Event,
    ) -> None:
        """Flush expected state and store final brightness after fade completion."""
        entity = self.get_entity(entity_id)
        if entity:
            await entity.flush_and_clear_expected_state()

        if not cancel_event.is_set():
            final_brightness = fade.end_brightness

            if final_brightness is not None and final_brightness > 0:
                self.store_orig_brightness(entity_id, final_brightness)
                await self.save_storage()
                _LOGGER.info("%s: Fade complete at brightness %s", entity_id, final_brightness)
            elif final_brightness == 0:
                _LOGGER.info("%s: Fade complete (turned off)", entity_id)
            else:
                _LOGGER.info("%s: Fade complete", entity_id)

    def _log_fade_start(self, entity_id: str, fade: FadeChange, native_transitions: bool) -> None:
        """Log fade parameters at start of fade loop."""
        _LOGGER.info(
            "%s: Fading in %s steps, (brightness=%s->%s, hs=%s->%s, mireds=%s->%s, "
            "easing=%s, hybrid=%s, crossover_step=%s, delay_ms=%s, native_transitions=%s)",
            entity_id,
            fade.step_count(),
            fade.start_brightness,
            fade.end_brightness,
            fade.start_hs,
            fade.end_hs,
            fade.start_mireds,
            fade.end_mireds,
            fade.easing_name,
            fade.hybrid_direction,
            fade.crossover_step,
            fade.delay_ms(),
            native_transitions,
        )

    async def _track_and_apply_step(
        self,
        entity_id: str,
        step: FadeStep,
        *,
        prev_step: FadeStep | None = None,
        use_transition: bool = False,
    ) -> None:
        """Register expected values for a step and apply it to the light.

        When prev_step is provided, from_* fields are populated so that
        match_and_remove can validate old state consistency. These from_* bounds
        drive matching only for software stepping; under native moving-anchor mode
        they are ignored (the live anchor overrides them) and kept only for log
        readability.
        """
        expected = ExpectedValues(
            brightness=step.brightness,
            from_brightness=prev_step.brightness if prev_step is not None else None,
            hs_color=step.hs_color,
            from_hs_color=prev_step.hs_color if prev_step is not None else None,
            color_temp_kelvin=step.color_temp_kelvin,
            from_color_temp_kelvin=(prev_step.color_temp_kelvin if prev_step is not None else None),
        )
        self._add_expected_values(entity_id, expected)
        await self._apply_step(entity_id, step, use_transition=use_transition)

    async def _apply_step(
        self,
        entity_id: str,
        step: FadeStep,
        *,
        use_transition: bool = False,
    ) -> None:
        """Apply a fade step to a light via service call.

        If brightness is 0, turns off the light. If step is empty, does nothing.
        """
        # Build service data based on what's in the step
        service_data: dict = {ATTR_ENTITY_ID: entity_id}

        if step.brightness is not None:
            if step.brightness == 0:
                # Turn off - no other attributes needed
                await self.hass.services.async_call(
                    LIGHT_DOMAIN,
                    SERVICE_TURN_OFF,
                    {ATTR_ENTITY_ID: entity_id},
                    blocking=True,
                )
                return
            service_data[ATTR_BRIGHTNESS] = step.brightness

        if step.hs_color is not None:
            service_data[HA_ATTR_HS_COLOR] = step.hs_color

        if step.color_temp_kelvin is not None:
            service_data[HA_ATTR_COLOR_TEMP_KELVIN] = step.color_temp_kelvin

        # Add short transition for smoother steps on lights that support native transitions
        if use_transition:
            service_data["transition"] = NATIVE_TRANSITION_MS / 1000

        # Only call service if there's something to set (beyond entity_id)
        if len(service_data) > 1:
            await self.hass.services.async_call(
                LIGHT_DOMAIN,
                SERVICE_TURN_ON,
                service_data,
                blocking=True,
            )

    # --------------------------------------------------------------------- #
    # OFF -> ON handling
    # --------------------------------------------------------------------- #

    def _handle_off_to_on(self, entity_id: str, new_state: State) -> None:
        """Handle OFF -> ON transition by restoring original brightness.

        Uses previous_brightness (brightness at turn-off) to distinguish a simple
        toggle from a toggle-with-brightness-change (e.g. holding a dimmer switch).
        If the turn-on brightness differs from previous, the user changed it
        intentionally, so we store it instead of restoring.
        """
        _LOGGER.info("%s: Light turned on", entity_id)

        # Non-dimmable lights can't have brightness restored
        if ColorMode.BRIGHTNESS not in new_state.attributes.get(ATTR_SUPPORTED_COLOR_MODES, []):
            return

        orig_brightness = self.get_orig_brightness(entity_id)
        current_brightness = new_state.attributes.get(ATTR_BRIGHTNESS, 0)

        # Check if user changed brightness while turning on
        entity = self.get_entity(entity_id)
        previous_brightness = entity.previous_brightness if entity else None

        _LOGGER.debug(
            "%s: orig_brightness=%s, current_brightness=%s, previous_brightness=%s",
            entity_id,
            orig_brightness,
            current_brightness,
            previous_brightness,
        )

        # Clear previous_brightness after reading
        if entity:
            entity.previous_brightness = None

        if previous_brightness is not None and current_brightness != previous_brightness:
            # User changed brightness while turning on — store as new original
            _LOGGER.info(
                "%s: Brightness changed on turn-on (%s -> %s), storing as original",
                entity_id,
                previous_brightness,
                current_brightness,
            )
            self.store_orig_brightness(entity_id, current_brightness)
            return

        # Simple toggle (or no previous_brightness) — restore original brightness
        if orig_brightness > 0 and current_brightness != orig_brightness:
            _LOGGER.info("%s: Restoring to brightness %s", entity_id, orig_brightness)
            self.hass.async_create_task(
                self._restore_original_brightness(entity_id, orig_brightness, current_brightness)
            )

    async def _restore_original_brightness(
        self,
        entity_id: str,
        brightness: int,
        from_brightness: int,
    ) -> None:
        """Restore original brightness and wait for confirmation."""
        await self._expected_call_and_wait(
            entity_id,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: entity_id, ATTR_BRIGHTNESS: brightness},
            ExpectedValues(brightness=brightness, from_brightness=from_brightness),
        )

    # --------------------------------------------------------------------- #
    # Manual intervention / restore intended state
    # --------------------------------------------------------------------- #

    def _handle_manual_intervention(
        self,
        entity_id: str,
        old_state: State | None,
        new_state: State,
    ) -> bool:
        """Detect and handle manual intervention during a fade or restore.

        If a fade or restore is active and the state change was unexpected,
        queues the intended state and spawns a restore task if needed.

        Returns True if manual intervention was detected (caller should stop processing).
        """
        entity = self.get_entity(entity_id)
        is_during_fade = entity is not None and entity.is_fading
        is_during_restore = entity is not None and entity.is_restoring
        if not is_during_fade and not is_during_restore:
            return False

        old_brightness = old_state.attributes.get(ATTR_BRIGHTNESS) if old_state else None
        _LOGGER.info(
            "%s: Manual intervention detected (state=%s, brightness=%s->%s)",
            entity_id,
            new_state.state,
            old_brightness,
            new_state.attributes.get(ATTR_BRIGHTNESS),
        )

        ent = self.get_or_create_entity(entity_id)

        # Initialize queue with old_state if this is the first manual event
        if not ent.intended_queue:
            ent.intended_queue = [old_state] if old_state else []

        # Append the new intended state
        ent.intended_queue.append(new_state)

        # Only spawn restore task if one isn't already running
        if not ent.is_restoring:
            task = self.hass.async_create_task(self._restore_intended_state(entity_id))
            ent.restore_task = task
        else:
            _LOGGER.debug("%s: Restore task already running, queued intended state", entity_id)
        return True

    async def _restore_intended_state(
        self,
        entity_id: str,
    ) -> None:
        """Restore intended state after manual intervention during fade.

        When manual intervention is detected during a fade, late fade events may
        overwrite the user's intended state. This function:
        1. Cancels the fade and waits for cleanup
        2. Loops: reads most recent intended state from queue and restores if needed
        3. Continues until no more intended states are queued

        The queue structure is: [old_state, intended_1, intended_2, ...]
        - First entry is the state before the first manual intervention
        - Subsequent entries are intended states from manual interventions
        """
        try:
            _LOGGER.debug(
                "%s: Waiting for state events to flush before restoring intended state",
                entity_id,
            )
            entity = self.get_or_create_entity(entity_id)
            await entity.cancel_and_wait()

            # Loop until no more intended states are queued
            # (handles case where another manual event arrives during restore)
            while True:
                queue = entity.intended_queue

                # Need at least 2 entries: previous state + intended state
                if len(queue) < 2:
                    _LOGGER.debug("%s: No more intended states in queue, done", entity_id)
                    entity.intended_queue = []
                    break

                # Pop the most recent pair and keep intended as new "previous"
                intended_state = queue[-1]
                previous_state = queue[-2]
                entity.intended_queue = [intended_state]

                intended_brightness = self._get_intended_brightness(
                    entity_id, previous_state, intended_state
                )
                _LOGGER.debug("%s: Got intended brightness (%s)", entity_id, intended_brightness)
                if intended_brightness is None:
                    break

                self._maybe_store_intended_brightness(
                    entity_id, previous_state, intended_brightness
                )

                current_state = self.hass.states.get(entity_id)
                if not current_state:
                    _LOGGER.debug("%s: No current state found, exiting", entity_id)
                    break

                await self._restore_single_intended(
                    entity_id, intended_state, intended_brightness, current_state
                )
        finally:
            entity = self.get_entity(entity_id)
            if entity is not None:
                entity.restore_task = None

    def _get_intended_brightness(
        self,
        entity_id: str,
        old_state: State | None,
        new_state: State,
    ) -> int | None:
        """Determine the intended brightness from a manual intervention.

        Returns:
            0: Light should be OFF
            >0: Light should be ON at this brightness
            None: Could not determine (integration unloaded)
        """
        if DOMAIN not in self.hass.data:
            return None

        if new_state.state == STATE_OFF:
            return 0

        new_brightness = new_state.attributes.get(ATTR_BRIGHTNESS)

        if old_state and old_state.state == STATE_OFF:
            # OFF -> ON: restore to original brightness
            orig = self.get_orig_brightness(entity_id)
            return orig if orig > 0 else new_brightness

        # ON -> ON: use the brightness from the event
        return new_brightness

    def _maybe_store_intended_brightness(
        self,
        entity_id: str,
        previous_state: State | None,
        intended_brightness: int,
    ) -> None:
        """Store intended brightness as original if this is an ON->ON brightness change."""
        previous_brightness = (
            previous_state.attributes.get(ATTR_BRIGHTNESS, 0)
            if previous_state and previous_state.state != STATE_OFF
            else 0
        )
        if (
            previous_brightness > 0
            and intended_brightness > 0
            and intended_brightness != previous_brightness
        ):
            _LOGGER.debug(
                "%s: Storing original brightness (%s) from transition %s->%s",
                entity_id,
                intended_brightness,
                previous_brightness,
                intended_brightness,
            )
            self.store_orig_brightness(entity_id, intended_brightness)

    async def _restore_single_intended(
        self,
        entity_id: str,
        intended_state: State,
        intended_brightness: int,
        current_state: State,
    ) -> None:
        """Restore a single intended state, comparing against current state."""
        current_brightness = current_state.attributes.get(ATTR_BRIGHTNESS) or 0
        if current_state.state == STATE_OFF:
            current_brightness = 0

        # Handle OFF case
        if intended_brightness == 0:
            if current_brightness != 0:
                _LOGGER.info("%s: Restoring to off as intended", entity_id)
                await self._expected_call_and_wait(
                    entity_id,
                    SERVICE_TURN_OFF,
                    {ATTR_ENTITY_ID: entity_id},
                    ExpectedValues(brightness=0, from_brightness=current_brightness),
                )
            else:
                _LOGGER.debug("%s: already off, nothing to restore", entity_id)
            return

        # Handle ON case — build service data for anything that differs
        service_data = self._build_restore_service_data(
            entity_id, intended_state, intended_brightness, current_state, current_brightness
        )

        if len(service_data) > 1:  # More than just entity_id
            _LOGGER.info("%s: Restoring intended state: %s", entity_id, service_data)
            current_attrs = current_state.attributes
            hs_raw = current_attrs.get(HA_ATTR_HS_COLOR)
            kelvin_raw = current_attrs.get(HA_ATTR_COLOR_TEMP_KELVIN)
            await self._expected_call_and_wait(
                entity_id,
                SERVICE_TURN_ON,
                service_data,
                ExpectedValues(
                    brightness=service_data.get(ATTR_BRIGHTNESS),
                    from_brightness=current_brightness,
                    hs_color=service_data.get(HA_ATTR_HS_COLOR),
                    from_hs_color=((float(hs_raw[0]), float(hs_raw[1])) if hs_raw else None),
                    color_temp_kelvin=service_data.get(HA_ATTR_COLOR_TEMP_KELVIN),
                    from_color_temp_kelvin=(int(kelvin_raw) if kelvin_raw else None),
                ),
            )
        else:
            _LOGGER.debug("%s: already in intended state, nothing to restore", entity_id)

    @staticmethod
    def _build_restore_service_data(
        entity_id: str,
        intended_state: State,
        intended_brightness: int,
        current_state: State,
        current_brightness: int,
    ) -> dict:
        """Build service data dict with only the attributes that need restoring."""
        service_data: dict = {ATTR_ENTITY_ID: entity_id}

        if current_brightness != intended_brightness:
            service_data[ATTR_BRIGHTNESS] = intended_brightness

        intended_hs = intended_state.attributes.get(HA_ATTR_HS_COLOR)
        current_hs = current_state.attributes.get(HA_ATTR_HS_COLOR)
        if intended_hs and intended_hs != current_hs:
            service_data[HA_ATTR_HS_COLOR] = intended_hs

        # Color temp is mutually exclusive with HS
        if HA_ATTR_HS_COLOR not in service_data:
            intended_kelvin = intended_state.attributes.get(HA_ATTR_COLOR_TEMP_KELVIN)
            current_kelvin = current_state.attributes.get(HA_ATTR_COLOR_TEMP_KELVIN)
            if intended_kelvin and intended_kelvin != current_kelvin:
                service_data[HA_ATTR_COLOR_TEMP_KELVIN] = intended_kelvin

        return service_data

    # --------------------------------------------------------------------- #
    # Expected state tracking & matching
    # --------------------------------------------------------------------- #

    def _match_and_remove_expected(
        self, entity_id: str, old_state: State | None, new_state: State
    ) -> bool:
        """Check if state matches expected, remove if found, notify if empty.

        Returns True if this was an expected state change (caller should ignore it).
        """
        entity = self.get_entity(entity_id)
        expected_state = entity.expected_state if entity else None
        if not expected_state or expected_state.is_empty:
            return False

        # Build ExpectedValues from old and new state
        old = self._state_to_expected_values(old_state)
        actual = self._state_to_expected_values(new_state)
        if actual is None:
            return False

        matched = expected_state.match_and_remove(actual, old=old)
        return matched is not None

    @staticmethod
    def _state_to_expected_values(state: State | None) -> ExpectedValues | None:
        """Build ExpectedValues from a light State for matching purposes."""
        if state is None:
            return None

        if state.state == STATE_OFF:
            return ExpectedValues(brightness=0)

        brightness = state.attributes.get(ATTR_BRIGHTNESS)
        if brightness is None:
            return None

        hs_raw = state.attributes.get(HA_ATTR_HS_COLOR)
        hs_color = (float(hs_raw[0]), float(hs_raw[1])) if hs_raw else None

        kelvin_raw = state.attributes.get(HA_ATTR_COLOR_TEMP_KELVIN)
        color_temp_kelvin = int(kelvin_raw) if kelvin_raw else None

        return ExpectedValues(
            brightness=brightness,
            hs_color=hs_color,
            color_temp_kelvin=color_temp_kelvin,
        )

    def _ensure_expected_state(self, entity_id: str) -> ExpectedState:
        """Return the entity's ExpectedState, creating it if absent."""
        entity = self.get_or_create_entity(entity_id)
        if entity.expected_state is None:
            entity.expected_state = ExpectedState(entity_id=entity_id)
        return entity.expected_state

    def _configure_moving_anchor(
        self, entity_id: str, fade: FadeChange, native_transitions: bool
    ) -> None:
        """Enable moving-anchor matching for native fades; clear it otherwise.

        Seeds per-dimension anchors from the fade's start values so the first
        step has a window (not a point) and lagging/coalesced device reports match.
        """
        if native_transitions:
            self._ensure_expected_state(entity_id).set_moving_anchor(
                brightness=fade.anchor_brightness,
                hs_color=fade.anchor_hs,
                color_temp_kelvin=fade.anchor_color_temp_kelvin,
            )
            return
        # Software fade: clear any anchor left over from a prior native fade on
        # the (persisted) ExpectedState. Use get_entity (not get_or_create) — if
        # there's no entity or ExpectedState yet, there's nothing to clear.
        entity = self.get_entity(entity_id)
        if entity is not None and entity.expected_state is not None:
            entity.expected_state.clear_moving_anchor()

    def _add_expected_values(self, entity_id: str, values: ExpectedValues) -> None:
        """Register expected values before making a service call."""
        self._ensure_expected_state(entity_id).add(values)

    def _add_expected_brightness(self, entity_id: str, brightness: int) -> None:
        """Register an expected brightness value (convenience wrapper)."""
        self._add_expected_values(entity_id, ExpectedValues(brightness=brightness))

    async def _expected_call_and_wait(
        self,
        entity_id: str,
        service: str,
        data: dict,
        expected: ExpectedValues,
    ) -> None:
        """Register expected values, call a light service, and wait for state flush."""
        self._add_expected_values(entity_id, expected)
        await self.hass.services.async_call(
            LIGHT_DOMAIN,
            service,
            data,
            blocking=True,
        )
        entity = self.get_or_create_entity(entity_id)
        await entity.wait_for_expected_state_flush()

    # --------------------------------------------------------------------- #
    # Entity state management
    # --------------------------------------------------------------------- #

    def get_entity(self, entity_id: str) -> EntityFadeState | None:
        """Return the EntityFadeState for *entity_id*, or ``None``."""
        return self._entities.get(entity_id)

    def get_or_create_entity(self, entity_id: str) -> EntityFadeState:
        """Return (or create) the EntityFadeState for *entity_id*."""
        if entity_id not in self._entities:
            self._entities[entity_id] = EntityFadeState()
        return self._entities[entity_id]

    # --------------------------------------------------------------------- #
    # Storage helpers
    # --------------------------------------------------------------------- #

    def get_light_config(self, entity_id: str) -> dict[str, Any]:
        """Get per-light configuration.

        Returns the config dict for the light, or empty dict if not configured.
        """
        return self.data.get(entity_id, {})

    def get_or_create_light_config(self, entity_id: str) -> dict[str, Any]:
        """Get per-light configuration, creating it if it doesn't exist."""
        if entity_id not in self.data:
            self.data[entity_id] = {}
        return self.data[entity_id]

    def get_orig_brightness(self, entity_id: str) -> int:
        """Get stored original brightness for an entity."""
        return self.get_light_config(entity_id).get("orig_brightness", 0)

    def store_orig_brightness(self, entity_id: str, level: int) -> None:
        """Store original brightness for an entity."""
        if entity_id not in self.data:
            self.data[entity_id] = {}
        self.data[entity_id]["orig_brightness"] = level

    def _update_and_get_stored_brightness(self, entity_id: str, state: State) -> int:
        """Store original brightness if changed and return the stored value.

        Updates the stored original brightness if the light is on and the
        brightness has changed since last stored. Returns the best known
        brightness (current if on, otherwise previously stored) for use as
        fallback when fading color from an off state.
        """
        current_brightness = state.attributes.get(ATTR_BRIGHTNESS)
        start_brightness = int(current_brightness) if current_brightness is not None else 0
        existing_orig = self.get_orig_brightness(entity_id)
        if start_brightness > 0 and start_brightness != existing_orig:
            self.store_orig_brightness(entity_id, start_brightness)
        return start_brightness if start_brightness > 0 else existing_orig

    async def set_exclude(self, entity_ids: list[str], exclude: bool) -> None:
        """Set the exclude flag for one or more lights and persist."""
        for entity_id in entity_ids:
            self.get_or_create_light_config(entity_id)["exclude"] = exclude
        await self.store.async_save(self.data)
        self.hass.bus.async_fire(EVENT_CONFIG_UPDATED)

    async def save_storage(self) -> None:
        """Save storage data to disk."""
        await self.store.async_save(self.data)

    # --------------------------------------------------------------------- #
    # Autoconfigure task tracking
    # --------------------------------------------------------------------- #

    def add_autoconfiguring_light(self, entity_id: str) -> AutoconfigureRun:
        """Mark a light as currently being autoconfigured (in-memory only)."""
        run = AutoconfigureRun(entity_id)
        self._autoconfiguring_lights[entity_id] = run
        return run

    def remove_autoconfiguring_light(self, run: AutoconfigureRun) -> None:
        """Forget a finished run, leaving any other run under the same entity ID."""
        if run.entity_id and self._autoconfiguring_lights.get(run.entity_id) is run:
            del self._autoconfiguring_lights[run.entity_id]

    def has_autoconfigure_run(self, entity_id: str) -> bool:
        """Check if a light has an unfinished run, including one that is restoring it."""
        return entity_id in self._autoconfiguring_lights

    def is_autoconfiguring(self, entity_id: str) -> bool:
        """Check if a light's state changes come from autoconfigure's tests.

        False while the light is being restored: those changes have to be tracked, or
        the next turn-on is compared with the brightness from before the tests.
        """
        run = self._autoconfiguring_lights.get(entity_id)
        return run is not None and not run.restoring

    def register_autoconfigure_task(self, task: asyncio.Task[None]) -> None:
        """Register an autoconfigure task for lifecycle tracking."""
        self._autoconfigure_tasks.add(task)
        task.add_done_callback(self._autoconfigure_tasks.discard)

    # --------------------------------------------------------------------- #
    # Cleanup
    # --------------------------------------------------------------------- #

    def _forget_light(self, entity_id: str) -> tuple[EntityFadeState | None, bool]:
        """Drop all that is kept under an entity ID and stop its autoconfigure.

        Returns its fade state, which the caller must clean up, and whether it had stored
        data. Call this before the first await: another light can take the ID after that.
        """
        run = self._autoconfiguring_lights.pop(entity_id, None)
        if run is not None:
            run.stop()
            run.entity_id = None
        had_data = self.data.pop(entity_id, None) is not None
        return self._entities.pop(entity_id, None), had_data

    async def cleanup_entity(self, entity_id: str) -> None:
        """Clean up all data associated with a deleted entity.

        This is called when an entity is removed from the entity registry.
        It cleans up:
        - Active fade tasks and cancellation events
        - Expected state tracking
        - Completion conditions
        - Intended state queues for brightness restoration
        - Restore tasks
        - Running autoconfigure
        - Persistent storage data
        """
        _LOGGER.debug("%s: Cleaning up data for deleted entity", entity_id)

        entity, had_data = self._forget_light(entity_id)
        if entity is not None:
            await entity.cleanup()

        if had_data:
            await self.store.async_save(self.data)
            _LOGGER.info("%s: Removed persistent data for deleted entity", entity_id)

    async def rename_entity(self, old_entity_id: str, new_entity_id: str) -> None:
        """Move a light's settings and turn-off brightness to its new entity ID.

        Stops its fade or autoconfigure.
        """
        # Move everything before the first await: another rename involving either ID can
        # be handled while we wait for a fade to stop.
        leftover_entity, had_leftover_data = self._forget_light(new_entity_id)

        config = self.data.pop(old_entity_id, None)
        if config is not None:
            self.data[new_entity_id] = config

        run = self._autoconfiguring_lights.pop(old_entity_id, None)
        if run is not None:
            run.stop()
            run.entity_id = new_entity_id
            self._autoconfiguring_lights[new_entity_id] = run

        entity = self._entities.pop(old_entity_id, None)
        if entity is not None and entity.previous_brightness is not None:
            new_entity = self.get_or_create_entity(new_entity_id)
            new_entity.previous_brightness = entity.previous_brightness

        for stale_entity in (entity, leftover_entity):
            if stale_entity is not None:
                await stale_entity.cleanup()

        if config is not None or had_leftover_data:
            await self.store.async_save(self.data)
        if config is not None:
            _LOGGER.info("%s: Migrated persistent data to %s", old_entity_id, new_entity_id)

    async def shutdown(self) -> None:
        """Shut down all active fades, autoconfigure tasks, and clean up state."""
        # Cancel autoconfigure tasks
        for task in self._autoconfigure_tasks:
            task.cancel()
        autoconfigure_tasks = list(self._autoconfigure_tasks)
        self._autoconfigure_tasks.clear()
        self._autoconfiguring_lights.clear()

        # Cancel fade tasks
        for entity in self._entities.values():
            entity.signal_cancel()
        fade_tasks: list[asyncio.Task[None]] = []
        for entity in self._entities.values():
            fade_tasks.extend(entity.cancel_all_tasks())

        # Await all cancelled tasks
        all_tasks = autoconfigure_tasks + fade_tasks
        if all_tasks:
            await asyncio.gather(*all_tasks, return_exceptions=True)
        self._entities.clear()


# =============================================================================
# Module-level utility functions (stateless)
# =============================================================================


def _is_off_to_on_transition(old_state: State | None, new_state: State) -> bool:
    """Check if this is an OFF -> ON transition."""
    return old_state is not None and old_state.state == STATE_OFF and new_state.state == STATE_ON


def _is_brightness_change(old_state: State | None, new_state: State) -> bool:
    """Check if this is an ON -> ON brightness change."""
    if not old_state or old_state.state != STATE_ON or new_state.state != STATE_ON:
        return False
    old_brightness = old_state.attributes.get(ATTR_BRIGHTNESS)
    new_brightness = new_state.attributes.get(ATTR_BRIGHTNESS)
    return new_brightness is not None and new_brightness != old_brightness


async def _sleep_remaining_step_time(step_start: float, delay_ms: float) -> None:
    """Sleep for the remaining time in a fade step.

    Subtracts elapsed time from target delay to maintain consistent fade duration
    regardless of how long the service call took.
    """
    elapsed_ms = (time.monotonic() - step_start) * 1000
    sleep_ms = max(0, delay_ms - elapsed_ms)
    if sleep_ms > 0:
        await asyncio.sleep(sleep_ms / 1000)


def _can_apply_fade_params(state: State, params: FadeParams) -> bool:
    """Check if a light can perform at least one of the requested fade operations.

    Returns True if the light can do ANY of:
    - Brightness fade (any light, including on/off only)
    - HS color fade (if requested and light supports HS/RGB/RGBW/RGBWW/XY)
    - Color temp fade (if requested and light supports COLOR_TEMP)
    """
    modes = set(state.attributes.get(ATTR_SUPPORTED_COLOR_MODES, []))

    # Check if brightness is requested - any light can handle it
    # (on/off lights get turned on/off, dimmable lights get faded)
    brightness_requested = (
        params.brightness_pct is not None or params.from_brightness_pct is not None
    )
    if brightness_requested:
        return True

    # Check if HS color is requested and light supports it
    hs_requested = params.hs_color is not None or params.from_hs_color is not None
    hs_capable = modes & {
        ColorMode.HS,
        ColorMode.RGB,
        ColorMode.RGBW,
        ColorMode.RGBWW,
        ColorMode.XY,
    }
    if hs_requested and hs_capable:
        return True

    # Check if color temp is requested and light supports it
    color_temp_requested = (
        params.color_temp_kelvin is not None or params.from_color_temp_kelvin is not None
    )
    return color_temp_requested and ColorMode.COLOR_TEMP in modes
