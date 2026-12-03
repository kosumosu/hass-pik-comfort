"""Scheduling and error handling of the data update coordinator."""

from __future__ import annotations

import asyncio
import copy
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.pik_comfort._base import BasePikComfortEntity
from custom_components.pik_comfort.binary_sensor import PikComfortMeterSensor
from custom_components.pik_comfort.const import DEFAULT_SCAN_INTERVAL, DOMAIN
from custom_components.pik_comfort.coordinator import PikComfortCoordinator
from custom_components.pik_comfort.sensor import (
    PikComfortMeterTariffSensor,
    PikComfortTicketSensor,
)

pytestmark = pytest.mark.fake_cloud


async def _setup_entry(hass, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_states(hass, entry) -> list[str]:
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert entities
    return [
        state.state
        for entity in entities
        if (state := hass.states.get(entity.entity_id)) is not None
    ]


def _dashboard_requests(pik_cloud) -> int:
    return sum(
        request["path"] == "/api/v20/aggregate/dashboard/"
        for request in pik_cloud.requests
    )


async def test_coordinator_uses_scan_interval_option(
    hass, pik_cloud, mock_config_entry
):
    """The coordinator polls at the interval from the entry options."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={CONF_SCAN_INTERVAL: 120}
    )
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    assert coordinator.update_interval == timedelta(seconds=120)


async def test_periodic_update_starts_reauth_when_token_expires(
    hass, pik_cloud, mock_config_entry
):
    """An expired token during a scheduled refresh starts the reauth flow."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    assert coordinator.last_update_success

    pik_cloud.token_invalidated = True
    async_fire_time_changed(
        hass,
        dt_util.utcnow() + timedelta(seconds=DEFAULT_SCAN_INTERVAL + 1),
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not coordinator.last_update_success
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert set(_entity_states(hass, mock_config_entry)) == {"unavailable"}

    reauth_flows = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == "reauth"
    ]
    assert len(reauth_flows) == 1


async def test_periodic_update_recovers_after_temporary_error(
    hass, pik_cloud, mock_config_entry
):
    """A non-auth failure marks entities unavailable but keeps retrying."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator

    pik_cloud.dashboard_error = {"code": "server_error", "message": "boom"}
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert set(_entity_states(hass, mock_config_entry)) == {"unavailable"}

    pik_cloud.dashboard_error = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    states = _entity_states(hass, mock_config_entry)
    assert "unavailable" not in states


async def test_failed_refresh_skips_reconciliation(hass, pik_cloud, mock_config_entry):
    """A fetch failure must not reconcile entities from stale data."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    original_reconcile = coordinator._reconcile
    assert original_reconcile is not None
    reconcile_calls = 0

    async def counting_reconcile() -> None:
        nonlocal reconcile_calls
        reconcile_calls += 1
        await original_reconcile()

    coordinator.async_set_reconcile_callback(counting_reconcile)

    assert "unavailable" not in _entity_states(hass, mock_config_entry)

    pik_cloud.dashboard_error = {"code": "server_error", "message": "boom"}
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert reconcile_calls == 0
    assert not coordinator.last_update_success
    assert set(_entity_states(hass, mock_config_entry)) == {"unavailable"}


async def test_refresh_tolerates_missing_account_number(
    hass, pik_cloud, mock_config_entry
):
    """An optional account number can disappear on a later refresh."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    account = coordinator.api_object.info.accounts[0]
    assert account.number is not None

    pik_cloud.account_data.pop("number")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert account.number is None


@pytest.mark.parametrize(
    ("entity_class", "payload_key"),
    [
        pytest.param(PikComfortTicketSensor, "tickets", id="sensor-ticket"),
        pytest.param(PikComfortMeterSensor, "meters", id="binary-sensor-meter"),
    ],
)
async def test_entity_removal_failure_marks_update_failed(
    hass, pik_cloud, mock_config_entry, monkeypatch, entity_class, payload_key
):
    """A failed entity removal must not be reported as a successful update."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    assert mock_config_entry.runtime_data.entities[entity_class]

    original_remove = entity_class.async_remove
    removal_calls = 0

    async def _fail_first_remove(self) -> None:
        nonlocal removal_calls
        removal_calls += 1
        if removal_calls == 1:
            raise RuntimeError("entity removal failed")
        await original_remove(self)

    monkeypatch.setattr(entity_class, "async_remove", _fail_first_remove)

    pik_cloud.account_data[payload_key].clear()
    await coordinator.async_update(force=True)
    await hass.async_block_till_done()

    assert removal_calls == 1
    assert not coordinator.last_update_success


@pytest.mark.parametrize(
    ("entity_class", "payload_key", "number_field", "new_number"),
    [
        pytest.param(
            PikComfortTicketSensor, "tickets", "number", "T-2", id="sensor-ticket"
        ),
        pytest.param(
            PikComfortMeterSensor,
            "meters",
            "factory_number",
            "00000002",
            id="binary-sensor-meter",
        ),
    ],
)
async def test_reconciliation_awaits_entity_addition(
    hass,
    pik_cloud,
    mock_config_entry,
    monkeypatch,
    entity_class,
    payload_key,
    number_field,
    new_number,
):
    """Reconciliation must not finish while a new entity is still being added."""
    await _setup_entry(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    coordinator = runtime.coordinator
    entities = runtime.entities
    count_before = len(entities[entity_class])

    new_item = copy.deepcopy(pik_cloud.account_data[payload_key][0])
    new_item["_uid"] = f"{payload_key}-new"
    new_item[number_field] = new_number
    pik_cloud.account_data[payload_key].append(new_item)

    started = asyncio.Event()
    release = asyncio.Event()
    original_add = EntityPlatform.async_add_entities

    async def blocking_add(
        self, new_entities, update_before_add=False, **kwargs
    ) -> None:
        started.set()
        await release.wait()
        await original_add(self, new_entities, update_before_add, **kwargs)

    monkeypatch.setattr(EntityPlatform, "async_add_entities", blocking_add)

    update_task = asyncio.create_task(coordinator.async_update(force=True))
    await asyncio.wait_for(started.wait(), timeout=5)

    # Give the old callback-based path enough loop turns to finish. The fixed
    # path stays suspended in the blocked add call, so it cannot complete.
    for _ in range(100):
        await asyncio.sleep(0)
        if update_task.done():
            break
    finished_while_blocked = update_task.done()

    release.set()
    await update_task
    await hass.async_block_till_done()

    assert not finished_while_blocked
    assert len(entities[entity_class]) == count_before + 1


async def test_concurrent_updates_share_one_request(
    hass, pik_cloud, mock_config_entry
):
    """Simultaneous manual updates join one fetch and one reconciliation."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    registry = er.async_get(hass)
    entities_before = len(
        er.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    )
    requests_before = _dashboard_requests(pik_cloud)

    await asyncio.gather(*(coordinator.async_update() for _ in range(5)))

    assert _dashboard_requests(pik_cloud) - requests_before == 1
    entities_after = len(
        er.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    )
    assert entities_after == entities_before


async def test_update_waits_for_running_update(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A non-forced update waits for the running one without fetching again."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    api_object = mock_config_entry.runtime_data.api_object
    original_update = api_object.async_update_info
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_update():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return await original_update()

    monkeypatch.setattr(api_object, "async_update_info", slow_update)

    first = asyncio.create_task(coordinator.async_update())
    await started.wait()

    second = asyncio.create_task(coordinator.async_update())
    await asyncio.sleep(0)
    assert not second.done()

    release.set()
    await asyncio.gather(first, second)

    assert calls == 1


async def test_force_update_runs_another_pass(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A forced update waits for the running one and then fetches again."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    api_object = mock_config_entry.runtime_data.api_object
    original_update = api_object.async_update_info
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_update():
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        return await original_update()

    monkeypatch.setattr(api_object, "async_update_info", slow_update)

    first = asyncio.create_task(coordinator.async_update())
    await started.wait()

    forced = asyncio.create_task(coordinator.async_update(force=True))
    await asyncio.sleep(0)

    release.set()
    await asyncio.gather(first, forced)

    assert calls == 2


async def test_unload_cancels_running_update(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """Unloading an entry does not wait for a stuck update or reconcile."""
    await _setup_entry(hass, mock_config_entry)

    coordinator = mock_config_entry.runtime_data.coordinator
    api_object = mock_config_entry.runtime_data.api_object
    started = asyncio.Event()
    never = asyncio.Event()

    async def blocked_update():
        started.set()
        await never.wait()

    monkeypatch.setattr(api_object, "async_update_info", blocked_update)

    update_task = asyncio.create_task(coordinator.async_update())
    await started.wait()

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)

    with pytest.raises(asyncio.CancelledError):
        await update_task

    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED


async def test_failed_entity_rebuild_marks_update_failed(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A platform failure is not reported as a successful data update."""
    await _setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    async def _fail(*args, **kwargs):
        raise RuntimeError("reconcile failed")

    monkeypatch.setattr(
        "custom_components.pik_comfort.sensor.async_process_update", _fail
    )

    await coordinator.async_update(force=True)
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert set(_entity_states(hass, mock_config_entry)) == {"unavailable"}

    monkeypatch.undo()
    await coordinator.async_update(force=True)
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert "unavailable" not in _entity_states(hass, mock_config_entry)


async def test_initial_entity_rebuild_failure_marks_update_failed(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A broken initial rebuild loads the entry with a failed update status."""
    async def _fail(*args, **kwargs):
        raise RuntimeError("reconcile failed")

    monkeypatch.setattr(
        "custom_components.pik_comfort.sensor.async_process_update", _fail
    )
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data.coordinator
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert not coordinator.last_update_success

    monkeypatch.undo()
    await coordinator.async_update(force=True)
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert "unavailable" not in _entity_states(hass, mock_config_entry)


async def test_entities_are_coordinator_entities(
    hass, pik_cloud, mock_config_entry
):
    """Every entity subscribes through the coordinator base class."""
    await _setup_entry(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    entities = [
        entity for group in runtime.entities.values() for entity in group
    ]
    assert entities

    for entity in entities:
        assert isinstance(entity, CoordinatorEntity)
        assert entity.coordinator is runtime.coordinator


async def test_coordinator_update_writes_state_without_manual_scheduling(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A successful refresh reaches the state machine through the listener."""
    await _setup_entry(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    coordinator = runtime.coordinator
    tariff = runtime.entities[PikComfortMeterTariffSensor][0]
    entity_id = tariff.entity_id
    assert hass.states.get(entity_id).state == "123.45"

    manual_calls = []

    def _record_manual_schedule(self, force_refresh=False) -> None:
        manual_calls.append(self)

    monkeypatch.setattr(
        BasePikComfortEntity,
        "async_schedule_update_ha_state",
        _record_manual_schedule,
        raising=False,
    )

    pik_cloud.account_data["meters"][0]["tariffs"][0]["value"] = 55.5
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == "55.5"
    assert manual_calls == []


async def test_failed_update_reaches_entities_without_manual_write(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """A failed refresh unsubscribes nothing and still rewrites the state."""
    await _setup_entry(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    coordinator = runtime.coordinator
    tariff = runtime.entities[PikComfortMeterTariffSensor][0]
    entity_id = tariff.entity_id

    def _unexpected_manual_write(self) -> None:
        raise AssertionError("coordinator must not write entity states directly")

    monkeypatch.setattr(
        PikComfortCoordinator,
        "_async_write_entity_states",
        _unexpected_manual_write,
        raising=False,
    )

    pik_cloud.dashboard_error = {"code": "server_error", "message": "boom"}
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert hass.states.get(entity_id).state == "unavailable"

    pik_cloud.dashboard_error = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert hass.states.get(entity_id).state == "123.45"


async def test_standard_refresh_uses_single_flight_and_reconciles(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """The CoordinatorEntity request path joins the normal update operation."""
    await _setup_entry(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    coordinator = runtime.coordinator
    api_object = runtime.api_object
    original_update = api_object.async_update_info
    original_reconcile = coordinator._reconcile
    assert original_reconcile is not None

    fetch_calls = 0
    reconcile_calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_update():
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            started.set()
            await release.wait()
        return await original_update()

    async def counting_reconcile() -> None:
        nonlocal reconcile_calls
        reconcile_calls += 1
        await original_reconcile()

    monkeypatch.setattr(api_object, "async_update_info", slow_update)
    coordinator.async_set_reconcile_callback(counting_reconcile)

    first = asyncio.create_task(coordinator.async_request_refresh())
    await started.wait()

    second = asyncio.create_task(coordinator.async_request_refresh())
    await asyncio.sleep(0)
    try:
        assert not second.done()
    finally:
        release.set()
    await asyncio.gather(first, second)

    assert fetch_calls == 1
    assert reconcile_calls == 1

    # The standard entity update method must use the same path.
    entity = runtime.entities[PikComfortTicketSensor][0]
    await entity.async_update()

    assert fetch_calls == 2
    assert reconcile_calls == 2


async def test_entity_removal_unsubscribes_and_unregisters(
    hass, pik_cloud, mock_config_entry
):
    """Removing an entity drops its listener and runtime registration."""
    await _setup_entry(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    coordinator = runtime.coordinator
    entity = runtime.entities[PikComfortTicketSensor][0]
    listeners_before = len(coordinator._listeners)
    assert entity in runtime.entities[PikComfortTicketSensor]

    await entity.async_remove()
    await hass.async_block_till_done()

    assert entity not in runtime.entities[PikComfortTicketSensor]
    assert len(coordinator._listeners) == listeners_before - 1


async def test_aborted_entity_addition_cleans_listener_and_registration(
    hass, pik_cloud, mock_config_entry, monkeypatch
):
    """An add aborted after registration leaves no listener or runtime entry."""
    await _setup_entry(hass, mock_config_entry)

    runtime = mock_config_entry.runtime_data
    coordinator = runtime.coordinator
    ticket_entities = runtime.entities[PikComfortTicketSensor]
    listeners_before = len(coordinator._listeners)
    entity_count_before = len(ticket_entities)

    new_ticket = copy.deepcopy(pik_cloud.account_data["tickets"][0])
    new_ticket["_uid"] = "ticket-0002"
    new_ticket["number"] = "T-2"
    pik_cloud.account_data["tickets"].append(new_ticket)

    attempted: list[PikComfortTicketSensor] = []
    original_added_to_hass = PikComfortTicketSensor.async_added_to_hass

    async def _abort_after_registration(self) -> None:
        await original_added_to_hass(self)
        if self.ticket_id == "ticket-0002":
            attempted.append(self)
            raise RuntimeError("simulated aborted addition")

    monkeypatch.setattr(
        PikComfortTicketSensor,
        "async_added_to_hass",
        _abort_after_registration,
    )

    await coordinator.async_update(force=True)
    await hass.async_block_till_done()

    # HA logs and swallows a per-entity add failure, so the update succeeds.
    assert coordinator.last_update_success
    assert len(attempted) == 1
    aborted = attempted[0]
    assert aborted.ticket_id == "ticket-0002"
    assert aborted not in runtime.entities[PikComfortTicketSensor]
    assert all(
        entity.ticket_id != "ticket-0002"
        for entity in runtime.entities[PikComfortTicketSensor]
    )
    assert len(runtime.entities[PikComfortTicketSensor]) == entity_count_before
    assert len(coordinator._listeners) == listeners_before

    # A later healthy refresh must be able to add the same entity normally.
    monkeypatch.setattr(
        PikComfortTicketSensor,
        "async_added_to_hass",
        original_added_to_hass,
    )
    await coordinator.async_update(force=True)
    await hass.async_block_till_done()

    restored = [
        entity
        for entity in runtime.entities[PikComfortTicketSensor]
        if entity.ticket_id == "ticket-0002"
    ]
    assert len(restored) == 1
    assert len(runtime.entities[PikComfortTicketSensor]) == entity_count_before + 1
    assert len(coordinator._listeners) == listeners_before + 1
    state = hass.states.get(restored[0].entity_id)
    assert state is not None
    assert state.state != "unavailable"
