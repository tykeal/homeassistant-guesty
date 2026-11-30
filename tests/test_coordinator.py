# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Tests for the ListingsCoordinator."""

from __future__ import annotations

import asyncio
import logging
import traceback
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.guesty import coordinator as coordinator_module
from custom_components.guesty.api.auth import GuestyTokenManager
from custom_components.guesty.api.client import GuestyApiClient
from custom_components.guesty.api.const import (
    BASE_URL,
    DEFAULT_FUTURE_DAYS,
    DEFAULT_PAST_DAYS,
    RESERVATIONS_API_LEGACY,
    RESERVATIONS_API_V3,
    RESERVATIONS_ENDPOINT,
    RESERVATIONS_V3_SEARCH_ENDPOINT,
    TOKEN_URL,
)
from custom_components.guesty.api.exceptions import (
    GuestyAuthError,
    GuestyConnectionError,
    GuestyFilterRejectedError,
    GuestyPermissionError,
    GuestyRateLimitError,
    GuestyResponseError,
)
from custom_components.guesty.api.guest_cache import GuestLookupResult
from custom_components.guesty.api.models import (
    FallbackCandidate,
    FallbackCounters,
    GuestyCustomFieldDefinition,
    GuestyGuest,
    GuestyListing,
    GuestyReservation,
    GuestyStaySegment,
    RejectedCode,
    ReservationFetchResult,
)
from custom_components.guesty.api.validation import ValidationReason
from custom_components.guesty.const import (
    CONF_CF_SCAN_INTERVAL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_FUTURE_DAYS,
    CONF_PAST_DAYS,
    CONF_RESERVATION_SCAN_INTERVAL,
    CONF_RESERVATIONS_API,
    CONF_SCAN_INTERVAL,
    CONF_SELECTED_LISTINGS,
    DEFAULT_CF_SCAN_INTERVAL,
    DEFAULT_RESERVATION_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from custom_components.guesty.coordinator import (
    CustomFieldsDefinitionCoordinator,
    ListingsCoordinator,
    ReservationsCoordinator,
    _apply_same_date_handoffs,
    _reservation_sort_key,
    _within_window,
)
from custom_components.guesty.diagnostics import async_get_config_entry_diagnostics
from custom_components.guesty.identity import (
    CONTINUITY_VERIFIED,
    EVIDENCE_READY,
    MAX_BASELINE_CODES,
    REFUSAL_AMBIGUOUS,
    REFUSAL_REVALIDATING,
    REFUSAL_UPGRADE_WATERMARK,
    CandidateHint,
    ConflictOnlyEvidence,
    IdentityBaseline,
    ReservationIdentityGuard,
    conflict_evidence_storage_key,
)
from custom_components.guesty.sensor import _build_upcoming
from tests.conftest import (
    FakeTokenStorage,
    make_fetch_result,
    make_listing_dict,
    make_reservation_dict,
    make_token_response,
    make_v3_reservation,
    make_v3_search_page,
    make_v3_segment,
)


def _rel(days: int, hour: int, minute: int = 0) -> datetime:
    """Build a datetime offset from now, so fixtures stay in window.

    The coordinator trims reservations outside the configured
    instant window, so fixture dates must track the clock.

    Args:
        days: Day offset from today.
        hour: Hour of day, UTC.
        minute: Minute of hour, UTC.

    Returns:
        The offset datetime, in UTC.
    """
    return (datetime.now(UTC) + timedelta(days=days)).replace(
        hour=hour,
        minute=minute,
        second=0,
        microsecond=0,
    )


def _make_entry(**overrides: object) -> MockConfigEntry:
    """Create a MockConfigEntry with test defaults.

    Args:
        **overrides: Fields to override.

    Returns:
        A MockConfigEntry for the Guesty integration.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        title="Guesty (test)",
        data={
            CONF_CLIENT_ID: "test-client-id",
            CONF_CLIENT_SECRET: "test-client-secret",
        },
        unique_id="test-client-id",
        **overrides,  # type: ignore[arg-type]
    )


async def _write_miss_refresh(
    coordinator: ReservationsCoordinator, generation: int
) -> bool:
    """Exercise recovery when present, otherwise the existing refresh behavior."""
    recovery = getattr(coordinator, "async_refresh_for_write_miss", None)
    if recovery is not None:
        return bool(await recovery(generation))
    await coordinator.async_refresh()
    return coordinator.last_update_success


@asynccontextmanager
async def _recovery_dispatch_lock(
    coordinator: ReservationsCoordinator,
) -> AsyncIterator[None]:
    """Use the intended dispatch lock or the existing HA lock as a control."""
    factory = getattr(coordinator, "async_write_miss_dispatch_lock", None)
    if factory is None:
        async with coordinator._debounced_refresh.async_lock():
            yield
    else:
        async with factory():
            yield


class TestWriteMissHomeAssistantSemantics:
    """Unchanged Home Assistant refresh and failure behavior."""

    async def test_request_returns_early_and_direct_refresh_fetches_again(
        self, hass: HomeAssistant
    ) -> None:
        """A request can return early while a direct refresh queues another fetch."""
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def fetch() -> int:
            """Pause the first fetch."""
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
            return calls

        coordinator = DataUpdateCoordinator(
            hass,
            logging.getLogger(__name__),
            config_entry=None,
            name="write_miss_semantics",
            update_method=fetch,
        )
        first = asyncio.create_task(coordinator.async_refresh())
        try:
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(coordinator.async_request_refresh(), 2)
            assert calls == 1
            assert not first.done()
            second = asyncio.create_task(coordinator.async_refresh())
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), 2)
            assert calls == 2
            assert coordinator.data == 2
            assert coordinator.last_update_success
        finally:
            release.set()
            await coordinator.async_shutdown()

    async def test_failure_retains_data_and_shutdown_skips(
        self, hass: HomeAssistant
    ) -> None:
        """A failed update retains old data and a stopped coordinator skips."""
        fetch = AsyncMock(side_effect=[{"old": 1}, UpdateFailed("failed")])
        coordinator = DataUpdateCoordinator(
            hass,
            logging.getLogger(__name__),
            config_entry=None,
            name="write_miss_semantics",
            update_method=fetch,
        )
        await coordinator.async_refresh()
        assert coordinator.data == {"old": 1}
        assert coordinator.last_update_success
        await coordinator.async_refresh()
        assert coordinator.data == {"old": 1}
        assert not coordinator.last_update_success
        await coordinator.async_shutdown()
        await coordinator.async_refresh()
        assert fetch.await_count == 2


class TestWriteMissAttemptLifecycle:
    """Real coordinator outcomes needed for safe recovery."""

    @pytest.mark.parametrize("recovery", [False, True])
    async def test_scheduled_polls_keep_unexpected_error_details(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        recovery: bool,
    ) -> None:
        """Real scheduled polls retain ordinary tracebacks after a recovery."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        coordinator.update_interval = timedelta(seconds=0.1)
        coordinator._microsecond = hass.loop.time() % 1
        updates: asyncio.Queue[tuple[bool, BaseException | None]] = asyncio.Queue()
        notifications = 0

        def listen() -> None:
            """Record updates and stop polling after the last expected one."""
            nonlocal notifications
            notifications += 1
            updates.put_nowait(
                (coordinator.last_update_success, coordinator.last_exception)
            )
            if notifications == 4:
                remove_listener()

        remove_listener = coordinator.async_add_listener(listen)
        first_error = "ordinary-poll-first-error"
        second_error = "ordinary-poll-second-error"
        with patch.object(
            coordinator,
            "_async_fetch_reservations",
            side_effect=[{}, RuntimeError(first_error), {}, RuntimeError(second_error)],
        ) as fetch:
            try:
                with caplog.at_level(logging.ERROR):
                    if recovery:
                        assert await coordinator.async_refresh_for_write_miss(
                            coordinator.write_miss_generation
                        )
                    else:
                        await coordinator.async_refresh()
                    assert (await asyncio.wait_for(updates.get(), 2))[0]
                    first = await asyncio.wait_for(updates.get(), 2)
                    success = await asyncio.wait_for(updates.get(), 2)
                    second = await asyncio.wait_for(updates.get(), 2)
                assert not first[0]
                assert isinstance(first[1], RuntimeError)
                assert str(first[1]) == first_error
                assert success[0]
                assert not second[0]
                assert isinstance(second[1], RuntimeError)
                assert str(second[1]) == second_error
                assert first_error in caplog.text
                assert second_error in caplog.text
                assert "Traceback" in caplog.text
                assert fetch.await_count == 4
            finally:
                await coordinator.async_shutdown()

    async def test_refresh_queued_by_recovery_listener_is_ordinary(
        self, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A separate refresh task spawned during recovery keeps normal errors."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        queued: asyncio.Future[asyncio.Task[None]] = hass.loop.create_future()

        def listen() -> None:
            """Queue a distinct ordinary refresh in the recovery task's context."""
            if not queued.done():
                queued.set_result(
                    hass.async_create_background_task(
                        coordinator.async_refresh(),
                        "ordinary refresh queued by recovery listener",
                        eager_start=True,
                    )
                )

        coordinator.async_add_listener(listen)
        detail = "ordinary-queued-refresh-error"
        with patch.object(
            coordinator,
            "_async_fetch_reservations",
            side_effect=[{}, RuntimeError(detail)],
        ):
            try:
                with caplog.at_level(logging.ERROR):
                    assert await coordinator.async_refresh_for_write_miss(
                        coordinator.write_miss_generation
                    )
                    task = await asyncio.wait_for(queued, 2)
                    await asyncio.wait_for(task, 2)
                assert isinstance(coordinator.last_exception, RuntimeError)
                assert str(coordinator.last_exception) == detail
                assert detail in caplog.text
                assert "Traceback" in caplog.text
            finally:
                await coordinator.async_shutdown()

    async def test_shared_recovery_failure_remains_private_after_cancellation(
        self, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Cancelling one waiter cannot expose a shared recovery's error chain."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        started = asyncio.Event()
        release = asyncio.Event()
        secret = "recovery-private-error-chain"

        async def fail() -> dict[str, list[GuestyReservation]]:
            """Pause the shared recovery before raising a chained error."""
            started.set()
            await release.wait()
            try:
                raise ValueError(secret)
            except ValueError as exc:
                raise RuntimeError(secret) from exc

        with patch.object(coordinator, "_async_fetch_reservations", side_effect=fail):
            generation = coordinator.write_miss_generation
            first = asyncio.create_task(
                coordinator.async_refresh_for_write_miss(generation)
            )
            second: asyncio.Task[bool] | None = None
            try:
                with caplog.at_level(logging.DEBUG):
                    await asyncio.wait_for(started.wait(), 2)
                    second = asyncio.create_task(
                        coordinator.async_refresh_for_write_miss(generation)
                    )
                    await asyncio.sleep(0)
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                    release.set()
                    assert await asyncio.wait_for(second, 2) is False
                assert isinstance(coordinator.last_exception, UpdateFailed)
                assert coordinator.last_exception.__suppress_context__
                assert secret not in str(coordinator.last_exception)
                assert secret not in "".join(
                    traceback.format_exception(coordinator.last_exception)
                )
                assert secret not in caplog.text
            finally:
                release.set()
                await coordinator.async_shutdown()

    async def test_multiple_expired_timers_coalesce_behind_dispatch(
        self, hass: HomeAssistant
    ) -> None:
        """Expired requests during one long write schedule only one refresh."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        debouncer = coordinator._debounced_refresh
        debouncer.cooldown = 0.01
        debouncer.immediate = False
        first_started = asyncio.Event()
        second_started = asyncio.Event()
        completed = asyncio.Event()
        count = 0
        original_finish = debouncer._handle_timer_finish

        async def finish_timer() -> None:
            """Observe both actual HA timer handlers."""
            nonlocal count
            count += 1
            if count == 1:
                first_started.set()
            elif count == 2:
                second_started.set()
            try:
                await original_finish()
            finally:
                if count >= 2:
                    completed.set()

        with (
            patch.object(debouncer, "_handle_timer_finish", side_effect=finish_timer),
            patch.object(coordinator, "_async_update_data", return_value={}) as update,
        ):
            try:
                async with _recovery_dispatch_lock(coordinator):
                    await coordinator.async_request_refresh()
                    await asyncio.wait_for(first_started.wait(), 2)
                    await coordinator.async_request_refresh()
                    await asyncio.wait_for(second_started.wait(), 2)
                    update.assert_not_awaited()
                await asyncio.wait_for(completed.wait(), 2)
                await hass.async_block_till_done()
                update.assert_awaited_once()
            finally:
                await coordinator.async_shutdown()

    @pytest.mark.parametrize("requested", ["before-dispatch", "during-dispatch"])
    async def test_debounced_refresh_survives_long_dispatch(
        self, hass: HomeAssistant, requested: str
    ) -> None:
        """A timer expiring during a write must refresh after the write finishes."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        debouncer = coordinator._debounced_refresh
        debouncer.cooldown = 0.01
        debouncer.immediate = False
        timer_started = asyncio.Event()
        timer_finished = asyncio.Event()
        fetched = asyncio.Event()
        original_finish = debouncer._handle_timer_finish

        async def finish_timer() -> None:
            """Record when the actual HA timer handler enters and completes."""
            timer_started.set()
            try:
                await original_finish()
            finally:
                timer_finished.set()

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Record the normal coordinator refresh."""
            fetched.set()
            return {}

        with (
            patch.object(debouncer, "_handle_timer_finish", side_effect=finish_timer),
            patch.object(
                coordinator, "_async_update_data", side_effect=fetch
            ) as update,
        ):
            try:
                if requested == "before-dispatch":
                    await coordinator.async_request_refresh()
                async with _recovery_dispatch_lock(coordinator):
                    if requested == "during-dispatch":
                        await coordinator.async_request_refresh()
                    await asyncio.wait_for(timer_started.wait(), 2)
                    await asyncio.sleep(0)
                    assert not timer_finished.is_set()
                    update.assert_not_awaited()
                await asyncio.wait_for(fetched.wait(), 2)
                await asyncio.wait_for(timer_finished.wait(), 2)
                update.assert_awaited_once()
            finally:
                await coordinator.async_shutdown()

    @pytest.mark.parametrize("cancel", ["cancel", "shutdown"])
    async def test_deferred_refresh_honors_debouncer_cancellation(
        self, hass: HomeAssistant, cancel: str
    ) -> None:
        """A cancelled pending request must not run when dispatch releases."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        debouncer = coordinator._debounced_refresh
        debouncer.cooldown = 0.01
        debouncer.immediate = False
        timer_started = asyncio.Event()
        timer_finished = asyncio.Event()
        original_finish = debouncer._handle_timer_finish

        async def finish_timer() -> None:
            """Record the timer handler even when deferred work is cancelled."""
            timer_started.set()
            try:
                await original_finish()
            finally:
                timer_finished.set()

        with (
            patch.object(debouncer, "_handle_timer_finish", side_effect=finish_timer),
            patch.object(coordinator, "_async_update_data", return_value={}) as update,
        ):
            try:
                async with _recovery_dispatch_lock(coordinator):
                    await coordinator.async_request_refresh()
                    await asyncio.wait_for(timer_started.wait(), 2)
                    if cancel == "cancel":
                        debouncer.async_cancel()
                    else:
                        await coordinator.async_shutdown()
                await asyncio.wait_for(timer_finished.wait(), 2)
                update.assert_not_awaited()
            finally:
                await coordinator.async_shutdown()

    async def test_newer_debounce_timer_retains_its_pending_refresh(
        self, hass: HomeAssistant
    ) -> None:
        """An older deferred timer must not consume a newer timer's request."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        debouncer = coordinator._debounced_refresh
        debouncer.cooldown = 0.1
        debouncer.immediate = False
        first_started = asyncio.Event()
        first_finished = asyncio.Event()
        fetched = asyncio.Event()
        timer_count = 0
        original_finish = debouncer._handle_timer_finish

        async def finish_timer() -> None:
            """Record the first actual timer."""
            nonlocal timer_count
            timer_count += 1
            first = timer_count == 1
            if first:
                first_started.set()
            try:
                await original_finish()
            finally:
                if first:
                    first_finished.set()

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Record the eventual configured refresh."""
            fetched.set()
            return {}

        with (
            patch.object(debouncer, "_handle_timer_finish", side_effect=finish_timer),
            patch.object(
                coordinator, "_async_update_data", side_effect=fetch
            ) as update,
        ):
            try:
                async with _recovery_dispatch_lock(coordinator):
                    await coordinator.async_request_refresh()
                    await asyncio.wait_for(first_started.wait(), 2)
                    await coordinator.async_request_refresh()
                    assert debouncer._timer_task is not None
                    assert debouncer._execute_at_end_of_timer
                await asyncio.wait_for(first_finished.wait(), 2)
                assert debouncer._execute_at_end_of_timer
                await asyncio.wait_for(fetched.wait(), 2)
                update.assert_awaited_once()
            finally:
                await coordinator.async_shutdown()

    @pytest.mark.parametrize("stopping", ["none", "coordinator", "home-assistant"])
    async def test_shutdown_after_shared_task_finishes_before_waiter_resumes(
        self, hass: HomeAssistant, stopping: str
    ) -> None:
        """A waiter rechecks shutdown after consuming a completed shared task."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        original_state = hass.state
        started = asyncio.Event()
        release = asyncio.Event()
        observations: list[tuple[bool, bool, bool]] = []
        stopping_observed: list[bool] = []
        shutdown_task: asyncio.Task[None] | None = None

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Pause the shared refresh until its completion callback is installed."""
            started.set()
            await release.wait()
            return {}

        with patch.object(
            coordinator, "_async_update_data", side_effect=fetch
        ) as update:
            waiter = asyncio.create_task(
                coordinator.async_refresh_for_write_miss(
                    coordinator.write_miss_generation
                )
            )
            try:
                await asyncio.wait_for(started.wait(), 2)
                shared = next(iter(coordinator._write_miss_tasks))

                def stop_after_completion(task: asyncio.Task[bool]) -> None:
                    """Stop after the shared result, before its waiter resumes."""
                    nonlocal shutdown_task
                    observations.append((task.done(), task.result(), waiter.done()))
                    if stopping == "coordinator":
                        shutdown_task = asyncio.create_task(
                            coordinator.async_shutdown(), eager_start=True
                        )
                    elif stopping == "home-assistant":
                        hass.set_state(CoreState.stopping)
                    stopping_observed.append(
                        coordinator._shutdown_requested or hass.is_stopping
                    )

                shared.add_done_callback(stop_after_completion)
                release.set()
                result = await asyncio.wait_for(waiter, 2)
                assert observations == [(True, True, False)]
                assert stopping_observed == [stopping != "none"]
                if shutdown_task is not None:
                    await shutdown_task
                assert result is (stopping == "none")
                update.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(waiter, return_exceptions=True)
                hass.set_state(original_state)
                await coordinator.async_shutdown()

    @pytest.mark.parametrize(
        ("change", "expected_witness"),
        [
            ("none", (True, True, True, True)),
            ("token-data", (True, True, True, True)),
            ("options", (True, True, False, True)),
            ("options-reverted", (True, True, False, True)),
            ("source", (True, True, False, False)),
            ("selection", (True, True, True, False)),
            ("entry", (False, True, False, True)),
            ("client", (True, False, True, True)),
        ],
    )
    async def test_changed_witness_after_shared_task_finishes(
        self,
        hass: HomeAssistant,
        change: str,
        expected_witness: tuple[bool, bool, bool, bool],
    ) -> None:
        """A waiter rejects a witness changed after the shared task completed."""
        selection = ["listing-1"]
        entry = _make_entry(options={CONF_SELECTED_LISTINGS: selection})
        entry.add_to_hass(hass)
        client = AsyncMock()
        coordinator = ReservationsCoordinator(hass, entry, client, AsyncMock())
        options = entry.options
        settings = coordinator._write_miss_settings()
        started = asyncio.Event()
        release = asyncio.Event()
        ordering: list[tuple[bool, bool, bool]] = []
        witnesses: list[tuple[bool, bool, bool, bool]] = []

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Pause the real coordinator refresh before it completes."""
            started.set()
            await release.wait()
            return {}

        with patch.object(
            coordinator, "_async_update_data", side_effect=fetch
        ) as update:
            waiter = asyncio.create_task(
                coordinator.async_refresh_for_write_miss(
                    coordinator.write_miss_generation
                )
            )
            try:
                await asyncio.wait_for(started.wait(), 2)
                shared = next(iter(coordinator._write_miss_tasks))

                def change_after_completion(task: asyncio.Task[bool]) -> None:
                    """Change the witness after success, before the waiter runs."""
                    ordering.append((task.done(), task.result(), waiter.done()))
                    if change == "token-data":
                        hass.config_entries.async_update_entry(
                            entry,
                            data={**entry.data, "cached_token": {"value": "test"}},
                        )
                    elif change == "options":
                        hass.config_entries.async_update_entry(
                            entry, options={**options, CONF_SCAN_INTERVAL: 67}
                        )
                    elif change == "options-reverted":
                        hass.config_entries.async_update_entry(
                            entry, options={**options, CONF_PAST_DAYS: 77}
                        )
                        hass.config_entries.async_update_entry(
                            entry, options=dict(options)
                        )
                    elif change == "source":
                        hass.config_entries.async_update_entry(
                            entry,
                            options={
                                **options,
                                CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY,
                            },
                        )
                    elif change == "selection":
                        selection.append("listing-2")
                    elif change == "entry":
                        coordinator.config_entry = _make_entry(options=dict(options))
                    elif change == "client":
                        coordinator.api_client = AsyncMock()
                    witnesses.append(
                        (
                            coordinator.config_entry is entry,
                            coordinator.api_client is client,
                            coordinator.config_entry.options is options,
                            coordinator._write_miss_settings() == settings,
                        )
                    )

                shared.add_done_callback(change_after_completion)
                release.set()
                result = await asyncio.wait_for(waiter, 2)
                assert ordering == [(True, True, False)]
                assert witnesses == [expected_witness]
                assert result is (change in {"none", "token-data"})
                update.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(waiter, return_exceptions=True)
                await coordinator.async_shutdown()

    @pytest.mark.parametrize("stopping", ["coordinator", "home-assistant"])
    @pytest.mark.parametrize("stage", ["during-fetch", "before-consumption"])
    async def test_shutdown_invalidates_a_refresh_attempt(
        self, hass: HomeAssistant, stopping: str, stage: str
    ) -> None:
        """A fetch cannot authorize recovery once shutdown begins."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        original_state = hass.state
        fetch_started = asyncio.Event()
        release_fetch = asyncio.Event()
        original_refresh = coordinator._async_refresh

        async def stop() -> None:
            """Start one of the two supported shutdown lifecycles."""
            if stopping == "coordinator":
                await coordinator.async_shutdown()
            else:
                hass.set_state(CoreState.stopping)

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Pause the coordinator fetch while shutdown begins."""
            fetch_started.set()
            if stage == "during-fetch":
                await release_fetch.wait()
            return {}

        async def refresh(
            log_failures: bool = True,
            raise_on_auth_failed: bool = False,
            scheduled: bool = False,
            raise_on_entry_error: bool = False,
        ) -> None:
            """Start shutdown after success but before outcome consumption."""
            await original_refresh(
                log_failures=log_failures,
                raise_on_auth_failed=raise_on_auth_failed,
                scheduled=scheduled,
                raise_on_entry_error=raise_on_entry_error,
            )
            if stage == "before-consumption":
                await stop()

        with (
            patch.object(coordinator, "_async_update_data", side_effect=fetch),
            patch.object(coordinator, "_async_refresh", side_effect=refresh),
        ):
            request = asyncio.create_task(
                coordinator.async_refresh_for_write_miss(
                    coordinator.write_miss_generation
                )
            )
            try:
                await asyncio.wait_for(fetch_started.wait(), 2)
                if stage == "during-fetch":
                    await stop()
                release_fetch.set()
                assert await asyncio.wait_for(request, 2) is False
            finally:
                release_fetch.set()
                await asyncio.gather(request, return_exceptions=True)
                hass.set_state(original_state)
                await coordinator.async_shutdown()

    @pytest.mark.parametrize("stopping", ["coordinator", "home-assistant"])
    async def test_shutdown_invalidates_joined_inflight_attempt(
        self, hass: HomeAssistant, stopping: str
    ) -> None:
        """A waiter cannot accept a shared fetch that finishes after shutdown."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        original_state = hass.state
        started = asyncio.Event()
        release = asyncio.Event()

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Pause the shared coordinator update."""
            started.set()
            await release.wait()
            return {}

        with patch.object(
            coordinator, "_async_update_data", side_effect=fetch
        ) as update:
            generation = coordinator.write_miss_generation
            existing = asyncio.create_task(coordinator.async_refresh())
            waiter: asyncio.Task[bool] | None = None
            try:
                await asyncio.wait_for(started.wait(), 2)
                waiter = asyncio.create_task(
                    coordinator.async_refresh_for_write_miss(generation)
                )
                await asyncio.sleep(0)
                assert not waiter.done()
                if stopping == "coordinator":
                    await coordinator.async_shutdown()
                else:
                    hass.set_state(CoreState.stopping)
                release.set()
                await asyncio.wait_for(existing, 2)
                assert await asyncio.wait_for(waiter, 2) is False
                update.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(
                    *(task for task in (existing, waiter) if task is not None),
                    return_exceptions=True,
                )
                hass.set_state(original_state)
                await coordinator.async_shutdown()

    async def test_attempt_generation_starts_before_fetch(
        self, hass: HomeAssistant
    ) -> None:
        """An actual fetch starts a distinct generation before it completes."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        initial = getattr(coordinator, "write_miss_attempt_generation", 0)
        observed: list[int] = []

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Observe the generation while fetching."""
            observed.append(getattr(coordinator, "write_miss_attempt_generation", 0))
            return {}

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            try:
                await coordinator.async_refresh()
                assert observed == [initial + 1]
                assert coordinator.write_miss_attempt_generation == observed[0]
            finally:
                await coordinator.async_shutdown()

    @pytest.mark.parametrize("fails", [False, True])
    async def test_inflight_attempt_is_consumed_once(
        self, hass: HomeAssistant, fails: bool
    ) -> None:
        """A pre-existing in-flight fetch is joined, including on failure."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        started = asyncio.Event()
        waiter_started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Hold the first fetch; any second fetch would succeed."""
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
                if fails:
                    raise UpdateFailed("failed")
            return {}

        async def recover(generation: int) -> bool:
            """Join while the original update is active."""
            waiter_started.set()
            return await _write_miss_refresh(coordinator, generation)

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            first = asyncio.create_task(coordinator.async_refresh())
            try:
                await asyncio.wait_for(started.wait(), 2)
                generation = getattr(coordinator, "write_miss_generation", 0)
                waiter = asyncio.create_task(recover(generation))
                await asyncio.wait_for(waiter_started.wait(), 2)
                assert not waiter.done()
                release.set()
                result = await asyncio.wait_for(waiter, 2)
                await asyncio.wait_for(first, 2)
                assert result is not fails
                assert calls == 1
            finally:
                release.set()
                await coordinator.async_shutdown()

    async def test_skipped_update_cannot_authorize_retained_data(
        self, hass: HomeAssistant
    ) -> None:
        """A shut-down coordinator cannot reuse stale successful data."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        coordinator.data = {"old": []}
        await coordinator.async_shutdown()
        generation = getattr(coordinator, "write_miss_generation", 0)
        with patch.object(coordinator, "_async_update_data") as update:
            assert await _write_miss_refresh(coordinator, generation) is False
            update.assert_not_awaited()
        assert coordinator.data == {"old": []}

    async def test_successful_outcome_cannot_authorize_after_shutdown(
        self, hass: HomeAssistant
    ) -> None:
        """A successful intervening fetch cannot authorize after unload."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        generation = coordinator.write_miss_generation
        with patch.object(coordinator, "_async_update_data", return_value={}):
            await coordinator.async_refresh()
        await coordinator.async_shutdown()
        assert await _write_miss_refresh(coordinator, generation) is False

    @pytest.mark.parametrize("error_type", [GuestyResponseError, RuntimeError])
    async def test_joined_refresh_contains_untrusted_error(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        error_type: type[Exception],
    ) -> None:
        """A waiter joining an ordinary attempt must not leak its failure."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        started = asyncio.Event()
        release = asyncio.Event()
        secret = "private-response-sentinel"

        async def fail(*args: object, **kwargs: object) -> None:
            """Pause the original attempt until the recovery waiter joins."""
            started.set()
            await release.wait()
            raise error_type(secret)

        api_client.get_reservations.side_effect = fail
        listings = AsyncMock()
        listings.data = {}
        coordinator = ReservationsCoordinator(hass, entry, api_client, listings)
        generation = coordinator.write_miss_generation
        with caplog.at_level(logging.DEBUG):
            task = asyncio.create_task(coordinator.async_refresh())
            try:
                await asyncio.wait_for(started.wait(), 2)
                waiter = asyncio.create_task(
                    _write_miss_refresh(coordinator, generation)
                )
                await asyncio.sleep(0)
                release.set()
                await asyncio.wait_for(task, 2)
                assert await asyncio.wait_for(waiter, 2) is False
                assert secret not in caplog.text
                assert secret not in str(coordinator.last_exception)
                assert secret not in "".join(
                    traceback.format_exception(coordinator.last_exception)
                )
                api_client.get_reservations.assert_awaited_once()
            finally:
                release.set()
                await coordinator.async_shutdown()

    @pytest.mark.parametrize(
        ("error_type", "category"),
        [
            (GuestyAuthError, "authentication"),
            (GuestyPermissionError, "permission"),
            (GuestyRateLimitError, "rate limit"),
            (GuestyConnectionError, "connection"),
            (GuestyResponseError, "response"),
        ],
    )
    async def test_joined_api_error_keeps_safe_actionable_category(
        self, hass: HomeAssistant, error_type: type[Exception], category: str
    ) -> None:
        """A joined API error reports a useful category without untrusted text."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        started = asyncio.Event()
        release = asyncio.Event()
        secret = "private-response-sentinel"

        async def fail(*args: object, **kwargs: object) -> None:
            """Pause the original attempt until the recovery waiter joins."""
            started.set()
            await release.wait()
            raise error_type(secret)

        api_client.get_reservations.side_effect = fail
        listings = AsyncMock()
        listings.data = {}
        coordinator = ReservationsCoordinator(hass, entry, api_client, listings)
        generation = coordinator.write_miss_generation
        task = asyncio.create_task(coordinator.async_refresh())
        try:
            await asyncio.wait_for(started.wait(), 2)
            waiter = asyncio.create_task(_write_miss_refresh(coordinator, generation))
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(task, 2)
            assert await asyncio.wait_for(waiter, 2) is False
            detail = str(coordinator.last_exception)
            assert category in detail.lower()
            assert secret not in detail
        finally:
            release.set()
            await coordinator.async_shutdown()

    async def test_cancelled_joined_attempt_cannot_authorize(
        self, hass: HomeAssistant
    ) -> None:
        """A cancelled in-flight update consumes the single attempt."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        started = asyncio.Event()
        waiter_started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Pause the first update until its owner is cancelled."""
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {}

        async def recover(generation: int) -> bool:
            """Join the in-progress attempt."""
            waiter_started.set()
            return await _write_miss_refresh(coordinator, generation)

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            first = asyncio.create_task(coordinator.async_refresh())
            try:
                await asyncio.wait_for(started.wait(), 2)
                generation = getattr(coordinator, "write_miss_generation", 0)
                waiter = asyncio.create_task(recover(generation))
                await asyncio.wait_for(waiter_started.wait(), 2)
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                release.set()
                assert await asyncio.wait_for(waiter, 2) is False
                assert calls == 1
            finally:
                release.set()
                await coordinator.async_shutdown()

    @pytest.mark.parametrize("first_fails", [False, True])
    async def test_superseding_attempt_never_misrepresents_joined_outcome(
        self, hass: HomeAssistant, first_fails: bool
    ) -> None:
        """A later update cannot replace the joined failure or hide a later failure."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        started = asyncio.Event()
        later_started = asyncio.Event()
        waiter_started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Produce opposite outcomes for the joined and later refresh."""
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
                if first_fails:
                    raise UpdateFailed("first failed")
                return {}
            if not first_fails:
                raise UpdateFailed("later failed")
            return {}

        async def later_refresh() -> None:
            """Queue a later update before the action requests recovery."""
            later_started.set()
            await coordinator.async_refresh()

        async def recover(generation: int) -> bool:
            """Wait behind both actual coordinator updates."""
            waiter_started.set()
            return await _write_miss_refresh(coordinator, generation)

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            first = asyncio.create_task(coordinator.async_refresh())
            try:
                await asyncio.wait_for(started.wait(), 2)
                generation = getattr(coordinator, "write_miss_generation", 0)
                later = asyncio.create_task(later_refresh())
                await asyncio.wait_for(later_started.wait(), 2)
                waiter = asyncio.create_task(recover(generation))
                await asyncio.wait_for(waiter_started.wait(), 2)
                release.set()
                assert await asyncio.wait_for(waiter, 2) is False
                await asyncio.wait_for(asyncio.gather(first, later), 2)
                assert calls == 2
            finally:
                release.set()
                await coordinator.async_shutdown()

    async def test_completed_before_miss_does_not_authorize(
        self, hass: HomeAssistant
    ) -> None:
        """An earlier successful update cannot stand in for a fresh attempt."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        with patch.object(coordinator, "_async_update_data", return_value={}) as fetch:
            try:
                await coordinator.async_refresh()
                generation = getattr(coordinator, "write_miss_generation", 0)
                assert await _write_miss_refresh(coordinator, generation) is True
                assert fetch.await_count == 2
                assert getattr(coordinator, "write_miss_generation", 0) > generation
            finally:
                await coordinator.async_shutdown()

    async def test_changed_client_cannot_authorize_refresh(
        self, hass: HomeAssistant
    ) -> None:
        """A fetch started by a replaced client cannot authorize recovery."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Replace the client while the update is running."""
            coordinator.api_client = AsyncMock()
            return {}

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            try:
                generation = getattr(coordinator, "write_miss_generation", 0)
                assert await _write_miss_refresh(coordinator, generation) is False
            finally:
                await coordinator.async_shutdown()

    @pytest.mark.parametrize(
        ("key", "changed"),
        [
            (CONF_RESERVATIONS_API, RESERVATIONS_API_LEGACY),
            (CONF_PAST_DAYS, 77),
            (CONF_FUTURE_DAYS, 88),
            (CONF_SELECTED_LISTINGS, ["another-listing"]),
            (CONF_SCAN_INTERVAL, 67),
        ],
    )
    async def test_inflight_options_change_and_revert_refuses(
        self, hass: HomeAssistant, key: str, changed: object
    ) -> None:
        """A replaced options object invalidates the in-flight attempt."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        started = asyncio.Event()
        waiter_started = asyncio.Event()
        release = asyncio.Event()

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Pause the update while options change and revert."""
            started.set()
            await release.wait()
            return {}

        async def recover(generation: int) -> bool:
            """Join the in-progress attempt."""
            waiter_started.set()
            return await _write_miss_refresh(coordinator, generation)

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            first = asyncio.create_task(coordinator.async_refresh())
            try:
                await asyncio.wait_for(started.wait(), 2)
                generation = getattr(coordinator, "write_miss_generation", 0)
                waiter = asyncio.create_task(recover(generation))
                await asyncio.wait_for(waiter_started.wait(), 2)
                options = dict(entry.options)
                hass.config_entries.async_update_entry(
                    entry, options={**options, key: changed}
                )
                hass.config_entries.async_update_entry(entry, options=options)
                release.set()
                assert await asyncio.wait_for(waiter, 2) is False
                await asyncio.wait_for(first, 2)
            finally:
                release.set()
                await coordinator.async_shutdown()

    async def test_cancelled_waiter_does_not_cancel_shared_attempt(
        self, hass: HomeAssistant
    ) -> None:
        """Cancelling one waiter leaves the shared fetch for the other."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        started = asyncio.Event()
        second_started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Pause the shared coordinator work."""
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {}

        async def recover(generation: int) -> bool:
            """Register the second waiter."""
            second_started.set()
            return await _write_miss_refresh(coordinator, generation)

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            generation = getattr(coordinator, "write_miss_generation", 0)
            first = asyncio.create_task(_write_miss_refresh(coordinator, generation))
            try:
                await asyncio.wait_for(started.wait(), 2)
                second = asyncio.create_task(recover(generation))
                await asyncio.wait_for(second_started.wait(), 2)
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                release.set()
                assert await asyncio.wait_for(second, 2) is True
                assert calls == 1
            finally:
                release.set()
                await coordinator.async_shutdown()

    @pytest.mark.parametrize("error_type", [GuestyResponseError, RuntimeError])
    async def test_recovery_failure_does_not_log_error_contents(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        error_type: type[Exception],
    ) -> None:
        """A recovery fetch cannot log untrusted error contents."""
        secret = "sample-sensitive-recovery-error"
        entry = _make_entry()
        entry.add_to_hass(hass)
        client = AsyncMock()
        client.get_reservations.side_effect = error_type(secret)
        coordinator = ReservationsCoordinator(hass, entry, client, AsyncMock())
        generation = getattr(coordinator, "write_miss_generation", 0)
        try:
            with caplog.at_level(logging.DEBUG):
                assert await _write_miss_refresh(coordinator, generation) is False
            assert secret not in caplog.text
        finally:
            await coordinator.async_shutdown()

    async def test_evicted_attempt_outcome_fails_closed(
        self, hass: HomeAssistant
    ) -> None:
        """An unavailable first completion cannot be replaced with a later one."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        generation = getattr(coordinator, "write_miss_generation", 0)
        with patch.object(coordinator, "_async_update_data", return_value={}) as fetch:
            try:
                for _ in range(257):
                    await coordinator.async_refresh()
                assert await _write_miss_refresh(coordinator, generation) is False
                assert fetch.await_count == 257
            finally:
                await coordinator.async_shutdown()

    async def test_token_data_update_does_not_invalidate_options(
        self, hass: HomeAssistant
    ) -> None:
        """Token-only entry-data changes do not replace the options witness."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Update token storage while a normal refresh is running."""
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "cached_token": {"access_token": "test"}}
            )
            return {}

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            try:
                generation = getattr(coordinator, "write_miss_generation", 0)
                assert await _write_miss_refresh(coordinator, generation) is True
            finally:
                await coordinator.async_shutdown()

    async def test_mutated_selection_snapshot_refuses(
        self, hass: HomeAssistant
    ) -> None:
        """Selection mutation invalidates even the same options object."""
        selection = ["listing-1"]
        entry = _make_entry(options={CONF_SELECTED_LISTINGS: selection})
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Mutate selection while the refresh is running."""
            selection.append("listing-2")
            return {}

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            try:
                generation = getattr(coordinator, "write_miss_generation", 0)
                assert await _write_miss_refresh(coordinator, generation) is False
            finally:
                await coordinator.async_shutdown()

    async def test_failed_fetch_does_not_authorize_retained_data(
        self, hass: HomeAssistant
    ) -> None:
        """A joined failure is not rescued by old data or a second success."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = ReservationsCoordinator(hass, entry, AsyncMock(), AsyncMock())
        started = asyncio.Event()
        waiter_started = asyncio.Event()
        release = asyncio.Event()
        coordinator.data = {"old": []}
        calls = 0

        async def fetch() -> dict[str, list[GuestyReservation]]:
            """Fail the first update, then succeed if called again."""
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
                raise UpdateFailed("failed")
            return {}

        async def recover(generation: int) -> bool:
            """Join the failing fetch."""
            waiter_started.set()
            return await _write_miss_refresh(coordinator, generation)

        with patch.object(coordinator, "_async_update_data", side_effect=fetch):
            first = asyncio.create_task(coordinator.async_refresh())
            try:
                await asyncio.wait_for(started.wait(), 2)
                generation = getattr(coordinator, "write_miss_generation", 0)
                waiter = asyncio.create_task(recover(generation))
                await asyncio.wait_for(waiter_started.wait(), 2)
                release.set()
                assert await asyncio.wait_for(waiter, 2) is False
                await asyncio.wait_for(first, 2)
                assert calls == 1
                assert coordinator.data == {"old": []}
                assert not coordinator.last_update_success
            finally:
                release.set()
                await coordinator.async_shutdown()


class TestListingsCoordinator:
    """Tests for ListingsCoordinator._async_update_data."""

    async def test_update_data_returns_dict_keyed_by_id(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """_async_update_data returns dict keyed by listing.id."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(return_value=[sample_listing])

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        data = await coordinator._async_update_data()
        assert isinstance(data, dict)
        assert sample_listing.id in data
        assert data[sample_listing.id] is sample_listing
        api_client.get_listings.assert_awaited_once()

    async def test_update_interval_from_options(
        self,
        hass: HomeAssistant,
    ) -> None:
        """update_interval matches scan_interval from entry.options."""
        entry = _make_entry(options={CONF_SCAN_INTERVAL: 10})
        entry.add_to_hass(hass)
        api_client = AsyncMock()

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        assert coordinator.update_interval == timedelta(minutes=10)

    async def test_update_interval_default(
        self,
        hass: HomeAssistant,
    ) -> None:
        """update_interval uses DEFAULT_SCAN_INTERVAL when not set."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        assert coordinator.update_interval == timedelta(
            minutes=DEFAULT_SCAN_INTERVAL,
        )

    async def test_update_raises_update_failed_on_connection_error(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data raises UpdateFailed on GuestyConnectionError."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            side_effect=GuestyConnectionError("network down"),
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_update_raises_update_failed_on_auth_error(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data raises UpdateFailed on GuestyAuthError."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            side_effect=GuestyAuthError("auth failed"),
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_update_raises_update_failed_on_response_error(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data raises UpdateFailed on GuestyResponseError."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            side_effect=GuestyResponseError("malformed"),
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_empty_listing_list_returns_empty_dict(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data returns empty dict for no listings."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(return_value=[])

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        data = await coordinator._async_update_data()
        assert data == {}


class TestListingsCoordinatorFiltering:
    """Tests for ListingsCoordinator selected-listings filtering."""

    @staticmethod
    def _models_from_dicts(
        dicts: list[dict[str, object]],
    ) -> list[GuestyListing]:
        """Convert multi-listing API dicts to GuestyListing models.

        Args:
            dicts: Raw API listing dictionaries.

        Returns:
            List of parsed GuestyListing instances.
        """
        models: list[GuestyListing] = []
        for d in dicts:
            model = GuestyListing.from_api_dict(d)
            assert model is not None
            models.append(model)
        return models

    async def test_returns_only_selected_listings(
        self,
        hass: HomeAssistant,
        multi_listing_dicts: list[dict[str, object]],
    ) -> None:
        """Coordinator returns only selected listings (T005).

        When CONF_SELECTED_LISTINGS is set in options, only listings
        whose IDs appear in that list are included in coordinator
        data.
        """
        models = self._models_from_dicts(multi_listing_dicts)
        selected = ["lst_miami_beach", "lst_tampa_bay"]

        entry = _make_entry(
            options={CONF_SELECTED_LISTINGS: selected},
        )
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(return_value=models)

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        data = await coordinator._async_update_data()

        assert set(data.keys()) == {"lst_miami_beach", "lst_tampa_bay"}
        assert len(data) == 2

    async def test_retains_unselected_exact_room_for_timing_only(
        self,
        hass: HomeAssistant,
    ) -> None:
        """The fetched lookup includes unselected rooms without selecting them."""
        selected = GuestyListing.from_api_dict(
            make_listing_dict(_id="selected-room", timezone="UTC"),
        )
        child = GuestyListing.from_api_dict(
            make_listing_dict(
                _id="unselected-child",
                timezone="America/New_York",
                defaultCheckInTime="16:00",
                defaultCheckOutTime="11:00",
            ),
        )
        assert selected is not None
        assert child is not None
        entry = _make_entry(options={CONF_SELECTED_LISTINGS: [selected.id]})
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(return_value=[selected, child])
        coordinator = ListingsCoordinator(hass, entry, api_client)

        data = await coordinator._async_update_data()

        assert set(data) == {selected.id}
        assert set(coordinator.timing_listings) == {
            selected.id,
            child.id,
        }
        assert coordinator.timing_listings[child.id] is child
        api_client.get_listings.assert_awaited_once()

    async def test_returns_all_when_selected_absent(
        self,
        hass: HomeAssistant,
        multi_listing_dicts: list[dict[str, object]],
    ) -> None:
        """Coordinator returns all listings when option absent (T006).

        When CONF_SELECTED_LISTINGS is not present in entry options
        the coordinator must return every listing from the API
        (backward-compatible default).
        """
        models = self._models_from_dicts(multi_listing_dicts)

        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(return_value=models)

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        data = await coordinator._async_update_data()

        expected_ids = {m.id for m in models}
        assert set(data.keys()) == expected_ids
        assert len(data) == 5

    async def test_ignores_nonexistent_selected_ids(
        self,
        hass: HomeAssistant,
        multi_listing_dicts: list[dict[str, object]],
    ) -> None:
        """Coordinator silently ignores unknown selected IDs (T007).

        IDs in CONF_SELECTED_LISTINGS that do not appear in the API
        response are silently dropped — no error is raised.
        """
        models = self._models_from_dicts(multi_listing_dicts)
        selected = ["lst_miami_beach", "nonexistent_id"]

        entry = _make_entry(
            options={CONF_SELECTED_LISTINGS: selected},
        )
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(return_value=models)

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        data = await coordinator._async_update_data()

        assert set(data.keys()) == {"lst_miami_beach"}
        assert len(data) == 1

    async def test_empty_result_all_selected_missing(
        self,
        hass: HomeAssistant,
        multi_listing_dicts: list[dict[str, object]],
    ) -> None:
        """Coordinator returns empty dict when all IDs missing (T008).

        When every ID in CONF_SELECTED_LISTINGS is absent from the
        API response, coordinator data is an empty dict with no error.
        """
        models = self._models_from_dicts(multi_listing_dicts)
        selected = ["nonexistent1", "nonexistent2"]

        entry = _make_entry(
            options={CONF_SELECTED_LISTINGS: selected},
        )
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(return_value=models)

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        data = await coordinator._async_update_data()

        assert data == {}

    async def test_filter_does_not_trigger_disappeared(
        self,
        hass: HomeAssistant,
        multi_listing_dicts: list[dict[str, object]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Filtering does not mark unselected listings disappeared.

        Listings still present in the API but excluded by the
        selected-listings filter must not appear in
        ``disappeared_listing_ids`` or produce warnings.
        """
        models = self._models_from_dicts(multi_listing_dicts)
        selected = ["lst_miami_beach", "lst_tampa_bay"]

        entry = _make_entry(
            options={CONF_SELECTED_LISTINGS: selected},
        )
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(return_value=models)

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        # First call sets _previous_listing_ids
        await coordinator._async_update_data()

        # Second call should not mark unselected as disappeared
        with caplog.at_level(logging.WARNING):
            data = await coordinator._async_update_data()

        assert set(data.keys()) == set(selected)
        assert coordinator.disappeared_listing_ids == set()
        assert not [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING and "disappeared" in r.getMessage().lower()
        ]


class TestDisappearedListings:
    """Tests for disappeared listing tracking (T028)."""

    async def test_disappeared_listing_ids_initially_empty(
        self,
        hass: HomeAssistant,
    ) -> None:
        """disappeared_listing_ids is empty on init."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        assert coordinator.disappeared_listing_ids == set()

    async def test_disappeared_listing_detected(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """Listing absent from current fetch is marked disappeared."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing],
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        # First fetch — establishes baseline
        await coordinator._async_update_data()

        # Second fetch — listing disappears
        api_client.get_listings = AsyncMock(return_value=[])
        await coordinator._async_update_data()

        assert sample_listing.id in coordinator.disappeared_listing_ids

    async def test_disappeared_listing_cleared_on_reappear(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """Disappeared listing ID cleared when listing reappears."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing],
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        # First fetch
        await coordinator._async_update_data()

        # Listing disappears
        api_client.get_listings = AsyncMock(return_value=[])
        await coordinator._async_update_data()
        assert sample_listing.id in coordinator.disappeared_listing_ids

        # Listing reappears
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing],
        )
        await coordinator._async_update_data()
        assert sample_listing.id not in coordinator.disappeared_listing_ids

    async def test_disappeared_listing_warning_logged(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Warning logged for each disappeared listing ID."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing],
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        # First fetch
        await coordinator._async_update_data()

        # Listing disappears
        api_client.get_listings = AsyncMock(return_value=[])
        caplog.clear()
        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty.coordinator",
        ):
            await coordinator._async_update_data()

        matching = [
            r
            for r in caplog.records
            if r.name == "custom_components.guesty.coordinator"
            and r.levelno == logging.WARNING
            and sample_listing.id in r.getMessage()
        ]
        assert len(matching) == 1

    async def test_last_known_good_data_retained_on_error(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """Coordinator retains last-known-good data after error."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing],
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        # Successful first refresh through the public coordinator flow
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True
        assert coordinator.data == {sample_listing.id: sample_listing}

        # Now API fails during a coordinator refresh
        api_client.get_listings = AsyncMock(
            side_effect=GuestyConnectionError("network down"),
        )
        await coordinator.async_refresh()

        # DataUpdateCoordinator preserves last-known-good data
        assert coordinator.last_update_success is False
        assert coordinator.data == {sample_listing.id: sample_listing}

    async def test_recovery_updates_data_after_error(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """Data updated on recovery after API error."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing],
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        # First successful refresh
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True

        # API error during refresh
        api_client.get_listings = AsyncMock(
            side_effect=GuestyConnectionError("network down"),
        )
        await coordinator.async_refresh()
        assert coordinator.last_update_success is False

        # Recovery with new listing
        new_listing = GuestyListing(
            id="listing-002",
            title="Mountain Cabin",
            nickname="cabin",
            status="active",
            address=None,
            property_type="house",
            room_type="entire_home",
            listing_type="SINGLE",
            bedrooms=3,
            bathrooms=2.0,
            accommodates=6,
            timezone="America/Denver",
            check_in_time="16:00",
            check_out_time="10:00",
            tags=(),
            custom_fields=MappingProxyType({}),
        )
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing, new_listing],
        )
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True
        assert coordinator.data is not None
        assert new_listing.id in coordinator.data
        assert sample_listing.id in coordinator.data

    async def test_disappeared_not_set_on_first_fetch(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """No disappeared IDs on first successful fetch."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing],
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        await coordinator._async_update_data()
        assert coordinator.disappeared_listing_ids == set()

    async def test_disappeared_ids_preserved_on_api_error(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """disappeared_listing_ids unchanged after UpdateFailed."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_listings = AsyncMock(
            return_value=[sample_listing],
        )

        coordinator = ListingsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
        )

        # First fetch
        await coordinator._async_update_data()

        # Listing disappears
        api_client.get_listings = AsyncMock(return_value=[])
        await coordinator._async_update_data()
        assert sample_listing.id in coordinator.disappeared_listing_ids

        # API error — disappeared set should be unchanged
        api_client.get_listings = AsyncMock(
            side_effect=GuestyResponseError("bad response"),
        )
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

        assert sample_listing.id in coordinator.disappeared_listing_ids


class TestReservationsCoordinator:
    """Tests for ReservationsCoordinator._async_update_data."""

    async def test_update_data_returns_dict_keyed_by_listing_id(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        sample_reservation: GuestyReservation,
    ) -> None:
        """_async_update_data returns dict keyed by listing_id."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([sample_reservation]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {sample_listing.id: sample_listing}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        data = await coordinator._async_update_data()
        assert isinstance(data, dict)
        assert sample_listing.id in data
        assert data[sample_listing.id] == [sample_reservation]
        api_client.get_reservations.assert_awaited_once()

    async def test_groups_reservations_by_listing_id(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """Reservations are grouped by listing_id."""

        entry = _make_entry()
        entry.add_to_hass(hass)

        res_a = GuestyReservation(
            id="res-a",
            listing_id="listing-001",
            status="confirmed",
            check_in=_rel(0, 15),
            check_out=_rel(4, 11),
        )
        listing_b = GuestyListing(
            id="listing-002",
            title="Mountain Cabin",
            nickname="cabin",
            status="active",
            address=None,
            property_type="house",
            room_type="entire_home",
            listing_type="SINGLE",
            bedrooms=3,
            bathrooms=2.0,
            accommodates=6,
            timezone="America/Denver",
            check_in_time="16:00",
            check_out_time="10:00",
            tags=(),
            custom_fields=MappingProxyType({}),
        )
        res_b = GuestyReservation(
            id="res-b",
            listing_id="listing-002",
            status="checked_in",
            check_in=_rel(1, 15),
            check_out=_rel(5, 11),
        )

        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([res_a, res_b]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {
            sample_listing.id: sample_listing,
            listing_b.id: listing_b,
        }

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        data = await coordinator._async_update_data()
        assert "listing-001" in data
        assert "listing-002" in data
        assert len(data["listing-001"]) == 1
        assert len(data["listing-002"]) == 1

    async def test_filters_unknown_listing_ids(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Reservations for unknown listings are filtered out."""

        entry = _make_entry()
        entry.add_to_hass(hass)

        known_res = GuestyReservation(
            id="res-known",
            listing_id="listing-001",
            status="confirmed",
            check_in=_rel(0, 15),
            check_out=_rel(4, 11),
        )
        unknown_res = GuestyReservation(
            id="res-unknown",
            listing_id="unknown-listing",
            status="confirmed",
            check_in=_rel(0, 15),
            check_out=_rel(4, 11),
        )

        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([known_res, unknown_res]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {sample_listing.id: sample_listing}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty.coordinator",
        ):
            data = await coordinator._async_update_data()

        assert "listing-001" in data
        assert "unknown-listing" not in data
        matching = [
            r
            for r in caplog.records
            if r.name == "custom_components.guesty.coordinator"
            and r.levelno == logging.WARNING
            and "unknown-listing" in r.getMessage()
        ]
        assert len(matching) == 1

    async def test_single_segment_fallback_unknown_listing_is_not_inferred(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Fallback dates do not attribute an unknown segment to a known listing.

        Updated for feature 013 (research R4 decision 8): a stay
        without a verified zone is published only when its segment
        dates conclusively overlap the window, and the fixture's 2025
        segment defaults would be trimmed before attribution is ever
        attempted. The segment's own localized dates are therefore
        removed and in-window top-level ``checkInDateLocalized`` /
        ``checkOutDateLocalized`` supplied, so the dates still reach
        the segment through the feature 010 single-segment fill that
        this test exercises.

        Args:
            hass: The Home Assistant test instance.
            sample_listing: The only tracked listing.
            caplog: Log capture fixture.
        """
        check_in = _rel(1, 15)
        check_out = _rel(4, 11)
        parsed = GuestyReservation.from_v3_api_dict(
            make_v3_reservation(
                "res-fallback-unknown",
                segments=[
                    make_v3_segment(
                        listingId="unknown-listing",
                        checkIn=None,
                        checkOut=None,
                        checkInDateLocalized=None,
                        checkOutDateLocalized=None,
                    ),
                ],
                checkIn=check_in.isoformat(),
                checkOut=check_out.isoformat(),
                checkInDateLocalized=check_in.date().isoformat(),
                checkOutDateLocalized=check_out.date().isoformat(),
                listingId=sample_listing.id,
            ),
        )
        assert parsed is not None
        assert parsed.listing_id == "unknown-listing"
        assert [
            (segment.check_in_local, segment.check_out_local) for segment in parsed.stay
        ] == [(check_in.date().isoformat(), check_out.date().isoformat())]

        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([parsed]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {sample_listing.id: sample_listing}
        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty.coordinator",
        ):
            result = await coordinator._async_update_data()

        assert result == {}
        assert "unknown-listing" in caplog.text

    async def test_v3_resolves_from_exact_listing_local_schedule(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """V3 endpoints use exact-room localized settings, not raw suffixes."""
        listing = replace(
            sample_listing,
            timezone="America/New_York",
            timezone_explicit=True,
            check_in_time="16:00",
            check_out_time="11:00",
        )
        local_check_in = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
        local_check_out = (datetime.now(UTC).date() + timedelta(days=4)).isoformat()
        parsed = GuestyReservation.from_v3_api_dict(
            make_v3_reservation(
                guest_id=None,
                segments=[
                    make_v3_segment(
                        checkIn="2026-01-01T00:00:00Z",
                        checkOut="2026-01-02T00:00:00Z",
                        checkInDateLocalized=local_check_in,
                        checkOutDateLocalized=local_check_out,
                    ),
                ],
            ),
        )
        assert parsed is not None
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([parsed]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {listing.id: listing}
        listings_coordinator.timing_listings = {listing.id: listing}
        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        result = await coordinator._async_update_data()

        reservation = result[listing.id][0]
        zone = ZoneInfo("America/New_York")
        expected_check_in = (
            datetime.fromisoformat(
                f"{local_check_in}T16:00:00",
            )
            .replace(tzinfo=zone)
            .astimezone(UTC)
        )
        expected_check_out = (
            datetime.fromisoformat(
                f"{local_check_out}T11:00:00",
            )
            .replace(tzinfo=zone)
            .astimezone(UTC)
        )
        assert reservation.check_in == expected_check_in
        assert reservation.check_out == expected_check_out
        api_client.get_reservations.assert_awaited_once()

    async def test_moved_stay_uses_each_rooms_distinct_schedule(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A different-zone handoff keeps the destination room's defaults."""
        origin = GuestyListing.from_api_dict(
            make_listing_dict(
                _id="room-origin",
                timezone="UTC",
                defaultCheckInTime="16:00",
                defaultCheckOutTime="11:00",
            ),
        )
        destination = GuestyListing.from_api_dict(
            make_listing_dict(
                _id="room-destination",
                timezone="America/Los_Angeles",
                defaultCheckInTime="15:00",
                defaultCheckOutTime="10:00",
            ),
        )
        assert origin is not None
        assert destination is not None
        today = datetime.now(UTC).date()
        origin_date = (today + timedelta(days=1)).isoformat()
        handoff_date = (today + timedelta(days=2)).isoformat()
        final_date = (today + timedelta(days=4)).isoformat()
        reservation = GuestyReservation.from_v3_api_dict(
            make_v3_reservation(
                "res-two-room-zones",
                guest_id=None,
                segments=[
                    make_v3_segment(
                        listingId=origin.id,
                        checkInDateLocalized=origin_date,
                        checkOutDateLocalized=handoff_date,
                    ),
                    make_v3_segment(
                        listingId=destination.id,
                        checkInDateLocalized=handoff_date,
                        checkOutDateLocalized=final_date,
                    ),
                ],
            ),
        )
        assert reservation is not None
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([reservation]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {
            origin.id: origin,
            destination.id: destination,
        }
        listings_coordinator.timing_listings = dict(
            listings_coordinator.data,
        )
        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        data = await coordinator._async_update_data()

        origin_projection = data[origin.id][0]
        destination_projection = data[destination.id][0]
        expected_origin_checkout = datetime.fromisoformat(
            f"{handoff_date}T11:00:00+00:00",
        )
        expected_destination_checkin = (
            datetime.fromisoformat(
                f"{handoff_date}T15:00:00",
            )
            .replace(
                tzinfo=ZoneInfo("America/Los_Angeles"),
            )
            .astimezone(UTC)
        )
        assert origin_projection.check_out == expected_origin_checkout
        assert destination_projection.check_in == expected_destination_checkin
        assert destination_projection.check_in != expected_origin_checkout

    async def test_missing_child_schedule_never_uses_parent_defaults(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Parent attribution does not authorize parent schedule substitution."""
        parent = GuestyListing.from_api_dict(
            make_listing_dict(
                _id="parent-room",
                timezone="UTC",
                defaultCheckInTime="16:00",
                defaultCheckOutTime="11:00",
            ),
        )
        assert parent is not None
        check_in_date = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
        check_out_date = (datetime.now(UTC).date() + timedelta(days=3)).isoformat()
        reservation = GuestyReservation.from_v3_api_dict(
            make_v3_reservation(
                "res-child-without-settings",
                guest_id=None,
                segments=[
                    make_v3_segment(
                        listingId="child-room",
                        parentListingId=parent.id,
                        checkInDateLocalized=check_in_date,
                        checkOutDateLocalized=check_out_date,
                    ),
                ],
            ),
        )
        assert reservation is not None
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([reservation]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {parent.id: parent}
        listings_coordinator.timing_listings = {parent.id: parent}
        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        data = await coordinator._async_update_data()

        projection = data[parent.id][0]
        assert projection.listing_id == parent.id
        assert projection.check_in is None
        assert projection.check_out is None
        assert projection.check_in_local == check_in_date
        assert projection.check_out_local == check_out_date
        assert projection.status == "unknown"

    async def test_unknown_v3_keeps_local_dates_and_source_status(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """Missing timezone provenance retains the bounded result as unknown."""
        check_in_date = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
        check_out_date = (datetime.now(UTC).date() + timedelta(days=4)).isoformat()
        parsed = GuestyReservation.from_v3_api_dict(
            make_v3_reservation(
                guest_id=None,
                segments=[
                    make_v3_segment(
                        checkInDateLocalized=check_in_date,
                        checkOutDateLocalized=check_out_date,
                    ),
                ],
            ),
        )
        assert parsed is not None
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([parsed]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {sample_listing.id: sample_listing}
        listings_coordinator.timing_listings = {
            sample_listing.id: sample_listing,
        }
        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        result = await coordinator._async_update_data()

        projected = result[sample_listing.id][0]
        assert projected.check_in is None
        assert projected.check_out is None
        assert projected.check_in_local == check_in_date
        assert projected.check_out_local == check_out_date
        assert projected.status == "unknown"
        assert projected.reservation_status == "confirmed"

    async def test_timing_certainty_survives_refresh_and_reload(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Known→partial-unknown→known never reuses stale instants."""
        listing = GuestyListing.from_api_dict(
            make_listing_dict(
                _id="listing-001",
                timezone="UTC",
                defaultCheckInTime="16:00",
                defaultCheckOutTime="11:00",
            ),
        )
        assert listing is not None
        today = datetime.now(UTC).date()
        check_in_date = (today + timedelta(days=1)).isoformat()
        check_out_date = (today + timedelta(days=4)).isoformat()

        def reservation(*, checkout_date: str | None) -> GuestyReservation:
            """Build one source observation with current date evidence."""
            segment = GuestyStaySegment(
                listing_id=listing.id,
                check_in=None,
                check_out=None,
                check_in_local=check_in_date,
                check_out_local=checkout_date,
                raw_position=0,
            )
            return GuestyReservation(
                id="res-timing-reload",
                listing_id=listing.id,
                status="confirmed",
                check_in=None,
                check_out=None,
                confirmation_code="CONF-TIMING",
                check_in_local=check_in_date,
                check_out_local=checkout_date,
                stay=(segment,),
                is_v3=True,
                raw_stay_count=1,
            )

        entry = _make_entry(
            entry_id="entry-timing-reload",
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3},
        )
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            side_effect=[
                make_fetch_result([reservation(checkout_date=check_out_date)]),
                make_fetch_result([reservation(checkout_date=None)]),
                make_fetch_result([reservation(checkout_date=check_out_date)]),
            ],
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {listing.id: listing}
        listings_coordinator.timing_listings = {listing.id: listing}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )
        await coordinator.async_refresh()
        first = coordinator.data[listing.id][0]
        assert first.check_in is not None
        assert first.check_out is not None
        assert first.status == "confirmed"
        assert coordinator.identity.baseline is not None
        assert (
            coordinator.identity.baseline.candidates["res-timing-reload"].timing_status
            == "known"
        )
        initial_write_refusal = coordinator.identity.write_refusal(
            "res-timing-reload",
        )

        await coordinator.async_refresh()
        partial = coordinator.data[listing.id][0]
        assert partial.check_in is not None
        assert partial.check_out is None
        assert partial.check_in_local == check_in_date
        assert partial.check_out_local is None
        assert partial.status == "unknown"
        assert partial.reservation_status == "confirmed"
        assert coordinator.identity.baseline is not None
        assert (
            coordinator.identity.baseline.candidates["res-timing-reload"].timing_status
            == "unknown"
        )
        assert coordinator.identity.baseline.codes == {
            "CONF-TIMING": "res-timing-reload",
        }
        assert (
            coordinator.identity.write_refusal("res-timing-reload")
            == initial_write_refusal
        )

        reloaded = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )
        await reloaded.async_refresh()
        restored = reloaded.data[listing.id][0]
        assert restored.check_in is not None
        assert restored.check_out is not None
        assert restored.status == "confirmed"
        assert reloaded.identity.baseline is not None
        assert (
            reloaded.identity.baseline.candidates["res-timing-reload"].timing_status
            == "known"
        )
        assert reloaded.identity.baseline.codes == {
            "CONF-TIMING": "res-timing-reload",
        }
        assert (
            reloaded.identity.write_refusal("res-timing-reload")
            == initial_write_refusal
        )
        assert api_client.get_reservations.await_count == 3
        assert api_client.get_reservations.await_args_list[2].kwargs["candidates"] == {}

    async def test_adjacent_same_zone_handoff_uses_prior_exact_checkout(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Only an adjacent same-local-date same-zone move shares checkout."""
        zone = ZoneInfo("America/New_York")
        local_today = datetime.now(zone).date()
        first_date = (local_today + timedelta(days=1)).isoformat()
        handoff_date = (local_today + timedelta(days=2)).isoformat()
        final_date = (local_today + timedelta(days=4)).isoformat()
        rooms = {
            listing_id: GuestyListing.from_api_dict(
                make_listing_dict(
                    _id=listing_id,
                    timezone="America/New_York",
                    defaultCheckInTime="16:00",
                    defaultCheckOutTime="11:00",
                ),
            )
            for listing_id in ("room-a", "room-b")
        }
        assert all(room is not None for room in rooms.values())
        reservation = GuestyReservation.from_v3_api_dict(
            make_v3_reservation(
                guest_id=None,
                segments=[
                    make_v3_segment(
                        listingId="room-a",
                        checkInDateLocalized=first_date,
                        checkOutDateLocalized=handoff_date,
                    ),
                    make_v3_segment(
                        listingId="room-b",
                        checkInDateLocalized=handoff_date,
                        checkOutDateLocalized=final_date,
                    ),
                ],
            ),
        )
        assert reservation is not None
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([reservation]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = rooms
        listings_coordinator.timing_listings = rooms
        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        result = await coordinator._async_update_data()

        prior_checkout = (
            datetime.fromisoformat(
                f"{handoff_date}T11:00:00",
            )
            .replace(tzinfo=zone)
            .astimezone(UTC)
        )
        destination = next(
            item for item in result["room-b"] if item.id == reservation.id
        )
        assert destination.check_in == prior_checkout

    @pytest.mark.parametrize(
        "blocked_reason",
        [
            "different-date",
            "different-zone",
            "implicit-zone",
            "missing-settings",
            "invalid-settings",
            "unknown-prior-checkout",
            "nonadjacent-raw-position",
            "destination-checkout-not-later",
        ],
    )
    def test_nonqualifying_handoffs_keep_destination_schedule(
        self,
        blocked_reason: str,
    ) -> None:
        """Every failed handoff predicate leaves the destination unchanged."""
        boundary = datetime(2026, 1, 2, 11, tzinfo=UTC)
        destination_date = "2026-01-02"
        destination_checkout = datetime(2026, 1, 4, 11, tzinfo=UTC)
        destination_zone = "UTC"
        raw_position = 1
        prior_checkout: datetime | None = boundary
        explicit_destination_zone = True
        destination_check_in_time: str | None = "16:00"
        destination_check_out_time: str | None = "11:00"

        if blocked_reason == "different-date":
            destination_date = "2026-01-03"
        elif blocked_reason == "different-zone":
            destination_zone = "America/New_York"
            destination_checkout = datetime(
                2026,
                1,
                4,
                16,
                tzinfo=UTC,
            )
        elif blocked_reason == "implicit-zone":
            explicit_destination_zone = False
        elif blocked_reason == "missing-settings":
            destination_check_out_time = None
        elif blocked_reason == "invalid-settings":
            destination_check_in_time = "25:00"
        elif blocked_reason == "unknown-prior-checkout":
            prior_checkout = None
        elif blocked_reason == "nonadjacent-raw-position":
            raw_position = 2
        elif blocked_reason == "destination-checkout-not-later":
            destination_checkout = boundary

        prior = GuestyStaySegment(
            listing_id="room-a",
            check_in=datetime(2026, 1, 1, 16, tzinfo=UTC),
            check_out=prior_checkout,
            check_in_local="2026-01-01",
            check_out_local="2026-01-02",
            raw_position=0,
        )
        destination_check_in = (
            datetime.fromisoformat(f"{destination_date}T16:00:00")
            .replace(tzinfo=ZoneInfo(destination_zone))
            .astimezone(UTC)
        )
        destination = GuestyStaySegment(
            listing_id="room-b",
            check_in=destination_check_in,
            check_out=destination_checkout,
            check_in_local=destination_date,
            check_out_local="2026-01-04",
            raw_position=raw_position,
        )

        prior_listing = GuestyListing.from_api_dict(
            make_listing_dict(
                _id="room-a",
                timezone="UTC",
                defaultCheckInTime="16:00",
                defaultCheckOutTime="11:00",
            ),
        )
        destination_listing_data = make_listing_dict(
            _id="room-b",
            timezone=destination_zone if explicit_destination_zone else "",
            defaultCheckInTime=destination_check_in_time,
            defaultCheckOutTime=destination_check_out_time,
        )
        destination_listing = GuestyListing.from_api_dict(
            destination_listing_data,
        )
        assert prior_listing is not None
        assert destination_listing is not None
        zones: dict[str, ZoneInfo | None] = {
            "UTC": ZoneInfo("UTC"),
            "America/New_York": ZoneInfo("America/New_York"),
        }

        adjusted = _apply_same_date_handoffs(
            (prior, destination),
            {"room-a": prior_listing, "room-b": destination_listing},
            zones,
        )

        assert adjusted[1].check_in == destination_check_in
        assert adjusted[1].check_out == destination_checkout

    async def test_sorts_reservations_by_check_in(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """Reservations per listing are sorted by check_in date."""

        entry = _make_entry()
        entry.add_to_hass(hass)

        res_late = GuestyReservation(
            id="res-late",
            listing_id="listing-001",
            status="confirmed",
            check_in=_rel(31, 15),
            check_out=_rel(35, 11),
        )
        res_early = GuestyReservation(
            id="res-early",
            listing_id="listing-001",
            status="confirmed",
            check_in=_rel(0, 15),
            check_out=_rel(4, 11),
        )

        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([res_late, res_early]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {sample_listing.id: sample_listing}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        data = await coordinator._async_update_data()
        listing_res = data["listing-001"]
        assert listing_res[0].id == "res-early"
        assert listing_res[1].id == "res-late"

    async def test_update_interval_from_options(
        self,
        hass: HomeAssistant,
    ) -> None:
        """update_interval matches reservation_scan_interval option."""
        entry = _make_entry(
            options={CONF_RESERVATION_SCAN_INTERVAL: 10},
        )
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        assert coordinator.update_interval == timedelta(minutes=10)

    async def test_update_interval_default(
        self,
        hass: HomeAssistant,
    ) -> None:
        """update_interval uses default when option not set."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        assert coordinator.update_interval == timedelta(
            minutes=DEFAULT_RESERVATION_SCAN_INTERVAL,
        )

    async def test_raises_update_failed_on_connection_error(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data raises UpdateFailed on connection error."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            side_effect=GuestyConnectionError("network down"),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_raises_update_failed_on_auth_error(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data raises UpdateFailed on auth error."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            side_effect=GuestyAuthError("auth failed"),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_raises_update_failed_on_response_error(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data raises UpdateFailed on response error."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            side_effect=GuestyResponseError("malformed"),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    async def test_empty_reservation_list_returns_empty_dict(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data returns empty dict for no reservations."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(return_value=make_fetch_result([]))
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        data = await coordinator._async_update_data()
        assert data == {}

    async def test_passes_date_range_to_api(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data passes configured date range to API."""
        from custom_components.guesty.const import (
            CONF_FUTURE_DAYS,
            CONF_PAST_DAYS,
        )

        entry = _make_entry(
            options={CONF_PAST_DAYS: 7, CONF_FUTURE_DAYS: 30},
        )
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(return_value=make_fetch_result([]))
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        await coordinator._async_update_data()
        api_client.get_reservations.assert_awaited_once_with(
            past_days=7,
            future_days=30,
            candidates={},
        )

    async def test_uses_default_date_range(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data uses default date range when not set."""
        from custom_components.guesty.api.const import (
            DEFAULT_FUTURE_DAYS,
            DEFAULT_PAST_DAYS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(return_value=make_fetch_result([]))
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        await coordinator._async_update_data()
        api_client.get_reservations.assert_awaited_once_with(
            past_days=DEFAULT_PAST_DAYS,
            future_days=DEFAULT_FUTURE_DAYS,
            candidates={},
        )

    async def test_empty_listings_skips_all_reservations(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Empty listings data skips all reservations gracefully."""

        entry = _make_entry()
        entry.add_to_hass(hass)

        reservation = GuestyReservation(
            id="res-orphan",
            listing_id="listing-orphan",
            status="confirmed",
            check_in=_rel(0, 15),
            check_out=_rel(4, 11),
        )

        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([reservation]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = None

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        data = await coordinator._async_update_data()
        assert data == {}


class TestReservationsCoordinatorErrorResilience:
    """Tests for US5 — reservations coordinator error resilience (T024)."""

    async def test_raises_update_failed_on_rate_limit_error(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data raises UpdateFailed on GuestyRateLimitError."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            side_effect=GuestyRateLimitError("rate limited"),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        with pytest.raises(UpdateFailed, match="rate limited"):
            await coordinator._async_update_data()

    async def test_filter_rejection_surfaces_safe_guidance(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A rejected filter exposes trusted guidance without response contents."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            side_effect=GuestyFilterRejectedError(
                "Guesty rejected the reservation search filters",
                endpoint="/reservations-v3/search",
                status_code=400,
                body_excerpt="private-response-sentinel",
            ),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        with pytest.raises(UpdateFailed) as excinfo:
            await coordinator._async_update_data()

        detail = str(excinfo.value)
        assert "/reservations-v3/search" in detail
        assert "400" in detail
        assert "search settings" in detail.lower()
        assert "contact support" in detail.lower()
        assert "private-response-sentinel" not in detail
        assert "private-response-sentinel" not in "".join(
            traceback.format_exception(excinfo.value)
        )
        api_client.get_reservations.assert_awaited_once()

    @pytest.mark.parametrize("joined", [False, True])
    async def test_logged_filter_rejection_omits_response_and_chain(
        self, hass: HomeAssistant, caplog: pytest.LogCaptureFixture, joined: bool
    ) -> None:
        """Ordinary and joined refreshes log only trusted filter guidance."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        started = asyncio.Event()
        release = asyncio.Event()
        secret = "private-response-sentinel"

        async def reject(*args: object, **kwargs: object) -> None:
            """Pause the search so recovery can join the actual refresh."""
            started.set()
            await release.wait()
            raise GuestyFilterRejectedError(
                "Guesty rejected the reservation search filters",
                endpoint="/reservations-v3/search",
                status_code=400,
                body_excerpt=secret,
            )

        api_client.get_reservations.side_effect = reject
        listings = AsyncMock()
        listings.data = {}
        coordinator = ReservationsCoordinator(hass, entry, api_client, listings)
        coordinator.data = {"old": []}
        api_client.legacy_write_routing_available = True
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "reservations_coordinator": coordinator,
            "api_client": api_client,
        }
        generation = coordinator.write_miss_generation
        with caplog.at_level(logging.DEBUG):
            task = asyncio.create_task(coordinator.async_refresh())
            try:
                await asyncio.wait_for(started.wait(), 2)
                waiter = None
                if joined:
                    waiter = asyncio.create_task(
                        _write_miss_refresh(coordinator, generation)
                    )
                    await asyncio.sleep(0)
                release.set()
                await asyncio.wait_for(task, 2)
                if waiter is not None:
                    assert await asyncio.wait_for(waiter, 2) is False
                assert coordinator.data == {"old": []}
                assert not coordinator.last_update_success
                api_client.get_reservations.assert_awaited_once()
                diagnostics = await async_get_config_entry_diagnostics(hass, entry)
                assert secret not in str(diagnostics)
                detail = str(coordinator.last_exception)
                assert "/reservations-v3/search" in detail
                assert "400" in detail
                assert "search settings" in detail.lower()
                assert "contact support" in detail.lower()
                assert secret not in detail
                assert secret not in caplog.text
                assert secret not in "".join(
                    traceback.format_exception(coordinator.last_exception)
                )
            finally:
                release.set()
                await coordinator.async_shutdown()

    async def test_scheduled_filter_rejection_omits_response_and_chain(
        self, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A scheduled HA refresh reports trusted guidance, not the body."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        secret = "private-response-sentinel"
        api_client.get_reservations.side_effect = GuestyFilterRejectedError(
            "Guesty rejected the reservation search filters",
            endpoint="/reservations-v3/search",
            status_code=400,
            body_excerpt=secret,
        )
        listings = AsyncMock()
        listings.data = {}
        coordinator = ReservationsCoordinator(hass, entry, api_client, listings)
        coordinator.data = {"old": []}
        api_client.legacy_write_routing_available = True
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "reservations_coordinator": coordinator,
            "api_client": api_client,
        }
        try:
            with caplog.at_level(logging.DEBUG):
                await coordinator._handle_refresh_interval()
            assert coordinator.data == {"old": []}
            assert not coordinator.last_update_success
            api_client.get_reservations.assert_awaited_once()
            api_client.get_guests.assert_not_awaited()
            diagnostics = await async_get_config_entry_diagnostics(hass, entry)
            assert secret not in str(diagnostics)
            detail = str(coordinator.last_exception)
            assert "/reservations-v3/search" in detail
            assert "400" in detail
            assert "search settings" in detail.lower()
            assert "contact support" in detail.lower()
            assert secret not in detail
            assert secret not in caplog.text
            assert secret not in "".join(
                traceback.format_exception(coordinator.last_exception)
            )
        finally:
            await coordinator.async_shutdown()

    @respx.mock
    @pytest.mark.parametrize("mode", ["scheduled", "direct", "joined"])
    async def test_real_search_rejection_has_no_followup_requests(
        self, hass: HomeAssistant, caplog: pytest.LogCaptureFixture, mode: str
    ) -> None:
        """A search 400 causes no fallback, guest or unfiltered request."""
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        entry.add_to_hass(hass)
        secret = "private-response-sentinel"
        started = asyncio.Event()
        release = asyncio.Event()

        async def reject(request: httpx.Request) -> httpx.Response:
            """Pause the already-running search until recovery joins it."""
            if mode == "joined":
                started.set()
                await release.wait()
            return httpx.Response(400, text=secret)

        search = respx.get(f"{BASE_URL}{RESERVATIONS_V3_SEARCH_ENDPOINT}").mock(
            side_effect=reject
        )
        listings = AsyncMock()
        listings.data = {}
        async with httpx.AsyncClient() as http:
            manager = GuestyTokenManager(
                client_id="fake-client",
                client_secret="fake-secret",
                http_client=http,
                storage=FakeTokenStorage(),
                refresh_buffer=0,
            )
            api = GuestyApiClient(manager, http, reservations_api=RESERVATIONS_API_V3)
            coordinator = ReservationsCoordinator(hass, entry, api, listings)
            coordinator.data = {"old": []}
            try:
                with (
                    caplog.at_level(logging.DEBUG),
                    patch.object(manager, "get_token", return_value="token"),
                    patch.object(
                        coordinator,
                        "_fallback_candidates",
                        return_value={
                            "fallback-reservation": FallbackCandidate(
                                check_in=_rel(-1, 15), check_out=_rel(2, 11)
                            )
                        },
                    ),
                ):
                    if mode == "scheduled":
                        await coordinator._handle_refresh_interval()
                    elif mode == "direct":
                        await coordinator.async_refresh()
                    else:
                        generation = coordinator.write_miss_generation
                        existing = asyncio.create_task(coordinator.async_refresh())
                        await asyncio.wait_for(started.wait(), 2)
                        recovery = asyncio.create_task(
                            coordinator.async_refresh_for_write_miss(generation)
                        )
                        await asyncio.sleep(0)
                        release.set()
                        await asyncio.wait_for(existing, 2)
                        assert await asyncio.wait_for(recovery, 2) is False
                assert coordinator.data == {"old": []}
                assert not coordinator.last_update_success
                assert len(search.calls) == 1
                assert len(respx.calls) == 1
                detail = str(coordinator.last_exception)
                assert "/reservations-v3/search" in detail
                assert "400" in detail
                assert "search settings" in detail.lower()
                assert "contact support" in detail.lower()
                assert secret not in detail
                assert secret not in caplog.text
            finally:
                release.set()
                await coordinator.async_shutdown()

    async def test_filter_rejection_retains_last_known_good(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        sample_reservation: GuestyReservation,
    ) -> None:
        """A rejected filter leaves last-known-good data intact."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([sample_reservation]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {sample_listing.id: sample_listing}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )
        await coordinator.async_refresh()

        api_client.get_reservations = AsyncMock(
            side_effect=GuestyFilterRejectedError(
                "Guesty rejected the reservation search filters",
                endpoint="/reservations-v3/search",
                status_code=400,
            ),
        )
        await coordinator.async_refresh()

        assert coordinator.last_update_success is False
        assert coordinator.data is not None
        assert coordinator.data[sample_listing.id] == [sample_reservation]

    async def test_retains_last_known_good_data_after_error(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        sample_reservation: GuestyReservation,
    ) -> None:
        """Coordinator retains last-known-good data after failure (FR-014)."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([sample_reservation]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {sample_listing.id: sample_listing}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        # Successful first refresh
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True
        assert coordinator.data is not None
        assert sample_listing.id in coordinator.data

        # API fails during next refresh
        api_client.get_reservations = AsyncMock(
            side_effect=GuestyConnectionError("network down"),
        )
        await coordinator.async_refresh()

        # Last-known-good data retained
        assert coordinator.last_update_success is False
        assert coordinator.data is not None
        assert sample_listing.id in coordinator.data
        assert coordinator.data[sample_listing.id] == [
            sample_reservation,
        ]

    async def test_recovery_updates_data_on_successful_fetch(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        sample_reservation: GuestyReservation,
    ) -> None:
        """Recovery updates data on next successful fetch."""

        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([sample_reservation]),
        )
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {sample_listing.id: sample_listing}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        # Successful first refresh
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True

        # API error during refresh
        api_client.get_reservations = AsyncMock(
            side_effect=GuestyRateLimitError("rate limited"),
        )
        await coordinator.async_refresh()
        assert coordinator.last_update_success is False

        # Recovery with new reservation data
        new_reservation = GuestyReservation(
            id="res-new",
            listing_id="listing-001",
            status="checked_in",
            check_in=_rel(31, 15),
            check_out=_rel(35, 11),
        )
        api_client.get_reservations = AsyncMock(
            return_value=make_fetch_result([new_reservation]),
        )
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True
        assert coordinator.data is not None
        assert len(coordinator.data[sample_listing.id]) == 1
        assert coordinator.data[sample_listing.id][0].id == "res-new"

    async def test_error_logged_on_api_failure(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Error logged on API failure with error context."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        api_client = AsyncMock()
        api_client.get_reservations = AsyncMock(return_value=make_fetch_result([]))
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {}

        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=api_client,
            listings_coordinator=listings_coordinator,
        )

        # Successful first refresh
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True

        # API failure with specific error context
        api_client.get_reservations = AsyncMock(
            side_effect=GuestyResponseError("malformed JSON body"),
        )
        caplog.clear()
        with caplog.at_level(
            logging.ERROR,
            logger="custom_components.guesty.coordinator",
        ):
            await coordinator.async_refresh()

        assert coordinator.last_update_success is False
        matching = [
            r
            for r in caplog.records
            if r.levelno == logging.ERROR and "response error" in r.getMessage()
        ]
        assert len(matching) >= 1
        assert "malformed JSON body" not in caplog.text


# ── T016 + T028 + T029: CustomFieldsDefinitionCoordinator Tests ─────

_SAMPLE_DEFS = [
    GuestyCustomFieldDefinition(
        field_id="cf-region",
        name="Region",
        field_type="text",
        applicable_to=frozenset({"listing"}),
    ),
    GuestyCustomFieldDefinition(
        field_id="cf-door-code",
        name="Door Code",
        field_type="text",
        applicable_to=frozenset({"reservation"}),
    ),
    GuestyCustomFieldDefinition(
        field_id="cf-priority",
        name="Priority",
        field_type="number",
        applicable_to=frozenset({"listing", "reservation"}),
    ),
]


class TestCustomFieldsDefinitionCoordinator:
    """Tests for CustomFieldsDefinitionCoordinator (T016)."""

    async def test_update_data_calls_get_definitions(
        self,
        hass: HomeAssistant,
    ) -> None:
        """_async_update_data calls get_definitions."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS,
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()

        assert coordinator.data == _SAMPLE_DEFS
        cf_client.get_definitions.assert_awaited_once()

    async def test_definitions_expose_name_id_type_applicability(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Coordinator data has name, field_id, field_type, applicable_to."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS,
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()

        assert coordinator.data is not None
        for defn in coordinator.data:
            assert defn.field_id is not None
            assert defn.name is not None
            assert defn.field_type is not None
            assert isinstance(defn.applicable_to, frozenset)
            assert len(defn.applicable_to) > 0

    async def test_get_field_returns_matching(
        self,
        hass: HomeAssistant,
    ) -> None:
        """get_field returns matching definition."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS,
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()

        field = coordinator.get_field("cf-region")
        assert field is not None
        assert field.name == "Region"

    async def test_get_field_returns_none_not_found(
        self,
        hass: HomeAssistant,
    ) -> None:
        """get_field returns None when not found."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS,
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()

        assert coordinator.get_field("cf-nonexistent") is None

    async def test_get_field_none_data_returns_none(
        self,
        hass: HomeAssistant,
    ) -> None:
        """get_field returns None when data is None."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        # Don't refresh — data is None
        assert coordinator.get_field("cf-region") is None

    async def test_get_fields_for_listing(
        self,
        hass: HomeAssistant,
    ) -> None:
        """get_fields_for_target('listing') filters correctly."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS,
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()

        listing_fields = coordinator.get_fields_for_target("listing")
        ids = [f.field_id for f in listing_fields]
        assert "cf-region" in ids
        assert "cf-priority" in ids
        assert "cf-door-code" not in ids

    async def test_get_fields_for_reservation(
        self,
        hass: HomeAssistant,
    ) -> None:
        """get_fields_for_target('reservation') filters correctly."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS,
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()

        res_fields = coordinator.get_fields_for_target("reservation")
        ids = [f.field_id for f in res_fields]
        assert "cf-door-code" in ids
        assert "cf-priority" in ids
        assert "cf-region" not in ids

    async def test_both_target_appears_in_both(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Field applicable to 'both' appears in both queries."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS,
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()

        listing_ids = [f.field_id for f in coordinator.get_fields_for_target("listing")]
        res_ids = [f.field_id for f in coordinator.get_fields_for_target("reservation")]
        assert "cf-priority" in listing_ids
        assert "cf-priority" in res_ids

    async def test_empty_definitions_returns_empty(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Empty definitions returns empty list without error."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(return_value=[])
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()

        assert coordinator.data == []
        assert coordinator.get_fields_for_target("listing") == []

    async def test_get_fields_none_data_returns_empty(
        self,
        hass: HomeAssistant,
    ) -> None:
        """get_fields_for_target returns empty when data is None."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        assert coordinator.get_fields_for_target("listing") == []

    async def test_update_interval_default(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Update interval defaults to DEFAULT_CF_SCAN_INTERVAL."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        assert coordinator.update_interval == timedelta(
            minutes=DEFAULT_CF_SCAN_INTERVAL,
        )

    async def test_update_interval_from_options(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Update interval respects CONF_CF_SCAN_INTERVAL."""
        entry = _make_entry(
            options={CONF_CF_SCAN_INTERVAL: 30},
        )
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        assert coordinator.update_interval == timedelta(minutes=30)

    async def test_api_error_raises_update_failed(
        self,
        hass: HomeAssistant,
    ) -> None:
        """GuestyApiError raises UpdateFailed."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            side_effect=GuestyConnectionError("network down"),
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()
        assert coordinator.last_update_success is False


class TestCustomFieldDefinitionRefresh:
    """Tests for definition refresh behavior (T028-T029)."""

    async def test_new_field_appears_after_refresh(
        self,
        hass: HomeAssistant,
    ) -> None:
        """New field added in Guesty appears after refresh."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS[:1],
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()
        assert len(coordinator.data) == 1

        # Simulate new field added
        cf_client.get_definitions.return_value = _SAMPLE_DEFS
        await coordinator.async_refresh()
        assert len(coordinator.data) == 3

    async def test_deleted_field_removed_after_refresh(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Deleted field removed after coordinator refresh."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        cf_client = AsyncMock()
        cf_client.get_definitions = AsyncMock(
            return_value=_SAMPLE_DEFS,
        )
        coordinator = CustomFieldsDefinitionCoordinator(
            hass=hass,
            entry=entry,
            cf_client=cf_client,
        )
        await coordinator.async_refresh()
        assert len(coordinator.data) == 3

        # Simulate field deleted
        cf_client.get_definitions.return_value = _SAMPLE_DEFS[:1]
        await coordinator.async_refresh()
        assert len(coordinator.data) == 1


# ── Phase 4: attribution, projection, state and trim (T041-T047) ────

_NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)


def _listing(listing_id: str) -> GuestyListing:
    """Build a GuestyListing with the given identifier.

    Args:
        listing_id: The listing identifier.

    Returns:
        A parsed GuestyListing for the identifier.
    """
    listing = GuestyListing.from_api_dict(
        make_listing_dict(_id=listing_id),
    )
    assert listing is not None
    return listing


def _seg(
    listing_id: str,
    start_days: float,
    end_days: float,
    *,
    parent: str | None = None,
    guests: int | None = 2,
) -> GuestyStaySegment:
    """Build a stay segment relative to the frozen test instant.

    Args:
        listing_id: Listing the interval belongs to.
        start_days: Days from ``_NOW`` the interval starts.
        end_days: Days from ``_NOW`` the interval ends.
        parent: Parent listing identifier, when any.
        guests: Party size for the interval.

    Returns:
        A GuestyStaySegment for the interval.
    """
    check_in = _NOW + timedelta(days=start_days)
    check_out = _NOW + timedelta(days=end_days)
    return GuestyStaySegment(
        listing_id=listing_id,
        check_in=check_in,
        check_out=check_out,
        parent_listing_id=parent,
        check_in_local=check_in.date().isoformat(),
        check_out_local=check_out.date().isoformat(),
        guests_count=guests,
    )


def _v3_res(
    res_id: str,
    segments: list[GuestyStaySegment],
    *,
    status: str = "confirmed",
    **overrides: object,
) -> GuestyReservation:
    """Build a v3-shaped reservation carrying stay segments.

    Args:
        res_id: Reservation identifier.
        segments: The stay segments of the reservation.
        status: Reservation-level status.
        **overrides: Further reservation fields.

    Returns:
        A GuestyReservation with the segments attached.
    """
    fields: dict[str, object] = {
        "confirmation_code": f"CONF-{res_id}",
        "source": "airbnb",
        "guests_count": segments[0].guests_count,
        "nights_count": 1,
    }
    fields.update(overrides)
    return GuestyReservation(
        id=res_id,
        listing_id=segments[0].listing_id,
        status=status,
        check_in=segments[0].check_in,
        check_out=segments[-1].check_out,
        check_in_local=segments[0].check_in_local,
        check_out_local=segments[-1].check_out_local,
        stay=tuple(segments),
        **fields,  # type: ignore[arg-type]
    )


def _legacy_res(
    res_id: str,
    listing_id: str,
    start_days: float,
    end_days: float,
    *,
    status: str = "confirmed",
) -> GuestyReservation:
    """Build a legacy-shaped reservation without stay segments.

    Args:
        res_id: Reservation identifier.
        listing_id: Listing the reservation belongs to.
        start_days: Days from ``_NOW`` the stay starts.
        end_days: Days from ``_NOW`` the stay ends.
        status: Reservation status.

    Returns:
        A GuestyReservation with an empty ``stay``.
    """
    return GuestyReservation(
        id=res_id,
        listing_id=listing_id,
        status=status,
        check_in=_NOW + timedelta(days=start_days),
        check_out=_NOW + timedelta(days=end_days),
    )


def _build_coordinator(
    hass: HomeAssistant,
    reservations: list[GuestyReservation],
    known_listing_ids: list[str],
    *,
    entry: MockConfigEntry | None = None,
    fetch_counters: dict[str, object] | None = None,
    guest_result: GuestLookupResult | None = None,
    guest_error: Exception | None = None,
) -> ReservationsCoordinator:
    """Build a ReservationsCoordinator over canned reservations.

    Passing ``guest_result`` or ``guest_error`` also selects the v3
    path, because guest lookups exist only there.

    Args:
        hass: Home Assistant instance.
        reservations: Reservations the API returns.
        known_listing_ids: Listing IDs the listings coordinator knows.
        entry: Config entry to use; a default one when None.
        fetch_counters: Diagnostics counters for the fetch result.
        guest_result: Result the guest cache returns, if any.
        guest_error: Error the guest lookup raises, if any.

    Returns:
        A ReservationsCoordinator wired to mocks.
    """
    if entry is None:
        entry = _make_entry()
        entry.add_to_hass(hass)
    api_client = AsyncMock()
    api_client.get_reservations = AsyncMock(
        return_value=make_fetch_result(
            reservations,
            **(fetch_counters or {}),
        ),
    )
    if guest_result is not None or guest_error is not None:
        api_client.reservations_api = RESERVATIONS_API_V3
        api_client.resolve_guests = AsyncMock(
            return_value=guest_result,
            side_effect=guest_error,
        )
    listings_coordinator = AsyncMock()
    listings_coordinator.data = {
        listing_id: _listing(listing_id) for listing_id in known_listing_ids
    }
    return ReservationsCoordinator(
        hass=hass,
        entry=entry,
        api_client=api_client,
        listings_coordinator=listings_coordinator,
    )


class TestSegmentAttribution:
    """Tests for stay-segment attribution (T041, T045, T046)."""

    async def test_timing_listing_lookup_is_shared_for_refresh(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """The fetched listing map is prepared once per reservation refresh."""
        freezer.move_to(_NOW)
        reservations = [
            _legacy_res(f"res-{index}", "listing-001", 1, 2) for index in range(3)
        ]
        coordinator = _build_coordinator(
            hass,
            reservations,
            ["listing-001"],
        )

        with patch.object(
            coordinator,
            "_timing_listings",
            wraps=coordinator._timing_listings,
        ) as timing_listings:
            await coordinator._async_update_data()

        timing_listings.assert_called_once()

    async def test_single_segment_attributed_to_its_listing(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A single-segment reservation lands on its listing."""
        freezer.move_to(_NOW)
        reservation = _v3_res("res-1", [_seg("listing-001", -1, 3)])
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
        )

        data = await coordinator._async_update_data()

        assert list(data) == ["listing-001"]
        assert [r.id for r in data["listing-001"]] == ["res-1"]

    async def test_two_segments_attributed_to_both_listings(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A mid-stay move is visible on origin and destination."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-move",
            [_seg("listing-001", -2, 0), _seg("listing-002", 0, 3)],
            status="checked_in",
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001", "listing-002"],
        )
        data = await coordinator._async_update_data()

        assert set(data) == {"listing-001", "listing-002"}
        assert data["listing-001"][0].id == "res-move"
        assert data["listing-002"][0].id == "res-move"

    async def test_segment_resolves_through_parent_listing(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An unknown sub-unit resolves through its parent."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-sub",
            [_seg("sub-unit-9", -1, 2, parent="listing-001")],
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
        )

        data = await coordinator._async_update_data()

        assert list(data) == ["listing-001"]
        assert data["listing-001"][0].listing_id == "listing-001"

    async def test_partly_unknown_reservation_is_published(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An unknown segment is logged at debug, not dropped."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-partial",
            [_seg("listing-001", -2, 0), _seg("listing-999", 0, 3)],
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
        )

        with caplog.at_level(
            logging.DEBUG,
            logger="custom_components.guesty.coordinator",
        ):
            data = await coordinator._async_update_data()

        assert list(data) == ["listing-001"]
        debug_messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "custom_components.guesty.coordinator"
            and record.levelno == logging.DEBUG
        ]
        assert any("listing-999" in message for message in debug_messages)
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        ]
        assert not any("res-partial" in message for message in warnings)

    async def test_wholly_unknown_reservation_is_skipped(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A reservation with no known segment is skipped."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-orphan",
            [_seg("listing-998", -1, 2), _seg("listing-999", 2, 4)],
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
        )

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty.coordinator",
        ):
            data = await coordinator._async_update_data()

        assert data == {}
        assert any(
            "res-orphan" in record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        )

    async def test_reservation_without_stay_uses_listing_id(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A legacy reservation keeps its top-level attribution."""
        freezer.move_to(_NOW)
        reservation = _legacy_res("res-legacy", "listing-001", -1, 2)
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
        )

        data = await coordinator._async_update_data()

        assert data["listing-001"] == [reservation]

    async def test_reservation_without_stay_unknown_is_skipped(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A stay-less reservation off a known listing is skipped."""
        freezer.move_to(_NOW)
        reservation = _legacy_res("res-nostay", "listing-999", -1, 2)
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
        )

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty.coordinator",
        ):
            data = await coordinator._async_update_data()

        assert data == {}
        assert any(
            "res-nostay" in record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        )

    async def test_alteration_reservation_is_dropped(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An alteration never reaches the published data (FR-024)."""
        freezer.move_to(_NOW)
        published = _v3_res("res-ok", [_seg("listing-001", -1, 2)])
        alteration = _v3_res(
            "res-alt",
            [_seg("listing-001", 1, 4)],
            status="alteration",
        )
        coordinator = _build_coordinator(
            hass,
            [published, alteration],
            ["listing-001"],
        )

        with caplog.at_level(
            logging.DEBUG,
            logger="custom_components.guesty.coordinator",
        ):
            data = await coordinator._async_update_data()

        assert [r.id for r in data["listing-001"]] == ["res-ok"]
        assert any(
            "res-alt" in record.getMessage()
            for record in caplog.records
            if record.levelno == logging.DEBUG
        )
        assert any(
            "alteration_drops=1" in record.getMessage()
            for record in caplog.records
            if record.levelno == logging.DEBUG
        )

    async def test_filtered_out_listing_publishes_nothing(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Feature 007 filtering alone decides tracking (FR-014)."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-filtered",
            [_seg("listing-001", -1, 2), _seg("listing-002", 2, 4)],
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-002"],
        )

        data = await coordinator._async_update_data()

        assert list(data) == ["listing-002"]
        fetch = cast("AsyncMock", coordinator.api_client.get_reservations)
        fetch.assert_awaited_once_with(
            past_days=DEFAULT_PAST_DAYS,
            future_days=DEFAULT_FUTURE_DAYS,
            candidates={},
        )


class TestPerListingProjection:
    """Tests for the per-listing projection (T042)."""

    async def test_single_segment_projects_to_itself(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A single-segment projection keeps every own field."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-single",
            [_seg("listing-001", -1, 3)],
            guest=GuestyGuest(full_name="Jane", guest_id="guest-1"),
            custom_fields=MappingProxyType({"cf_a": "A"}),
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
        )

        projection = (await coordinator._async_update_data())["listing-001"][0]

        assert projection.id == reservation.id
        assert projection.listing_id == "listing-001"
        assert projection.status == reservation.status
        assert projection.check_in == reservation.check_in
        assert projection.check_out == reservation.check_out
        assert projection.check_in_local == reservation.check_in_local
        assert projection.check_out_local == reservation.check_out_local
        assert projection.guests_count == reservation.guests_count
        assert projection.nights_count == reservation.nights_count
        assert projection.confirmation_code == reservation.confirmation_code
        assert projection.source == reservation.source
        assert projection.guest == reservation.guest
        assert projection.custom_fields == reservation.custom_fields
        assert projection.stay == ()

    async def test_multi_segment_uses_that_listings_segment(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Each listing gets its own dates, guests and nights."""
        freezer.move_to(_NOW)
        first = _seg("listing-001", -2, 0, guests=2)
        second = _seg("listing-002", 0, 3, guests=4)
        reservation = _v3_res(
            "res-multi",
            [first, second],
            status="checked_in",
            guest=GuestyGuest(full_name="Jane", guest_id="guest-1"),
            custom_fields=MappingProxyType({"cf_a": "A"}),
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001", "listing-002"],
        )

        data = await coordinator._async_update_data()
        origin = data["listing-001"][0]
        destination = data["listing-002"][0]

        assert origin.check_in == first.check_in
        assert origin.check_out == first.check_out
        assert origin.check_in_local == first.check_in_local
        assert origin.check_out_local == first.check_out_local
        assert origin.guests_count == 2
        assert origin.nights_count == 2
        assert destination.check_in == second.check_in
        assert destination.check_out == second.check_out
        assert destination.guests_count == 4
        assert destination.nights_count == 3
        for projection in (origin, destination):
            assert projection.id == "res-multi"
            assert projection.confirmation_code == "CONF-res-multi"
            assert projection.source == "airbnb"
            assert projection.guest == reservation.guest
            assert projection.custom_fields == reservation.custom_fields
            assert projection.stay == ()

    async def test_source_night_count_survives_unknown_local_checkout(
        self,
        hass: HomeAssistant,
    ) -> None:
        """Timing resolution does not erase a valid source night count."""
        listing_data = make_listing_dict(
            _id="listing-001",
            timezone="UTC",
            defaultCheckInTime="16:00",
            defaultCheckOutTime="11:00",
        )
        listing = GuestyListing.from_api_dict(listing_data)
        assert listing is not None
        local_check_in = "2026-06-20"
        segment = GuestyStaySegment(
            listing_id="listing-001",
            check_in=None,
            check_out=None,
            check_in_local=local_check_in,
            check_out_local=None,
            raw_position=0,
        )
        reservation = GuestyReservation(
            id="res-night-count",
            listing_id="listing-001",
            status="confirmed",
            check_in=None,
            check_out=None,
            check_in_local=local_check_in,
            check_out_local=None,
            nights_count=4,
            is_v3=True,
            raw_stay_count=1,
            stay=(segment,),
        )
        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=_make_entry(),
            api_client=AsyncMock(),
            listings_coordinator=AsyncMock(
                data={"listing-001": listing},
                timing_listings={"listing-001": listing},
            ),
        )

        resolved = await coordinator._resolve_v3_reservations((reservation,))

        assert resolved[0].nights_count == 4

    async def test_repeat_listing_selects_current_interval(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An A → B → A stay keeps A's intervals disjoint."""
        freezer.move_to(_NOW)
        first_a = _seg("listing-001", -6, -4)
        stay_b = _seg("listing-002", -4, -1)
        second_a = _seg("listing-001", -1, 2)
        reservation = _v3_res(
            "res-aba",
            [first_a, stay_b, second_a],
            status="checked_in",
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001", "listing-002"],
        )

        projection = (await coordinator._async_update_data())["listing-001"][0]

        assert projection.check_in == second_a.check_in
        assert projection.check_out == second_a.check_out

    async def test_repeat_listing_selects_earliest_future_interval(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """With no current interval the earliest future one wins."""
        freezer.move_to(_NOW)
        first_a = _seg("listing-001", 2, 4)
        stay_b = _seg("listing-002", 4, 6)
        second_a = _seg("listing-001", 6, 8)
        reservation = _v3_res("res-future", [first_a, stay_b, second_a])
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001", "listing-002"],
        )

        projection = (await coordinator._async_update_data())["listing-001"][0]

        assert projection.check_in == first_a.check_in
        assert projection.check_out == first_a.check_out

    async def test_repeat_listing_selects_latest_past_interval(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """With only past intervals the latest one wins."""
        freezer.move_to(_NOW)
        first_a = _seg("listing-001", -8, -6)
        stay_b = _seg("listing-002", -6, -4)
        second_a = _seg("listing-001", -4, -2)
        reservation = _v3_res(
            "res-past",
            [first_a, stay_b, second_a],
            status="checked_out",
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001", "listing-002"],
        )

        projection = (await coordinator._async_update_data())["listing-001"][0]

        assert projection.check_in == second_a.check_in
        assert projection.check_out == second_a.check_out


class TestSegmentAwareState:
    """Tests for segment-aware status derivation (T043)."""

    async def test_before_move_origin_in_destination_upcoming(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Before the move the guest is only in the origin."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-move",
            [_seg("listing-001", -1, 1), _seg("listing-002", 1, 4)],
            status="checked_in",
        )
        occupant = _v3_res(
            "res-occupant",
            [_seg("listing-002", -2, 1)],
            status="checked_in",
        )
        coordinator = _build_coordinator(
            hass,
            [reservation, occupant],
            ["listing-001", "listing-002"],
        )

        data = await coordinator._async_update_data()

        assert data["listing-001"][0].status == "checked_in"
        moving = next(r for r in data["listing-002"] if r.id == "res-move")
        current = next(r for r in data["listing-002"] if r.id == "res-occupant")
        assert moving.status == "confirmed"
        assert current.status == "checked_in"

    async def test_after_move_origin_checked_out(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """After the move the origin is past and destination live."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-move",
            [_seg("listing-001", -4, -1), _seg("listing-002", -1, 2)],
            status="checked_in",
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001", "listing-002"],
        )

        data = await coordinator._async_update_data()

        assert data["listing-001"][0].status == "checked_out"
        assert data["listing-002"][0].status == "checked_in"

    async def test_canceled_multi_segment_stays_canceled(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A canceled stay is canceled on every listing it touches."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-canceled",
            [_seg("listing-001", -1, 1), _seg("listing-002", 1, 4)],
            status="canceled",
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001", "listing-002"],
        )

        data = await coordinator._async_update_data()

        assert data["listing-001"][0].status == "canceled"
        assert data["listing-002"][0].status == "canceled"

    async def test_unknown_multi_segment_status_stays_temporally_unknown(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Localized dates do not turn unknown intervals into live states."""
        freezer.move_to(_NOW)
        stay = (
            GuestyStaySegment(
                listing_id="listing-001",
                check_in=None,
                check_out=None,
                check_in_local=_NOW.date().isoformat(),
                check_out_local=(_NOW + timedelta(days=2)).date().isoformat(),
                raw_position=0,
            ),
            GuestyStaySegment(
                listing_id="listing-002",
                check_in=None,
                check_out=None,
                check_in_local=(_NOW + timedelta(days=2)).date().isoformat(),
                check_out_local=(_NOW + timedelta(days=4)).date().isoformat(),
                raw_position=1,
            ),
        )
        reservation = GuestyReservation(
            id="res-unknown-move",
            listing_id="listing-001",
            status="checked_in",
            check_in=None,
            check_out=None,
            confirmation_code="CONF-UNKNOWN-MOVE",
            check_in_local=stay[0].check_in_local,
            check_out_local=stay[-1].check_out_local,
            stay=stay,
            is_v3=True,
            raw_stay_count=2,
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001", "listing-002"],
        )
        coordinator.listings_coordinator.timing_listings = {
            listing_id: replace(_listing(listing_id), timezone_explicit=False)
            for listing_id in ("listing-001", "listing-002")
        }

        data = await coordinator._async_update_data()

        assert set(data) == {"listing-001", "listing-002"}
        for projections in data.values():
            projection = projections[0]
            assert projection.check_in is None
            assert projection.check_out is None
            assert projection.status == "unknown"
            assert projection.reservation_status == "checked_in"


class TestWindowTrim:
    """Tests for the instant-based window trim (T044)."""

    async def test_padded_boundary_results_are_dropped(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Results outside the configured window are not published."""
        freezer.move_to(_NOW)
        entry = _make_entry(
            options={CONF_PAST_DAYS: 2, CONF_FUTURE_DAYS: 5},
        )
        entry.add_to_hass(hass)
        too_old = _v3_res(
            "res-old",
            [_seg("listing-001", -6, -3)],
            status="checked_out",
        )
        too_far = _v3_res("res-far", [_seg("listing-001", 6, 8)])
        inside = _v3_res("res-inside", [_seg("listing-001", -1, 1)])
        coordinator = _build_coordinator(
            hass,
            [too_old, too_far, inside],
            ["listing-001"],
            entry=entry,
        )

        data = await coordinator._async_update_data()

        assert [r.id for r in data["listing-001"]] == ["res-inside"]

    async def test_in_progress_stay_is_never_dropped(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A long in-progress stay survives however old (FR-004)."""
        freezer.move_to(_NOW)
        entry = _make_entry(
            options={CONF_PAST_DAYS: 2, CONF_FUTURE_DAYS: 5},
        )
        entry.add_to_hass(hass)
        long_stay = _v3_res(
            "res-long",
            [_seg("listing-001", -400, 1)],
            status="checked_in",
        )
        coordinator = _build_coordinator(
            hass,
            [long_stay],
            ["listing-001"],
            entry=entry,
        )

        data = await coordinator._async_update_data()

        assert [r.id for r in data["listing-001"]] == ["res-long"]

    async def test_trim_applies_to_legacy_shaped_reservations(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """The trim also narrows the legacy path (FR-002a)."""
        freezer.move_to(_NOW)
        entry = _make_entry(
            options={CONF_PAST_DAYS: 2, CONF_FUTURE_DAYS: 5},
        )
        entry.add_to_hass(hass)
        too_old = _legacy_res(
            "res-old",
            "listing-001",
            -9,
            -6,
            status="checked_out",
        )
        inside = _legacy_res("res-inside", "listing-001", -1, 1)
        coordinator = _build_coordinator(
            hass,
            [too_old, inside],
            ["listing-001"],
            entry=entry,
        )

        data = await coordinator._async_update_data()

        assert [r.id for r in data["listing-001"]] == ["res-inside"]

    def test_unknown_v3_window_uses_inclusive_local_date_boundaries(self) -> None:
        """Date-only candidates include both configured local-date edges."""
        now = datetime(2026, 1, 10, 12, tzinfo=UTC)
        listing = GuestyListing.from_api_dict(
            make_listing_dict(
                _id="listing-001",
                timezone="UTC",
                defaultCheckInTime="16:00",
                defaultCheckOutTime="11:00",
            ),
        )
        assert listing is not None
        reservations = (
            GuestyReservation(
                id="res-lower-bound",
                listing_id=listing.id,
                status="confirmed",
                check_in=None,
                check_out=None,
                is_v3=True,
                raw_stay_count=1,
                stay=(
                    GuestyStaySegment(
                        listing_id=listing.id,
                        check_in=None,
                        check_out=None,
                        check_in_local="2026-01-07",
                        check_out_local="2026-01-08",
                        raw_position=0,
                    ),
                ),
            ),
            GuestyReservation(
                id="res-upper-bound",
                listing_id=listing.id,
                status="confirmed",
                check_in=None,
                check_out=None,
                is_v3=True,
                raw_stay_count=1,
                stay=(
                    GuestyStaySegment(
                        listing_id=listing.id,
                        check_in=None,
                        check_out=None,
                        check_in_local="2026-01-15",
                        check_out_local="2026-01-16",
                        raw_position=0,
                    ),
                ),
            ),
        )

        assert all(
            _within_window(
                reservation,
                now=now,
                past_days=2,
                future_days=5,
                timing_listings={listing.id: listing},
                zones={"UTC": ZoneInfo("UTC")},
            )
            for reservation in reservations
        )

    def test_unverifiable_date_window_retains_server_bounded_v3_result(
        self,
    ) -> None:
        """Missing date or explicit zone never guesses an instant.

        Updated for feature 013 (research R4 decision 8): without a
        verified zone a date-only stay is published only when its
        window membership is conclusive, and an invalid date never
        is, so ``_within_window`` is now False. The record itself
        stays valid for writes (FR-008, R11); the name is kept for
        history.
        """
        now = datetime(2026, 1, 10, 12, tzinfo=UTC)
        implicit_zone = GuestyListing.from_api_dict(
            make_listing_dict(
                _id="listing-001",
                timezone="",
                defaultCheckInTime="16:00",
                defaultCheckOutTime="11:00",
            ),
        )
        assert implicit_zone is not None
        reservation = GuestyReservation(
            id="res-unbounded",
            listing_id=implicit_zone.id,
            status="confirmed",
            check_in=None,
            check_out=None,
            is_v3=True,
            raw_stay_count=1,
            stay=(
                GuestyStaySegment(
                    listing_id=implicit_zone.id,
                    check_in=None,
                    check_out=None,
                    check_in_local="invalid",
                    check_out_local="2025-01-01",
                    raw_position=0,
                ),
            ),
        )

        assert not _within_window(
            reservation,
            now=now,
            past_days=2,
            future_days=5,
            timing_listings={implicit_zone.id: implicit_zone},
            zones={"UTC": ZoneInfo("UTC")},
        )

    @pytest.mark.parametrize(
        ("check_in_local", "check_out_local", "instants", "expected"),
        [
            (None, None, None, False),
            ("invalid", "2026-03-01", None, False),
            ("2025-12-01", None, None, False),
            (None, "2026-03-01", None, False),
            ("2026-01-09", None, None, True),
            ("invalid", "2026-01-11", None, True),
            (None, None, (-1.0, 1.0), True),
            (None, None, (30.0, 31.0), False),
        ],
        ids=[
            "no-dates",
            "unparsable-date",
            "one-date-before-window",
            "one-date-after-window",
            "one-date-in-window",
            "unparsable-with-date-in-window",
            "instants-in-window",
            "instants-out-of-window",
        ],
    )
    def test_verified_zone_without_local_dates_is_inconclusive(
        self,
        check_in_local: str | None,
        check_out_local: str | None,
        instants: tuple[float, float] | None,
        expected: bool,
    ) -> None:
        """A verified zone never makes missing dates a member (R4 d8).

        Membership must be established from verified local dates (a
        single known endpoint date inside the window is conclusive,
        since a stay contains its endpoints) or from verified exact
        segment instants; anything else is inconclusive, so the stay
        is not published (it stays writable).
        """
        now = datetime(2026, 1, 10, 12, tzinfo=UTC)
        listing = GuestyListing.from_api_dict(
            make_listing_dict(_id="listing-001", timezone="UTC"),
        )
        assert listing is not None
        check_in = check_out = None
        if instants is not None:
            check_in = now + timedelta(days=instants[0])
            check_out = now + timedelta(days=instants[1])
        reservation = GuestyReservation(
            id="res-undated",
            listing_id=listing.id,
            status="confirmed",
            check_in=None,
            check_out=None,
            is_v3=True,
            partial=True,
            raw_stay_count=1,
            stay=(
                GuestyStaySegment(
                    listing_id=listing.id,
                    check_in=check_in,
                    check_out=check_out,
                    check_in_local=check_in_local,
                    check_out_local=check_out_local,
                    raw_position=0,
                ),
            ),
        )

        assert (
            _within_window(
                reservation,
                now=now,
                past_days=2,
                future_days=5,
                timing_listings={listing.id: listing},
                zones={"UTC": ZoneInfo("UTC")},
            )
            is expected
        )

    def test_unknown_timing_order_is_deterministic_after_known_instants(self) -> None:
        """Known instants lead; unknown dates and absent dates remain stable."""
        known = GuestyReservation(
            id="res-known",
            listing_id="listing-001",
            status="confirmed",
            check_in=datetime(2026, 1, 1, tzinfo=UTC),
            check_out=datetime(2026, 1, 2, tzinfo=UTC),
        )
        unknown_later = GuestyReservation(
            id="res-z",
            listing_id="listing-001",
            status="unknown",
            check_in=None,
            check_out=None,
            check_in_local="2026-01-03",
            is_v3=True,
        )
        unknown_earlier_id = replace(unknown_later, id="res-a")
        unknown_earlier_date = replace(
            unknown_later,
            id="res-b",
            check_in_local="2026-01-02",
        )
        unknown_without_date = replace(
            unknown_later,
            id="res-no-date",
            check_in_local=None,
        )
        partial = replace(
            unknown_later,
            id="res-partial",
            check_in=datetime(2020, 1, 1, tzinfo=UTC),
            check_out=None,
        )

        ordered = sorted(
            [
                unknown_without_date,
                unknown_later,
                known,
                unknown_earlier_id,
                unknown_earlier_date,
                partial,
            ],
            key=_reservation_sort_key,
        )

        assert [reservation.id for reservation in ordered] == [
            "res-known",
            "res-b",
            "res-a",
            "res-partial",
            "res-z",
            "res-no-date",
        ]


class TestRefreshDiagnostics:
    """Tests for the per-refresh DEBUG diagnostics (T052)."""

    async def test_debug_line_carries_counters_without_guest_data(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The refresh line reports counters and no personal data."""
        freezer.move_to(_NOW)
        entry = _make_entry(
            options={CONF_PAST_DAYS: 2, CONF_FUTURE_DAYS: 5},
        )
        entry.add_to_hass(hass)
        guest = GuestyGuest(
            full_name="Jane Traveller",
            phone="+15551234567",
            email="jane@example.com",
            guest_id="guest-1",
        )
        published = _v3_res(
            "res-ok",
            [_seg("listing-001", -1, 1), _seg("listing-999", 1, 3)],
            guest=guest,
        )
        alteration = _v3_res(
            "res-alt",
            [_seg("listing-001", 1, 2)],
            status="alteration",
        )
        trimmed = _v3_res(
            "res-far",
            [_seg("listing-001", 9, 11)],
        )
        coordinator = _build_coordinator(
            hass,
            [published, alteration, trimmed],
            ["listing-001"],
            entry=entry,
            fetch_counters={
                "pages": 2,
                "status_counts": MappingProxyType(
                    {"confirmed": 2, "alteration": 1},
                ),
                "segment_histogram": MappingProxyType({1: 2, 2: 1}),
            },
        )

        with caplog.at_level(
            logging.DEBUG,
            logger="custom_components.guesty.coordinator",
        ):
            await coordinator._async_update_data()

        lines = [
            record.getMessage()
            for record in caplog.records
            if record.name == "custom_components.guesty.coordinator"
            and record.levelno == logging.DEBUG
            and "pages=2" in record.getMessage()
        ]
        assert len(lines) == 1
        line = lines[0]
        assert "'confirmed': 2" in line
        assert "segments=" in line
        assert "attributed=1" in line
        assert "partially_attributed=1" in line
        assert "skipped=0" in line
        assert "alteration_drops=1" in line
        assert "trim_drops=1" in line
        for secret in ("Jane Traveller", "+15551234567", "jane@example.com"):
            assert secret not in caplog.text


class TestGuestLookupScope:
    """Tests for which reservations cost a guest lookup (T055)."""

    async def test_only_attributed_reservations_are_looked_up(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Untracked, dropped and guest-less stays cost nothing."""
        freezer.move_to(_NOW)
        tracked = _v3_res(
            "res-1",
            [_seg("listing-001", -1, 3)],
            guest=GuestyGuest(guest_id="guest-1"),
        )
        untracked = _v3_res(
            "res-2",
            [_seg("listing-999", -1, 3)],
            guest=GuestyGuest(guest_id="guest-2"),
        )
        altered = _v3_res(
            "res-3",
            [_seg("listing-001", 1, 2)],
            status="alteration",
            guest=GuestyGuest(guest_id="guest-3"),
        )
        far_away = _v3_res(
            "res-4",
            [_seg("listing-001", 400, 402)],
            guest=GuestyGuest(guest_id="guest-4"),
        )
        no_guest = _v3_res("res-5", [_seg("listing-001", -1, 3)])
        coordinator = _build_coordinator(
            hass,
            [tracked, untracked, altered, far_away, no_guest],
            ["listing-001"],
            guest_result=GuestLookupResult(
                guests={"guest-1": GuestyGuest(guest_id="guest-1")},
            ),
        )

        await coordinator._async_update_data()

        resolve = cast(AsyncMock, coordinator.api_client.resolve_guests)
        resolve.assert_awaited_once()
        assert resolve.await_args is not None
        assert set(resolve.await_args.args[0]) == {"guest-1"}

    async def test_no_lookup_when_no_reservation_has_a_guest(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A refresh with no guest ids issues no lookup at all."""
        freezer.move_to(_NOW)
        reservation = _v3_res("res-1", [_seg("listing-001", -1, 3)])
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
            guest_result=GuestLookupResult(),
        )

        await coordinator._async_update_data()

        cast(
            AsyncMock,
            coordinator.api_client.resolve_guests,
        ).assert_not_awaited()

    async def test_resolved_guest_is_published(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A resolved guest replaces the id-only placeholder."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-1",
            [_seg("listing-001", -1, 3)],
            guest=GuestyGuest(guest_id="guest-1"),
        )
        resolved = GuestyGuest(
            full_name="Jane Traveller",
            phone="+15551234567",
            email="jane@example.com",
            guest_id="guest-1",
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
            guest_result=GuestLookupResult(guests={"guest-1": resolved}),
        )

        data = await coordinator._async_update_data()

        assert data["listing-001"][0].guest == resolved

    async def test_unresolved_guest_publishes_the_reservation(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A deferred or missing guest still publishes the stay."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-1",
            [_seg("listing-001", -1, 3)],
            guest=GuestyGuest(guest_id="guest-1"),
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
            guest_result=GuestLookupResult(deferrals=1),
        )

        data = await coordinator._async_update_data()

        published = data["listing-001"][0]
        assert published.id == "res-1"
        assert published.guest == GuestyGuest(guest_id="guest-1")

    async def test_guest_lookup_error_never_fails_the_refresh(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An exception from the cache degrades only the guest."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-1",
            [_seg("listing-001", -1, 3)],
            guest=GuestyGuest(guest_id="guest-1"),
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
            guest_error=GuestyConnectionError("offline"),
        )

        data = await coordinator._async_update_data()

        assert [r.id for r in data["listing-001"]] == ["res-1"]

    async def test_untranslated_guest_error_is_contained(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An error the client never wraps still cannot escape."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-1",
            [_seg("listing-001", -1, 3)],
            guest=GuestyGuest(guest_id="guest-1"),
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
            guest_error=httpx.ReadError("connection reset"),
        )

        data = await coordinator._async_update_data()

        assert [r.id for r in data["listing-001"]] == ["res-1"]

    async def test_legacy_path_issues_no_guest_lookup(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """The legacy path keeps its embedded guest untouched."""
        freezer.move_to(_NOW)
        embedded = GuestyGuest(
            full_name="Jane Traveller",
            guest_id="guest-1",
        )
        reservation = _legacy_res("res-1", "listing-001", -1, 3)
        reservation = replace(reservation, guest=embedded)
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
        )
        cast(
            AsyncMock,
            coordinator.api_client,
        ).reservations_api = RESERVATIONS_API_LEGACY

        data = await coordinator._async_update_data()

        assert data["listing-001"][0].guest == embedded
        cast(
            AsyncMock,
            coordinator.api_client.resolve_guests,
        ).assert_not_awaited()

    async def test_diagnostics_report_guest_counters(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The FR-042 line carries the guest cache counters."""
        freezer.move_to(_NOW)
        reservation = _v3_res(
            "res-1",
            [_seg("listing-001", -1, 3)],
            guest=GuestyGuest(guest_id="guest-1"),
        )
        coordinator = _build_coordinator(
            hass,
            [reservation],
            ["listing-001"],
            guest_result=GuestLookupResult(
                guests={
                    "guest-1": GuestyGuest(
                        full_name="Jane Traveller",
                        phone="+15551234567",
                        email="jane@example.com",
                        guest_id="guest-1",
                    ),
                },
                hits=3,
                lookups=1,
                failures=2,
                deferrals=4,
            ),
        )

        with caplog.at_level(
            logging.DEBUG,
            logger="custom_components.guesty.coordinator",
        ):
            await coordinator._async_update_data()

        lines = [
            record.getMessage()
            for record in caplog.records
            if "guest_hits=" in record.getMessage()
        ]
        assert len(lines) == 1
        assert "guest_hits=3" in lines[0]
        assert "guest_lookups=1" in lines[0]
        assert "guest_failures=2" in lines[0]
        assert "guest_deferrals=4" in lines[0]
        for secret in ("Jane Traveller", "+15551234567", "jane@example.com"):
            assert secret not in caplog.text


class TestNoFolioOrPaymentsRequests:
    """No financial resource is ever contacted (T088, FR-043)."""

    @staticmethod
    def _client(path: str) -> GuestyApiClient:
        """Build a real API client on one reservation path.

        Args:
            path: The reservation path to select.

        Returns:
            A client whose HTTP calls respx can observe.
        """
        http = httpx.AsyncClient()
        return GuestyApiClient(
            token_manager=GuestyTokenManager(
                client_id="test-client-id",
                client_secret="test-client-secret",
                http_client=http,
                storage=FakeTokenStorage(),
                refresh_buffer=0,
            ),
            http_client=http,
            reservations_api=path,
        )

    async def _refresh(
        self,
        hass: HomeAssistant,
        path: str,
        page: dict[str, object],
        endpoint: str,
    ) -> list[str]:
        """Run one full refresh and report the URLs it requested.

        Args:
            hass: Home Assistant instance.
            path: The reservation path to run.
            page: The reservation page the endpoint answers with.
            endpoint: The reservation endpoint of that path.

        Returns:
            Every URL the refresh requested, as a string.
        """
        entry = _make_entry()
        entry.add_to_hass(hass)
        listings_coordinator = AsyncMock()
        listings_coordinator.data = {"listing-001": _listing("listing-001")}
        coordinator = ReservationsCoordinator(
            hass=hass,
            entry=entry,
            api_client=self._client(path),
            listings_coordinator=listings_coordinator,
        )
        with respx.mock(assert_all_called=False) as router:
            router.post(TOKEN_URL).mock(
                return_value=httpx.Response(200, json=make_token_response()),
            )
            router.get(f"{BASE_URL}{endpoint}").mock(
                return_value=httpx.Response(200, json=page),
            )
            catch_all = router.route().mock(
                return_value=httpx.Response(200, json={}),
            )
            await coordinator._async_update_data()
            assert not catch_all.called
            return [str(call.request.url) for call in router.calls]

    async def test_v3_refresh_touches_no_financial_resource(
        self,
        hass: HomeAssistant,
    ) -> None:
        """The v3 path asks for no folio and no payments."""
        urls = await self._refresh(
            hass,
            RESERVATIONS_API_V3,
            make_v3_search_page([make_v3_reservation("res-001")]),
            RESERVATIONS_V3_SEARCH_ENDPOINT,
        )

        assert urls
        for url in urls:
            assert "guest-folio" not in url
            assert "payments" not in url

    async def test_legacy_refresh_touches_no_financial_resource(
        self,
        hass: HomeAssistant,
    ) -> None:
        """The rollback target asks for nothing extra either."""
        urls = await self._refresh(
            hass,
            RESERVATIONS_API_LEGACY,
            {"results": [], "count": 0, "limit": 100, "skip": 0},
            RESERVATIONS_ENDPOINT,
        )

        assert urls
        for url in urls:
            assert "guest-folio" not in url
            assert "payments" not in url


# ── Feature 014: accepted-refresh snapshot (T016) ───────────────────


def _snapshot_coordinator(
    hass: HomeAssistant,
    reservations: list[GuestyReservation],
    *,
    known_listing_ids: tuple[str, ...] = ("listing-001",),
    **fetch_counters: object,
) -> ReservationsCoordinator:
    """Build a coordinator whose fetch carries explicit returned IDs.

    Args:
        hass: Home Assistant instance.
        reservations: Reservations the API returns.
        known_listing_ids: Listing IDs the listings coordinator knows.
        **fetch_counters: Further fetch-result fields; by default
            ``returned_ids`` lists every reservation.

    Returns:
        The coordinator, with synchronous client helpers stubbed.
    """
    fetch_counters.setdefault("returned_ids", tuple(sorted(r.id for r in reservations)))
    coordinator = _build_coordinator(
        hass,
        reservations,
        list(known_listing_ids),
        fetch_counters=fetch_counters,
    )
    client = cast(AsyncMock, coordinator.api_client)
    client.acknowledge_absent_reservations = MagicMock()
    client.legacy_write_routing_available = True
    return coordinator


class TestAcceptedRefreshSnapshot:
    """The in-memory evidence of the last accepted refresh (T016)."""

    @pytest.mark.parametrize(
        "failure",
        ["update_failed", "identity_abort", "ambiguous", "search_rejected", "unstored"],
    )
    async def test_snapshot_recorded_only_on_accepted_refresh(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        failure: str,
    ) -> None:
        """Nothing is recorded when the refresh is not accepted."""
        freezer.move_to(_NOW)
        reservations = [_legacy_res("res-1", "listing-001", 1, 2)]
        reservations = [replace(reservations[0], confirmation_code="CONF-1")]
        coordinator = _snapshot_coordinator(hass, reservations)
        client = cast(AsyncMock, coordinator.api_client)
        await coordinator.identity.async_load()
        if failure == "update_failed":
            client.get_reservations.side_effect = GuestyConnectionError("down")
        elif failure == "search_rejected":
            client.get_reservations.side_effect = GuestyFilterRejectedError("no")
        elif failure == "ambiguous":
            twin = replace(reservations[0], id="res-2")
            client.get_reservations.return_value = make_fetch_result(
                [reservations[0], twin], returned_ids=("res-1", "res-2")
            )
        elif failure == "identity_abort":
            await coordinator.identity.async_store(
                IdentityBaseline(
                    path=coordinator.reservations_path,
                    continuity=CONTINUITY_VERIFIED,
                    codes={"CONF-1": "res-other"},
                ),
            )

        if failure == "unstored":
            with patch.object(
                coordinator.identity._store,
                "async_save",
                side_effect=OSError("disk full"),
            ):
                await coordinator.async_refresh()
            assert coordinator.last_update_success
        else:
            await coordinator.async_refresh()
            assert not coordinator.last_update_success

        assert coordinator._accepted_snapshot is None
        assert coordinator.accepted_refresh_snapshot() is None

    async def test_snapshot_bound_to_outcome_attempt(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Only the latest successful, matching attempt is valid."""
        freezer.move_to(_NOW)
        coordinator = _snapshot_coordinator(
            hass, [_legacy_res("res-1", "listing-001", 1, 2)]
        )

        await coordinator.async_refresh()
        snapshot = coordinator.accepted_refresh_snapshot()
        assert snapshot is not None
        assert snapshot.attempt == coordinator.write_miss_attempt_generation
        assert snapshot.path == coordinator.reservations_path

        coordinator._accepted_snapshot = replace(snapshot, attempt=snapshot.attempt - 1)
        assert coordinator.accepted_refresh_snapshot() is None
        coordinator._accepted_snapshot = snapshot

        hass.config_entries.async_update_entry(
            coordinator.config_entry,
            options={**coordinator.config_entry.options, CONF_PAST_DAYS: 7},
        )
        assert coordinator.accepted_refresh_snapshot() is None

    async def test_snapshot_invalid_after_failed_refresh(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A later failed attempt invalidates the earlier snapshot."""
        freezer.move_to(_NOW)
        coordinator = _snapshot_coordinator(
            hass, [_legacy_res("res-1", "listing-001", 1, 2)]
        )
        await coordinator.async_refresh()
        assert coordinator.accepted_refresh_snapshot() is not None

        cast(
            AsyncMock, coordinator.api_client
        ).get_reservations.side_effect = GuestyConnectionError("down")
        await coordinator.async_refresh()

        assert coordinator.accepted_refresh_snapshot() is None

    async def test_snapshot_invalid_for_other_client(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A replaced client invalidates the snapshot."""
        freezer.move_to(_NOW)
        coordinator = _snapshot_coordinator(
            hass, [_legacy_res("res-1", "listing-001", 1, 2)]
        )
        await coordinator.async_refresh()

        coordinator.api_client = AsyncMock()

        assert coordinator.accepted_refresh_snapshot() is None

    async def test_snapshot_replaced_wholesale_on_next_accepted_refresh(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A later accepted refresh replaces every field."""
        freezer.move_to(_NOW)
        first = replace(
            _legacy_res("res-1", "listing-001", 1, 2), confirmation_code="CONF-1"
        )
        second = replace(
            _legacy_res("res-2", "listing-001", 1, 2), confirmation_code="CONF-2"
        )
        coordinator = _snapshot_coordinator(hass, [first])
        await coordinator.async_refresh()
        before = coordinator.accepted_refresh_snapshot()
        assert before is not None

        cast(
            AsyncMock, coordinator.api_client
        ).get_reservations.return_value = make_fetch_result(
            [second], returned_ids=("res-2",)
        )
        await coordinator.async_refresh()
        after = coordinator.accepted_refresh_snapshot()

        assert after is not None
        assert after.attempt > before.attempt
        assert set(after.records) == {"res-2"}
        assert dict(after.observed_codes) == {"CONF-2": "res-2"}
        assert after.returned_ids == frozenset({"res-2"})

    async def test_snapshot_cleared_on_shutdown(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Shutdown drops the snapshot."""
        freezer.move_to(_NOW)
        coordinator = _snapshot_coordinator(
            hass, [_legacy_res("res-1", "listing-001", 1, 2)]
        )
        await coordinator.async_refresh()
        assert coordinator._accepted_snapshot is not None

        await coordinator.async_shutdown()

        assert coordinator._accepted_snapshot is None
        assert coordinator.accepted_refresh_snapshot() is None

    async def test_record_facts(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Each record carries its code kind, hold and listing pairs."""
        freezer.move_to(_NOW)
        reservations = [
            _legacy_res("res-none", "listing-001", 1, 2),
            replace(
                _legacy_res("res-empty", "listing-001", 1, 2),
                confirmation_code="",
            ),
            _v3_res(
                "res-string",
                [
                    _seg("unit-1", 1, 2, parent="listing-001"),
                    _seg("listing-002", 2, 3),
                ],
            ),
            replace(
                _legacy_res("res-invalid", "listing-001", 1, 2),
                confirmation_code=123,  # type: ignore[arg-type]
            ),
            replace(
                _legacy_res("res-hold", "listing-001", 1, 2),
                status="alteration",
                confirmation_code="CONF-HOLD",
            ),
        ]
        coordinator = _snapshot_coordinator(
            hass, reservations, known_listing_ids=("listing-001", "listing-002")
        )

        await coordinator.async_refresh()
        snapshot = coordinator.accepted_refresh_snapshot()

        assert snapshot is not None
        records = snapshot.records
        assert {i: r.code_kind for i, r in records.items()} == {
            "res-none": "none",
            "res-empty": "empty",
            "res-string": "string",
            "res-invalid": "invalid",
            "res-hold": "string",
        }
        assert {i for i, r in records.items() if r.hold} == {"res-hold"}
        assert records["res-string"].listing_ids == frozenset(
            {("unit-1", "listing-001"), ("listing-002", None)}
        )
        assert records["res-none"].listing_ids == frozenset({("listing-001", None)})
        assert dict(snapshot.observed_codes) == {"CONF-res-string": "res-string"}

    @pytest.mark.parametrize(
        ("where", "value"),
        [
            ("segment", ["listing-x"]),
            ("segment", {"id": "listing-x"}),
            ("top", ["listing-x"]),
            ("top", {"id": "listing-x"}),
        ],
    )
    async def test_malformed_listing_ids_mark_record_unverifiable(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        where: str,
        value: object,
    ) -> None:
        """A non-string listing reference makes the pairs unverifiable."""
        freezer.move_to(_NOW)
        if where == "segment":
            segment = GuestyStaySegment.from_api_dict(
                make_v3_segment(listingId="unit-1", parentListingId=value)
            )
            assert segment is not None
            assert segment.parent_listing_id == value
            bad = _v3_res("res-bad", [segment])
            known: tuple[str, ...] = ("listing-001",)
        else:
            bad = replace(
                _legacy_res("res-bad", "listing-001", 1, 2),
                listing_id=value,  # type: ignore[arg-type]
            )
            known = ()
        good = _legacy_res("res-good", "listing-001", 1, 2)
        coordinator = _snapshot_coordinator(hass, [bad, good], known_listing_ids=known)

        await coordinator.async_refresh()

        assert coordinator.last_update_success
        snapshot = coordinator.accepted_refresh_snapshot()
        assert snapshot is not None
        assert snapshot.records["res-bad"].listing_ids is None
        assert snapshot.records["res-good"].listing_ids == frozenset(
            {("listing-001", None)}
        )

    async def test_v3_flag_comes_from_returned_ids_not_is_v3(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A republished retained v3 record is not a v3 record."""
        freezer.move_to(_NOW)
        returned = _v3_res("res-v3", [_seg("listing-001", 1, 2)], is_v3=True)
        retained = _v3_res("res-retained", [_seg("listing-001", 1, 2)], is_v3=True)
        coordinator = _snapshot_coordinator(
            hass,
            [returned, retained],
            returned_ids=("res-v3",),
            fallback_sourced=("res-retained",),
        )

        await coordinator.async_refresh()
        snapshot = coordinator.accepted_refresh_snapshot()

        assert snapshot is not None
        assert snapshot.records["res-v3"].v3
        assert not snapshot.records["res-retained"].v3

    async def test_observed_codes_exceed_baseline_bound(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """The snapshot holds every code, not the bounded baseline."""
        freezer.move_to(_NOW)
        base = _legacy_res("res-0", "listing-001", 1, 2)
        reservations = [
            replace(base, id=f"res-{index}", confirmation_code=f"CONF-{index}")
            for index in range(MAX_BASELINE_CODES + 1)
        ]
        coordinator = _snapshot_coordinator(hass, reservations, known_listing_ids=())

        await coordinator.async_refresh()
        snapshot = coordinator.accepted_refresh_snapshot()

        assert snapshot is not None
        assert len(snapshot.observed_codes) == MAX_BASELINE_CODES + 1

    async def test_fallback_observed_codes_ignore_status_filter_but_skip_holds_and_empty(  # noqa: E501
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Out-of-selection legacy codes count; holds and blanks do not."""
        freezer.move_to(_NOW)
        base = _legacy_res("res-0", "listing-001", 1, 2)
        observed = (
            replace(base, id="res-cancel", status="canceled", confirmation_code="C1"),
            replace(base, id="res-hold", status="alteration", confirmation_code="C2"),
            replace(base, id="res-blank", confirmation_code=""),
        )
        coordinator = _snapshot_coordinator(
            hass, [base], observed_reservations=observed
        )

        await coordinator.async_refresh()
        snapshot = coordinator.accepted_refresh_snapshot()

        assert snapshot is not None
        assert dict(snapshot.fallback_observed_codes) == {"C1": "res-cancel"}

    async def test_fallback_sets_copied(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Fallback provenance and the rejected IDs are copied."""
        freezer.move_to(_NOW)
        served = _legacy_res("res-served", "listing-001", 1, 2)
        coordinator = _snapshot_coordinator(
            hass,
            [served],
            returned_ids=("res-rejected",),
            rejected_ids=("res-rejected",),
            fallback_served=("res-served",),
            fallback_sourced=("res-served",),
            fallback_absent=("res-gone",),
            fallback_observed=("res-served", "res-out"),
        )

        await coordinator.async_refresh()
        snapshot = coordinator.accepted_refresh_snapshot()

        assert snapshot is not None
        assert snapshot.rejected_ids == frozenset({"res-rejected"})
        assert snapshot.fallback_served == frozenset({"res-served"})
        assert snapshot.fallback_sourced == frozenset({"res-served"})
        assert snapshot.fallback_absent == frozenset({"res-gone"})
        assert snapshot.fallback_observed == frozenset({"res-served", "res-out"})

    async def test_repr_contains_no_codes(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """No confirmation code appears in the snapshot's repr."""
        freezer.move_to(_NOW)
        base = _legacy_res("res-1", "listing-001", 1, 2)
        coordinator = _snapshot_coordinator(
            hass,
            [replace(base, confirmation_code="SECRET-A")],
            observed_reservations=(
                replace(base, id="res-2", confirmation_code="SECRET-B"),
            ),
        )

        await coordinator.async_refresh()
        snapshot = coordinator.accepted_refresh_snapshot()

        assert snapshot is not None
        rendered = repr(snapshot)
        assert "SECRET" not in rendered
        assert "res-1" in rendered


# ── Feature 013: conflict-only evidence wiring (T020) ───────────────


def _coded(res_id: str, code: str | None = None) -> GuestyReservation:
    """Build a coded, in-window legacy-shaped reservation.

    Args:
        res_id: Reservation identifier.
        code: Its confirmation code; ``CONF-<id>`` when None.

    Returns:
        The reservation.
    """
    return replace(
        _legacy_res(res_id, "listing-001", 1, 2),
        confirmation_code=code or f"CONF-{res_id}",
    )


def _evidence_coordinator(
    hass: HomeAssistant,
    *fetches: ReservationFetchResult,
    path: str = RESERVATIONS_API_V3,
    entry: MockConfigEntry | None = None,
) -> ReservationsCoordinator:
    """Build a coordinator over canned fetches on one path.

    Args:
        hass: Home Assistant instance.
        *fetches: The fetch results, one per refresh; the last repeats.
        path: The configured reservation path.
        entry: The config entry to reuse, as a reload would.

    Returns:
        The coordinator, with synchronous client helpers stubbed.
    """
    if entry is None:
        entry = _make_entry(options={CONF_RESERVATIONS_API: path})
        entry.add_to_hass(hass)
    api_client = AsyncMock()
    api_client.reservations_api = path
    queue = list(fetches)

    async def _fetch(**_: object) -> ReservationFetchResult:
        """Return the next canned fetch, repeating the last."""
        return queue.pop(0) if len(queue) > 1 else queue[0]

    api_client.get_reservations = AsyncMock(side_effect=_fetch)
    api_client.acknowledge_absent_reservations = MagicMock()
    api_client.legacy_write_routing_available = True
    api_client.resolve_guests = AsyncMock(return_value=GuestLookupResult())
    listings = AsyncMock()
    listings.data = {"listing-001": _listing("listing-001")}
    return ReservationsCoordinator(
        hass=hass,
        entry=entry,
        api_client=api_client,
        listings_coordinator=listings,
    )


def _evidence_pairs(coordinator: ReservationsCoordinator) -> set[tuple[str, str]]:
    """Collect every conflict-only pair the coordinator would compare.

    Args:
        coordinator: The coordinator.

    Returns:
        ``(code, reservation_id)`` pairs.
    """
    evidence = coordinator.identity.conflict_evidence
    return {
        pair
        for stored in evidence.compare_maps(coordinator.reservations_path)
        for pair in stored.pairs
    }


class TestCoordinatorConflictEvidence:
    """Coordinator wiring of conflict-only evidence (T020, R7, R8)."""

    async def test_identity_reads_only_verified_records(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """Partial records feed the comparison as conflict-only pairs."""
        freezer.move_to(_NOW)
        partial = replace(_coded("res-2"), partial=True)
        rejected = (RejectedCode("res-2", "CONF-res-2"),)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1"), partial],
                rejected_ids=("res-2",),
                rejected_codes=rejected,
            ),
        )
        await coordinator.identity.async_load()

        with patch.object(
            coordinator.identity, "compare", wraps=coordinator.identity.compare
        ) as compare:
            await coordinator.async_refresh()

        assert coordinator.last_update_success
        records, *_ = compare.call_args.args
        assert [r.id for r in records] == ["res-1"]
        assert compare.call_args.kwargs["conflict_only"] == rejected
        baseline = coordinator.identity.baseline
        assert baseline is not None
        assert baseline.codes == {"CONF-res-1": "res-1"}
        assert _evidence_pairs(coordinator) == {("CONF-res-2", "res-2")}

    async def test_invalid_fallback_pair_is_stored_as_fallback(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, object],
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An ``_INVALID`` lookup's pair reaches the store as fallback."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1")],
                fallback_invalid_ids=("res-9",),
                rejected_codes=(RejectedCode("res-9", "CONF-9"),),
            ),
        )

        await coordinator.async_refresh()

        key = conflict_evidence_storage_key(coordinator.config_entry.entry_id)
        stored = cast(dict[str, Any], hass_storage[key])["data"]
        assert [
            (e["reservation_id"], e["code"], e["fallback"]) for e in stored["entries"]
        ] == [("res-9", "CONF-9", True)]

    @pytest.mark.parametrize("map_name", ["codes", "legacy_codes"])
    async def test_invalid_pair_conflicting_with_stored_map_aborts(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        map_name: str,
    ) -> None:
        """A fallback-invalid pair re-keying a stored code aborts."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1")],
                fallback_invalid_ids=("res-9",),
                rejected_codes=(RejectedCode("res-9", "CONF-9"),),
            ),
        )
        await coordinator.identity.async_load()
        await coordinator.identity.async_store(
            IdentityBaseline(
                path=RESERVATIONS_API_V3,
                continuity=CONTINUITY_VERIFIED,
                **{map_name: {"CONF-9": "res-other"}},  # type: ignore[arg-type]
            )
        )

        await coordinator.async_refresh()

        assert not coordinator.last_update_success
        assert coordinator.identity._ambiguous is True

    async def test_stored_invalid_pair_aborts_a_later_refresh(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """A stored ``_INVALID`` pair still decides the next refresh."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1")],
                fallback_invalid_ids=("res-9",),
                rejected_codes=(RejectedCode("res-9", "CONF-9"),),
            ),
            make_fetch_result([_coded("res-1"), _coded("res-other", "CONF-9")]),
        )
        await coordinator.async_refresh()
        assert coordinator.last_update_success

        await coordinator.async_refresh()

        assert not coordinator.last_update_success
        assert coordinator.identity._ambiguous is True

    async def test_rejected_hints_are_popped_not_retired(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """Rejected or invalid IDs lose their hint but are not absent."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-x")],
                rejected_ids=("res-1",),
                fallback_invalid_ids=("res-9",),
            ),
        )
        hint = CandidateHint(
            timing_status="known",
            check_in=(_NOW + timedelta(days=1)).isoformat(),
            check_out=(_NOW + timedelta(days=2)).isoformat(),
            observed_at=_NOW.isoformat(),
        )
        await coordinator.identity.async_load()
        await coordinator.identity.async_store(
            IdentityBaseline(
                path=RESERVATIONS_API_V3,
                continuity=CONTINUITY_VERIFIED,
                codes={"CONF-res-x": "res-x"},
                candidates={"res-1": hint, "res-9": hint},
            )
        )

        await coordinator.async_refresh()

        baseline = coordinator.identity.baseline
        assert baseline is not None
        assert "res-1" not in baseline.candidates
        assert "res-9" not in baseline.candidates
        client = cast(AsyncMock, coordinator.api_client)
        client.acknowledge_absent_reservations.assert_not_called()

    @pytest.mark.parametrize(
        "failure",
        ["none", "identity_abort", "after_check", "identity_save", "after_step2"],
    )
    async def test_routing_sets_follow_the_stored_baseline(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        failure: str,
    ) -> None:
        """Fallback routing changes only once the baseline is stored.

        An accepted refresh first stores a baseline that serves
        ``res-f`` through the fallback. The next refresh serves
        ``res-g`` instead; unless its baseline reaches storage, the
        routing sets keep following the stored ``res-f`` baseline.
        """
        freezer.move_to(_NOW)
        second = [_coded("res-1"), _coded("res-g")]
        if failure == "identity_abort":
            second.append(_coded("res-other", "CONF-res-1"))
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1"), _coded("res-f")],
                fallback_served=("res-f",),
                fallback_sourced=("res-f",),
            ),
            make_fetch_result(
                second,
                fallback_served=("res-g",),
                fallback_sourced=("res-g",),
            ),
        )
        identity = coordinator.identity
        await identity.async_load()
        await identity.async_store(
            IdentityBaseline(path=RESERVATIONS_API_V3, continuity=CONTINUITY_VERIFIED)
        )
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.fallback_served_ids == frozenset({"res-f"})
        assert coordinator.fallback_sourced_ids == frozenset({"res-f"})
        save = identity._store.async_save

        async def _save_then_fail(data: object) -> None:
            """Write the baseline, then fail with a non-OSError."""
            await save(data)  # type: ignore[arg-type]
            raise RuntimeError("after step 2")

        patches: dict[str, AbstractContextManager[object]] = {
            "after_check": patch.object(
                coordinator, "_resolve_guests", side_effect=RuntimeError("boom")
            ),
            "identity_save": patch.object(
                identity._store, "async_save", side_effect=OSError("disk full")
            ),
            "after_step2": patch.object(identity._store, "async_save", _save_then_fail),
        }
        with patches.get(failure, patch.object(coordinator, "_identity_logged_path")):
            await coordinator.async_refresh()

        if failure == "none":
            assert coordinator.last_update_success
            assert coordinator.fallback_served_ids == frozenset({"res-g"})
            assert coordinator.fallback_sourced_ids == frozenset({"res-g"})
            return
        assert coordinator.fallback_served_ids == frozenset({"res-f"})
        assert coordinator.fallback_sourced_ids == frozenset({"res-f"})
        if failure == "identity_abort":
            assert coordinator.last_update_success is False
            assert identity.write_refusal("res-1") == REFUSAL_AMBIGUOUS

    async def test_write_during_step_three_uses_new_routing(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """Routing is adopted before the retirement save awaits."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1")],
                rejected_ids=("res-x",),
                rejected_codes=(RejectedCode("res-x", "CONF-res-x"),),
            ),
            make_fetch_result(
                [_coded("res-1"), _coded("res-x"), _coded("res-f")],
                fallback_served=("res-f",),
                fallback_sourced=("res-f",),
            ),
        )
        await coordinator.async_refresh()
        evidence = coordinator.identity.conflict_evidence
        save = evidence._store.async_save
        seen: list[frozenset[str]] = []

        async def _save(data: object) -> None:
            """Capture the routing set each evidence save sees."""
            seen.append(coordinator.fallback_served_ids)
            await save(data)  # type: ignore[arg-type]

        with patch.object(evidence._store, "async_save", _save):
            await coordinator.async_refresh()

        assert seen == [frozenset(), frozenset({"res-f"})]
        assert _evidence_pairs(coordinator) == set()

    async def test_last_fallback_counters_stay_live(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """An aborted refresh still reports its fallback counters."""
        freezer.move_to(_NOW)
        counters = FallbackCounters(attempted=2, failed=1)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1"), _coded("res-2", "CONF-res-1")],
                fallback=counters,
            ),
        )

        await coordinator.async_refresh()

        assert not coordinator.last_update_success
        assert coordinator.last_fallback_counters == counters

    async def test_repeated_failures_add_no_lookups(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """Aborted refreshes offer the same fallback candidates."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1"), _coded("res-2", "CONF-res-1")],
                fallback_served=("res-f",),
                fallback_sourced=("res-f",),
            ),
        )

        for _ in range(3):
            await coordinator.async_refresh()

        client = cast(AsyncMock, coordinator.api_client)
        offered = [
            c.kwargs["candidates"] for c in client.get_reservations.call_args_list
        ]
        assert len(offered) == 3
        assert all(candidates == offered[0] for candidates in offered)
        assert coordinator.fallback_served_ids == frozenset()

    async def test_past_days_supplier_follows_options(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """A wider window revalidates without a reload."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result([_coded("res-1")]),
            path=RESERVATIONS_API_LEGACY,
        )
        await coordinator.async_refresh()
        assert coordinator.identity.write_refusal("res-1") is None

        hass.config_entries.async_update_entry(
            coordinator.config_entry,
            options={**coordinator.config_entry.options, CONF_PAST_DAYS: 60},
        )
        assert coordinator.identity.write_refusal("res-1") == REFUSAL_REVALIDATING

        await coordinator.async_refresh()
        assert coordinator.identity.write_refusal("res-1") is None

    async def test_conflict_evidence_is_the_014_adapter_target(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """014 reads ``coordinator.identity.conflict_evidence``."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1")],
                rejected_ids=("res-2",),
                rejected_codes=(RejectedCode("res-2", "CONF-res-2"),),
            ),
            path=RESERVATIONS_API_LEGACY,
        )
        evidence = coordinator.identity.conflict_evidence
        assert isinstance(evidence, ConflictOnlyEvidence)
        assert evidence.available() is False

        await coordinator.async_refresh()

        assert evidence.available() is True
        assert evidence.codes_for("res-2") == frozenset({"CONF-res-2"})
        assert evidence.ids_for("CONF-res-2") == frozenset({"res-2"})

    async def test_source_switch_reload_fails_closed(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """A reload onto the other source reuses nothing unproven."""
        freezer.move_to(_NOW)
        legacy = _evidence_coordinator(
            hass,
            make_fetch_result([_coded("res-1"), _coded("res-2")]),
            path=RESERVATIONS_API_LEGACY,
        )
        await legacy.async_refresh()
        assert legacy.identity.write_refusal("res-1") is None
        assert legacy.identity.baseline is not None
        await legacy.identity.async_store(
            replace(legacy.identity.baseline, bootstrap_attempted=True),
        )
        entry = legacy.config_entry
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_RESERVATIONS_API: RESERVATIONS_API_V3}
        )

        v3 = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1")],
                rejected_ids=("res-3",),
                rejected_codes=(RejectedCode("res-3", "CONF-res-3"),),
            ),
            entry=entry,
        )
        await v3.identity.async_load()

        assert v3.fallback_served_ids == frozenset()
        assert v3.fallback_sourced_ids == frozenset()
        assert v3.identity.write_refusal("res-1") == REFUSAL_REVALIDATING

        await v3.async_refresh()

        client = cast(AsyncMock, v3.api_client)
        client.acknowledge_absent_reservations.assert_not_called()
        assert v3.identity.write_refusal("res-1") is None
        refusal = v3.identity.classify_write_refusal("res-2")
        assert refusal is not None
        assert refusal.missing_current_code is True
        rejected = v3.identity.classify_write_refusal("res-3")
        assert rejected is not None
        assert rejected.missing_current_code is True


def _timed_listing(
    listing_id: str,
    *,
    timezone: str = "UTC",
    check_in_time: str | None = "15:00",
    check_out_time: str | None = "11:00",
) -> GuestyListing:
    """Build a listing with explicit timing metadata.

    Args:
        listing_id: The listing identifier.
        timezone: The listing timezone; empty for the model default.
        check_in_time: Default local check-in time, or None.
        check_out_time: Default local check-out time, or None.

    Returns:
        The parsed listing.
    """
    listing = GuestyListing.from_api_dict(
        make_listing_dict(
            _id=listing_id,
            timezone=timezone,
            defaultCheckInTime=check_in_time,
            defaultCheckOutTime=check_out_time,
        ),
    )
    assert listing is not None
    return listing


def _dated_seg(
    listing_id: str,
    check_in_local: str,
    check_out_local: str,
    *,
    position: int = 0,
    guests: int | None = 2,
) -> GuestyStaySegment:
    """Build a verified v3 segment carrying listing-local dates only.

    Args:
        listing_id: Listing the segment belongs to.
        check_in_local: Listing-local check-in date.
        check_out_local: Listing-local check-out date.
        position: Raw position in the source ``stay`` array.
        guests: Party size of the segment.

    Returns:
        The unresolved segment, as the v3 source builds it.
    """
    return GuestyStaySegment(
        listing_id=listing_id,
        check_in=None,
        check_out=None,
        check_in_local=check_in_local,
        check_out_local=check_out_local,
        guests_count=guests,
        raw_position=position,
    )


def _dated_v3(
    res_id: str,
    segments: list[GuestyStaySegment],
    *,
    status: str = "confirmed",
    raw_stay_count: int | None = None,
    partial: bool = False,
) -> GuestyReservation:
    """Build a v3 record shaped like ``from_v3_api_dict`` output.

    Args:
        res_id: Reservation identifier.
        segments: The verified segments, in raw order.
        status: Mapped reservation status.
        raw_stay_count: Entries in the raw ``stay`` array.
        partial: Whether any raw segment was rejected.

    Returns:
        The record; a partial one has no reservation-level span.
    """
    return GuestyReservation(
        id=res_id,
        listing_id=segments[0].listing_id,
        status=status,
        check_in=None,
        check_out=None,
        confirmation_code=f"CONF-{res_id}",
        check_in_local=None if partial else segments[0].check_in_local,
        check_out_local=None if partial else segments[-1].check_out_local,
        guests_count=None if partial else segments[0].guests_count,
        is_v3=True,
        raw_stay_count=raw_stay_count or len(segments),
        partial=partial,
        stay=tuple(segments),
    )


def _published_coordinator(
    hass: HomeAssistant,
    reservations: list[GuestyReservation],
    listings: list[GuestyListing],
    *,
    past_days: int = 30,
    future_days: int = 30,
) -> ReservationsCoordinator:
    """Build a coordinator over canned records and timing listings.

    Args:
        hass: Home Assistant instance.
        reservations: Records each refresh returns.
        listings: Tracked listings, which also carry the timing data.
        past_days: Configured past window.
        future_days: Configured future window.

    Returns:
        The coordinator, with synchronous client helpers stubbed.
    """
    entry = _make_entry(
        options={CONF_PAST_DAYS: past_days, CONF_FUTURE_DAYS: future_days},
    )
    entry.add_to_hass(hass)
    coordinator = _build_coordinator(
        hass,
        reservations,
        [],
        entry=entry,
        fetch_counters={
            "returned_ids": tuple(sorted(r.id for r in reservations)),
        },
    )
    by_id = {listing.id: listing for listing in listings}
    listings_coordinator = cast(AsyncMock, coordinator.listings_coordinator)
    listings_coordinator.data = by_id
    listings_coordinator.timing_listings = by_id
    client = cast(AsyncMock, coordinator.api_client)
    client.acknowledge_absent_reservations = MagicMock()
    client.legacy_write_routing_available = True
    return coordinator


def _published(
    data: dict[str, list[GuestyReservation]],
    listing_id: str,
    res_id: str,
) -> GuestyReservation:
    """Return the one projection of a reservation on a listing.

    Args:
        data: Published coordinator data.
        listing_id: The listing to read.
        res_id: The reservation identifier.

    Returns:
        The projection.
    """
    matches = [r for r in data.get(listing_id, []) if r.id == res_id]
    assert len(matches) == 1, (listing_id, res_id, data)
    return matches[0]


class TestVerifiedPublication:
    """Verified-timezone expiry, uncertainty and window rules (T025)."""

    def test_verified_timezone_predicate(self) -> None:
        """Only an explicit, loadable zone is verified (R4 decision 1)."""
        from custom_components.guesty.coordinator import _verified_timezone

        utc = ZoneInfo("UTC")
        zones: dict[str, ZoneInfo | None] = {"UTC": utc, "Not/AZone": None}
        explicit_utc = _timed_listing("listing-001", timezone="UTC")
        model_default = _timed_listing("listing-001", timezone="")
        invalid = _timed_listing("listing-001", timezone="Not/AZone")
        unloaded = _timed_listing("listing-001", timezone="America/New_York")

        assert model_default.timezone == "UTC"
        assert not model_default.timezone_explicit
        assert _verified_timezone(explicit_utc, zones) is utc
        assert _verified_timezone(model_default, zones) is None
        assert _verified_timezone(invalid, zones) is None
        assert _verified_timezone(unloaded, zones) is None
        assert _verified_timezone(None, zones) is None

    @pytest.mark.parametrize(
        "shape",
        [
            "single_v3_exact",
            "single_v3_date_only",
            "single_v3_local_day_ahead",
            "multi_v3_exact",
            "multi_v3_date_only",
            "legacy",
        ],
    )
    async def test_past_confirmed_stay_expires(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        shape: str,
    ) -> None:
        """A conclusively past stay is history, not current (FR-004)."""
        freezer.move_to(_NOW)
        if shape == "legacy":
            listings = [_timed_listing("listing-001")]
            reservation = replace(
                _legacy_res("res-past", "listing-001", -5, -3),
                confirmation_code="CONF-res-past",
            )
        elif shape.startswith("multi"):
            times = ("15:00", "11:00") if shape == "multi_v3_exact" else (None, None)
            listings = [
                _timed_listing(
                    listing_id,
                    check_in_time=times[0],
                    check_out_time=times[1],
                )
                for listing_id in ("listing-001", "listing-002")
            ]
            reservation = _dated_v3(
                "res-past",
                [
                    _dated_seg("listing-002", "2026-06-08", "2026-06-10"),
                    _dated_seg(
                        "listing-001",
                        "2026-06-10",
                        "2026-06-12",
                        position=1,
                    ),
                ],
            )
        else:
            check_out_local = "2026-06-12"
            if shape == "single_v3_exact":
                listing = _timed_listing("listing-001")
            elif shape == "single_v3_date_only":
                listing = _timed_listing(
                    "listing-001",
                    check_in_time=None,
                    check_out_time=None,
                )
            else:
                # Local time is already 2026-06-16 at Kiritimati (+14).
                listing = _timed_listing(
                    "listing-001",
                    timezone="Pacific/Kiritimati",
                    check_in_time=None,
                    check_out_time=None,
                )
                check_out_local = "2026-06-15"
            listings = [listing]
            reservation = _dated_v3(
                "res-past",
                [_dated_seg("listing-001", "2026-06-10", check_out_local)],
            )
        coordinator = _published_coordinator(hass, [reservation], listings)

        data = await coordinator._async_update_data()

        projection = _published(data, "listing-001", "res-past")
        assert projection.status == "checked_out"
        assert projection.reservation_status is None

    @pytest.mark.parametrize("shape", ["single", "multi", "local_day_ahead"])
    async def test_checkout_day_is_uncertain(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        shape: str,
    ) -> None:
        """A date-only checkout on the local day is uncertain (FR-004a)."""
        freezer.move_to(_NOW)
        timezone = "Pacific/Kiritimati" if shape == "local_day_ahead" else "UTC"
        listings = [
            _timed_listing(
                listing_id,
                timezone=timezone,
                check_in_time=None,
                check_out_time=None,
            )
            for listing_id in ("listing-001", "listing-002")
        ]
        if shape == "multi":
            segments = [
                _dated_seg("listing-002", "2026-06-10", "2026-06-12"),
                _dated_seg("listing-001", "2026-06-12", "2026-06-15", position=1),
            ]
        elif shape == "single":
            segments = [_dated_seg("listing-001", "2026-06-12", "2026-06-15")]
        else:
            segments = [_dated_seg("listing-001", "2026-06-13", "2026-06-16")]
        coordinator = _published_coordinator(
            hass,
            [_dated_v3("res-today", segments)],
            listings,
        )

        data = await coordinator._async_update_data()

        projection = _published(data, "listing-001", "res-today")
        assert projection.status == "unknown"
        assert projection.reservation_status == "confirmed"
        assert projection.timing_status == "unknown"

    async def test_unverified_timezone_expiry_bound(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Without a verified zone a checkout past in every zone expires.

        At 12:00 UTC on 06-15 every real zone is already past 06-14,
        so that checkout has ended, while 06-20 is ahead everywhere
        and stays an unmarked uncertain candidate (016 FR-004).
        """
        freezer.move_to(_NOW)
        listing = _timed_listing("listing-001", timezone="")
        records = [
            _dated_v3(
                "res-expired",
                [_dated_seg("listing-001", "2026-06-10", "2026-06-13")],
            ),
            _dated_v3(
                "res-boundary",
                [_dated_seg("listing-001", "2026-06-10", "2026-06-14")],
            ),
            _dated_v3(
                "res-ahead",
                [_dated_seg("listing-001", "2026-06-14", "2026-06-20")],
            ),
        ]
        coordinator = _published_coordinator(hass, records, [listing])

        data = await coordinator._async_update_data()

        for res_id in ("res-expired", "res-boundary"):
            expired = _published(data, "listing-001", res_id)
            assert expired.status == "checked_out"
            assert expired.reservation_status is None
            assert expired.checkout_indeterminate is False
        uncertain = _published(data, "listing-001", "res-ahead")
        assert uncertain.status == "unknown"
        assert uncertain.reservation_status == "confirmed"
        assert uncertain.timing_status == "unknown"
        assert uncertain.checkout_indeterminate is False

    async def test_unverified_timezone_window_is_conclusive(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An inconclusive stay is unpublished yet writable (R4 d8, R11)."""
        freezer.move_to(_NOW)
        listing = _timed_listing("listing-001", timezone="")
        inside = {
            "res-in-low": ("2026-06-12", "2026-06-14"),
            "res-in-high": ("2026-06-19", "2026-06-21"),
        }
        inconclusive = {
            "res-out-low": ("2026-06-11", "2026-06-13"),
            "res-out-high": ("2026-06-20", "2026-06-22"),
        }
        records = [
            _dated_v3(res_id, [_dated_seg("listing-001", *dates)])
            for res_id, dates in {**inside, **inconclusive}.items()
        ]
        coordinator = _published_coordinator(
            hass,
            records,
            [listing],
            past_days=2,
            future_days=5,
        )
        await coordinator.identity.async_load()
        # A previously verified v3 entry; a fresh one stays
        # unconfirmed until legacy evidence exists (FR-031d), which
        # would refuse every write regardless of publication.
        await coordinator.identity.async_store(
            IdentityBaseline(
                path=coordinator.reservations_path,
                continuity=CONTINUITY_VERIFIED,
                bootstrap_attempted=True,
            )
        )

        await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert {r.id for r in coordinator.data["listing-001"]} == set(inside)
        snapshot = coordinator.accepted_refresh_snapshot()
        assert snapshot is not None
        assert set(snapshot.records) == set(inside) | set(inconclusive)
        assert coordinator.identity.conflict_evidence.state == EVIDENCE_READY
        for res_id in (*inside, *inconclusive):
            assert coordinator.identity.write_refusal(res_id) is None

    async def test_partial_stay_projection(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Only verified segments of a partial record count (FR-005b)."""
        freezer.move_to(_NOW)
        listings = [
            _timed_listing("listing-001"),
            _timed_listing("listing-002"),
        ]
        single = _dated_v3(
            "res-single",
            [
                _dated_seg(
                    "listing-001",
                    "2026-06-10",
                    "2026-06-12",
                    position=1,
                    guests=3,
                ),
            ],
            raw_stay_count=2,
            partial=True,
        )
        gap = _dated_v3(
            "res-gap",
            [
                _dated_seg("listing-001", "2026-06-01", "2026-06-03"),
                _dated_seg("listing-002", "2026-07-20", "2026-07-25", position=2),
            ],
            raw_stay_count=3,
            partial=True,
        )
        handoff = _dated_v3(
            "res-handoff",
            [
                _dated_seg("listing-002", "2026-06-14", "2026-06-16"),
                _dated_seg("listing-001", "2026-06-16", "2026-06-18", position=2),
            ],
            raw_stay_count=3,
            partial=True,
        )
        coordinator = _published_coordinator(
            hass,
            [single, gap, handoff],
            listings,
            past_days=5,
            future_days=5,
        )

        resolved = await coordinator._resolve_v3_reservations((handoff,))
        assert resolved[0].check_in is None
        assert resolved[0].check_out is None
        assert resolved[0].check_in_local is None
        assert resolved[0].check_out_local is None
        assert resolved[0].guests_count is None

        data = await coordinator._async_update_data()

        projection = _published(data, "listing-001", "res-single")
        assert projection.status == "checked_out"
        assert projection.check_in == datetime(2026, 6, 10, 15, tzinfo=UTC)
        assert projection.check_out == datetime(2026, 6, 12, 11, tzinfo=UTC)
        assert projection.nights_count == 2
        assert projection.guests_count == 3
        assert all(r.id != "res-gap" for rows in data.values() for r in rows)
        destination = _published(data, "listing-001", "res-handoff")
        assert destination.check_in == datetime(2026, 6, 16, 15, tzinfo=UTC)

    def test_unrecognized_status_from_sources_is_never_published(self) -> None:
        """Neither source can produce an unrecognized status (FR-005)."""
        from custom_components.guesty.api.validation import assess_legacy_record

        assert (
            GuestyReservation.from_v3_api_dict(
                make_v3_reservation("res-001", status="mystery"),
            )
            is None
        )
        assert not assess_legacy_record(
            make_reservation_dict(status="mystery"),
        ).accepted

    async def test_verified_exact_instants_and_dst_handling_unchanged(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Baseline: verified exact instants and gap or fold refusal."""
        freezer.move_to(datetime(2026, 3, 1, 12, tzinfo=UTC))
        new_york = ZoneInfo("America/New_York")
        gap_listing = _timed_listing(
            "listing-001",
            timezone="America/New_York",
            check_in_time="02:30",
        )
        fold_listing = _timed_listing(
            "listing-002",
            timezone="America/New_York",
            check_in_time="01:30",
        )
        records = [
            _dated_v3(
                "res-normal",
                [_dated_seg("listing-001", "2026-03-03", "2026-03-05")],
            ),
            _dated_v3(
                "res-gap",
                [_dated_seg("listing-001", "2026-03-08", "2026-03-10")],
            ),
            _dated_v3(
                "res-fold",
                [_dated_seg("listing-002", "2026-11-01", "2026-11-03")],
            ),
        ]
        coordinator = _published_coordinator(
            hass,
            records,
            [gap_listing, fold_listing],
            future_days=365,
        )

        data = await coordinator._async_update_data()

        normal = _published(data, "listing-001", "res-normal")
        assert normal.check_in == datetime(2026, 3, 3, 2, 30, tzinfo=new_york)
        assert normal.check_out == datetime(2026, 3, 5, 11, tzinfo=new_york)
        assert normal.status == "confirmed"
        gap = _published(data, "listing-001", "res-gap")
        assert gap.check_in is None
        assert gap.check_out == datetime(2026, 3, 10, 11, tzinfo=new_york)
        assert gap.status == "unknown"
        assert gap.reservation_status == "confirmed"
        fold = _published(data, "listing-002", "res-fold")
        assert fold.check_in is None
        assert fold.status == "unknown"


def _stay(res_id: str, start_days: float, end_days: float) -> GuestyReservation:
    """Build a coded legacy-shaped stay relative to ``_NOW``.

    Args:
        res_id: Reservation identifier.
        start_days: Days from ``_NOW`` the stay starts.
        end_days: Days from ``_NOW`` the stay ends.

    Returns:
        The reservation, with a confirmation code.
    """
    return replace(
        _legacy_res(res_id, "listing-001", start_days, end_days),
        confirmation_code=f"CONF-{res_id}",
    )


async def _stale_coordinator(
    hass: HomeAssistant,
    reservations: list[GuestyReservation],
    **fetch_counters: object,
) -> ReservationsCoordinator:
    """Build a coordinator and complete one accepted refresh.

    Args:
        hass: Home Assistant instance.
        reservations: Records the first refresh accepts.
        **fetch_counters: Further fields of the first fetch result.

    Returns:
        The coordinator after its first accepted refresh.
    """
    entry = _make_entry(options={CONF_PAST_DAYS: 30, CONF_FUTURE_DAYS: 30})
    entry.add_to_hass(hass)
    fetch_counters.setdefault(
        "returned_ids",
        tuple(sorted(r.id for r in reservations)),
    )
    coordinator = _build_coordinator(
        hass,
        reservations,
        ["listing-001"],
        entry=entry,
        fetch_counters=fetch_counters,
    )
    client = cast(AsyncMock, coordinator.api_client)
    client.acknowledge_absent_reservations = MagicMock()
    client.legacy_write_routing_available = True
    await coordinator.identity.async_load()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    return coordinator


def _ids(data: dict[str, list[GuestyReservation]] | None) -> set[str]:
    """Return every reservation identifier in published data.

    Args:
        data: Published coordinator data.

    Returns:
        The identifiers.
    """
    return {r.id for rows in (data or {}).values() for r in rows}


class TestStaleSnapshot:
    """The memory-only verified display snapshot (T027)."""

    async def test_snapshot_stored_after_every_accepted_refresh(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Each accepted refresh replaces the snapshot wholesale."""
        freezer.move_to(_NOW)
        current = _stay("res-current", -1, 1)
        future = _stay("res-future", 5, 6)
        coordinator = await _stale_coordinator(hass, [current, future])

        snapshot = coordinator._verified_snapshot
        assert snapshot is not None
        assert {r.id for r in snapshot.reservations} == {
            "res-current",
            "res-future",
        }
        assert snapshot.accepted_at == _NOW
        assert snapshot.stale_ids == frozenset()
        assert coordinator.snapshot_stale is False

        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.return_value = make_fetch_result(
            [future],
            returned_ids=("res-future",),
        )
        freezer.tick(timedelta(minutes=15))
        await coordinator.async_refresh()

        snapshot = coordinator._verified_snapshot
        assert snapshot is not None
        assert {r.id for r in snapshot.reservations} == {"res-future"}
        assert snapshot.accepted_at == _NOW + timedelta(minutes=15)

    async def test_snapshot_not_gated_on_identity_storage(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Unlike the routing evidence, display needs no stored baseline."""
        freezer.move_to(_NOW)
        entry = _make_entry()
        entry.add_to_hass(hass)
        coordinator = _snapshot_coordinator(hass, [_stay("res-current", -1, 1)])
        await coordinator.identity.async_load()

        with patch.object(
            coordinator.identity._store,
            "async_save",
            side_effect=OSError("disk full"),
        ):
            await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert coordinator._accepted_snapshot is None
        snapshot = coordinator._verified_snapshot
        assert snapshot is not None
        assert {r.id for r in snapshot.reservations} == {"res-current"}

    async def test_failed_identity_save_still_replaces_display_snapshot(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A record a later refresh rejected never returns (FR-012b)."""
        freezer.move_to(_NOW)
        current = _stay("res-current", -1, 1)
        future = _stay("res-future", 5, 6)
        coordinator = await _stale_coordinator(hass, [current, future])
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.return_value = make_fetch_result(
            [future],
            returned_ids=("res-current", "res-future"),
            rejected_ids=("res-current",),
        )
        with patch.object(
            coordinator.identity._store,
            "async_save",
            side_effect=OSError("disk full"),
        ):
            await coordinator.async_refresh()
        assert coordinator.last_update_success

        client.get_reservations.side_effect = GuestyConnectionError("down")
        await coordinator.async_refresh()

        assert not coordinator.last_update_success
        assert coordinator.stale_display_available
        assert _ids(coordinator.data) == {"res-future"}

    @pytest.mark.parametrize(
        "failure",
        [
            "update_failed",
            "search_rejected",
            "identity_abort",
            "other_exception",
            "cancelled",
        ],
    )
    async def test_failed_refresh_reprojects_snapshot(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        failure: str,
    ) -> None:
        """Stale state is set before Home Assistant notifies (R10)."""
        freezer.move_to(_NOW)
        current = _stay("res-current", -1, 1)
        future = _stay("res-future", 5, 6)
        coordinator = await _stale_coordinator(hass, [current, future])
        assert _ids(coordinator.data) == {"res-current", "res-future"}
        seen: list[tuple[bool, bool, set[str], list[str]]] = []

        def _listener() -> None:
            """Record what a listener sees when notified."""
            rows = (coordinator.data or {}).get("listing-001", [])
            seen.append(
                (
                    coordinator.last_update_success,
                    coordinator.snapshot_stale,
                    _ids(coordinator.data),
                    [r.status for r in rows],
                ),
            )

        unsubscribe = coordinator.async_add_listener(_listener)
        # The current stay has ended, and the narrowed future window
        # no longer reaches the future stay.
        freezer.move_to(_NOW + timedelta(days=2))
        hass.config_entries.async_update_entry(
            coordinator.config_entry,
            options={CONF_PAST_DAYS: 30, CONF_FUTURE_DAYS: 2},
        )
        client = cast(AsyncMock, coordinator.api_client)
        context: AbstractContextManager[Any]
        context = patch.object(coordinator, "_async_timezone")
        if failure == "update_failed":
            client.get_reservations.side_effect = GuestyConnectionError("down")
        elif failure == "search_rejected":
            client.get_reservations.side_effect = GuestyFilterRejectedError("no")
        elif failure == "identity_abort":
            await coordinator.identity.async_store(
                IdentityBaseline(
                    path=coordinator.reservations_path,
                    continuity=CONTINUITY_VERIFIED,
                    codes={"CONF-res-current": "res-other"},
                ),
            )
        else:
            error: BaseException = (
                RuntimeError("boom")
                if failure == "other_exception"
                else asyncio.CancelledError()
            )
            context = patch.object(
                coordinator,
                "_resolve_v3_reservations",
                side_effect=error,
            )

        with context:
            await coordinator.async_refresh()
        unsubscribe()

        assert coordinator.last_update_success is False
        assert seen
        assert seen[0] == (False, True, {"res-current"}, ["checked_out"])
        assert coordinator.snapshot_stale is True
        assert coordinator.stale_display_available is True
        assert coordinator.last_verified_at == _NOW
        assert coordinator.accepted_refresh_snapshot() is None

    @pytest.mark.parametrize("failure", ["identity_abort", "after_identity_check"])
    async def test_failed_refresh_never_reshows_what_it_disproved(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        failure: str,
    ) -> None:
        """A fetched batch's invalid records leave the stale display."""
        freezer.move_to(_NOW)
        current = _stay("res-current", -1, 1)
        future = _stay("res-future", 5, 6)
        other = _stay("res-other", 3, 4)
        part = _stay("res-part", 2, 3)
        coordinator = await _stale_coordinator(
            hass, [current, future, other, part], stale_ids=("res-current",)
        )
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.return_value = make_fetch_result(
            [future, replace(part, partial=True)],
            returned_ids=("res-current", "res-future", "res-part"),
            rejected_ids=("res-current",),
            fallback_invalid_ids=("res-other",),
        )
        context: AbstractContextManager[Any]
        if failure == "identity_abort":
            await coordinator.identity.async_store(
                IdentityBaseline(
                    path=coordinator.reservations_path,
                    continuity=CONTINUITY_VERIFIED,
                    codes={"CONF-res-future": "res-elsewhere"},
                ),
            )
            context = patch.object(coordinator, "_async_timezone")
        else:
            context = patch.object(
                coordinator, "_record_identity", side_effect=RuntimeError("boom")
            )

        with context:
            await coordinator.async_refresh()

        assert coordinator.last_update_success is False
        assert coordinator.stale_display_available is True
        assert _ids(coordinator.data) == {"res-future"}
        snapshot = coordinator._verified_snapshot
        assert snapshot is not None
        assert {r.id for r in snapshot.reservations} == {"res-future"}
        assert snapshot.accepted_at == _NOW
        assert snapshot.stale_ids == frozenset()
        assert coordinator.stale_reservation_ids == frozenset()

    async def test_reprojection_failure_clears_stale_display(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A failing re-projection shows nothing and keeps the cause."""
        freezer.move_to(_NOW)
        coordinator = await _stale_coordinator(hass, [_stay("res-current", -1, 1)])
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.side_effect = GuestyConnectionError("down")

        with patch(
            "custom_components.guesty.coordinator._publish_reservations",
            side_effect=ValueError("bad projection"),
        ):
            await coordinator.async_refresh()

        assert coordinator.data is None
        assert coordinator.snapshot_stale is False
        assert coordinator.stale_display_available is False
        assert coordinator.last_verified_at is None
        assert isinstance(coordinator.last_exception, UpdateFailed)

    async def test_no_snapshot_invents_nothing(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A failure before any accepted refresh publishes nothing."""
        freezer.move_to(_NOW)
        coordinator = _snapshot_coordinator(hass, [_stay("res-current", -1, 1)])
        await coordinator.identity.async_load()
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.side_effect = GuestyConnectionError("down")

        await coordinator.async_refresh()

        assert coordinator.data is None
        assert coordinator._verified_snapshot is None
        assert coordinator.snapshot_stale is False
        assert coordinator.stale_display_available is False
        assert coordinator.last_verified_at is None

    async def test_consecutive_failure_updates_listeners(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A second failure still writes the newer re-projection."""
        freezer.move_to(_NOW)
        coordinator = await _stale_coordinator(hass, [_stay("res-current", -1, 1)])
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.side_effect = GuestyConnectionError("down")
        await coordinator.async_refresh()
        rows = coordinator.data["listing-001"]
        assert [r.status for r in rows] == ["confirmed"]
        seen: list[list[str]] = []
        unsubscribe = coordinator.async_add_listener(
            lambda: seen.append(
                [r.status for r in coordinator.data["listing-001"]],
            ),
        )

        freezer.move_to(_NOW + timedelta(days=2))
        await coordinator.async_refresh()
        unsubscribe()

        assert seen == [["checked_out"]]
        assert coordinator.snapshot_stale is True
        assert coordinator.last_verified_at == _NOW

    async def test_accepted_refresh_clears_stale_and_removes_invalid(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Only an accepted refresh ends staleness (FR-012c)."""
        freezer.move_to(_NOW)
        current = _stay("res-current", -1, 1)
        future = _stay("res-future", 5, 6)
        coordinator = await _stale_coordinator(hass, [current, future])
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.side_effect = GuestyConnectionError("down")
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert coordinator.snapshot_stale is True
        assert _ids(coordinator.data) == {"res-current", "res-future"}

        client.get_reservations.side_effect = None
        client.get_reservations.return_value = make_fetch_result(
            [future],
            returned_ids=("res-current", "res-future"),
            rejected_ids=("res-current",),
        )
        await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert coordinator.snapshot_stale is False
        assert coordinator.stale_display_available is False
        assert coordinator.last_verified_at is None
        assert _ids(coordinator.data) == {"res-future"}

    async def test_stale_reservation_ids_follow_stale_ids(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Per-record staleness is not a stale snapshot (FR-012g)."""
        freezer.move_to(_NOW)
        coordinator = await _stale_coordinator(
            hass,
            [_stay("res-current", -1, 1), _stay("res-future", 5, 6)],
            stale_ids=("res-current",),
        )

        assert coordinator.stale_reservation_ids == frozenset({"res-current"})
        snapshot = coordinator._verified_snapshot
        assert snapshot is not None
        assert snapshot.stale_ids == frozenset({"res-current"})
        assert coordinator.snapshot_stale is False
        assert coordinator.stale_display_available is False
        assert coordinator.last_verified_at is None

        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.return_value = make_fetch_result(
            [_stay("res-current", -1, 1)],
            returned_ids=("res-current",),
        )
        await coordinator.async_refresh()

        assert coordinator.stale_reservation_ids == frozenset()

    async def test_stale_display_never_satisfies_write_guard(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Stale data only picks the refusal's error type (R10)."""
        from custom_components.guesty.actions import (
            ReservationIdentityPresentError,
            guard_reservation_write,
        )
        from custom_components.guesty.identity import IdentityWriteRefusal

        freezer.move_to(_NOW)
        coordinator = await _stale_coordinator(hass, [_stay("res-current", -1, 1)])
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.side_effect = GuestyConnectionError("down")
        await coordinator.async_refresh()
        assert coordinator.stale_display_available

        assert coordinator.last_update_success is False
        assert coordinator.accepted_refresh_snapshot() is None
        with (
            patch.object(
                coordinator.identity,
                "classify_write_refusal",
                return_value=IdentityWriteRefusal(
                    "refused",
                    missing_current_code=True,
                ),
            ),
            pytest.raises(ReservationIdentityPresentError),
        ):
            guard_reservation_write(
                {"reservations_coordinator": coordinator},
                "res-current",
                "add_reservation_note",
            )

    async def test_stale_reprojection_reclassifies(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A stale re-projection reclassifies the checkout (016 R5)."""
        freezer.move_to(_NOW.replace(hour=2))
        listing = _timed_listing(
            "listing-001",
            timezone="",
            check_in_time=None,
            check_out_time=None,
        )
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-stay",
                    [_dated_seg("listing-001", "2026-06-12", "2026-06-15")],
                ),
            ],
            [listing],
        )
        await coordinator.identity.async_load()
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        accepted = _published(coordinator.data, "listing-001", "res-stay")
        assert accepted.status == "unknown"
        assert accepted.checkout_indeterminate is False

        freezer.move_to(_NOW)
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.side_effect = GuestyConnectionError("down")
        await coordinator.async_refresh()

        assert not coordinator.last_update_success
        assert coordinator.snapshot_stale is True
        stale = _published(coordinator.data, "listing-001", "res-stay")
        assert stale.status == "unknown"
        assert stale.reservation_status == "confirmed"
        assert stale.checkout_indeterminate is True


# ── Feature 013 Phase 6: reporting (T034, T035) ─────────────────────

_EXCLUSION_LOGGER = "custom_components.guesty.coordinator"
_TRACKED_BOUND = 256
_TZ_REASON = ValidationReason.LISTING_TIMEZONE_UNVERIFIED


def _exclusion_records(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    """Return the per-key exclusion log records captured so far.

    A per-key record carries exactly the reason and the identifier as
    its arguments.

    Args:
        caplog: The log capture fixture.

    Returns:
        The records, in emission order.
    """
    reasons = {reason.value for reason in ValidationReason}
    return [
        record
        for record in caplog.records
        if record.name == _EXCLUSION_LOGGER
        and isinstance(record.args, tuple)
        and len(record.args) == 2
        and record.args[0] in reasons
    ]


def _exclusion_levels(
    caplog: pytest.LogCaptureFixture,
) -> list[tuple[int, str, str]]:
    """Summarize the per-key exclusion records captured so far.

    Args:
        caplog: The log capture fixture.

    Returns:
        ``(level, reason, identifier)`` per record.
    """
    return [
        (record.levelno, *cast(tuple[str, str], record.args))
        for record in _exclusion_records(caplog)
    ]


def _aggregate_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the overflow aggregate warnings captured so far.

    Args:
        caplog: The log capture fixture.

    Returns:
        The WARNING records announcing untracked exclusions.
    """
    return [
        record
        for record in caplog.records
        if record.name == _EXCLUSION_LOGGER
        and record.levelno == logging.WARNING
        and "further" in record.getMessage()
    ]


def _excluded(*keys: tuple[ValidationReason, str]) -> ReservationFetchResult:
    """Build an accepted fetch result carrying exclusion keys.

    Args:
        *keys: The ``(reason, reservation_id)`` keys.

    Returns:
        The fetch result, with one verified record.
    """
    return make_fetch_result(
        [_coded("res-ok")],
        returned_ids=("res-ok",),
        exclusions=tuple(sorted(set(keys))),
    )


def _many_keys(count: int, start: int = 0) -> list[tuple[ValidationReason, str]]:
    """Build distinct unrecognized-status exclusion keys.

    Args:
        count: How many keys.
        start: The first numeric suffix.

    Returns:
        The keys.
    """
    return [
        (ValidationReason.UNRECOGNIZED_STATUS, f"res-x{index:04d}")
        for index in range(start, start + count)
    ]


def _v3_api_client() -> GuestyApiClient:
    """Build a real v3 API client whose requests respx can serve.

    Returns:
        The client.
    """
    http = httpx.AsyncClient()
    return GuestyApiClient(
        token_manager=GuestyTokenManager(
            client_id="test-client-id",
            client_secret="test-client-secret",
            http_client=http,
            storage=FakeTokenStorage(),
            refresh_buffer=0,
        ),
        http_client=http,
        reservations_api=RESERVATIONS_API_V3,
    )


def _tz_coordinator(
    hass: HomeAssistant,
    timezone: str,
) -> ReservationsCoordinator:
    """Build a coordinator over one v3 stay on ``listing-001``.

    Args:
        hass: Home Assistant instance.
        timezone: The listing timezone; empty for an unverified one.

    Returns:
        The coordinator.
    """
    record = _dated_v3("res-1", [_dated_seg("listing-001", "2026-06-16", "2026-06-18")])
    return _published_coordinator(
        hass, [record], [_timed_listing("listing-001", timezone=timezone)]
    )


def _set_listings(
    coordinator: ReservationsCoordinator,
    listings: list[GuestyListing],
) -> None:
    """Replace the tracked listings and their timing metadata.

    Args:
        coordinator: The coordinator.
        listings: The listings now tracked.
    """
    by_id = {listing.id: listing for listing in listings}
    listings_coordinator = cast(AsyncMock, coordinator.listings_coordinator)
    listings_coordinator.data = by_id
    listings_coordinator.timing_listings = by_id


def _issue(hass: HomeAssistant, issue_id: str) -> ir.IssueEntry | None:
    """Return one of this integration's repair issues.

    Args:
        hass: Home Assistant instance.
        issue_id: The issue identifier.

    Returns:
        The issue, or None when it is not raised.
    """
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def _preset_evidence(
    hass_storage: dict[str, Any],
    entry_id: str,
    count: int,
    **overrides: Any,
) -> None:
    """Persist undated conflict-only pairs before the coordinator loads.

    Args:
        hass_storage: The storage fixture.
        entry_id: The owning config entry.
        count: The number of distinct pairs.
        **overrides: Top-level payload fields to replace.
    """
    key = conflict_evidence_storage_key(entry_id)
    payload: dict[str, Any] = {
        "entries": [
            {
                "code": f"CODE-{index:05d}",
                "reservation_id": f"res-e{index:05d}",
                "path": RESERVATIONS_API_V3,
                "fallback": False,
                "observed_at": "2026-06-01T00:00:00+00:00",
                "check_out_bound": None,
            }
            for index in range(count)
        ],
        "saturated": False,
        "generation": 0,
        "covered_past_days": None,
    }
    payload.update(overrides)
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": payload}


class TestExclusionReporting:
    """Non-repeating, bounded, privacy-safe exclusion logs (T034)."""

    async def test_new_key_warns_once_then_repeats_at_debug(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An unresolved exclusion warns once, not on every refresh."""
        freezer.move_to(_NOW)
        key = (ValidationReason.UNRECOGNIZED_STATUS, "res-1")
        coordinator = _evidence_coordinator(hass, _excluded(key))

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            await coordinator.async_refresh()
            await coordinator.async_refresh()

        assert _exclusion_levels(caplog) == [
            (logging.WARNING, "unrecognized_status", "res-1"),
            (logging.DEBUG, "unrecognized_status", "res-1"),
        ]

    async def test_resolved_key_is_forgotten_and_warns_again(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A key missing from an accepted refresh can warn again."""
        freezer.move_to(_NOW)
        key = (ValidationReason.INVALID_LISTING, "res-1")
        coordinator = _evidence_coordinator(
            hass, _excluded(key), _excluded(), _excluded(key)
        )

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            for _ in range(3):
                await coordinator.async_refresh()
                assert coordinator.last_update_success

        assert _exclusion_levels(caplog) == [
            (logging.WARNING, "invalid_listing", "res-1"),
            (logging.WARNING, "invalid_listing", "res-1"),
        ]

    async def test_failed_refresh_resolves_nothing(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A failed refresh neither reports nor forgets a key."""
        freezer.move_to(_NOW)
        key = (ValidationReason.UNRECOGNIZED_STATUS, "res-1")
        coordinator = _evidence_coordinator(hass, _excluded(key))
        client = cast(AsyncMock, coordinator.api_client)
        fetch = client.get_reservations.side_effect

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            await coordinator.async_refresh()
            client.get_reservations.side_effect = GuestyConnectionError("down")
            await coordinator.async_refresh()
            assert not coordinator.last_update_success
            client.get_reservations.side_effect = fetch
            await coordinator.async_refresh()

        assert _exclusion_levels(caplog) == [
            (logging.WARNING, "unrecognized_status", "res-1"),
            (logging.DEBUG, "unrecognized_status", "res-1"),
        ]

    async def test_identity_aborted_refresh_resolves_nothing(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An identity-aborted refresh is not accepted, so not reported."""
        freezer.move_to(_NOW)
        key = (ValidationReason.UNRECOGNIZED_STATUS, "res-1")
        aborted = make_fetch_result(
            [_coded("res-a", "CONF-SAME"), _coded("res-b", "CONF-SAME")],
            exclusions=((ValidationReason.MALFORMED_STATUS, "res-2"),),
        )
        coordinator = _evidence_coordinator(
            hass, _excluded(key), aborted, _excluded(key)
        )

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            await coordinator.async_refresh()
            await coordinator.async_refresh()
            assert not coordinator.last_update_success
            await coordinator.async_refresh()

        assert _exclusion_levels(caplog) == [
            (logging.WARNING, "unrecognized_status", "res-1"),
            (logging.DEBUG, "unrecognized_status", "res-1"),
        ]

    async def test_messages_hold_only_the_reason_and_the_id(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """No code, status or payload value is ever formatted in."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            replace(
                _excluded((ValidationReason.UNRECOGNIZED_STATUS, "res-1")),
                rejected_ids=("res-1",),
                rejected_codes=(RejectedCode("res-1", "CODE-SENTINEL-77"),),
            ),
        )

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            await coordinator.async_refresh()

        records = _exclusion_records(caplog)
        assert len(records) == 1
        assert records[0].args == ("unrecognized_status", "res-1")
        for record in caplog.records:
            if record.name.startswith("custom_components.guesty"):
                assert "CODE-SENTINEL-77" not in record.getMessage()

    async def test_overflow_logs_one_aggregate_warning_per_episode(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Keys beyond the bound log at DEBUG under one aggregate warning."""
        freezer.move_to(_NOW)
        full = _many_keys(_TRACKED_BOUND + 4)
        churned = full[1:] + _many_keys(1, start=_TRACKED_BOUND + 4)
        below = full[1:201]
        coordinator = _evidence_coordinator(
            hass,
            _excluded(*full),
            _excluded(*full),
            _excluded(*churned),
            _excluded(*below),
            _excluded(*full),
        )

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            await coordinator.async_refresh()
            levels = _exclusion_levels(caplog)
            assert [lvl for lvl, *_ in levels].count(logging.WARNING) == _TRACKED_BOUND
            assert [lvl for lvl, *_ in levels].count(logging.DEBUG) == 4
            aggregate = _aggregate_warnings(caplog)
            assert len(aggregate) == 1
            assert "4" in aggregate[0].getMessage()
            caplog.clear()

            await coordinator.async_refresh()
            assert {lvl for lvl, *_ in _exclusion_levels(caplog)} == {logging.DEBUG}
            assert _aggregate_warnings(caplog) == []
            caplog.clear()

            # Churn at the bound: one tracked key resolves, so one
            # untracked key is tracked and warns, but the episode goes
            # on without another aggregate warning.
            await coordinator.async_refresh()
            warned = [
                key_id
                for lvl, _, key_id in _exclusion_levels(caplog)
                if lvl == logging.WARNING
            ]
            assert warned == [full[_TRACKED_BOUND][1]]
            assert _aggregate_warnings(caplog) == []
            caplog.clear()

            await coordinator.async_refresh()
            assert {lvl for lvl, *_ in _exclusion_levels(caplog)} == {logging.DEBUG}
            assert _aggregate_warnings(caplog) == []
            caplog.clear()

            # Below the bound, the episode is over: a new overflow
            # warns again, once.
            await coordinator.async_refresh()
            assert len(_aggregate_warnings(caplog)) == 1

    @respx.mock
    async def test_swapped_reasons_from_the_source_warn_as_new_keys(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Keys come from the source's exclusions, reason included."""
        freezer.move_to(_NOW)
        respx.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json=make_token_response()),
        )
        unrecognized: dict[str, Any] = {"status": "inquiry"}
        malformed: dict[str, Any] = {"status": 123}

        def _record(res_id: str, **fields: Any) -> dict[str, Any]:
            """Build a raw v3 record with its own confirmation code."""
            return make_v3_reservation(res_id, confirmationCode=f"C-{res_id}", **fields)

        pages = [
            make_v3_search_page(
                [
                    _record("res-0"),
                    _record("res-1", **unrecognized),
                    _record("res-2", **malformed),
                ]
            ),
            make_v3_search_page(
                [
                    _record("res-0"),
                    _record("res-1", **malformed),
                    _record("res-2", **unrecognized),
                ]
            ),
        ]
        respx.get(f"{BASE_URL}{RESERVATIONS_V3_SEARCH_ENDPOINT}").mock(
            side_effect=[httpx.Response(200, json=page) for page in pages],
        )
        client = _v3_api_client()
        coordinator = _evidence_coordinator(hass, make_fetch_result([]))
        mock_client = cast(AsyncMock, coordinator.api_client)
        mock_client.get_reservations = AsyncMock(side_effect=client.get_reservations)
        mock_client.resolve_guests = AsyncMock(return_value=GuestLookupResult())

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            await coordinator.async_refresh()
            assert coordinator.last_update_success
            await coordinator.async_refresh()
            assert coordinator.last_update_success

        assert [
            (lvl, reason, key_id)
            for lvl, reason, key_id in _exclusion_levels(caplog)
            if lvl == logging.WARNING
        ] == [
            (logging.WARNING, "malformed_status", "res-2"),
            (logging.WARNING, "unrecognized_status", "res-1"),
            (logging.WARNING, "malformed_status", "res-1"),
            (logging.WARNING, "unrecognized_status", "res-2"),
        ]

    async def test_listing_timezone_key_reports_resolves_and_recurs(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An unverified listing timezone is a listing-scoped key."""
        freezer.move_to(_NOW)
        coordinator = _tz_coordinator(hass, "")
        unverified = [_timed_listing("listing-001", timezone="")]
        verified = [_timed_listing("listing-001", timezone="UTC")]

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            for listings in (unverified, unverified, verified, unverified):
                _set_listings(coordinator, listings)
                await coordinator.async_refresh()
                assert coordinator.last_update_success

        assert _exclusion_levels(caplog) == [
            (logging.WARNING, _TZ_REASON.value, "listing-001"),
            (logging.DEBUG, _TZ_REASON.value, "listing-001"),
            (logging.WARNING, _TZ_REASON.value, "listing-001"),
        ]

    async def test_untracked_listing_has_no_timezone_key(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Only tracked listings with reservations are reported."""
        freezer.move_to(_NOW)
        coordinator = _tz_coordinator(hass, "")
        _set_listings(coordinator, [_timed_listing("listing-002", timezone="")])

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert _exclusion_levels(caplog) == []


class TestValidationRepairs:
    """Listing-timezone and conflict-evidence repair issues (T035)."""

    @staticmethod
    def _tz_issue_id(coordinator: ReservationsCoordinator, listing_id: str) -> str:
        """Return the timezone issue ID of one listing.

        Args:
            coordinator: The coordinator.
            listing_id: The listing identifier.

        Returns:
            The issue identifier.
        """
        entry_id = coordinator.config_entry.entry_id
        return f"listing_timezone_unverified_{entry_id}_{listing_id}"

    async def test_timezone_issue_raised_and_withdrawn_when_verified(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """The listing issue follows the timezone after accepted refreshes."""
        freezer.move_to(_NOW)
        coordinator = _tz_coordinator(hass, "")
        issue_id = self._tz_issue_id(coordinator, "listing-001")

        await coordinator.async_refresh()

        issue = _issue(hass, issue_id)
        assert issue is not None
        assert issue.severity == ir.IssueSeverity.WARNING
        assert issue.is_fixable is False
        assert issue.translation_key == "listing_timezone_unverified"
        assert issue.translation_placeholders == {
            "listing_name": "Beach House",
            "listing_id": "listing-001",
        }

        _set_listings(coordinator, [_timed_listing("listing-001", timezone="UTC")])
        await coordinator.async_refresh()

        assert _issue(hass, issue_id) is None

    async def test_timezone_issue_withdrawn_when_listing_untracked(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An untracked listing has no standing repair."""
        freezer.move_to(_NOW)
        coordinator = _tz_coordinator(hass, "")
        issue_id = self._tz_issue_id(coordinator, "listing-001")
        await coordinator.async_refresh()
        assert _issue(hass, issue_id) is not None

        _set_listings(coordinator, [_timed_listing("listing-002", timezone="UTC")])
        await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert _issue(hass, issue_id) is None

    async def test_timezone_issue_names_the_unit_published_on_its_parent(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A unit shown on its tracked parent is reported by its own ID."""
        freezer.move_to(_NOW)
        segment = replace(
            _dated_seg("listing-unit", "2026-06-16", "2026-06-18"),
            parent_listing_id="listing-parent",
        )
        unit = GuestyListing.from_api_dict(
            make_listing_dict(_id="listing-unit", timezone="", title="Garden Unit"),
        )
        assert unit is not None
        parent = _timed_listing("listing-parent", timezone="UTC")
        coordinator = _published_coordinator(
            hass, [_dated_v3("res-1", [segment])], [parent, unit]
        )
        cast(AsyncMock, coordinator.listings_coordinator).data = {
            "listing-parent": parent,
        }

        with caplog.at_level(logging.WARNING, logger="custom_components.guesty"):
            await coordinator.async_refresh()

        assert coordinator.data is not None
        published = coordinator.data["listing-parent"][0]
        assert published.check_in is None
        issue = _issue(hass, self._tz_issue_id(coordinator, "listing-unit"))
        assert issue is not None
        assert issue.translation_placeholders == {
            "listing_name": "Garden Unit",
            "listing_id": "listing-unit",
        }
        assert _issue(hass, self._tz_issue_id(coordinator, "listing-parent")) is None
        assert "listing_timezone_unverified" in caplog.text
        assert "listing-unit" in caplog.text

    @staticmethod
    def _unit_on_parent(
        hass: HomeAssistant,
        parent_listing_id: object = "listing-parent",
    ) -> tuple[ReservationsCoordinator, GuestyListing]:
        """Build a coordinator over an untracked unit's stay.

        The unit's timezone is unverified; only its parent is tracked.

        Args:
            hass: Home Assistant instance.
            parent_listing_id: The segment's parent listing value.

        Returns:
            The coordinator and the tracked parent listing.
        """
        segment = replace(
            _dated_seg("listing-unit", "2026-06-16", "2026-06-18"),
            parent_listing_id=cast(Any, parent_listing_id),
        )
        unit = GuestyListing.from_api_dict(
            make_listing_dict(_id="listing-unit", timezone="", title="Garden Unit"),
        )
        assert unit is not None
        parent = _timed_listing("listing-parent", timezone="UTC")
        coordinator = _published_coordinator(
            hass, [_dated_v3("res-1", [segment])], [parent, unit]
        )
        cast(AsyncMock, coordinator.listings_coordinator).data = {
            "listing-parent": parent,
        }
        return coordinator, parent

    async def test_unit_timezone_issue_withdrawn_when_unit_verified(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """The unit's issue goes once the unit's own zone verifies."""
        freezer.move_to(_NOW)
        coordinator, parent = self._unit_on_parent(hass)
        issue_id = self._tz_issue_id(coordinator, "listing-unit")
        await coordinator.async_refresh()
        assert _issue(hass, issue_id) is not None

        cast(AsyncMock, coordinator.listings_coordinator).timing_listings = {
            "listing-parent": parent,
            "listing-unit": _timed_listing("listing-unit", timezone="UTC"),
        }
        await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert _issue(hass, issue_id) is None

    async def test_unit_timezone_issue_withdrawn_when_parent_untracked(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """The unit's issue goes once its parent is no longer tracked."""
        freezer.move_to(_NOW)
        coordinator, _parent = self._unit_on_parent(hass)
        issue_id = self._tz_issue_id(coordinator, "listing-unit")
        await coordinator.async_refresh()
        assert _issue(hass, issue_id) is not None

        _set_listings(coordinator, [_timed_listing("listing-002", timezone="UTC")])
        await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert _issue(hass, issue_id) is None

    async def test_non_string_parent_raises_no_unit_timezone_issue(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An untracked unit without a usable parent is never reported."""
        freezer.move_to(_NOW)
        coordinator, _parent = self._unit_on_parent(hass, 123)

        with caplog.at_level(logging.DEBUG, logger="custom_components.guesty"):
            await coordinator.async_refresh()

        assert coordinator.last_update_success
        assert _issue(hass, self._tz_issue_id(coordinator, "listing-unit")) is None
        assert _exclusion_levels(caplog) == []

    async def test_timezone_issue_not_changed_by_a_failed_refresh(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Only an accepted refresh raises or withdraws the issue."""
        freezer.move_to(_NOW)
        coordinator = _tz_coordinator(hass, "UTC")
        issue_id = self._tz_issue_id(coordinator, "listing-001")
        await coordinator.async_refresh()
        assert _issue(hass, issue_id) is None

        _set_listings(coordinator, [_timed_listing("listing-001", timezone="")])
        client = cast(AsyncMock, coordinator.api_client)
        client.get_reservations.side_effect = GuestyConnectionError("down")
        await coordinator.async_refresh()

        assert not coordinator.last_update_success
        assert _issue(hass, issue_id) is None

    async def test_near_capacity_issue_follows_the_hysteresis(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, Any],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Raised at 80% on load, kept until occupancy is below 70%."""
        coordinator = _evidence_coordinator(hass, make_fetch_result([]))
        entry_id = coordinator.config_entry.entry_id
        issue_id = f"conflict_evidence_near_capacity_{entry_id}"
        _preset_evidence(hass_storage, entry_id, 4000)

        with caplog.at_level(logging.WARNING, logger="custom_components.guesty"):
            await coordinator.identity.async_load()

        issue = _issue(hass, issue_id)
        assert issue is not None
        assert issue.severity == ir.IssueSeverity.WARNING
        assert issue.is_fixable is False
        assert issue.translation_key == "conflict_evidence_near_capacity"
        assert not issue.translation_placeholders
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
        assert _issue(hass, f"conflict_evidence_unavailable_{entry_id}") is None

        evidence = coordinator.identity.conflict_evidence
        evidence.retire(
            superseded=[f"res-e{index:05d}" for index in range(400)],
            absent=(),
            returned=(),
            past_days=30,
            now=_NOW,
        )
        assert evidence.count == 3600
        assert _issue(hass, issue_id) is not None

        evidence.retire(
            superseded=[f"res-e{index:05d}" for index in range(400, 600)],
            absent=(),
            returned=(),
            past_days=30,
            now=_NOW,
        )
        assert evidence.count == 3400
        assert _issue(hass, issue_id) is None

    @pytest.mark.parametrize("raised", [True, False], ids=["raised", "not-raised"])
    async def test_near_capacity_hysteresis_survives_a_restart(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, Any],
        raised: bool,
    ) -> None:
        """A persisted issue is kept between 70% and 80% after a restart."""
        coordinator = _evidence_coordinator(hass, make_fetch_result([]))
        entry_id = coordinator.config_entry.entry_id
        issue_id = f"conflict_evidence_near_capacity_{entry_id}"
        if raised:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="conflict_evidence_near_capacity",
            )
        _preset_evidence(hass_storage, entry_id, 3600)

        await coordinator.identity.async_load()

        evidence = coordinator.identity.conflict_evidence
        assert (_issue(hass, issue_id) is not None) is raised
        assert evidence.near_capacity is raised

        evidence.retire(
            superseded=[f"res-e{index:05d}" for index in range(101)],
            absent=(),
            returned=(),
            past_days=30,
            now=_NOW,
        )
        assert evidence.count == 3499
        assert _issue(hass, issue_id) is None
        assert evidence.near_capacity is False

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"saturated": True}, id="saturated"),
            pytest.param({"entries": "corrupt"}, id="compromised"),
        ],
    )
    async def test_unavailable_issue_raised_on_load(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, Any],
        payload: dict[str, Any],
    ) -> None:
        """A saturated or compromised store raises the error issue."""
        coordinator = _evidence_coordinator(hass, make_fetch_result([]))
        entry_id = coordinator.config_entry.entry_id
        _preset_evidence(hass_storage, entry_id, 1, **payload)

        await coordinator.identity.async_load()

        issue = _issue(hass, f"conflict_evidence_unavailable_{entry_id}")
        assert issue is not None
        assert issue.severity == ir.IssueSeverity.ERROR
        assert issue.is_fixable is False
        assert issue.translation_key == "conflict_evidence_unavailable"
        assert not issue.translation_placeholders

    async def test_no_evidence_issue_while_revalidating_or_ready(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Neither conflict-evidence issue exists for a healthy store."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(hass, _excluded())
        entry_id = coordinator.config_entry.entry_id

        await coordinator.identity.async_load()
        assert coordinator.identity.conflict_evidence.state == "revalidating"
        await coordinator.async_refresh()
        assert coordinator.identity.conflict_evidence.state == "ready"

        for name in ("near_capacity", "unavailable"):
            assert _issue(hass, f"conflict_evidence_{name}_{entry_id}") is None

    async def test_saturation_during_a_refresh_raises_the_issue(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, Any],
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A state change inside a refresh reconciles the issue."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result(
                [_coded("res-1")],
                rejected_ids=("res-new",),
                rejected_codes=(RejectedCode("res-new", "CONF-NEW"),),
            ),
        )
        entry_id = coordinator.config_entry.entry_id
        _preset_evidence(hass_storage, entry_id, 5000)
        await coordinator.identity.async_load()
        issue_id = f"conflict_evidence_unavailable_{entry_id}"
        assert _issue(hass, issue_id) is None

        await coordinator.async_refresh()

        assert coordinator.identity.conflict_evidence.state == "saturated"
        assert _issue(hass, issue_id) is not None

    async def test_compromised_store_raises_issue_despite_aborted_refresh(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, Any],
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A lagging store whose pairs abort every refresh is still reported."""
        freezer.move_to(_NOW)
        coordinator = _evidence_coordinator(
            hass,
            make_fetch_result([_coded("res-1"), _coded("res-other", "CODE-00000")]),
        )
        entry_id = coordinator.config_entry.entry_id
        _preset_evidence(hass_storage, entry_id, 1)
        await ReservationIdentityGuard(hass, entry_id).async_store(
            IdentityBaseline(
                path=RESERVATIONS_API_V3,
                continuity=CONTINUITY_VERIFIED,
                conflict_evidence_generation=1,
            )
        )

        await coordinator.async_refresh()

        assert not coordinator.last_update_success
        assert coordinator.identity._ambiguous is True
        assert coordinator.identity.conflict_evidence.state == "compromised"
        issue = _issue(hass, f"conflict_evidence_unavailable_{entry_id}")
        assert issue is not None
        assert issue.severity == ir.IssueSeverity.ERROR


async def _unknown_timing_coordinator(
    hass: HomeAssistant,
) -> ReservationsCoordinator:
    """Refresh one unknown-timing v3 stay on a verified v3 entry.

    The listing's zone is the model default, which is not verified,
    so the stay keeps only its local dates and its timing is unknown.

    Args:
        hass: Home Assistant instance.

    Returns:
        The refreshed coordinator.
    """
    record = _dated_v3(
        "res-floor", [_dated_seg("listing-001", "2026-06-14", "2026-06-17")]
    )
    coordinator = _published_coordinator(
        hass, [record], [_timed_listing("listing-001", timezone="")]
    )
    await coordinator.identity.async_load()
    await coordinator.identity.async_store(
        IdentityBaseline(
            path=coordinator.reservations_path,
            continuity=CONTINUITY_VERIFIED,
            bootstrap_attempted=True,
        )
    )
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    return coordinator


class TestIdentityPathSupplier:
    """The guard sees the configured path and stored floors (T014)."""

    async def test_undecided_bootstrap_refuses_only_on_configured_v3(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """A legacy rollback remains usable while v3 stays undecided."""
        freezer.move_to(_NOW)
        coordinator = await _unknown_timing_coordinator(hass)
        baseline = coordinator.identity.baseline
        assert baseline is not None
        baseline.bootstrap_attempted = False

        refusal = coordinator.identity.write_refusal("res-floor")
        assert refusal is not None
        assert "bootstrap" in refusal.lower()

        coordinator.reservations_path = RESERVATIONS_API_LEGACY
        assert coordinator.identity.write_refusal("res-floor") is None

        coordinator.reservations_path = RESERVATIONS_API_V3
        assert coordinator.identity.write_refusal("res-floor") == refusal

    @pytest.mark.parametrize(
        ("pending", "incomplete"),
        [(True, False), (False, True)],
    )
    async def test_refresh_preserves_bootstrap_verdict(
        self,
        hass: HomeAssistant,
        pending: bool,
        incomplete: bool,
    ) -> None:
        """Refreshes cannot erase durable pending or incomplete verdicts."""
        coordinator = _evidence_coordinator(hass, make_fetch_result([_coded("res-1")]))
        identity = coordinator.identity
        await identity.async_load()
        identity._baseline = IdentityBaseline(
            path=RESERVATIONS_API_V3,
            continuity=CONTINUITY_VERIFIED,
            codes={"CONF-res-1": "res-1"},
            bootstrap_attempted=incomplete,
            bootstrap_pending=pending,
            bootstrap_incomplete=incomplete,
        )

        await coordinator.async_refresh()

        assert identity.baseline is not None
        assert identity.baseline.bootstrap_pending is pending
        assert identity.baseline.bootstrap_incomplete is incomplete

    async def test_unknown_timing_refresh_stores_floor(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """The floor is the latest local check-out minus one day."""
        freezer.move_to(_NOW)
        coordinator = await _unknown_timing_coordinator(hass)
        baseline = coordinator.identity.baseline
        assert baseline is not None
        hint = baseline.candidates["res-floor"]
        assert hint.timing_status == "unknown"
        assert hint.check_out_floor == "2026-06-16"
        assert coordinator.identity.write_refusal("res-floor") is None

        baseline.upgrade_watermark = "2026-06-16T00:00:00+00:00"
        assert coordinator.identity.write_refusal(
            "res-floor"
        ) == REFUSAL_UPGRADE_WATERMARK.format(reservation_id="res-floor")

        baseline.upgrade_watermark = "2026-06-15T23:59:59+00:00"
        assert coordinator.identity.write_refusal("res-floor") is None

    async def test_supplier_reflects_configured_path_live(
        self, hass: HomeAssistant, freezer: FrozenDateTimeFactory
    ) -> None:
        """A legacy entry is spared until its configured path is v3."""
        freezer.move_to(_NOW)
        coordinator = await _unknown_timing_coordinator(hass)
        baseline = coordinator.identity.baseline
        assert baseline is not None
        baseline.upgrade_watermark = "2026-06-20T00:00:00+00:00"
        baseline.path = RESERVATIONS_API_LEGACY
        coordinator.reservations_path = RESERVATIONS_API_LEGACY
        assert coordinator.identity.write_refusal("res-floor") is None

        coordinator.reservations_path = RESERVATIONS_API_V3
        assert coordinator.identity.write_refusal(
            "res-floor"
        ) == REFUSAL_UPGRADE_WATERMARK.format(reservation_id="res-floor")

    @pytest.mark.parametrize("cached", [True, False])
    async def test_resolve_record_timing_uses_cached_zones_only(
        self, hass: HomeAssistant, cached: bool
    ) -> None:
        """Only a cached zone resolves; nothing is loaded or requested."""
        record = _dated_v3(
            "res-by-id", [_dated_seg("listing-001", "2026-06-14", "2026-06-17")]
        )
        coordinator = _published_coordinator(
            hass, [], [_timed_listing("listing-001", timezone="America/New_York")]
        )
        if cached:
            coordinator._zone_cache["America/New_York"] = ZoneInfo("America/New_York")
        with patch.object(
            hass, "async_add_executor_job", new_callable=AsyncMock
        ) as executor:
            resolved = coordinator.resolve_record_timing(record)

        executor.assert_not_called()
        assert not cast(AsyncMock, coordinator.api_client).mock_calls
        segment = resolved.stay[0]
        if cached:
            assert segment.check_out == datetime(2026, 6, 17, 15, 0, tzinfo=UTC)
        else:
            assert segment.check_out is None
            assert segment.check_out_local == "2026-06-17"
            assert "America/New_York" not in coordinator._zone_cache


# ── Feature 016: past reservation cutoff (T002-T004) ─────────────────


def _dated_listing(listing_id: str, timezone: str) -> GuestyListing:
    """Build a listing without default stay times.

    Args:
        listing_id: The listing identifier.
        timezone: The listing timezone; empty when absent.

    Returns:
        The parsed listing, so its stays stay date-only.
    """
    return _timed_listing(
        listing_id,
        timezone=timezone,
        check_in_time=None,
        check_out_time=None,
    )


async def _cutoff_publish(
    hass: HomeAssistant,
    reservations: list[GuestyReservation],
    listings: list[GuestyListing],
    *,
    past_days: int = 30,
) -> dict[str, list[GuestyReservation]]:
    """Publish canned records once and return the coordinator data.

    Args:
        hass: Home Assistant instance.
        reservations: Records the refresh returns.
        listings: Tracked listings carrying the timing data.
        past_days: Configured past window.

    Returns:
        The published data by listing.
    """
    coordinator = _published_coordinator(
        hass,
        reservations,
        listings,
        past_days=past_days,
    )
    return await coordinator._async_update_data()


class TestCheckoutCutoff:
    """Checkout classification at publication (016 FR-001 to FR-006)."""

    @staticmethod
    def _three_stays() -> list[GuestyReservation]:
        """Build stays checking out 06-14, 06-15 and 06-20.

        Returns:
            The three date-only records on ``listing-001``.
        """
        return [
            _dated_v3(
                "res-0614",
                [_dated_seg("listing-001", "2026-06-12", "2026-06-14")],
            ),
            _dated_v3(
                "res-0615",
                [_dated_seg("listing-001", "2026-06-13", "2026-06-15")],
            ),
            _dated_v3(
                "res-0620",
                [_dated_seg("listing-001", "2026-06-18", "2026-06-20")],
            ),
        ]

    async def _assert_three_stays(
        self,
        hass: HomeAssistant,
        timezone: str,
    ) -> None:
        """Assert the noon-UTC outcome of the three stays.

        Args:
            hass: Home Assistant instance.
            timezone: The listing's unverified timezone value.
        """
        data = await _cutoff_publish(
            hass,
            self._three_stays(),
            [_dated_listing("listing-001", timezone)],
        )

        past = _published(data, "listing-001", "res-0614")
        assert (past.status, past.reservation_status) == ("checked_out", None)
        assert past.checkout_indeterminate is False
        band = _published(data, "listing-001", "res-0615")
        assert (band.status, band.reservation_status) == ("unknown", "confirmed")
        assert band.checkout_indeterminate is True
        ahead = _published(data, "listing-001", "res-0620")
        assert (ahead.status, ahead.reservation_status) == ("unknown", "confirmed")
        assert ahead.checkout_indeterminate is False

    async def test_absent_zone_at_noon_utc(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Past, indeterminate and pending without a zone (US2-S1)."""
        freezer.move_to(_NOW)
        await self._assert_three_stays(hass, "")

    async def test_invalid_zone_matches_absent(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An unloadable zone behaves like an absent one (US2-S5)."""
        freezer.move_to(_NOW)
        await self._assert_three_stays(hass, "Not/AZone")

    async def test_absent_zone_early_utc(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Early in the UTC day the UTC date is still pending (US2-S2)."""
        freezer.move_to(_NOW.replace(hour=2))
        data = await _cutoff_publish(
            hass,
            self._three_stays()[:2],
            [_dated_listing("listing-001", "")],
        )

        today = _published(data, "listing-001", "res-0615")
        assert (today.status, today.reservation_status) == ("unknown", "confirmed")
        assert today.checkout_indeterminate is False
        yesterday = _published(data, "listing-001", "res-0614")
        assert yesterday.status == "unknown"
        assert yesterday.reservation_status == "confirmed"
        assert yesterday.checkout_indeterminate is True

    @pytest.mark.parametrize(
        ("instant", "status", "marker"),
        [
            (datetime(2026, 6, 15, 9, 59, tzinfo=UTC), "unknown", False),
            (datetime(2026, 6, 15, 10, 0, tzinfo=UTC), "unknown", True),
            (datetime(2026, 6, 16, 11, 59, tzinfo=UTC), "unknown", True),
            (datetime(2026, 6, 16, 12, 0, tzinfo=UTC), "checked_out", False),
        ],
    )
    async def test_band_edges(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        instant: datetime,
        status: str,
        marker: bool,
    ) -> None:
        """The band runs from 10:00 UTC on C to 12:00 UTC on C+1 (FR-004)."""
        freezer.move_to(instant)
        data = await _cutoff_publish(
            hass,
            [self._three_stays()[1]],
            [_dated_listing("listing-001", "")],
        )

        projection = _published(data, "listing-001", "res-0615")
        assert projection.status == status
        assert projection.checkout_indeterminate is marker

    async def test_checked_in_source_is_marked(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A checked-in source in the band is marked too (US1-S2)."""
        freezer.move_to(_NOW)
        data = await _cutoff_publish(
            hass,
            [
                _dated_v3(
                    "res-in",
                    [_dated_seg("listing-001", "2026-06-13", "2026-06-15")],
                    status="checked_in",
                ),
            ],
            [_dated_listing("listing-001", "")],
        )

        projection = _published(data, "listing-001", "res-in")
        assert projection.status == "unknown"
        assert projection.reservation_status == "checked_in"
        assert projection.checkout_indeterminate is True

    @pytest.mark.parametrize(
        ("timezone", "ahead_today"),
        [
            ("Pacific/Kiritimati", "2026-06-16"),
            ("Pacific/Pago_Pago", "2026-06-15"),
        ],
    )
    async def test_verified_zone_checkout_day(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        timezone: str,
        ahead_today: str,
    ) -> None:
        """A verified local checkout day stays a candidate (US3-S2)."""
        freezer.move_to(_NOW)
        local_today = date.fromisoformat(ahead_today)
        local_yesterday = (local_today - timedelta(days=1)).isoformat()
        data = await _cutoff_publish(
            hass,
            [
                _dated_v3(
                    "res-today",
                    [_dated_seg("listing-001", "2026-06-10", ahead_today)],
                ),
                _dated_v3(
                    "res-yesterday",
                    [_dated_seg("listing-001", "2026-06-10", local_yesterday)],
                ),
            ],
            [_dated_listing("listing-001", timezone)],
        )

        today = _published(data, "listing-001", "res-today")
        assert (today.status, today.reservation_status) == ("unknown", "confirmed")
        assert today.checkout_indeterminate is False
        yesterday = _published(data, "listing-001", "res-yesterday")
        assert yesterday.status == "checked_out"
        assert yesterday.reservation_status is None
        assert yesterday.checkout_indeterminate is False

    async def test_verified_zone_ongoing(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An ongoing date-only stay stays a candidate (US3-S3)."""
        freezer.move_to(_NOW)
        data = await _cutoff_publish(
            hass,
            [
                _dated_v3(
                    "res-ongoing",
                    [_dated_seg("listing-001", "2026-06-14", "2026-06-16")],
                ),
            ],
            [_dated_listing("listing-001", "UTC")],
        )

        projection = _published(data, "listing-001", "res-ongoing")
        assert projection.status == "unknown"
        assert projection.reservation_status == "confirmed"
        assert projection.checkout_indeterminate is False

    @pytest.mark.parametrize(
        ("minute_offset", "status"),
        [(-1, "confirmed"), (0, "checked_out")],
    )
    async def test_exact_checkout_boundary(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        minute_offset: int,
        status: str,
    ) -> None:
        """An exact checkout ends the stay at its instant (US3-S1)."""
        freezer.move_to(
            datetime(2026, 6, 15, 11, 0, tzinfo=UTC) + timedelta(minutes=minute_offset),
        )
        data = await _cutoff_publish(
            hass,
            [
                _dated_v3(
                    "res-exact",
                    [_dated_seg("listing-001", "2026-06-12", "2026-06-15")],
                ),
            ],
            [_timed_listing("listing-001")],
        )

        projection = _published(data, "listing-001", "res-exact")
        assert projection.status == status
        assert projection.reservation_status is None
        assert projection.checkout_indeterminate is False

    async def test_canceled_unchanged(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A canceled stay in the band keeps its status (FR-011)."""
        freezer.move_to(_NOW)
        data = await _cutoff_publish(
            hass,
            [
                _dated_v3(
                    "res-canceled",
                    [_dated_seg("listing-001", "2026-06-13", "2026-06-15")],
                    status="canceled",
                ),
            ],
            [_dated_listing("listing-001", "")],
        )

        projection = _published(data, "listing-001", "res-canceled")
        assert projection.status == "canceled"
        assert projection.reservation_status is None
        assert projection.checkout_indeterminate is False

    async def test_history_window_unchanged(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Classification never trims the history window (FR-011)."""
        freezer.move_to(_NOW)
        stays = self._three_stays()[:2]
        listing = _dated_listing("listing-001", "")

        narrow = await _cutoff_publish(hass, stays, [listing], past_days=1)

        assert {r.id for r in narrow.get("listing-001", [])} == {"res-0615"}
        projection = _published(narrow, "listing-001", "res-0615")
        assert projection.status == "unknown"
        assert projection.reservation_status == "confirmed"
        assert projection.checkout_indeterminate is True


class TestCheckoutOutcome:
    """The pure checkout classification helper (016 FR-002 to FR-005)."""

    @pytest.mark.parametrize("check_out_local", [None, "not-a-date", "2026-6-15"])
    @pytest.mark.parametrize("zone", [None, ZoneInfo("UTC")])
    def test_no_checkout_is_indeterminate(
        self,
        check_out_local: str | None,
        zone: ZoneInfo | None,
    ) -> None:
        """Without a date or an instant nothing is decided (FR-005)."""
        outcome = coordinator_module._checkout_outcome(
            None,
            check_out_local,
            zone,
            _NOW,
        )
        assert outcome == "indeterminate"

    @pytest.mark.parametrize(
        ("offset", "expected"),
        [(timedelta(minutes=-1), "pending"), (timedelta(0), "past")],
    )
    def test_exact_instant(self, offset: timedelta, expected: str) -> None:
        """An exact checkout decides at its instant (FR-002)."""
        check_out = datetime(2026, 6, 15, 11, 0, tzinfo=UTC)
        outcome = coordinator_module._checkout_outcome(
            check_out,
            "2026-06-15",
            None,
            check_out + offset,
        )
        assert outcome == expected

    @pytest.mark.parametrize(
        ("check_out_local", "expected"),
        [("2026-06-14", "past"), ("2026-06-15", "pending")],
    )
    def test_verified_zone_date(self, check_out_local: str, expected: str) -> None:
        """A verified zone decides on the local date (FR-003)."""
        outcome = coordinator_module._checkout_outcome(
            None,
            check_out_local,
            ZoneInfo("UTC"),
            _NOW,
        )
        assert outcome == expected

    @pytest.mark.parametrize(
        ("check_out_local", "expected"),
        [
            ("2026-06-14", "past"),
            ("2026-06-15", "indeterminate"),
            ("2026-06-16", "pending"),
        ],
    )
    def test_unverified_zone_date(self, check_out_local: str, expected: str) -> None:
        """Without a zone every offset must agree (FR-004)."""
        outcome = coordinator_module._checkout_outcome(
            None,
            check_out_local,
            None,
            _NOW,
        )
        assert outcome == expected


class TestCheckoutCutoffSegments:
    """Segment choice under the checkout cutoff (016 FR-008, US4)."""

    async def test_return_stay_prefers_pending_segment(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An A -> B -> A stay projects its pending A segment (US4-S1)."""
        freezer.move_to(_NOW)
        data = await _cutoff_publish(
            hass,
            [
                _dated_v3(
                    "res-return",
                    [
                        _dated_seg("listing-001", "2026-06-13", "2026-06-15"),
                        _dated_seg(
                            "listing-002",
                            "2026-06-15",
                            "2026-06-17",
                            position=1,
                        ),
                        _dated_seg(
                            "listing-001",
                            "2026-06-17",
                            "2026-06-19",
                            position=2,
                        ),
                    ],
                ),
            ],
            [
                _dated_listing("listing-001", ""),
                _dated_listing("listing-002", ""),
            ],
        )

        projection = _published(data, "listing-001", "res-return")
        assert projection.check_in_local == "2026-06-17"
        assert projection.check_out_local == "2026-06-19"
        assert projection.status == "unknown"
        assert projection.reservation_status == "confirmed"
        assert projection.checkout_indeterminate is False

    async def test_earliest_indeterminate_segment(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """The earliest indeterminate segment wins over the latest."""
        freezer.move_to(datetime(2026, 6, 16, 11, 0, tzinfo=UTC))
        segments = [
            replace(
                _dated_seg("unit-0", "2026-06-10", "2026-06-12"),
                parent_listing_id="listing-p",
            ),
            replace(
                _dated_seg("unit-1", "2026-06-13", "2026-06-15", position=1),
                parent_listing_id="listing-p",
            ),
            replace(
                _dated_seg("unit-2", "2026-06-14", "2026-06-16", position=2),
                parent_listing_id="listing-p",
            ),
        ]
        data = await _cutoff_publish(
            hass,
            [_dated_v3("res-units", segments)],
            [_dated_listing("listing-p", "")],
        )

        projection = _published(data, "listing-p", "res-units")
        assert projection.check_in_local == "2026-06-13"
        assert projection.check_out_local == "2026-06-15"
        assert projection.status == "unknown"
        assert projection.reservation_status == "confirmed"
        assert projection.checkout_indeterminate is True

    async def test_segment_per_listing(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Each listing classifies its own segment (US4-S2)."""
        freezer.move_to(_NOW)
        data = await _cutoff_publish(
            hass,
            [
                _dated_v3(
                    "res-move",
                    [
                        _dated_seg("listing-001", "2026-06-10", "2026-06-12"),
                        _dated_seg(
                            "listing-002",
                            "2026-06-12",
                            "2026-06-20",
                            position=1,
                        ),
                    ],
                ),
            ],
            [
                _dated_listing("listing-001", ""),
                _dated_listing("listing-002", ""),
            ],
        )

        ended = _published(data, "listing-001", "res-move")
        assert (ended.status, ended.reservation_status) == ("checked_out", None)
        assert ended.checkout_indeterminate is False
        pending = _published(data, "listing-002", "res-move")
        assert pending.status == "unknown"
        assert pending.reservation_status == "confirmed"
        assert pending.checkout_indeterminate is False

    async def test_verified_and_unverified_listings(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """One checkout date is decided per listing zone (US4-S3)."""
        freezer.move_to(_NOW)
        data = await _cutoff_publish(
            hass,
            [
                _dated_v3(
                    "res-verified",
                    [_dated_seg("listing-001", "2026-06-13", "2026-06-15")],
                ),
                _dated_v3(
                    "res-unverified",
                    [_dated_seg("listing-002", "2026-06-13", "2026-06-15")],
                ),
            ],
            [
                _dated_listing("listing-001", "UTC"),
                _dated_listing("listing-002", ""),
            ],
        )

        verified = _published(data, "listing-001", "res-verified")
        assert verified.status == "unknown"
        assert verified.checkout_indeterminate is False
        unverified = _published(data, "listing-002", "res-unverified")
        assert unverified.status == "unknown"
        assert unverified.checkout_indeterminate is True


def _capture_boundary_timers(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[datetime, Any, MagicMock]]:
    """Capture scheduled boundary callbacks without starting real timers.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        Scheduled UTC instants, callbacks and cancellation handles.
    """
    timers: list[tuple[datetime, Any, MagicMock]] = []

    def track_boundary(
        _hass: HomeAssistant,
        callback: Any,
        point_in_time: datetime,
    ) -> MagicMock:
        """Capture a scheduled callback without starting a real timer."""
        cancel = MagicMock()
        timers.append((point_in_time, callback, cancel))
        return cancel

    monkeypatch.setattr(
        coordinator_module,
        "async_track_point_in_utc_time",
        track_boundary,
        raising=False,
    )
    return timers


async def _refresh_with_boundary_capture(
    coordinator: ReservationsCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[datetime, Any, MagicMock]]:
    """Refresh a coordinator while capturing its scheduled boundary callbacks.

    Args:
        coordinator: The coordinator to refresh.
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        Scheduled UTC instants, callbacks and cancellation handles.
    """
    timers = _capture_boundary_timers(monkeypatch)
    await coordinator.identity.async_load()
    await coordinator.async_refresh()
    return timers


class TestCheckoutBoundaryReprojection:
    """Schedule local checkout state transitions from verified snapshots."""

    async def test_stop_listener_is_event_loop_safe_and_removed_once(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A stop callback is loop-safe and shutdown avoids double removal."""
        remove_listener = MagicMock()
        with patch.object(
            type(hass.bus),
            "async_listen_once",
            autospec=True,
            return_value=remove_listener,
        ) as listen_once:
            coordinator = _published_coordinator(hass, [], [])

        stop_callback = listen_once.call_args.args[2]
        assert getattr(stop_callback, "_hass_callback", False)
        stop_callback(MagicMock())

        await coordinator.async_shutdown()

        remove_listener.assert_not_called()

    async def test_exact_checkout_schedules_api_free_reprojection(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An exact instant is reprojected without making another API request."""
        freezer.move_to(_NOW)
        checkout = _NOW + timedelta(minutes=1)
        coordinator = _published_coordinator(
            hass,
            [_stay("res-boundary", -1, 1 / 1440)],
            [_timed_listing("listing-001")],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert [point for point, _callback, _cancel in timers] == [checkout]
        api_client = cast(AsyncMock, coordinator.api_client)
        assert api_client.get_reservations.await_count == 1

        freezer.move_to(checkout)
        timers[0][1](checkout)

        assert api_client.get_reservations.await_count == 1
        projection = _published(coordinator.data, "listing-001", "res-boundary")
        assert projection.status == "checked_out"
        assert _build_upcoming(coordinator.data["listing-001"]) == []

    @pytest.mark.parametrize(
        ("now", "timezone", "expected"),
        [
            (
                _NOW,
                "America/New_York",
                datetime(2026, 6, 16, 4, 0, tzinfo=UTC),
            ),
            (
                datetime(2026, 6, 15, 2, 0, tzinfo=UTC),
                "",
                datetime(2026, 6, 15, 10, 0, tzinfo=UTC),
            ),
            (
                _NOW,
                "",
                datetime(2026, 6, 16, 12, 0, tzinfo=UTC),
            ),
        ],
    )
    async def test_date_only_checkout_schedules_policy_boundary(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
        now: datetime,
        timezone: str,
        expected: datetime,
    ) -> None:
        """Date-only boundaries preserve verified and unverified policies."""
        freezer.move_to(now)
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-date-boundary",
                    [_dated_seg("listing-001", "2026-06-15", "2026-06-15")],
                ),
            ],
            [_dated_listing("listing-001", timezone)],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert [point for point, _callback, _cancel in timers] == [expected]

    async def test_resolved_listing_checkout_time_schedules_exact_instant(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A cached listing default resolves the date-only checkout instant."""
        freezer.move_to(_NOW)
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-default-checkout-time",
                    [_dated_seg("listing-001", "2026-06-13", "2026-06-15")],
                ),
            ],
            [
                _timed_listing(
                    "listing-001",
                    timezone="America/New_York",
                    check_in_time="15:00",
                    check_out_time="11:00",
                ),
            ],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert [point for point, _callback, _cancel in timers] == [
            datetime(2026, 6, 15, 15, 0, tzinfo=UTC),
        ]

    async def test_unverified_checkout_schedules_both_band_edges(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The indeterminate band ends at noon UTC the following day."""
        freezer.move_to(datetime(2026, 6, 15, 11, 0, tzinfo=UTC))
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-band-edges",
                    [_dated_seg("listing-001", "2026-06-15", "2026-06-15")],
                ),
            ],
            [_dated_listing("listing-001", "")],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert [point for point, _callback, _cancel in timers] == [
            datetime(2026, 6, 16, 12, 0, tzinfo=UTC),
        ]

    async def test_unverified_first_edge_recomputes_second_edge(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The 10:00 UTC transition schedules the later 12:00 UTC edge."""
        freezer.move_to(datetime(2026, 6, 15, 2, 0, tzinfo=UTC))
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-band-transition",
                    [_dated_seg("listing-001", "2026-06-15", "2026-06-15")],
                ),
            ],
            [_dated_listing("listing-001", "")],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert timers[0][0] == datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
        freezer.move_to(timers[0][0])
        timers[0][1](timers[0][0])

        assert len(timers) == 2
        assert timers[1][0] == datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
        projection = _published(coordinator.data, "listing-001", "res-band-transition")
        assert projection.status == "unknown"
        assert projection.checkout_indeterminate

    async def test_simultaneous_checkouts_share_one_timer(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Multiple records at one instant are projected by a single callback."""
        freezer.move_to(_NOW)
        checkout = _NOW + timedelta(minutes=1)
        coordinator = _published_coordinator(
            hass,
            [
                _stay("res-simultaneous-a", -1, 1 / 1440),
                _stay("res-simultaneous-b", -1, 1 / 1440),
            ],
            [_timed_listing("listing-001")],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert len(timers) == 1
        assert timers[0][0] == checkout
        freezer.move_to(checkout)
        timers[0][1](checkout)

        assert {
            reservation.id: reservation.status
            for reservation in coordinator.data["listing-001"]
        } == {
            "res-simultaneous-a": "checked_out",
            "res-simultaneous-b": "checked_out",
        }

    async def test_earliest_candidate_runs_before_later_checkout(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One timer selects the earliest instant and then schedules the next."""
        freezer.move_to(_NOW)
        first_checkout = _NOW + timedelta(minutes=1)
        second_checkout = _NOW + timedelta(minutes=2)
        coordinator = _published_coordinator(
            hass,
            [
                _stay("res-later", -1, 2 / 1440),
                _stay("res-earlier", -1, 1 / 1440),
            ],
            [_timed_listing("listing-001")],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert timers[0][0] == first_checkout
        freezer.move_to(first_checkout)
        timers[0][1](first_checkout)
        assert timers[1][0] == second_checkout

        freezer.move_to(second_checkout)
        timers[1][1](second_checkout)
        statuses = {
            reservation.id: reservation.status
            for reservation in coordinator.data["listing-001"]
        }
        assert statuses == {
            "res-earlier": "checked_out",
            "res-later": "checked_out",
        }

    async def test_dst_midnight_boundary_uses_first_instant_of_new_date(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A nonexistent wall-clock midnight resolves to the date transition."""
        freezer.move_to(datetime(2018, 11, 3, 12, 0, tzinfo=UTC))
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-dst-boundary",
                    [_dated_seg("listing-001", "2018-11-02", "2018-11-03")],
                ),
            ],
            [_dated_listing("listing-001", "America/Sao_Paulo")],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert [point for point, _callback, _cancel in timers] == [
            datetime(2018, 11, 4, 3, 0, tzinfo=UTC),
        ]

    async def test_ambiguous_midnight_reprojects_each_date_transition(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A repeated midnight can cross the checkout date more than once."""
        freezer.move_to(datetime(2000, 10, 28, 12, 0, tzinfo=UTC))
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-fold-boundary",
                    [_dated_seg("listing-001", "2000-10-27", "2000-10-28")],
                ),
            ],
            [_dated_listing("listing-001", "America/Goose_Bay")],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        first_transition = datetime(2000, 10, 29, 3, 0, tzinfo=UTC)
        repeated_date_transition = datetime(2000, 10, 29, 3, 1, tzinfo=UTC)
        second_midnight = datetime(2000, 10, 29, 4, 0, tzinfo=UTC)

        assert timers[0][0] == first_transition
        freezer.move_to(first_transition)
        timers[0][1](first_transition)
        assert timers[1][0] == repeated_date_transition
        assert (
            _published(
                coordinator.data,
                "listing-001",
                "res-fold-boundary",
            ).status
            == "checked_out"
        )

        freezer.move_to(repeated_date_transition)
        timers[1][1](repeated_date_transition)
        assert timers[2][0] == second_midnight
        assert (
            _published(
                coordinator.data,
                "listing-001",
                "res-fold-boundary",
            ).status
            == "unknown"
        )

        freezer.move_to(second_midnight)
        timers[2][1](second_midnight)
        assert (
            _published(
                coordinator.data,
                "listing-001",
                "res-fold-boundary",
            ).status
            == "checked_out"
        )

    async def test_fold_reversal_schedules_an_earlier_segment_again(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A reselected earlier segment keeps its date-reversal boundary."""
        freezer.move_to(datetime(2000, 10, 28, 12, 0, tzinfo=UTC))
        reservation = _dated_v3(
            "res-fold-reselection",
            [
                _dated_seg("listing-001", "2000-10-27", "2000-10-28"),
                _dated_seg("listing-002", "2000-10-28", "2000-10-30"),
                _dated_seg("listing-001", "2000-10-30", "2000-10-31"),
            ],
        )
        coordinator = _published_coordinator(
            hass,
            [reservation],
            [
                _dated_listing("listing-001", "America/Goose_Bay"),
                _dated_listing("listing-002", "UTC"),
            ],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)
        first_transition = datetime(2000, 10, 29, 3, 0, tzinfo=UTC)
        date_reversal = datetime(2000, 10, 29, 3, 1, tzinfo=UTC)
        second_midnight = datetime(2000, 10, 29, 4, 0, tzinfo=UTC)

        assert timers[0][0] == first_transition
        freezer.move_to(first_transition)
        timers[0][1](first_transition)
        assert timers[1][0] == date_reversal
        assert (
            _published(
                coordinator.data,
                "listing-001",
                "res-fold-reselection",
            ).check_out_local
            == "2000-10-31"
        )

        freezer.move_to(date_reversal)
        timers[1][1](date_reversal)
        assert timers[2][0] == second_midnight
        assert (
            _published(
                coordinator.data,
                "listing-001",
                "res-fold-reselection",
            ).check_out_local
            == "2000-10-28"
        )

    async def test_projection_failure_clears_data_and_notifies_listeners(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed fresh projection makes entities unavailable immediately."""
        freezer.move_to(_NOW)
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-projection-failure",
                    [_dated_seg("listing-001", "2026-06-14", "2026-06-15")],
                ),
            ],
            [_dated_listing("listing-001", "UTC")],
        )
        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)
        boundary = timers[0][0]
        previous_data = coordinator.data

        with (
            patch.object(
                coordinator,
                "_project_verified_snapshot",
                side_effect=RuntimeError("projection failed"),
            ),
            patch.object(coordinator, "async_update_listeners") as update_listeners,
        ):
            freezer.move_to(boundary)
            timers[0][1](boundary)

        assert previous_data is not None
        assert coordinator.data is None
        assert coordinator.last_update_success
        assert not coordinator.snapshot_stale
        update_listeners.assert_called_once_with()

    async def test_skipped_local_date_boundary_uses_first_existing_instant(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A skipped calendar date still advances at the correct UTC instant."""
        freezer.move_to(datetime(2011, 12, 29, 12, 0, tzinfo=UTC))
        coordinator = _published_coordinator(
            hass,
            [
                _dated_v3(
                    "res-skipped-date",
                    [_dated_seg("listing-001", "2011-12-28", "2011-12-29")],
                ),
            ],
            [_dated_listing("listing-001", "Pacific/Apia")],
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert [point for point, _callback, _cancel in timers] == [
            datetime(2011, 12, 30, 10, 0, tzinfo=UTC),
        ]

    async def test_parent_attributed_child_uses_child_timezone(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Parent attribution does not replace the source segment's zone."""
        freezer.move_to(_NOW)
        child_segment = replace(
            _dated_seg("unit-child", "2026-06-13", "2026-06-15"),
            parent_listing_id="listing-001",
        )
        coordinator = _published_coordinator(
            hass,
            [_dated_v3("res-child-zone", [child_segment])],
            [
                _dated_listing("listing-001", "UTC"),
                _dated_listing("unit-child", "America/Los_Angeles"),
            ],
        )
        coordinator.listings_coordinator.data = {
            "listing-001": _dated_listing("listing-001", "UTC"),
        }

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert [point for point, _callback, _cancel in timers] == [
            datetime(2026, 6, 16, 7, 0, tzinfo=UTC),
        ]

    @pytest.mark.parametrize(
        ("check_out", "check_out_local", "zone"),
        [
            (None, None, None),
            (None, "not-a-date", None),
            (datetime(2026, 6, 15, 11, 59, tzinfo=UTC), None, None),
        ],
    )
    def test_missing_invalid_or_past_checkout_has_no_candidate(
        self,
        check_out: datetime | None,
        check_out_local: str | None,
        zone: ZoneInfo | None,
    ) -> None:
        """Unknown or elapsed checkout data cannot create a timer."""
        assert (
            coordinator_module._checkout_boundary(
                check_out,
                check_out_local,
                zone,
                _NOW,
            )
            is None
        )

    def test_offset_checkout_normalizes_to_utc(
        self,
    ) -> None:
        """An offset-aware checkout preserves its exact instant."""
        checkout = datetime(
            2026,
            6,
            15,
            14,
            0,
            tzinfo=ZoneInfo("Europe/Paris"),
        )

        assert (
            coordinator_module._checkout_boundary(
                checkout,
                None,
                None,
                datetime(2026, 6, 15, 11, 59, tzinfo=UTC),
            )
            == _NOW
        )
        assert coordinator_module._checkout_boundary(checkout, None, None, _NOW) is None

    async def test_past_and_non_temporal_records_schedule_no_timer(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Past checkouts and non-temporal lifecycle states need no timer."""
        freezer.move_to(_NOW)
        reservations = [
            _stay("res-past", -2, -1 / 1440),
            replace(
                _stay("res-cancelled", -1, 1 / 1440),
                status="cancelled",
            ),
        ]
        coordinator = _published_coordinator(
            hass,
            reservations,
            [_timed_listing("listing-001")],
        )
        api_client = cast(AsyncMock, coordinator.api_client)
        api_client.get_reservations.return_value = make_fetch_result(
            reservations,
            returned_ids=("res-cancelled", "res-past"),
        )

        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)

        assert timers == []

    @pytest.mark.parametrize("with_existing_timer", [False, True])
    async def test_slow_guest_resolution_reprojects_at_completion(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
        with_existing_timer: bool,
    ) -> None:
        """A slow lookup cannot overwrite a checkout that crossed meanwhile."""
        freezer.move_to(_NOW)
        checkout = _NOW + timedelta(minutes=1)
        coordinator = _published_coordinator(
            hass,
            [_stay("res-slow-refresh", -1, 1 / 1440)],
            [_timed_listing("listing-001")],
        )
        timers = _capture_boundary_timers(monkeypatch)
        await coordinator.identity.async_load()
        if with_existing_timer:
            await coordinator.async_refresh()

        original_resolve_guests = coordinator._resolve_guests

        async def delayed_resolution(guest_ids: list[str]) -> GuestLookupResult:
            """Cross checkout and deliver any previously queued boundary."""
            freezer.move_to(checkout)
            if with_existing_timer:
                timers[0][1](checkout)
            return await original_resolve_guests(guest_ids)

        monkeypatch.setattr(coordinator, "_resolve_guests", delayed_resolution)
        await coordinator.async_refresh()

        projection = _published(
            coordinator.data,
            "listing-001",
            "res-slow-refresh",
        )
        assert projection.status == "checked_out"

    async def test_stale_snapshot_reprojects_at_boundary(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed refresh keeps stale data and reprojects it without a fetch."""
        freezer.move_to(_NOW)
        checkout = _NOW + timedelta(minutes=1)
        coordinator = _published_coordinator(
            hass,
            [_stay("res-stale-boundary", -1, 1 / 1440)],
            [_timed_listing("listing-001")],
        )
        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)
        api_client = cast(AsyncMock, coordinator.api_client)
        api_client.get_reservations.side_effect = GuestyConnectionError("offline")

        await coordinator.async_refresh()

        assert coordinator.snapshot_stale
        assert coordinator.last_update_success is False
        accepted_snapshot = coordinator._accepted_snapshot
        assert len(timers) == 2
        freezer.move_to(checkout)
        timers[-1][1](checkout)

        assert api_client.get_reservations.await_count == 2
        assert coordinator.snapshot_stale
        assert coordinator.last_update_success is False
        assert coordinator._accepted_snapshot is accepted_snapshot
        projection = _published(
            coordinator.data,
            "listing-001",
            "res-stale-boundary",
        )
        assert projection.status == "checked_out"

    async def test_refresh_replaces_timer_and_invalidates_old_callback(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Only a callback bound to the current snapshot can publish."""
        freezer.move_to(_NOW)
        checkout = _NOW + timedelta(minutes=1)
        coordinator = _published_coordinator(
            hass,
            [_stay("res-replaced-boundary", -1, 1 / 1440)],
            [_timed_listing("listing-001")],
        )
        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)
        await coordinator.async_refresh()

        assert len(timers) == 2
        timers[0][2].assert_called_once()
        with patch.object(
            coordinator,
            "_project_verified_snapshot",
            wraps=coordinator._project_verified_snapshot,
        ) as project:
            timers[0][1](checkout)
            project.assert_not_called()

    async def test_no_candidate_refresh_cancels_existing_timer(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An accepted empty snapshot removes the previous timer."""
        freezer.move_to(_NOW)
        coordinator = _published_coordinator(
            hass,
            [_stay("res-removed-boundary", -1, 1 / 1440)],
            [_timed_listing("listing-001")],
        )
        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)
        api_client = cast(AsyncMock, coordinator.api_client)
        api_client.get_reservations.return_value = make_fetch_result([])

        await coordinator.async_refresh()

        assert len(timers) == 1
        timers[0][2].assert_called_once()
        assert coordinator.data == {}

    async def test_shutdown_cancels_and_invalidates_boundary(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Shutdown prevents a queued timer from publishing."""
        freezer.move_to(_NOW)
        checkout = _NOW + timedelta(minutes=1)
        coordinator = _published_coordinator(
            hass,
            [_stay("res-shutdown-boundary", -1, 1 / 1440)],
            [_timed_listing("listing-001")],
        )
        timers = await _refresh_with_boundary_capture(coordinator, monkeypatch)
        before = coordinator.data

        await coordinator.async_shutdown()

        timers[0][2].assert_called_once()
        timers[0][1](checkout)
        assert coordinator.data == before
