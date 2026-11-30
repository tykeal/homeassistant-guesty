# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Tests for Guesty integration setup and teardown."""

from __future__ import annotations

import logging
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.guesty import ISSUE_FINANCIAL_DEPRECATED, HATokenStorage
from custom_components.guesty.actions import (
    SERVICE_ADD_NOTE,
    ReservationIdentityAbsentError,
    guard_reservation_write,
)
from custom_components.guesty.api.exceptions import (
    GuestyActionError,
    GuestyAuthError,
    GuestyConnectionError,
)
from custom_components.guesty.api.models import (
    CachedToken,
    GuestyListing,
    GuestyMoney,
    GuestyReservation,
    RejectedCode,
    ReservationFetchResult,
)
from custom_components.guesty.const import (
    CONF_CF_SCAN_INTERVAL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_RESERVATION_SCAN_INTERVAL,
    CONF_RESERVATIONS_API,
    CONF_SCAN_INTERVAL,
    CONF_SELECTED_LISTINGS,
    CONF_TAG_FILTER,
    DEFAULT_CF_SCAN_INTERVAL,
    DEFAULT_RESERVATION_SCAN_INTERVAL,
    DEFAULT_RESERVATIONS_API,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LEGACY_RESERVATIONS_RETIREMENT_DATE,
    RESERVATIONS_API_LEGACY,
    RESERVATIONS_API_V3,
    SERVICE_SET_CUSTOM_FIELD,
)
from custom_components.guesty.coordinator import (
    ReservationsCoordinator,
    VerifiedSnapshot,
)
from custom_components.guesty.identity import (
    CONTINUITY_VERIFIED,
    EVIDENCE_COMPROMISED,
    EVIDENCE_READY,
    EVIDENCE_REVALIDATING,
    REFUSAL_EVIDENCE_REPAIR,
    REFUSAL_EVIDENCE_UNAVAILABLE,
    REFUSAL_REVALIDATING,
    IdentityBaseline,
    ReservationIdentityGuard,
    _IdentityStore,
    conflict_evidence_storage_key,
    storage_key,
)
from tests.conftest import (
    device_for_listing,
    device_in_registry,
    make_fetch_result,
    make_identity_reservation,
    stub_guesty_network,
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


class TestAsyncSetupEntry:
    """Tests for async_setup_entry."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for setup tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_creates_runtime_data(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup creates token_manager, api_client, coordinator."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert DOMAIN in hass.data
        assert entry.entry_id in hass.data[DOMAIN]
        data = hass.data[DOMAIN][entry.entry_id]
        assert "token_manager" in data
        assert "api_client" in data
        assert "actions_client" in data

    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        side_effect=GuestyConnectionError("cannot connect"),
    )
    async def test_setup_failure_raises_not_ready(
        self,
        mock_test: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup raises ConfigEntryNotReady on connection failure."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.SETUP_RETRY

    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        side_effect=GuestyAuthError("bad creds"),
    )
    async def test_auth_error_raises_not_ready(
        self,
        mock_test: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup raises ConfigEntryNotReady on auth failure."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.SETUP_RETRY

    @patch(
        "custom_components.guesty.GuestyApiClient.get_account_id",
        new_callable=AsyncMock,
        side_effect=GuestyConnectionError("account lookup failed"),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_account_id_failure_logs_warning(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_account: AsyncMock,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Account ID failure logs warning but loads."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        with caplog.at_level(logging.WARNING):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert "Failed to fetch Guesty account ID" in caplog.text

    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        side_effect=GuestyConnectionError("network down"),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_first_refresh_failure_retries(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """First refresh failure triggers setup retry."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.SETUP_RETRY

    @patch(
        "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
        new_callable=AsyncMock,
        side_effect=GuestyConnectionError("cf network down"),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_cf_refresh_failure_logs_debug_but_loads(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_cf_defs: AsyncMock,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """CF coordinator failure logs debug but loads."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        with caplog.at_level(logging.DEBUG):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert "Custom field definitions unavailable" in caplog.text


class TestAsyncUnloadEntry:
    """Tests for async_unload_entry."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for unload tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_cleans_data(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Unload shuts down coordinators and removes hass.data."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.NOT_LOADED
        assert entry.entry_id not in hass.data.get(DOMAIN, {})

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_cancels_queued_checkout_boundary(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """A queued boundary callback cannot publish after real entry unload."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        timers: list[tuple[Any, datetime, Any]] = []

        def capture_timer(
            _hass: HomeAssistant,
            callback: Any,
            point_in_time: datetime,
        ) -> Any:
            """Record the real coordinator's scheduled timer."""
            cancel = MagicMock()
            timers.append((callback, point_in_time, cancel))
            return cancel

        with patch(
            "custom_components.guesty.coordinator.async_track_point_in_utc_time",
            side_effect=capture_timer,
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED
            data = hass.data[DOMAIN][entry.entry_id]
            coordinator = data["reservations_coordinator"]
            coordinator.listings_coordinator.data = {
                sample_listing.id: sample_listing,
            }
            now = datetime.now(UTC)
            reservation = GuestyReservation(
                id="res-unload-boundary",
                listing_id=sample_listing.id,
                status="confirmed",
                check_in=now - timedelta(days=1),
                check_out=now + timedelta(minutes=1),
            )
            coordinator._verified_snapshot = VerifiedSnapshot(
                reservations=(reservation,),
                stale_ids=frozenset(),
                accepted_at=now,
            )
            coordinator._schedule_checkout_boundary()
            assert len(timers) == 1
            published_before_unload = coordinator.data

            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()

            assert entry.state is ConfigEntryState.NOT_LOADED
            assert entry.entry_id not in hass.data.get(DOMAIN, {})
            timers[0][2].assert_called_once()
            timers[0][0](timers[0][1])
            assert coordinator.data == published_before_unload


class TestHATokenStorage:
    """Tests for HATokenStorage persistence."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for token tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_save_and_load_token(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """save_token persists to config_entry.data."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        storage = HATokenStorage(hass, entry)
        token = CachedToken(
            access_token="saved-token",
            token_type="Bearer",
            expires_in=86400,
            scope="open-api",
            issued_at=datetime(2025, 7, 18, 12, 0, 0, tzinfo=UTC),
        )
        await storage.save_token(token)
        assert entry.data.get("cached_token") is not None

        loaded = await storage.load_token()
        assert loaded is not None
        assert loaded.access_token == "saved-token"

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_load_token_returns_none_for_missing(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """load_token returns None when no token stored."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        storage = HATokenStorage(hass, entry)
        result = await storage.load_token()
        assert result is None

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_save_and_load_request_count(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """save/load_request_count round-trips correctly."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        storage = HATokenStorage(hass, entry)
        now = datetime(2025, 7, 18, 12, 0, 0, tzinfo=UTC)
        await storage.save_request_count(3, now)

        count, window = await storage.load_request_count()
        assert count == 3
        assert window == now

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_load_token_handles_corrupted_data(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """load_token returns None for corrupted data."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Manually corrupt token data
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, "cached_token": {"bad": "data"}},
        )

        storage = HATokenStorage(hass, entry)
        result = await storage.load_token()
        assert result is None


class TestHATokenStorageCorruptedCounters:
    """Tests for HATokenStorage handling corrupted counter data."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for counter tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_invalid_request_count_resets(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Invalid token_request_count resets to zero."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                "token_request_count": "not-a-number",
            },
        )

        storage = HATokenStorage(hass, entry)
        count, _ = await storage.load_request_count()
        assert count == 0

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_invalid_window_start_resets(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Invalid token_window_start resets to None."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                "token_request_count": 3,
                "token_window_start": "not-a-date",
            },
        )

        storage = HATokenStorage(hass, entry)
        count, window = await storage.load_request_count()
        assert window is None
        assert count == 0

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_naive_datetime_treated_as_utc(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Naive datetime from config entry is treated as UTC."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                "token_request_count": 2,
                "token_window_start": "2025-07-18T12:00:00",
            },
        )

        storage = HATokenStorage(hass, entry)
        count, window = await storage.load_request_count()
        assert window is not None
        assert window.tzinfo is UTC
        assert count == 2

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_count_resets_when_window_none(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Non-zero count with None window_start resets to 0."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                "token_request_count": 3,
            },
        )

        storage = HATokenStorage(hass, entry)
        count, window = await storage.load_request_count()
        assert window is None
        assert count == 0


class TestLogSanitization:
    """Tests ensuring credentials never appear in logs."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for log tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_no_secrets_in_logs(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Tokens and secrets never appear in log output."""
        import logging

        entry = _make_entry()
        entry.add_to_hass(hass)

        with caplog.at_level(logging.DEBUG):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        secret = entry.data[CONF_CLIENT_SECRET]
        for record in caplog.records:
            assert secret not in record.getMessage()


class TestEndToEnd:
    """End-to-end integration tests spanning full lifecycle."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for e2e tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.config_flow._validate_credentials",
        new_callable=AsyncMock,
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_flow_to_setup_to_unload(
        self,
        mock_test: AsyncMock,
        mock_validate: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Config flow → setup entry → client operational → unload."""
        from homeassistant.config_entries import SOURCE_USER
        from homeassistant.data_entry_flow import FlowResultType

        # Step 1: Config flow creates entry
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_USER},
            data={
                CONF_CLIENT_ID: "e2e-client",
                CONF_CLIENT_SECRET: "e2e-secret",
            },
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY

        # Step 2: Entry is loaded
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert entry.state is ConfigEntryState.LOADED
        assert DOMAIN in hass.data
        assert entry.entry_id in hass.data[DOMAIN]

        # Step 3: Unload
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.NOT_LOADED


class TestCoordinatorSetup:
    """Tests for coordinator integration in async_setup_entry."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for coord tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_creates_coordinator(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup creates coordinator and stores it in hass.data."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        data = hass.data[DOMAIN][entry.entry_id]
        assert "coordinator" in data

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_calls_first_refresh(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup calls async_config_entry_first_refresh."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # If first refresh was called, get_listings was called
        mock_listings.assert_awaited_once()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_removes_coordinator(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Unload removes coordinator from hass.data."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.entry_id not in hass.data.get(DOMAIN, {})

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_options_update_reconfigures_interval(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Options update listener reconfigures coordinator interval."""
        from datetime import timedelta

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        assert coordinator.update_interval == timedelta(
            minutes=DEFAULT_SCAN_INTERVAL,
        )

        # Update options
        hass.config_entries.async_update_entry(
            entry,
            options={CONF_SCAN_INTERVAL: 10},
        )
        await hass.async_block_till_done()

        assert coordinator.update_interval == timedelta(minutes=10)


class TestReservationsCoordinatorSetup:
    """Tests for ReservationsCoordinator in async_setup_entry."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for res tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_creates_reservations_coordinator(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup creates reservations coordinator in hass.data."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        data = hass.data[DOMAIN][entry.entry_id]
        assert "reservations_coordinator" in data

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_reservations_first_refresh_called(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup calls first refresh on reservations coordinator."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        mock_reservations.assert_awaited_once()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_removes_reservations_coordinator(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Unload removes reservations coordinator from hass.data."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.entry_id not in hass.data.get(DOMAIN, {})

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_options_update_reconfigures_reservation_interval(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Options update reconfigures reservation coordinator."""
        from datetime import timedelta

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        res_coordinator = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        assert res_coordinator.update_interval == timedelta(
            minutes=DEFAULT_RESERVATION_SCAN_INTERVAL,
        )

        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_SCAN_INTERVAL: 15,
                CONF_RESERVATION_SCAN_INTERVAL: 10,
            },
        )
        await hass.async_block_till_done()

        assert res_coordinator.update_interval == timedelta(
            minutes=10,
        )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        side_effect=GuestyConnectionError("network down"),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_reservation_refresh_failure_retries(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Reservation first refresh failure retries setup."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.SETUP_RETRY
        mock_reservations.assert_awaited()


class TestAsyncSetupEntryCustomFields:
    """Tests for custom field integration in async_setup_entry (T018)."""

    @patch(
        "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_creates_cf_client_and_coordinator(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_get_defs: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup creates custom fields client and coordinator."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        data = hass.data[DOMAIN][entry.entry_id]
        assert "cf_client" in data
        assert "cf_coordinator" in data

    @patch(
        "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_registers_service(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_get_defs: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup registers guesty.set_custom_field service."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert hass.services.has_service(DOMAIN, SERVICE_SET_CUSTOM_FIELD)

    @patch(
        "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_removes_service_and_coordinator(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_get_defs: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Unload cleans up coordinator and service."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert hass.services.has_service(DOMAIN, SERVICE_SET_CUSTOM_FIELD)

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.NOT_LOADED
        assert not hass.services.has_service(
            DOMAIN,
            SERVICE_SET_CUSTOM_FIELD,
        )

    @patch(
        "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
        new_callable=AsyncMock,
        side_effect=GuestyConnectionError(
            "custom fields API unreachable",
        ),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_cf_refresh_failure_still_loads(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_get_defs: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Custom fields coordinator failure still loads entry."""
        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED

    @patch(
        "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_options_update_reconfigures_cf_interval(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_get_defs: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Options update reconfigures cf_coordinator interval."""
        from datetime import timedelta

        from custom_components.guesty.const import (
            CONF_CF_SCAN_INTERVAL,
            DEFAULT_CF_SCAN_INTERVAL,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        cf_coord = hass.data[DOMAIN][entry.entry_id]["cf_coordinator"]
        assert cf_coord.update_interval == timedelta(
            minutes=DEFAULT_CF_SCAN_INTERVAL,
        )

        hass.config_entries.async_update_entry(
            entry,
            options={CONF_CF_SCAN_INTERVAL: 30},
        )
        await hass.async_block_till_done()

        assert cf_coord.update_interval == timedelta(minutes=30)


class TestEntityCleanup:
    """Tests for entity and coordinator cleanup on unload (T031)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for cleanup tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_removes_all_reservation_entities(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
        sample_reservation: GuestyReservation,
    ) -> None:
        """Unload removes all reservation sensor entities."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([sample_reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = "sensor.beach_house_reservation_status"
        assert hass.states.get(entity_id) is not None

        # Verify coordinator resources exist
        assert entry.entry_id in hass.data.get(DOMAIN, {})
        data = hass.data[DOMAIN][entry.entry_id]
        assert "reservations_coordinator" in data
        assert "coordinator" in data

        # Unload
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.NOT_LOADED
        assert entry.entry_id not in hass.data.get(DOMAIN, {})
        # HA marks unloaded entities as unavailable (not removed)
        post = hass.states.get(entity_id)
        assert post is not None
        assert post.state == "unavailable"

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_no_orphaned_entities_for_unknown_listings(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Reservations for non-existent listings create no entities."""
        from datetime import UTC, datetime

        mock_listings.return_value = [sample_listing]
        # Reservation for an unknown listing ID
        orphan_res = GuestyReservation(
            id="res-orphan",
            listing_id="listing-unknown",
            status="confirmed",
            check_in=datetime(2025, 8, 1, 15, 0, tzinfo=UTC),
            check_out=datetime(2025, 8, 5, 11, 0, tzinfo=UTC),
        )
        mock_reservations.return_value = make_fetch_result([orphan_res])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Known listing has sensor
        known_entity = "sensor.beach_house_reservation_status"
        assert hass.states.get(known_entity) is not None

        # Unknown listing does NOT create an additional reservation sensor
        all_states = hass.states.async_all("sensor")
        reservation_status_entities = [
            state.entity_id
            for state in all_states
            if state.entity_id.endswith("_reservation_status")
        ]
        assert reservation_status_entities == [known_entity]


class TestSetupEntryNoFilterOptions:
    """Test async_setup_entry with no filter options (T018)."""

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_entry_no_filter_options(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """T018: Setup succeeds with no filter options set."""
        entry = _make_entry()
        assert CONF_SELECTED_LISTINGS not in entry.options
        assert CONF_TAG_FILTER not in entry.options

        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert DOMAIN in hass.data
        assert entry.entry_id in hass.data[DOMAIN]


class TestDeselectedDeviceRemoval:
    """Tests for listing filter changes triggering reload (T030-T033).

    Also verifies that deselected listing devices are removed from
    the device registry before the config entry is reloaded.
    """

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for removal tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_options_updated_reloads_when_deselected(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """T030: Deselecting a listing triggers config entry reload."""
        from custom_components.guesty.api.models import (
            GuestyListing,
        )

        listing_a = sample_listing
        assert isinstance(listing_a, GuestyListing)

        mock_listings.return_value = [listing_a]

        entry = _make_entry(
            options={
                CONF_SELECTED_LISTINGS: [
                    listing_a.id,
                    "listing-002",
                ],
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ) as mock_reload:
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: [listing_a.id],
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_awaited_once_with(entry.entry_id)

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_options_updated_reloads_when_multiple_deselected(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """T031: Deselecting multiple listings triggers reload."""
        from custom_components.guesty.api.models import (
            GuestyListing,
        )

        listing_a = sample_listing
        assert isinstance(listing_a, GuestyListing)

        mock_listings.return_value = [listing_a]

        entry = _make_entry(
            options={
                CONF_SELECTED_LISTINGS: [
                    listing_a.id,
                    "listing-002",
                    "listing-003",
                ],
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ) as mock_reload:
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: [listing_a.id],
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_awaited_once_with(entry.entry_id)

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_options_updated_no_reload_when_same_selection(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """T032: Same selection does not trigger reload."""
        from custom_components.guesty.api.models import (
            GuestyListing,
        )

        listing_a = sample_listing
        assert isinstance(listing_a, GuestyListing)

        mock_listings.return_value = [listing_a]

        entry = _make_entry(
            options={
                CONF_SELECTED_LISTINGS: [listing_a.id],
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ) as mock_reload:
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: [listing_a.id],
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_not_awaited()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_options_updated_reloads_none_to_explicit(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """T033: None to explicit selection triggers reload."""
        from custom_components.guesty.api.models import (
            GuestyListing,
        )

        listing_a = sample_listing
        assert isinstance(listing_a, GuestyListing)

        mock_listings.return_value = [listing_a]

        # Start with no filter (None = all tracked)
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ) as mock_reload:
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: [listing_a.id],
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_awaited_once_with(entry.entry_id)

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_deselected_devices_removed_on_filter_change(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Deselected listing devices removed from registry."""
        from homeassistant.helpers import device_registry as dr

        from custom_components.guesty.api.models import (
            GuestyListing,
        )

        listing_a = sample_listing
        assert isinstance(listing_a, GuestyListing)

        mock_listings.return_value = [listing_a]

        entry = _make_entry(
            options={
                CONF_SELECTED_LISTINGS: [
                    listing_a.id,
                    "listing-002",
                ],
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        dev_reg = dr.async_get(hass)
        dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "listing-002")},
            name="Second Listing",
        )

        devices_before = dr.async_entries_for_config_entry(
            dev_reg,
            entry.entry_id,
        )
        listing_ids_before = {
            ident[1]
            for d in devices_before
            for ident in d.identifiers
            if ident[0] == DOMAIN
        }
        assert "listing-002" in listing_ids_before

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ) as mock_reload:
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: [listing_a.id],
                },
            )
            await hass.async_block_till_done()
            mock_reload.assert_awaited_once_with(entry.entry_id)

        devices_after = dr.async_entries_for_config_entry(
            dev_reg,
            entry.entry_id,
        )
        listing_ids_after = {
            ident[1]
            for d in devices_after
            for ident in d.identifiers
            if ident[0] == DOMAIN
        }
        assert "listing-002" not in listing_ids_after
        assert listing_a.id in listing_ids_after
        # Verify device fully removed from registry
        assert device_in_registry(dev_reg, "listing-002") is None

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_none_to_explicit_removes_deselected_devices(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """None→explicit selection removes deselected devices."""
        from homeassistant.helpers import device_registry as dr

        from custom_components.guesty.api.models import (
            GuestyListing,
        )

        listing_a = sample_listing
        assert isinstance(listing_a, GuestyListing)

        mock_listings.return_value = [listing_a]

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        dev_reg = dr.async_get(hass)
        dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "listing-002")},
            name="Second Listing",
        )
        dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "listing-003")},
            name="Third Listing",
        )

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ) as mock_reload:
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: [listing_a.id],
                },
            )
            await hass.async_block_till_done()
            mock_reload.assert_awaited_once_with(entry.entry_id)

        devices_after = dr.async_entries_for_config_entry(
            dev_reg,
            entry.entry_id,
        )
        listing_ids_after = {
            ident[1]
            for d in devices_after
            for ident in d.identifiers
            if ident[0] == DOMAIN
        }
        assert "listing-002" not in listing_ids_after
        assert "listing-003" not in listing_ids_after
        assert listing_a.id in listing_ids_after
        # Verify devices fully removed from registry
        assert device_in_registry(dev_reg, "listing-002") is None
        assert device_in_registry(dev_reg, "listing-003") is None

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_selected_devices_not_removed(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Devices for selected listings are preserved."""
        from homeassistant.helpers import device_registry as dr

        from custom_components.guesty.api.models import (
            GuestyListing,
        )

        listing_a = sample_listing
        assert isinstance(listing_a, GuestyListing)

        mock_listings.return_value = [listing_a]

        entry = _make_entry(
            options={
                CONF_SELECTED_LISTINGS: [
                    listing_a.id,
                    "listing-002",
                    "listing-003",
                ],
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        dev_reg = dr.async_get(hass)
        dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "listing-002")},
            name="Second Listing",
        )
        dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "listing-003")},
            name="Third Listing",
        )

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: [
                        listing_a.id,
                        "listing-002",
                    ],
                },
            )
            await hass.async_block_till_done()

        devices_after = dr.async_entries_for_config_entry(
            dev_reg,
            entry.entry_id,
        )
        ids_after = {
            ident[1]
            for d in devices_after
            for ident in d.identifiers
            if ident[0] == DOMAIN
        }
        assert listing_a.id in ids_after
        assert "listing-002" in ids_after
        assert "listing-003" not in ids_after
        # Verify listing-003 fully removed from registry
        assert device_in_registry(dev_reg, "listing-003") is None
        # Verify selected devices still exist in registry
        assert device_for_listing(dev_reg, entry.entry_id, listing_a.id) is not None
        assert device_for_listing(dev_reg, entry.entry_id, "listing-002") is not None


class TestIntervalRefreshOnOptionsUpdate:
    """Tests for immediate refresh on interval changes (T037-T039)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_interval_change_triggers_refresh(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """T037: Interval change calls async_request_refresh."""
        from datetime import timedelta

        entry = _make_entry(
            options={CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        res_coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        cf_coord = hass.data[DOMAIN][entry.entry_id]["cf_coordinator"]

        with (
            patch.object(
                coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_list_refresh,
            patch.object(
                res_coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_res_refresh,
            patch.object(
                cf_coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_cf_refresh,
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={CONF_SCAN_INTERVAL: 10},
            )
            await hass.async_block_till_done()

            mock_list_refresh.assert_awaited_once()
            mock_res_refresh.assert_awaited_once()
            mock_cf_refresh.assert_awaited_once()

        assert coord.update_interval == timedelta(minutes=10)

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_no_refresh_when_nothing_changes(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """T038: No refresh when options saved with identical values."""
        entry = _make_entry(
            options={
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_RESERVATION_SCAN_INTERVAL: DEFAULT_RESERVATION_SCAN_INTERVAL,
                CONF_CF_SCAN_INTERVAL: DEFAULT_CF_SCAN_INTERVAL,
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        res_coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        cf_coord = hass.data[DOMAIN][entry.entry_id]["cf_coordinator"]

        with (
            patch.object(
                hass.config_entries,
                "async_reload",
                new_callable=AsyncMock,
            ) as mock_reload,
            patch.object(
                coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_list_refresh,
            patch.object(
                res_coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_res_refresh,
            patch.object(
                cf_coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_cf_refresh,
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                    CONF_RESERVATION_SCAN_INTERVAL: DEFAULT_RESERVATION_SCAN_INTERVAL,
                    CONF_CF_SCAN_INTERVAL: DEFAULT_CF_SCAN_INTERVAL,
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_not_awaited()
            mock_list_refresh.assert_not_awaited()
            mock_res_refresh.assert_not_awaited()
            mock_cf_refresh.assert_not_awaited()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_reload_when_listings_change_not_refresh(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """T039: Listings change triggers reload, not refresh."""
        entry = _make_entry(
            options={
                CONF_SELECTED_LISTINGS: ["listing-001"],
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        res_coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]

        with (
            patch.object(
                hass.config_entries,
                "async_reload",
                new_callable=AsyncMock,
            ) as mock_reload,
            patch.object(
                coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_list_refresh,
            patch.object(
                res_coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_res_refresh,
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: ["listing-002"],
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_awaited_once_with(entry.entry_id)
            mock_list_refresh.assert_not_awaited()
            mock_res_refresh.assert_not_awaited()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_only_interval_change_refreshes_not_reloads(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """T039: Only interval change refreshes, does not reload."""
        entry = _make_entry(
            options={
                CONF_SELECTED_LISTINGS: ["listing-001"],
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        res_coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]

        with (
            patch.object(
                hass.config_entries,
                "async_reload",
                new_callable=AsyncMock,
            ) as mock_reload,
            patch.object(
                coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_list_refresh,
            patch.object(
                res_coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_res_refresh,
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: ["listing-001"],
                    CONF_SCAN_INTERVAL: 10,
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_not_awaited()
            mock_list_refresh.assert_awaited_once()
            mock_res_refresh.assert_awaited_once()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_both_change_triggers_reload_only(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """T039: Both listings and interval change triggers reload."""
        entry = _make_entry(
            options={
                CONF_SELECTED_LISTINGS: ["listing-001"],
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        res_coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]

        with (
            patch.object(
                hass.config_entries,
                "async_reload",
                new_callable=AsyncMock,
            ) as mock_reload,
            patch.object(
                coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_list_refresh,
            patch.object(
                res_coord,
                "async_request_refresh",
                new_callable=AsyncMock,
            ) as mock_res_refresh,
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={
                    CONF_SELECTED_LISTINGS: ["listing-002"],
                    CONF_SCAN_INTERVAL: 10,
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_awaited_once_with(entry.entry_id)
            mock_list_refresh.assert_not_awaited()
            mock_res_refresh.assert_not_awaited()


class TestGetCustomFieldsService:
    """Tests for guesty.get_custom_fields service."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for setup tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_get_custom_fields_returns_definitions(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service returns all cached field definitions."""
        from custom_components.guesty.api.models import (
            GuestyCustomFieldDefinition,
        )
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        cf_coord = hass.data[DOMAIN][entry.entry_id]["cf_coordinator"]
        cf_coord.data = [
            GuestyCustomFieldDefinition(
                field_id="cf-001",
                name="VIP Status",
                field_type="text",
                applicable_to=frozenset({"listing", "reservation"}),
                display_name="vip_status",
                is_public=True,
                is_required=False,
                options=(),
            ),
            GuestyCustomFieldDefinition(
                field_id="cf-002",
                name="Rating",
                field_type="number",
                applicable_to=frozenset({"listing"}),
                display_name="rating",
                is_public=False,
                is_required=True,
                options=("good", "bad"),
            ),
        ]

        result = await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_CUSTOM_FIELDS,
            {},
            blocking=True,
            return_response=True,
        )

        assert result is not None
        assert "fields" in result
        fields: Any = result["fields"]
        assert len(fields) == 2

        first: Any = fields[0]
        assert first["field_id"] == "cf-001"
        assert first["name"] == "VIP Status"
        assert first["display_name"] == "vip_status"
        assert first["type"] == "text"
        assert first["target_types"] == ["listing", "reservation"]
        assert first["is_public"] is True
        assert first["is_required"] is False
        assert first["options"] == []

        second: Any = fields[1]
        assert second["field_id"] == "cf-002"
        assert second["name"] == "Rating"
        assert second["display_name"] == "rating"
        assert second["type"] == "number"
        assert second["target_types"] == ["listing"]
        assert second["is_public"] is False
        assert second["is_required"] is True
        assert second["options"] == ["good", "bad"]

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_get_custom_fields_empty_list(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service returns empty list when no definitions."""
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        cf_coord = hass.data[DOMAIN][entry.entry_id]["cf_coordinator"]
        cf_coord.data = []

        result = await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_CUSTOM_FIELDS,
            {},
            blocking=True,
            return_response=True,
        )

        assert result is not None
        assert result["fields"] == []

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_get_custom_fields_coordinator_no_data(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service returns empty list when coordinator has None."""
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        cf_coord = hass.data[DOMAIN][entry.entry_id]["cf_coordinator"]
        cf_coord.data = None

        result = await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_CUSTOM_FIELDS,
            {},
            blocking=True,
            return_response=True,
        )

        assert result is not None
        assert result["fields"] == []

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_get_custom_fields_with_config_entry_id(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service resolves correct entry via config_entry_id."""
        from custom_components.guesty.api.models import (
            GuestyCustomFieldDefinition,
        )
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        cf_coord = hass.data[DOMAIN][entry.entry_id]["cf_coordinator"]
        cf_coord.data = [
            GuestyCustomFieldDefinition(
                field_id="cf-x",
                name="Test",
                field_type="boolean",
                applicable_to=frozenset({"reservation"}),
            ),
        ]

        result = await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_CUSTOM_FIELDS,
            {"config_entry_id": entry.entry_id},
            blocking=True,
            return_response=True,
        )

        assert result is not None
        fields: Any = result["fields"]
        assert len(fields) == 1
        assert fields[0]["field_id"] == "cf-x"

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_get_custom_fields_invalid_config_entry_id(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service raises error for unknown config_entry_id."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with pytest.raises(HomeAssistantError, match="not found"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELDS,
                {"config_entry_id": "nonexistent-id"},
                blocking=True,
                return_response=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_get_custom_fields_no_entries_loaded(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service raises error when no entries loaded."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Clear domain data to simulate no entries
        hass.data[DOMAIN].clear()

        with pytest.raises(
            HomeAssistantError,
            match="not loaded",
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELDS,
                {},
                blocking=True,
                return_response=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_get_custom_fields_multiple_entries_no_id(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service raises error with multiple entries and no id."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Add a second fake entry to domain data
        hass.data[DOMAIN]["fake-second-entry"] = {
            "cf_coordinator": None,
        }

        with pytest.raises(
            HomeAssistantError,
            match="config_entry_id",
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELDS,
                {},
                blocking=True,
                return_response=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_registers_get_custom_fields(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup registers guesty.get_custom_fields service."""
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert hass.services.has_service(
            DOMAIN,
            SERVICE_GET_CUSTOM_FIELDS,
        )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_removes_get_custom_fields(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Unload removes guesty.get_custom_fields service."""
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELDS,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)

        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.services.has_service(
            DOMAIN,
            SERVICE_GET_CUSTOM_FIELDS,
        )

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert not hass.services.has_service(
            DOMAIN,
            SERVICE_GET_CUSTOM_FIELDS,
        )


class TestGetCustomFieldValues:
    """Tests for guesty.get_custom_field_values service."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for setup tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_listing_returns_field_values(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Listing target returns resolved field values."""
        from custom_components.guesty.api.custom_fields import (
            GuestyCustomFieldsClient,
        )
        from custom_components.guesty.api.models import (
            GuestyCustomFieldDefinition,
        )
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Seed definitions for name resolution
        cf_coord = hass.data[DOMAIN][entry.entry_id]["cf_coordinator"]
        cf_coord.data = [
            GuestyCustomFieldDefinition(
                field_id="cf-a",
                name="Room Temp",
                field_type="text",
                applicable_to=frozenset({"listing"}),
            ),
        ]

        with patch.object(
            GuestyCustomFieldsClient,
            "get_field_values",
            new_callable=AsyncMock,
            return_value=[
                {"fieldId": "cf-a", "value": "72"},
            ],
        ):
            result = await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "listing",
                    "target_id": "lst-001",
                },
                blocking=True,
                return_response=True,
            )

        assert result is not None
        assert result["target_type"] == "listing"
        assert result["target_id"] == "lst-001"
        fields: Any = result["fields"]
        assert len(fields) == 1
        assert fields[0]["field_id"] == "cf-a"
        assert fields[0]["name"] == "Room Temp"
        assert fields[0]["value"] == "72"

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_reservation_returns_field_values(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Reservation target returns resolved field values."""
        from custom_components.guesty.api.custom_fields import (
            GuestyCustomFieldsClient,
        )
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with patch.object(
            GuestyCustomFieldsClient,
            "get_field_values",
            new_callable=AsyncMock,
            return_value=[
                {"fieldId": "cf-x", "value": "72"},
                {"fieldId": "cf-y", "value": "0679"},
            ],
        ):
            result = await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "reservation",
                    "target_id": "res-001",
                },
                blocking=True,
                return_response=True,
            )

        assert result is not None
        assert result["target_type"] == "reservation"
        assert result["target_id"] == "res-001"
        fields: Any = result["fields"]
        assert len(fields) == 2

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_fallback_name_when_definition_missing(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Field name falls back to fieldId when not defined."""
        from custom_components.guesty.api.custom_fields import (
            GuestyCustomFieldsClient,
        )
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # No definitions seeded — coordinator.data is []
        with patch.object(
            GuestyCustomFieldsClient,
            "get_field_values",
            new_callable=AsyncMock,
            return_value=[
                {"fieldId": "cf-unknown", "value": "hello"},
            ],
        ):
            result = await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "listing",
                    "target_id": "lst-fb",
                },
                blocking=True,
                return_response=True,
            )

        assert result is not None
        fields: Any = result["fields"]
        assert fields[0]["name"] == "cf-unknown"

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_no_entries_raises_error(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Missing entry data raises HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        hass.data[DOMAIN].clear()

        with pytest.raises(HomeAssistantError, match="not loaded"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "listing",
                    "target_id": "lst-x",
                },
                blocking=True,
                return_response=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_multiple_entries_no_id_raises_error(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Multiple entries without config_entry_id raises error."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        hass.data[DOMAIN]["fake-second-entry"] = {}

        with pytest.raises(HomeAssistantError, match="Multiple"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "listing",
                    "target_id": "lst-x",
                },
                blocking=True,
                return_response=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_invalid_config_entry_id_raises_error(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Invalid config_entry_id raises HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with pytest.raises(HomeAssistantError, match="not found"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "listing",
                    "target_id": "lst-x",
                    "config_entry_id": "nonexistent",
                },
                blocking=True,
                return_response=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_with_config_entry_id(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Explicit config_entry_id resolves correctly."""
        from custom_components.guesty.api.custom_fields import (
            GuestyCustomFieldsClient,
        )
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with patch.object(
            GuestyCustomFieldsClient,
            "get_field_values",
            new_callable=AsyncMock,
            return_value=[],
        ):
            result = await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "listing",
                    "target_id": "lst-001",
                    "config_entry_id": entry.entry_id,
                },
                blocking=True,
                return_response=True,
            )

        assert result is not None
        assert result["fields"] == []

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_cf_error_maps_to_ha_error(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """GuestyCustomFieldError maps to HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.api.custom_fields import (
            GuestyCustomFieldsClient,
        )
        from custom_components.guesty.api.exceptions import (
            GuestyCustomFieldError,
        )
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with (
            patch.object(
                GuestyCustomFieldsClient,
                "get_field_values",
                new_callable=AsyncMock,
                side_effect=GuestyCustomFieldError(
                    "Failed to fetch: HTTP 422",
                ),
            ),
            pytest.raises(
                HomeAssistantError,
                match=r"listing/lst-err",
            ),
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "listing",
                    "target_id": "lst-err",
                },
                blocking=True,
                return_response=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_api_error_maps_to_ha_error(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """GuestyApiError maps to HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.api.custom_fields import (
            GuestyCustomFieldsClient,
        )
        from custom_components.guesty.api.exceptions import (
            GuestyConnectionError as ConnErr,
        )
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with (
            patch.object(
                GuestyCustomFieldsClient,
                "get_field_values",
                new_callable=AsyncMock,
                side_effect=ConnErr("network failure"),
            ),
            pytest.raises(
                HomeAssistantError,
                match="API error",
            ),
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_CUSTOM_FIELD_VALUES,
                {
                    "target_type": "listing",
                    "target_id": "lst-err",
                },
                blocking=True,
                return_response=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_registers_service(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup registers guesty.get_custom_field_values service."""
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert hass.services.has_service(DOMAIN, SERVICE_GET_CUSTOM_FIELD_VALUES)

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_removes_service(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Unload removes guesty.get_custom_field_values service."""
        from custom_components.guesty.const import (
            SERVICE_GET_CUSTOM_FIELD_VALUES,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert hass.services.has_service(DOMAIN, SERVICE_GET_CUSTOM_FIELD_VALUES)

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert not hass.services.has_service(DOMAIN, SERVICE_GET_CUSTOM_FIELD_VALUES)


class TestSendGuestMessageService:
    """Tests for guesty.send_guest_message standalone service."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for setup."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_send_guest_message_happy_path(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service sends message via messaging client."""
        from custom_components.guesty.api.messaging import (
            GuestyMessagingClient,
        )
        from custom_components.guesty.api.models import (
            MessageDeliveryResult,
        )
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = MessageDeliveryResult(
            success=True,
            message_id="msg-001",
            reservation_id="res-001",
        )

        with patch.object(
            GuestyMessagingClient,
            "send_message",
            new_callable=AsyncMock,
            return_value=result,
        ) as mock_send:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-001",
                    "message": "Welcome!",
                },
                blocking=True,
            )
            mock_send.assert_awaited_once_with(
                reservation_id="res-001",
                body="Welcome!",
                channel=None,
                template_variables=None,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_send_with_channel_and_vars(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Service passes channel and template variables."""
        from custom_components.guesty.api.messaging import (
            GuestyMessagingClient,
        )
        from custom_components.guesty.api.models import (
            MessageDeliveryResult,
        )
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = MessageDeliveryResult(
            success=True,
            message_id="msg-002",
            reservation_id="res-002",
        )

        with patch.object(
            GuestyMessagingClient,
            "send_message",
            new_callable=AsyncMock,
            return_value=result,
        ) as mock_send:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-002",
                    "message": "Hello {name}!",
                    "channel": "email",
                    "template_variables": {"name": "John"},
                },
                blocking=True,
            )
            mock_send.assert_awaited_once_with(
                reservation_id="res-002",
                body="Hello {name}!",
                channel="email",
                template_variables={"name": "John"},
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_empty_message_raises(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Empty message body raises HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with pytest.raises(
            HomeAssistantError,
            match="message body is required",
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-001",
                    "message": "",
                },
                blocking=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_empty_reservation_id_raises(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Empty reservation_id raises HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with pytest.raises(
            HomeAssistantError,
            match="reservation_id is required",
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "",
                    "message": "Hello!",
                },
                blocking=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_message_error_maps_to_ha_error(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """GuestyMessageError maps to HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.api.exceptions import (
            GuestyMessageError,
        )
        from custom_components.guesty.api.messaging import (
            GuestyMessagingClient,
        )
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with (
            patch.object(
                GuestyMessagingClient,
                "send_message",
                new_callable=AsyncMock,
                side_effect=GuestyMessageError(
                    "delivery failed",
                    reservation_id="res-001",
                ),
            ),
            pytest.raises(
                HomeAssistantError,
                match="delivery failed",
            ),
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-001",
                    "message": "Hello!",
                },
                blocking=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_api_error_maps_to_ha_error(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """GuestyApiError maps to HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.api.exceptions import (
            GuestyConnectionError as ConnErr,
        )
        from custom_components.guesty.api.messaging import (
            GuestyMessagingClient,
        )
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with (
            patch.object(
                GuestyMessagingClient,
                "send_message",
                new_callable=AsyncMock,
                side_effect=ConnErr("network failure"),
            ),
            pytest.raises(
                HomeAssistantError,
                match="network failure",
            ),
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-001",
                    "message": "Hello!",
                },
                blocking=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_missing_template_variable_raises(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Missing template variable raises HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.api.messaging import (
            GuestyMessagingClient,
        )
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with (
            patch.object(
                GuestyMessagingClient,
                "send_message",
                new_callable=AsyncMock,
                side_effect=KeyError("guest_name"),
            ),
            pytest.raises(
                HomeAssistantError,
                match="Missing template variable: guest_name",
            ),
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-001",
                    "message": "Hello {guest_name}!",
                },
                blocking=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_value_error_maps_to_ha_error(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """ValueError maps to HomeAssistantError."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.api.messaging import (
            GuestyMessagingClient,
        )
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with (
            patch.object(
                GuestyMessagingClient,
                "send_message",
                new_callable=AsyncMock,
                side_effect=ValueError("bad channel"),
            ),
            pytest.raises(
                HomeAssistantError,
                match="bad channel",
            ),
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-001",
                    "message": "Hello!",
                },
                blocking=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_multi_entry_requires_config_entry_id(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Multiple entries without config_entry_id raises."""
        from homeassistant.exceptions import HomeAssistantError

        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Add a second fake entry to domain data
        hass.data[DOMAIN]["fake-second-entry"] = {
            "messaging_client": AsyncMock(),
        }

        with pytest.raises(
            HomeAssistantError,
            match="Multiple Guesty config entries",
        ):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-001",
                    "message": "Hello!",
                },
                blocking=True,
            )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_multi_entry_with_config_entry_id(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Explicit config_entry_id resolves correct entry."""
        from custom_components.guesty.api.messaging import (
            GuestyMessagingClient,
        )
        from custom_components.guesty.api.models import (
            MessageDeliveryResult,
        )
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = MessageDeliveryResult(
            success=True,
            message_id="msg-003",
            reservation_id="res-001",
        )

        with patch.object(
            GuestyMessagingClient,
            "send_message",
            new_callable=AsyncMock,
            return_value=result,
        ) as mock_send:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_GUEST_MESSAGE,
                {
                    "reservation_id": "res-001",
                    "message": "Hello!",
                    "config_entry_id": entry.entry_id,
                },
                blocking=True,
            )
            mock_send.assert_awaited_once()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_setup_registers_service(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Setup registers guesty.send_guest_message service."""
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert hass.services.has_service(
            DOMAIN,
            SERVICE_SEND_GUEST_MESSAGE,
        )

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_unload_removes_service(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Unload removes guesty.send_guest_message service."""
        from custom_components.guesty.const import (
            SERVICE_SEND_GUEST_MESSAGE,
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert hass.services.has_service(
            DOMAIN,
            SERVICE_SEND_GUEST_MESSAGE,
        )

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        assert not hass.services.has_service(
            DOMAIN,
            SERVICE_SEND_GUEST_MESSAGE,
        )


class TestReservationsApiOptionReload:
    """Tests for the reservations_api option listener (T006)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_reload_when_only_reservations_api_changes(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """The API-only options shortcut reloads a loaded entry once."""
        entry = _make_entry(
            options={
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_RESERVATION_SCAN_INTERVAL: DEFAULT_RESERVATION_SCAN_INTERVAL,
                CONF_CF_SCAN_INTERVAL: DEFAULT_CF_SCAN_INTERVAL,
                CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY,
            },
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ) as mock_reload:
            mock_listings.reset_mock()
            result = await hass.config_entries.options.async_init(entry.entry_id)
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], user_input={"next_step_id": "rollback"}
            )
            await hass.config_entries.options.async_configure(
                result["flow_id"],
                user_input={
                    CONF_RESERVATIONS_API: RESERVATIONS_API_V3,
                },
            )
            await hass.async_block_till_done()

            mock_reload.assert_awaited_once_with(entry.entry_id)
            mock_listings.assert_not_awaited()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_no_reload_when_reservations_api_unchanged(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """Re-saving the API-only form does not reload a loaded entry."""
        options = {
            CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
            CONF_RESERVATION_SCAN_INTERVAL: DEFAULT_RESERVATION_SCAN_INTERVAL,
            CONF_CF_SCAN_INTERVAL: DEFAULT_CF_SCAN_INTERVAL,
            CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY,
        }
        entry = _make_entry(options=dict(options))
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        with patch.object(
            hass.config_entries,
            "async_reload",
            new_callable=AsyncMock,
        ) as mock_reload:
            result = await hass.config_entries.options.async_init(entry.entry_id)
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], user_input={"next_step_id": "rollback"}
            )
            await hass.config_entries.options.async_configure(
                result["flow_id"],
                user_input={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
            )
            await hass.async_block_till_done()

            mock_reload.assert_not_awaited()

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_option_is_passed_to_the_client(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """The stored option selects the client's reservation path."""
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        api_client = hass.data[DOMAIN][entry.entry_id]["api_client"]
        assert api_client.reservations_api == RESERVATIONS_API_V3

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_entry_without_option_uses_default(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """An entry predating the feature needs no migration."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert CONF_RESERVATIONS_API not in entry.options
        api_client = hass.data[DOMAIN][entry.entry_id]["api_client"]
        assert api_client.reservations_api == DEFAULT_RESERVATIONS_API


class TestLegacyDeprecationWarning:
    """Tests for the FR-039 startup deprecation warning (T019)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_legacy_logs_retirement_warning_once(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The legacy path warns exactly once per setup."""
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty",
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        warnings = [
            record
            for record in caplog.records
            if LEGACY_RESERVATIONS_RETIREMENT_DATE in record.getMessage()
        ]
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_v3_does_not_log_retirement_warning(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The v3 path logs no retirement warning."""
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3},
        )
        entry.add_to_hass(hass)
        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty",
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        assert LEGACY_RESERVATIONS_RETIREMENT_DATE not in caplog.text


_FINANCIAL_KEYS = (
    "reservation_total",
    "reservation_balance",
    "reservation_currency",
)


def _make_money_reservation() -> GuestyReservation:
    """Build an in-window reservation carrying legacy money data.

    Returns:
        A reservation the coordinator will publish and keep.
    """
    now = datetime.now(UTC)
    return GuestyReservation(
        id="res-money",
        listing_id="listing-001",
        status="confirmed",
        check_in=now + timedelta(days=1),
        check_out=now + timedelta(days=4),
        money=GuestyMoney(
            total_paid=1500.50,
            balance_due=200.00,
            currency="USD",
        ),
    )


def _financial_unique_ids(entry: MockConfigEntry, listing_id: str) -> list[str]:
    """Build the three financial sensor unique ids of one listing.

    Args:
        entry: The config entry owning the entities.
        listing_id: The listing the sensors belong to.

    Returns:
        The three unique ids, in description order.
    """
    return [f"{entry.unique_id}_{listing_id}_{key}" for key in _FINANCIAL_KEYS]


def _register_financial_entities(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    listing_id: str = "listing-001",
) -> list[str]:
    """Pre-register the three financial sensors, as an upgrade would.

    An installation that ran an earlier release already has these
    registry entries; a fresh v3 installation never does.

    Args:
        hass: Home Assistant instance.
        entry: The config entry owning the entities.
        listing_id: The listing the sensors belong to.

    Returns:
        The entity ids that were registered.
    """
    registry = er.async_get(hass)
    return [
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            unique_id,
            config_entry=entry,
        ).entity_id
        for unique_id in _financial_unique_ids(entry, listing_id)
    ]


class TestReservationsApiDefaultIsV3:
    """An unattended entry runs v3 without migration (T085)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_fresh_entry_runs_v3(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """A new installation is v3 without being asked."""
        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        api_client = hass.data[DOMAIN][entry.entry_id]["api_client"]
        assert api_client.reservations_api == RESERVATIONS_API_V3

    @patch(
        "custom_components.guesty.GuestyApiClient.get_reservations",
        new_callable=AsyncMock,
        return_value=make_fetch_result([]),
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.get_listings",
        new_callable=AsyncMock,
        return_value=[],
    )
    @patch(
        "custom_components.guesty.GuestyApiClient.test_connection",
        new_callable=AsyncMock,
        return_value=True,
    )
    async def test_upgraded_entry_runs_v3_without_migration(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
    ) -> None:
        """A pre-feature entry is migrated by nothing at all."""
        entry = _make_entry(
            options={CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        api_client = hass.data[DOMAIN][entry.entry_id]["api_client"]
        coordinator = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        assert api_client.reservations_api == RESERVATIONS_API_V3
        assert coordinator.reservations_path == RESERVATIONS_API_V3
        assert CONF_RESERVATIONS_API not in entry.options
        assert entry.version == 1
        assert not hass.config_entries.flow.async_progress()


class TestFinancialDeprecationNotice:
    """The FR-046 deprecation notice (T087)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @staticmethod
    def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
        """Return this entry's deprecation issue, if raised.

        Args:
            hass: Home Assistant instance.
            entry: The config entry being inspected.

        Returns:
            The issue registry entry, or None.
        """
        return ir.async_get(hass).async_get_issue(
            DOMAIN,
            f"{ISSUE_FINANCIAL_DEPRECATED}_{entry.entry_id}",
        )

    @staticmethod
    async def _setup(
        hass: HomeAssistant,
        entry: MockConfigEntry,
    ) -> None:
        """Load an entry with its reservation calls stubbed.

        Args:
            hass: Home Assistant instance.
            entry: The config entry to load.
        """
        with stub_guesty_network():
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

    async def test_raised_once_with_a_warning_on_v3(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The repair and the log line both name the sensors."""
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        entry.add_to_hass(hass)
        _register_financial_entities(hass, entry)

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty",
        ):
            await self._setup(hass, entry)

        issue = self._issue(hass, entry)
        assert issue is not None
        assert issue.translation_key == ISSUE_FINANCIAL_DEPRECATED
        assert issue.is_fixable is False
        warnings = [
            record for record in caplog.records if "total_paid" in record.getMessage()
        ]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert warnings[0].levelno == logging.WARNING
        assert "balance_due" in message
        assert "currency" in message
        assert LEGACY_RESERVATIONS_RETIREMENT_DATE in message
        assert "legacy" in message

    async def test_not_raised_without_the_entities(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A fresh v3 install is told nothing it has not lost."""
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        entry.add_to_hass(hass)

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty",
        ):
            await self._setup(hass, entry)

        assert self._issue(hass, entry) is None
        assert "total_paid" not in caplog.text

    async def test_not_raised_on_the_legacy_path(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The rollback target still reports the values."""
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        _register_financial_entities(hass, entry)

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty",
        ):
            await self._setup(hass, entry)

        assert self._issue(hass, entry) is None
        assert "total_paid" not in caplog.text

    async def test_reload_does_not_repeat_the_warning(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """At most once per config entry per Home Assistant start."""
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        entry.add_to_hass(hass)
        _register_financial_entities(hass, entry)
        await self._setup(hass, entry)
        caplog.clear()

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty",
        ):
            with stub_guesty_network():
                await hass.config_entries.async_reload(entry.entry_id)
                await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED

        assert self._issue(hass, entry) is not None
        assert "total_paid" not in caplog.text

    async def test_a_round_trip_does_not_warn_twice(
        self,
        hass: HomeAssistant,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Rolling back and returning is still one warning."""
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        entry.add_to_hass(hass)
        _register_financial_entities(hass, entry)
        await self._setup(hass, entry)
        caplog.clear()

        with caplog.at_level(
            logging.WARNING,
            logger="custom_components.guesty",
        ):
            for path in (RESERVATIONS_API_LEGACY, RESERVATIONS_API_V3):
                with stub_guesty_network():
                    hass.config_entries.async_update_entry(
                        entry,
                        options={
                            **entry.options,
                            CONF_RESERVATIONS_API: path,
                        },
                    )
                    await hass.async_block_till_done()
                    await hass.config_entries.async_reload(entry.entry_id)
                    await hass.async_block_till_done()
                assert entry.state is ConfigEntryState.LOADED

        assert self._issue(hass, entry) is not None
        assert "total_paid" not in caplog.text

    async def test_rolling_back_withdraws_the_notice(
        self,
        hass: HomeAssistant,
    ) -> None:
        """The repair clears when the sensors come back."""
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        entry.add_to_hass(hass)
        _register_financial_entities(hass, entry)
        await self._setup(hass, entry)
        assert self._issue(hass, entry) is not None

        with stub_guesty_network():
            hass.config_entries.async_update_entry(
                entry,
                options={
                    **entry.options,
                    CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY,
                },
            )
            await hass.async_block_till_done()
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        assert self._issue(hass, entry) is None


class TestReservationsApiToggleLeavesRegistryAlone:
    """Toggling the path registers and removes nothing (T089)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @staticmethod
    def _snapshot(hass: HomeAssistant, entry: MockConfigEntry) -> set[tuple[str, str]]:
        """Capture the entry's registered entities.

        Args:
            hass: Home Assistant instance.
            entry: The config entry being inspected.

        Returns:
            Entity id and unique id of every registered entity.
        """
        registry = er.async_get(hass)
        return {
            (registered.entity_id, registered.unique_id)
            for registered in er.async_entries_for_config_entry(
                registry,
                entry.entry_id,
            )
        }

    @staticmethod
    async def _reload_with(
        hass: HomeAssistant,
        entry: MockConfigEntry,
        path: str,
        listing: Any,
        reservation: GuestyReservation,
    ) -> None:
        """Switch the path and reload with stubbed network calls.

        Args:
            hass: Home Assistant instance.
            entry: The config entry to reconfigure.
            path: The reservation path to switch to.
            listing: The listing the coordinator publishes.
            reservation: The reservation the coordinator publishes.
        """
        with stub_guesty_network(
            listings=[listing],
            reservations=[reservation],
            bootstrap=[reservation],
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, CONF_RESERVATIONS_API: path},
            )
            await hass.async_block_till_done()
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

    async def test_toggling_both_ways_changes_no_entity(
        self,
        hass: HomeAssistant,
        sample_listing: Any,
    ) -> None:
        """An upgraded installation keeps every entity id."""
        reservation = _make_money_reservation()
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        with stub_guesty_network(
            listings=[sample_listing],
            reservations=[reservation],
            bootstrap=[reservation],
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        on_legacy = self._snapshot(hass, entry)
        assert any("reservation_total" in unique for _, unique in on_legacy)

        await self._reload_with(
            hass,
            entry,
            RESERVATIONS_API_V3,
            sample_listing,
            reservation,
        )
        on_v3 = self._snapshot(hass, entry)

        await self._reload_with(
            hass,
            entry,
            RESERVATIONS_API_LEGACY,
            sample_listing,
            reservation,
        )
        back_on_legacy = self._snapshot(hass, entry)

        assert on_v3 == on_legacy
        assert back_on_legacy == on_legacy

    async def test_first_legacy_run_registers_the_three(
        self,
        hass: HomeAssistant,
        sample_listing: Any,
    ) -> None:
        """The only permitted change is additive registration."""
        reservation = _make_money_reservation()
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3},
        )
        entry.add_to_hass(hass)
        with stub_guesty_network(
            listings=[sample_listing],
            reservations=[reservation],
            bootstrap=[reservation],
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        on_v3 = self._snapshot(hass, entry)
        assert not any("reservation_total" in unique for _, unique in on_v3)

        await self._reload_with(
            hass,
            entry,
            RESERVATIONS_API_LEGACY,
            sample_listing,
            reservation,
        )
        on_legacy = self._snapshot(hass, entry)

        assert on_v3 < on_legacy
        assert {unique for _, unique in on_legacy - on_v3} == set(
            _financial_unique_ids(entry, "listing-001"),
        )


class TestValidationIssueRemoval:
    """Feature 013 repairs and the evidence store on entry removal (T035)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    @staticmethod
    async def _setup(hass: HomeAssistant) -> MockConfigEntry:
        """Load a v3 entry with its network calls stubbed.

        Args:
            hass: Home Assistant instance.

        Returns:
            The loaded entry.
        """
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        entry.add_to_hass(hass)
        with stub_guesty_network():
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        return entry

    @staticmethod
    def _raise(hass: HomeAssistant, issue_id: str) -> None:
        """Raise one non-fixable integration issue.

        Args:
            hass: Home Assistant instance.
            issue_id: The issue identifier.
        """
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="conflict_evidence_near_capacity",
        )

    async def test_removal_deletes_issues_and_the_evidence_store(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, Any],
    ) -> None:
        """Every issue of the removed entry goes, another entry's stays."""
        from custom_components.guesty.identity import conflict_evidence_storage_key

        entry = await self._setup(hass)
        key = conflict_evidence_storage_key(entry.entry_id)
        assert key in hass_storage
        own = [
            f"listing_timezone_unverified_{entry.entry_id}_listing-001",
            f"listing_timezone_unverified_{entry.entry_id}_listing-002",
            f"conflict_evidence_near_capacity_{entry.entry_id}",
            f"conflict_evidence_unavailable_{entry.entry_id}",
        ]
        other = "listing_timezone_unverified_OTHERENTRY_listing-001"
        for issue_id in (*own, other):
            self._raise(hass, issue_id)

        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()

        registry = ir.async_get(hass)
        for issue_id in own:
            assert registry.async_get_issue(DOMAIN, issue_id) is None
        assert registry.async_get_issue(DOMAIN, other) is not None
        assert key not in hass_storage

    async def test_unload_and_reload_keep_the_evidence_store(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, Any],
    ) -> None:
        """Only removal deletes the evidence store."""
        from custom_components.guesty.identity import conflict_evidence_storage_key

        entry = await self._setup(hass)
        key = conflict_evidence_storage_key(entry.entry_id)
        stored = hass_storage[key]

        with stub_guesty_network():
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert key in hass_storage

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert hass_storage[key]["data"]["generation"] >= stored["data"]["generation"]


_UPGRADE_LISTING = "listing-001"
_UPGRADE_ID = "res-1"
_UPGRADE_CODE = "CONF-res-1"
_UPGRADE_REJECTED = RejectedCode("res-9", "CONF-9")


def _upgrade_payload() -> dict[str, Any]:
    """Build a pre-013 identity payload with valid and malformed parts.

    Returns:
        A version 1, minor 1 identity payload.
    """
    return {
        "path": RESERVATIONS_API_V3,
        "continuity": CONTINUITY_VERIFIED,
        "codes": {
            _UPGRADE_CODE: _UPGRADE_ID,
            "CONF-NUMBER": 5,
            "CONF-EMPTY": "",
            "": "res-blank",
        },
        "legacy_codes": "not-a-map",
        "fallback_codes": {"CONF-LIST": ["res-x"]},
        "candidates": {
            _UPGRADE_ID: {
                "timing_status": "known",
                "check_in": "2026-01-01T00:00:00+00:00",
                "check_out": "2026-01-04T00:00:00+00:00",
                "observed_at": "2026-01-01T00:00:00+00:00",
            },
            "res-garbled": {"timing_status": "unknown", "observed_at": "not-a-time"},
            "res-not-a-dict": "x",
        },
    }


class _RecordedRefresh(NamedTuple):
    """What a guard held when an accepted refresh began recording.

    Attributes:
        guard: The recording guard.
        baseline: Its baseline before the refresh was recorded.
        evidence_state: Its evidence state before the refresh.
        refusals: The service-layer refusal for each probed target.
    """

    guard: ReservationIdentityGuard
    baseline: IdentityBaseline | None
    evidence_state: str
    refusals: dict[str, str | None]


class TestUpgradeVerification:
    """The quickstart's upgrade verification, end to end (T043).

    Each step loads a real config entry over ``hass_storage`` that
    starts from a version 1, minor 1 identity payload. Setup's first
    reservation refresh is itself an accepted refresh, so the state a
    restart loads is captured as that refresh starts recording.
    """

    @staticmethod
    def _entry(hass_storage: dict[str, Any]) -> MockConfigEntry:
        """Build a v3 entry whose identity store holds the old payload.

        Args:
            hass_storage: The storage fixture.

        Returns:
            The entry, not yet set up.
        """
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        key = storage_key(entry.entry_id)
        hass_storage[key] = {
            "version": 1,
            "minor_version": 1,
            "key": key,
            "data": _upgrade_payload(),
        }
        return entry

    @staticmethod
    def _fetch(*, rejected: bool = False) -> ReservationFetchResult:
        """Build one refresh's reservations.

        Args:
            rejected: Whether the refresh also returns a rejected record.

        Returns:
            The fetch result.
        """
        if not rejected:
            return make_fetch_result(
                [make_identity_reservation(_UPGRADE_ID, _UPGRADE_CODE)]
            )
        return make_fetch_result(
            [make_identity_reservation(_UPGRADE_ID, _UPGRADE_CODE)],
            rejected_ids=(_UPGRADE_REJECTED.reservation_id,),
            rejected_codes=(_UPGRADE_REJECTED,),
        )

    @staticmethod
    def _refusal(entry_data: Mapping[str, Any], reservation_id: str) -> str | None:
        """Run the service-layer write guard every reservation write uses.

        Args:
            entry_data: The entry's ``hass.data`` mapping.
            reservation_id: The write target.

        Returns:
            The refusal message, or None when the write may proceed.
        """
        try:
            guard_reservation_write(entry_data, reservation_id, SERVICE_ADD_NOTE)
        except GuestyActionError as exc:
            return exc.message
        return None

    @classmethod
    @contextmanager
    def _recording(cls, recorded: list[_RecordedRefresh]) -> Iterator[None]:
        """Capture each guard's state as an accepted refresh records.

        Args:
            recorded: Receives one entry per accepted refresh.

        Yields:
            None, while refreshes are captured.
        """
        original = ReservationIdentityGuard.async_record_refresh

        async def _record(
            self: ReservationIdentityGuard, *args: Any, **kwargs: Any
        ) -> bool:
            """Snapshot the guard, then record the refresh.

            Args:
                self: The guard.
                *args: Positional ``async_record_refresh`` arguments.
                **kwargs: Keyword ``async_record_refresh`` arguments.

            Returns:
                Whether the baseline was stored.
            """
            entry_data = {
                "reservations_coordinator": SimpleNamespace(identity=self, data={}),
            }
            recorded.append(
                _RecordedRefresh(
                    guard=self,
                    baseline=self.baseline,
                    evidence_state=self.conflict_evidence.state,
                    refusals={
                        target: cls._refusal(entry_data, target)
                        for target in (_UPGRADE_ID, "res-unknown")
                    },
                )
            )
            return await original(self, *args, **kwargs)

        with patch.object(ReservationIdentityGuard, "async_record_refresh", _record):
            yield

    @staticmethod
    def _listing() -> GuestyListing:
        """Build the tracked listing.

        Returns:
            The listing.
        """
        listing = GuestyListing.from_api_dict(
            {"_id": _UPGRADE_LISTING, "title": "Upgrade", "timezone": "UTC"}
        )
        assert listing is not None
        return listing

    async def _setup(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        recorded: list[_RecordedRefresh],
    ) -> ReservationsCoordinator:
        """Set up or reload the entry and capture its first refresh.

        Args:
            hass: Home Assistant instance.
            entry: The entry.
            recorded: Receives the first refresh's snapshot.

        Returns:
            The entry's reservations coordinator.
        """
        with (
            stub_guesty_network(
                listings=[self._listing()],
                reservations=list(self._fetch().reservations),
            ),
            self._recording(recorded),
        ):
            if entry.state is ConfigEntryState.LOADED:
                await hass.config_entries.async_reload(entry.entry_id)
            else:
                entry.add_to_hass(hass)
                await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        coordinator: ReservationsCoordinator = hass.data[DOMAIN][entry.entry_id][
            "reservations_coordinator"
        ]
        return coordinator

    @staticmethod
    async def _refresh(
        coordinator: ReservationsCoordinator, fetch: ReservationFetchResult
    ) -> None:
        """Run one coordinator refresh that returns the given records.

        Args:
            coordinator: The reservations coordinator.
            fetch: The refresh's fetch result.
        """
        with patch(
            "custom_components.guesty.GuestyApiClient.get_reservations",
            new_callable=AsyncMock,
            return_value=fetch,
        ):
            await coordinator.async_refresh()
        assert coordinator.last_update_success

    async def test_step_1_setup_loads_and_revalidates(
        self, hass: HomeAssistant, hass_storage: dict[str, Any]
    ) -> None:
        """The payload loads, malformed parts go, and writes revalidate."""
        recorded: list[_RecordedRefresh] = []
        entry = self._entry(hass_storage)

        await self._setup(hass, entry, recorded)

        first = recorded[0]
        baseline = first.baseline
        assert baseline is not None
        assert baseline.codes == {_UPGRADE_CODE: _UPGRADE_ID}
        assert baseline.legacy_codes == {}
        assert baseline.fallback_codes == {}
        assert set(baseline.candidates) == {_UPGRADE_ID}
        hint = baseline.candidates[_UPGRADE_ID]
        assert hint.timing_status == "unknown"
        assert hint.check_out is None
        assert baseline.revalidation_pending is True
        assert first.evidence_state == EVIDENCE_REVALIDATING
        assert first.refusals == {
            _UPGRADE_ID: REFUSAL_REVALIDATING,
            "res-unknown": REFUSAL_REVALIDATING,
        }

    async def test_step_2_accepted_refresh_saves_minor_four(
        self, hass: HomeAssistant, hass_storage: dict[str, Any]
    ) -> None:
        """One accepted refresh restores the normal guards."""
        entry = self._entry(hass_storage)

        coordinator = await self._setup(hass, entry, [])

        entry_data = hass.data[DOMAIN][entry.entry_id]
        assert self._refusal(entry_data, _UPGRADE_ID) is None
        with pytest.raises(ReservationIdentityAbsentError):
            guard_reservation_write(entry_data, "res-unknown", SERVICE_ADD_NOTE)
        saved = hass_storage[storage_key(entry.entry_id)]
        evidence = hass_storage[conflict_evidence_storage_key(entry.entry_id)]
        assert saved["minor_version"] == 4
        assert saved["data"]["revalidation_pending"] is False
        assert (
            saved["data"]["conflict_evidence_generation"]
            == evidence["data"]["generation"]
            == coordinator.identity.conflict_evidence.generation
        )
        assert coordinator.identity.conflict_evidence.state == EVIDENCE_READY

    async def test_step_3_minor_one_store_reads_the_saved_payload(
        self, hass: HomeAssistant, hass_storage: dict[str, Any]
    ) -> None:
        """A rolled-back release still loads the upgraded payload."""
        entry = self._entry(hass_storage)
        await self._setup(hass, entry, [])

        older = Store[dict[str, Any]](hass, 1, storage_key(entry.entry_id))
        data = await older.async_load()

        assert data is not None
        assert data["codes"] == {_UPGRADE_CODE: _UPGRADE_ID}
        assert IdentityBaseline.from_dict(data).codes == {_UPGRADE_CODE: _UPGRADE_ID}

    async def test_step_4_restart_revalidates_until_stored(
        self, hass: HomeAssistant, hass_storage: dict[str, Any]
    ) -> None:
        """A restart refuses until its first accepted refresh is stored."""
        entry = self._entry(hass_storage)
        await self._setup(hass, entry, [])
        recorded: list[_RecordedRefresh] = []
        during_save: list[str | None] = []
        original_save = _IdentityStore.async_save_checked

        async def _save(
            self: _IdentityStore,
            data: dict[str, Any],
            *,
            immediate_only: bool = False,
        ) -> None:
            """Probe the restarted guard while its baseline is saved.

            Args:
                self: The identity store.
                data: The payload.
            """
            if recorded:
                during_save.append(recorded[0].guard.write_refusal(_UPGRADE_ID))
            await original_save(self, data, immediate_only=immediate_only)

        with patch.object(_IdentityStore, "async_save_checked", _save):
            coordinator = await self._setup(hass, entry, recorded)

        assert recorded[0].evidence_state == EVIDENCE_REVALIDATING
        assert recorded[0].refusals[_UPGRADE_ID] == REFUSAL_REVALIDATING
        assert during_save == [REFUSAL_REVALIDATING]
        assert coordinator.identity.conflict_evidence.state == EVIDENCE_READY
        entry_data = hass.data[DOMAIN][entry.entry_id]
        assert self._refusal(entry_data, _UPGRADE_ID) is None

    @pytest.mark.parametrize("damage", ["removed", "rolled_back"])
    async def test_step_5_missing_or_older_evidence_compromises(
        self, hass: HomeAssistant, hass_storage: dict[str, Any], damage: str
    ) -> None:
        """Evidence older than the baseline expects refuses every write."""
        entry = self._entry(hass_storage)
        coordinator = await self._setup(hass, entry, [])
        await self._refresh(coordinator, self._fetch(rejected=True))
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        key = conflict_evidence_storage_key(entry.entry_id)
        expected = hass_storage[storage_key(entry.entry_id)]["data"][
            "conflict_evidence_generation"
        ]
        assert expected >= 1
        if damage == "removed":
            del hass_storage[key]
        else:
            hass_storage[key]["data"]["generation"] = expected - 1
        recorded: list[_RecordedRefresh] = []

        coordinator = await self._setup(hass, entry, recorded)

        repair = f"{REFUSAL_EVIDENCE_UNAVAILABLE} {REFUSAL_EVIDENCE_REPAIR}"
        assert recorded[0].evidence_state == EVIDENCE_COMPROMISED
        assert coordinator.identity.conflict_evidence.state == EVIDENCE_COMPROMISED
        entry_data = hass.data[DOMAIN][entry.entry_id]
        assert self._refusal(entry_data, _UPGRADE_ID) == repair
        assert self._refusal(entry_data, "res-unknown") == repair

    async def test_step_6_failed_first_evidence_save_loads_compromised(
        self, hass: HomeAssistant, hass_storage: dict[str, Any]
    ) -> None:
        """Only the evidence save failing leaves the baseline ahead."""
        entry = self._entry(hass_storage)
        coordinator = await self._setup(hass, entry, [])
        store = coordinator.identity.conflict_evidence._store
        original_save = store.async_save_checked
        calls: list[int] = []

        async def _fail_first(data: dict[str, Any]) -> None:
            """Fail the first evidence save only.

            Args:
                data: The payload.

            Raises:
                OSError: On the first call.
            """
            calls.append(len(calls))
            if len(calls) == 1:
                raise OSError("Storage write failed")
            await original_save(data)

        with patch.object(store, "async_save_checked", _fail_first):
            await self._refresh(coordinator, self._fetch(rejected=True))
        assert calls == [0]
        recorded: list[_RecordedRefresh] = []

        coordinator = await self._setup(hass, entry, recorded)

        assert recorded[0].evidence_state == EVIDENCE_COMPROMISED
        assert coordinator.identity.conflict_evidence.state == EVIDENCE_COMPROMISED

    async def test_step_7_failed_identity_save_keeps_the_pair(
        self, hass: HomeAssistant, hass_storage: dict[str, Any]
    ) -> None:
        """Evidence stored before a failed identity save survives."""
        entry = self._entry(hass_storage)
        coordinator = await self._setup(hass, entry, [])
        key = conflict_evidence_storage_key(entry.entry_id)

        with patch.object(
            coordinator.identity._store,
            "async_save_checked",
            AsyncMock(side_effect=OSError),
        ):
            await self._refresh(coordinator, self._fetch(rejected=True))
        await self._refresh(coordinator, self._fetch())

        stored = {
            (e["reservation_id"], e["code"])
            for e in hass_storage[key]["data"]["entries"]
        }
        assert stored == {tuple(_UPGRADE_REJECTED)}
        assert coordinator.identity.conflict_evidence.ids_for(
            _UPGRADE_REJECTED.code
        ) == frozenset({_UPGRADE_REJECTED.reservation_id})

    async def test_step_8_unchanged_evidence_restarts_revalidating(
        self, hass: HomeAssistant, hass_storage: dict[str, Any]
    ) -> None:
        """A refresh without evidence changes restarts revalidating."""
        entry = self._entry(hass_storage)
        coordinator = await self._setup(hass, entry, [])
        key = conflict_evidence_storage_key(entry.entry_id)
        entries = hass_storage[key]["data"]["entries"]
        await self._refresh(coordinator, self._fetch())
        assert hass_storage[key]["data"]["entries"] == entries
        recorded: list[_RecordedRefresh] = []

        coordinator = await self._setup(hass, entry, recorded)

        assert recorded[0].evidence_state == EVIDENCE_REVALIDATING
        assert recorded[0].refusals[_UPGRADE_ID] == REFUSAL_REVALIDATING
        assert coordinator.identity.conflict_evidence.state == EVIDENCE_READY
