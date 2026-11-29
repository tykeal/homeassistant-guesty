# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Tests for Guesty reservation sensor entities."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, EntityCategory
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.guesty.api.const import (
    RESERVATIONS_API_LEGACY,
    RESERVATIONS_API_V3,
)
from custom_components.guesty.api.exceptions import GuestyConnectionError
from custom_components.guesty.api.guest_cache import GuestLookupResult
from custom_components.guesty.api.models import (
    GuestyCustomFieldDefinition,
    GuestyGuest,
    GuestyListing,
    GuestyMoney,
    GuestyReservation,
    GuestyStaySegment,
)
from custom_components.guesty.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_RESERVATIONS_API,
    DOMAIN,
)
from custom_components.guesty.sensor import (
    _STATUS_PRIORITY,
    _build_attributes,
    _build_upcoming,
    _derive_state,
    _select_reservation,
)
from tests.conftest import (
    device_for_listing,
    make_fetch_result,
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


def _make_reservation(
    *,
    res_id: str = "res-001",
    listing_id: str = "listing-001",
    status: str = "confirmed",
    check_in: datetime | None = None,
    check_out: datetime | None = None,
    **kwargs: object,
) -> GuestyReservation:
    """Create a GuestyReservation with sensible defaults.

    Args:
        res_id: Reservation ID.
        listing_id: Parent listing ID.
        status: Reservation status.
        check_in: Check-in datetime.
        check_out: Check-out datetime.
        **kwargs: Additional reservation fields.

    Returns:
        A GuestyReservation instance.
    """
    return GuestyReservation(
        id=res_id,
        listing_id=listing_id,
        status=status,
        check_in=check_in or _rel(0, 15),
        check_out=check_out or _rel(4, 11),
        **kwargs,  # type: ignore[arg-type]
    )


def test_unknown_timing_publishes_dates_and_source_lifecycle_separately() -> None:
    """Unknown exact endpoints remain null in selected and upcoming data.

    Updated for feature 013 (data-model "Publication output", FR-012g):
    every upcoming item now carries ``stale``, False for a record of
    an accepted refresh that was not served stale.
    """
    reservation = GuestyReservation(
        id="res-unknown",
        listing_id="listing-001",
        status="unknown",
        check_in=None,
        check_out=None,
        check_in_local="2026-11-21",
        check_out_local="2026-11-24",
        reservation_status="confirmed",
        planned_arrival="15:00",
        planned_departure="11:00",
        is_v3=True,
    )

    attributes = _build_attributes(
        reservation,
        [reservation],
        "listing-001",
    )

    assert attributes["check_in"] is None
    assert attributes["check_out"] is None
    assert attributes["check_in_local"] == "2026-11-21"
    assert attributes["check_out_local"] == "2026-11-24"
    assert attributes["timing_status"] == "unknown"
    assert attributes["reservation_status"] == "confirmed"
    assert attributes["planned_arrival"] == "15:00"
    assert attributes["planned_departure"] == "11:00"
    assert attributes["upcoming_reservations"] == [
        {
            "reservation_id": "res-unknown",
            "guest_name": None,
            "check_in": None,
            "check_out": None,
            "check_in_local": "2026-11-21",
            "check_out_local": "2026-11-24",
            "timing_status": "unknown",
            "status": "unknown",
            "reservation_status": "confirmed",
            "stale": False,
        },
    ]


@pytest.mark.parametrize(
    ("check_in", "check_out"),
    [
        (_rel(1, 16), None),
        (None, _rel(3, 11)),
    ],
)
def test_sensor_preserves_independently_known_endpoints(
    check_in: datetime | None,
    check_out: datetime | None,
) -> None:
    """A missing endpoint never erases or fabricates its counterpart."""
    reservation = GuestyReservation(
        id="res-partial",
        listing_id="listing-001",
        status="unknown",
        check_in=check_in,
        check_out=check_out,
        check_in_local="2026-11-21",
        check_out_local="2026-11-24",
        reservation_status="confirmed",
        is_v3=True,
    )

    attributes = _build_attributes(
        reservation,
        [reservation],
        "listing-001",
    )

    expected_check_in = check_in.isoformat() if check_in is not None else None
    expected_check_out = check_out.isoformat() if check_out is not None else None
    assert attributes["check_in"] == expected_check_in
    assert attributes["check_out"] == expected_check_out
    assert attributes["timing_status"] == "unknown"
    upcoming = attributes["upcoming_reservations"][0]
    assert upcoming["check_in"] == expected_check_in
    assert upcoming["check_out"] == expected_check_out


class TestReservationSensorEnumConfig:
    """Tests for reservation sensor ENUM device class config."""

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
    async def test_device_class_is_enum(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Reservation sensor has ENUM device class."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.attributes["device_class"] == SensorDeviceClass.ENUM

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
    async def test_options_list(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Reservation sensor options match expected statuses."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        expected = [
            "no_reservation",
            "awaiting_checkin",
            "checked_in",
            "checked_out",
            "canceled",
        ]
        assert state.attributes["options"] == expected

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
    async def test_options_includes_unknown_status(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Options dynamically include unknown statuses."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(res_id="r1", status="future_status"),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "future_status"
        assert "future_status" in state.attributes["options"]


class TestPrioritySelection:
    """Tests for reservation status priority selection logic."""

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
    async def test_checked_in_highest_priority(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """checked_in takes priority over all other statuses."""
        mock_listings.return_value = [sample_listing]

        reservations = [
            _make_reservation(res_id="r1", status="confirmed"),
            _make_reservation(res_id="r2", status="checked_in"),
            _make_reservation(res_id="r3", status="checked_out"),
            _make_reservation(res_id="r4", status="canceled"),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "checked_in"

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
    async def test_confirmed_becomes_awaiting_checkin(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """confirmed status maps to awaiting_checkin."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(res_id="r1", status="confirmed"),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "awaiting_checkin"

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
    async def test_checked_out_lower_than_awaiting(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """checked_out has lower priority than awaiting_checkin."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(res_id="r1", status="confirmed"),
            _make_reservation(res_id="r2", status="checked_out"),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "awaiting_checkin"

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
    async def test_checked_out_only(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Only checked_out reservation shows checked_out state."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(res_id="r1", status="checked_out"),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "checked_out"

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
    async def test_canceled_only(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Only canceled reservation shows canceled state."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(res_id="r1", status="canceled"),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "canceled"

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
    async def test_canceled_lower_than_checked_out(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """canceled has lower priority than checked_out."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(res_id="r1", status="checked_out"),
            _make_reservation(res_id="r2", status="canceled"),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "checked_out"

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
    async def test_no_reservation_state(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """No reservations shows no_reservation state."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "no_reservation"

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
    async def test_unknown_status_passed_through(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Unknown status is passed through as-is (FR-025)."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(res_id="r1", status="future_status"),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "future_status"


class TestSensorAttributes:
    """Tests for reservation sensor extra_state_attributes."""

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
    async def test_full_attributes(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Sensor exposes all expected attributes."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-full",
            status="checked_in",
            confirmation_code="CONF-123",
            check_in_local="2025-08-01",
            check_out_local="2025-08-05",
            planned_arrival="15:00",
            planned_departure="11:00",
            nights_count=4,
            guests_count=2,
            source="airbnb",
            guest=GuestyGuest(
                full_name="Jane Doe",
                phone="+15559876543",
                email="jane@example.com",
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        attrs = state.attributes

        assert attrs["reservation_id"] == "res-full"
        assert attrs["check_in"] == _rel(0, 15).isoformat()
        assert attrs["check_out"] == _rel(4, 11).isoformat()
        assert attrs["check_in_local"] == "2025-08-01"
        assert attrs["check_out_local"] == "2025-08-05"
        assert attrs["planned_arrival"] == "15:00"
        assert attrs["planned_departure"] == "11:00"
        assert attrs["guest_name"] == "Jane Doe"
        assert attrs["guest_phone"] == "+15559876543"
        assert attrs["guest_email"] == "jane@example.com"
        assert attrs["confirmation_code"] == "CONF-123"
        assert attrs["guests_count"] == 2
        assert attrs["nights_count"] == 4
        assert attrs["source"] == "airbnb"
        assert attrs["listing_id"] == "listing-001"
        assert "upcoming_reservations" in attrs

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
    async def test_no_reservation_attributes(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """No reservation shows None attributes."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        attrs = state.attributes
        assert attrs["reservation_id"] is None
        assert attrs["guest_name"] is None
        assert attrs["listing_id"] == "listing-001"
        assert attrs["upcoming_reservations"] == []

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
    async def test_upcoming_reservations_limited_to_10(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """upcoming_reservations attribute limited to 10 entries."""
        mock_listings.return_value = [sample_listing]
        # The first is checked_in (selected), the rest are upcoming
        reservations = [
            _make_reservation(res_id="r-active", status="checked_in"),
        ]
        for i in range(15):
            reservations.append(
                _make_reservation(
                    res_id=f"r-upcoming-{i}",
                    status="confirmed",
                    check_in=datetime(
                        2025,
                        9,
                        i + 1,
                        15,
                        0,
                        0,
                        tzinfo=UTC,
                    ),
                    check_out=datetime(
                        2025,
                        9,
                        i + 5,
                        11,
                        0,
                        0,
                        tzinfo=UTC,
                    ),
                ),
            )
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        upcoming = state.attributes["upcoming_reservations"]
        assert len(upcoming) <= 10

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
    async def test_no_guest_attributes_when_guest_none(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Missing guest shows None for guest attributes."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="r1",
            status="checked_in",
            guest=None,
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.attributes["guest_name"] is None
        assert state.attributes["guest_phone"] is None
        assert state.attributes["guest_email"] is None


class TestSensorEntitySetup:
    """Tests for reservation sensor entity registration."""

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
    async def test_one_status_sensor_per_listing(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """One reservation status sensor created per listing."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None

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
    async def test_unique_id_format(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Unique ID follows {entry_unique_id}_{listing_id}_{key}."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        from homeassistant.helpers import entity_registry as er

        entity_reg = er.async_get(hass)
        entity_entry = entity_reg.async_get(
            "sensor.beach_house_reservation_status",
        )
        assert entity_entry is not None
        expected_uid = "test-client-id_listing-001_reservation_status"
        assert entity_entry.unique_id == expected_uid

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
    async def test_device_info_links_to_listing(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Sensor device_info links to the listing device."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        from homeassistant.helpers import device_registry as dr

        dev_reg = dr.async_get(hass)
        device = device_for_listing(dev_reg, entry.entry_id, "listing-001")
        assert device is not None


class TestGuestInformation:
    """Tests for US3 — guest information edge cases (T023)."""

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
    async def test_missing_guest_phone_shows_none(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Guest with no phone shows None for guest_phone."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-no-phone",
            status="checked_in",
            guest=GuestyGuest(
                full_name="Bob Jones",
                phone=None,
                email="bob@example.com",
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        attrs = state.attributes
        assert attrs["guest_name"] == "Bob Jones"
        assert attrs["guest_phone"] is None
        assert attrs["guest_email"] == "bob@example.com"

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
    async def test_missing_guest_email_shows_none(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Guest with no email shows None for guest_email."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-no-email",
            status="checked_in",
            guest=GuestyGuest(
                full_name="Carol White",
                phone="+15551234567",
                email=None,
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        attrs = state.attributes
        assert attrs["guest_name"] == "Carol White"
        assert attrs["guest_phone"] == "+15551234567"
        assert attrs["guest_email"] is None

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
    async def test_upcoming_reservations_include_guest_names(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Upcoming reservation summaries include guest names (FR-009)."""
        mock_listings.return_value = [sample_listing]
        active = _make_reservation(
            res_id="r-active",
            status="checked_in",
            guest=GuestyGuest(full_name="Current Guest"),
        )
        upcoming_with_guest = _make_reservation(
            res_id="r-upcoming-1",
            status="confirmed",
            check_in=_rel(31, 15),
            check_out=_rel(35, 11),
            guest=GuestyGuest(full_name="Future Guest"),
        )
        upcoming_no_guest = _make_reservation(
            res_id="r-upcoming-2",
            status="confirmed",
            check_in=_rel(61, 15),
            check_out=_rel(65, 11),
            guest=None,
        )
        mock_reservations.return_value = make_fetch_result(
            [
                active,
                upcoming_with_guest,
                upcoming_no_guest,
            ]
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        upcoming = state.attributes["upcoming_reservations"]
        assert len(upcoming) == 3
        assert upcoming[0]["guest_name"] == "Current Guest"
        assert upcoming[1]["guest_name"] == "Future Guest"
        assert upcoming[2]["guest_name"] is None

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
    async def test_partial_guest_data_name_only(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Name-only guest exposes name while phone/email are None."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-name-only",
            status="checked_in",
            guest=GuestyGuest(
                full_name="Dan Brown",
                phone=None,
                email=None,
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        attrs = state.attributes
        assert attrs["guest_name"] == "Dan Brown"
        assert attrs["guest_phone"] is None
        assert attrs["guest_email"] is None


class TestSensorErrorResilience:
    """Tests for US5 — sensor availability during API failures (T025)."""

    def test_sensor_stale_data_accessible_when_coordinator_fails(
        self,
    ) -> None:
        """Sensor retains data access when coordinator has stale data.

        Updated for feature 013 (research R13): availability is now
        ``last_update_success or stale_display_available``, so the
        mock declares that no verified snapshot is being displayed;
        a MagicMock attribute would otherwise be truthy.
        """
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        reservation = _make_reservation(
            res_id="res-stale",
            status="checked_in",
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {"listing-001": [reservation]}
        res_coordinator.last_update_success = False
        res_coordinator.stale_display_available = False
        listings_coordinator = MagicMock()
        listings_coordinator.data = {"listing-001": MagicMock()}

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )

        # Data is still accessible via _reservations
        assert sensor._reservations == [reservation]
        # But sensor reports unavailable to HA
        assert sensor.available is False

    def test_sensor_recovers_with_fresh_data(
        self,
    ) -> None:
        """Sensors recover to fresh data when API succeeds (US5-S3).

        Updated for feature 013 (research R13): the mock declares no
        displayed stale snapshot, which is what keeps the failed
        coordinator's entity unavailable.
        """
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        old_reservation = _make_reservation(
            res_id="res-old",
            status="checked_in",
        )
        new_reservation = _make_reservation(
            res_id="res-new",
            status="confirmed",
        )

        res_coordinator = MagicMock()
        res_coordinator.stale_display_available = False
        listings_coordinator = MagicMock()
        listings_coordinator.data = {"listing-001": MagicMock()}

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )

        # Simulate failure: stale data, unavailable
        res_coordinator.data = {"listing-001": [old_reservation]}
        res_coordinator.last_update_success = False
        assert sensor.available is False
        assert sensor.native_value == "checked_in"

        # Simulate recovery: fresh data, available
        res_coordinator.data = {"listing-001": [new_reservation]}
        res_coordinator.last_update_success = True
        assert sensor.available is True
        assert sensor.native_value == "awaiting_checkin"

    def test_unavailable_during_outage_prevents_misfire(
        self,
    ) -> None:
        """Unavailable state during outage prevents automation misfire.

        Updated for feature 013 (research R13): this is the outage
        with no displayable verified snapshot, so the mock sets
        ``stale_display_available`` False explicitly.
        """
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        reservation = _make_reservation(
            res_id="res-stale",
            status="checked_in",
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {"listing-001": [reservation]}
        res_coordinator.last_update_success = False
        res_coordinator.stale_display_available = False
        listings_coordinator = MagicMock()
        listings_coordinator.data = {"listing-001": MagicMock()}

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )

        # Sensor is unavailable — HA will not use its value
        assert sensor.available is False
        # native_value still computes from stale data
        assert sensor.native_value == "checked_in"
        # extra_state_attributes still populated from stale data
        attrs = sensor.extra_state_attributes
        assert attrs["reservation_id"] == "res-stale"


class TestReservationSensorEdgeCases:
    """Tests for GuestyReservationSensor edge case branches."""

    def test_device_info_none_when_listings_data_none(
        self,
        sample_listing: object,
    ) -> None:
        """device_info returns None when listings coordinator data is None."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {}
        listings_coordinator = MagicMock()
        listings_coordinator.data = None

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )
        assert sensor.device_info is None

    def test_device_info_none_when_listing_missing(
        self,
        sample_listing: object,
    ) -> None:
        """device_info returns None when listing not found."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {}
        listings_coordinator = MagicMock()
        listings_coordinator.data = {}

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )
        assert sensor.device_info is None

    def test_available_false_when_coordinator_unhealthy(
        self,
    ) -> None:
        """available returns False when coordinator is unhealthy.

        Updated for feature 013 (research R13): availability also
        admits a displayed stale snapshot, so the mock states that
        none is displayed.
        """
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {"listing-001": []}
        # Availability checks last_update_success or a stale display.
        res_coordinator.last_update_success = False
        res_coordinator.stale_display_available = False
        listings_coordinator = MagicMock()

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )

        assert sensor.available is False

    def test_reservations_empty_when_data_none(self) -> None:
        """_reservations returns empty list when data is None."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = None
        listings_coordinator = MagicMock()

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )
        assert sensor._reservations == []

    def test_available_false_when_listing_disappeared(
        self,
    ) -> None:
        """available returns False when listing is not in listings data."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {}
        res_coordinator.last_update_success = True
        listings_coordinator = MagicMock()
        listings_coordinator.data = {"other-listing": MagicMock()}

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )
        assert sensor.available is False

    def test_available_false_when_listings_data_none(
        self,
    ) -> None:
        """available returns False when listings coordinator data is None."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {"listing-001": []}
        res_coordinator.last_update_success = True
        listings_coordinator = MagicMock()
        listings_coordinator.data = None

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )
        assert sensor.available is False

    def test_available_false_when_data_none(
        self,
    ) -> None:
        """available returns False when coordinator data is None."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            GuestyReservationSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = None
        res_coordinator.last_update_success = True
        listings_coordinator = MagicMock()

        entry = _make_entry()
        sensor = GuestyReservationSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
        )
        assert sensor.available is False


class TestFinancialDiagnosticSensors:
    """Tests for financial diagnostic sensors (US4)."""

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
    async def test_reservation_total_returns_total_paid(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """reservation_total native_value returns money.total_paid."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-fin",
            status="checked_in",
            money=GuestyMoney(
                total_paid=1500.50,
                balance_due=200.00,
                currency="USD",
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_total",
        )
        assert state is not None
        assert float(state.state) == 1500.50
        assert state.attributes["listing_id"] == "listing-001"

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
    async def test_reservation_balance_returns_balance_due(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """reservation_balance returns money.balance_due."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-fin",
            status="checked_in",
            money=GuestyMoney(
                total_paid=1500.50,
                balance_due=200.00,
                currency="USD",
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_balance",
        )
        assert state is not None
        assert float(state.state) == 200.00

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
    async def test_reservation_currency_returns_currency(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """reservation_currency returns money.currency."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-fin",
            status="checked_in",
            money=GuestyMoney(
                total_paid=1500.50,
                balance_due=200.00,
                currency="USD",
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_currency",
        )
        assert state is not None
        assert state.state == "USD"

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
    async def test_financial_sensors_are_diagnostic(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """All financial sensors have EntityCategory.DIAGNOSTIC."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-fin",
            status="checked_in",
            money=GuestyMoney(
                total_paid=100.0,
                balance_due=0.0,
                currency="EUR",
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_reg = er.async_get(hass)
        for sensor_key in (
            "reservation_total",
            "reservation_balance",
            "reservation_currency",
        ):
            entity_id = f"sensor.beach_house_{sensor_key}"
            entity_entry = entity_reg.async_get(entity_id)
            assert entity_entry is not None, f"{entity_id} not found"
            assert entity_entry.entity_category == (EntityCategory.DIAGNOSTIC), (
                f"{entity_id} not DIAGNOSTIC"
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
    async def test_financial_sensors_unavailable_no_money(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Financial sensors unavailable when no money data."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-no-fin",
            status="checked_in",
            money=None,
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        for sensor_key in (
            "reservation_total",
            "reservation_balance",
            "reservation_currency",
        ):
            state = hass.states.get(
                f"sensor.beach_house_{sensor_key}",
            )
            assert state is not None, f"sensor.beach_house_{sensor_key} missing"
            assert state.state == "unavailable", f"{sensor_key} should be unavailable"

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
    async def test_financial_sensors_unavailable_no_reservation(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Financial sensors unavailable when no reservation."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        for sensor_key in (
            "reservation_total",
            "reservation_balance",
            "reservation_currency",
        ):
            state = hass.states.get(
                f"sensor.beach_house_{sensor_key}",
            )
            assert state is not None, f"sensor.beach_house_{sensor_key} missing"
            assert state.state == "unavailable", f"{sensor_key} should be unavailable"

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
    async def test_financial_sensors_unavailable_partial_money(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Financial sensors unavailable when field is None."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-partial",
            status="checked_in",
            money=GuestyMoney(
                total_paid=None,
                balance_due=None,
                currency=None,
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        for sensor_key in (
            "reservation_total",
            "reservation_balance",
            "reservation_currency",
        ):
            state = hass.states.get(
                f"sensor.beach_house_{sensor_key}",
            )
            assert state is not None, f"sensor.beach_house_{sensor_key} missing"
            assert state.state == "unavailable", f"{sensor_key} should be unavailable"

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
    async def test_financial_sensor_unique_id_format(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Financial sensor unique_id includes sensor key."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-fin",
            status="checked_in",
            money=GuestyMoney(
                total_paid=100.0,
                balance_due=0.0,
                currency="EUR",
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_reg = er.async_get(hass)
        for sensor_key in (
            "reservation_total",
            "reservation_balance",
            "reservation_currency",
        ):
            entity_id = f"sensor.beach_house_{sensor_key}"
            entity_entry = entity_reg.async_get(entity_id)
            assert entity_entry is not None
            expected = f"test-client-id_listing-001_{sensor_key}"
            assert entity_entry.unique_id == expected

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
    async def test_financial_sensor_device_info(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Financial sensors attach to listing device."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-fin",
            status="checked_in",
            money=GuestyMoney(
                total_paid=100.0,
                balance_due=0.0,
                currency="EUR",
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        from homeassistant.helpers import device_registry as dr

        dev_reg = dr.async_get(hass)
        device = device_for_listing(dev_reg, entry.entry_id, "listing-001")
        assert device is not None

        entity_reg = er.async_get(hass)
        for sensor_key in (
            "reservation_total",
            "reservation_balance",
            "reservation_currency",
        ):
            entity_id = f"sensor.beach_house_{sensor_key}"
            entity_entry = entity_reg.async_get(entity_id)
            assert entity_entry is not None
            assert entity_entry.device_id == device.id

    def test_financial_sensor_device_info_none_data_none(
        self,
    ) -> None:
        """Financial sensor device_info None when data None."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {}
        listings_coordinator = MagicMock()
        listings_coordinator.data = None

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        desc = RESERVATION_FINANCIAL_DESCRIPTIONS[0]
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=desc,
        )
        assert sensor.device_info is None

    def test_financial_sensor_device_info_none_missing(
        self,
    ) -> None:
        """Financial sensor device_info None when listing gone."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {}
        listings_coordinator = MagicMock()
        listings_coordinator.data = {}

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        desc = RESERVATION_FINANCIAL_DESCRIPTIONS[0]
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=desc,
        )
        assert sensor.device_info is None

    def test_financial_sensor_available_false_unhealthy(
        self,
    ) -> None:
        """Financial sensor unavailable when coordinator unhealthy.

        Updated for feature 013 (research R13): availability also
        admits a displayed stale snapshot, so the mock states that
        none is displayed.
        """
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {"listing-001": []}
        res_coordinator.last_update_success = False
        res_coordinator.stale_display_available = False
        listings_coordinator = MagicMock()

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        desc = RESERVATION_FINANCIAL_DESCRIPTIONS[0]
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=desc,
        )
        assert sensor.available is False

    def test_financial_sensor_available_false_data_none(
        self,
    ) -> None:
        """Financial sensor unavailable when data is None."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = None
        res_coordinator.last_update_success = True
        listings_coordinator = MagicMock()

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        desc = RESERVATION_FINANCIAL_DESCRIPTIONS[0]
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=desc,
        )
        assert sensor.available is False

    def test_financial_sensor_available_false_listings_none(
        self,
    ) -> None:
        """Financial sensor unavailable when listings data None."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {"listing-001": []}
        res_coordinator.last_update_success = True
        listings_coordinator = MagicMock()
        listings_coordinator.data = None

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        desc = RESERVATION_FINANCIAL_DESCRIPTIONS[0]
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=desc,
        )
        assert sensor.available is False

    def test_financial_sensor_available_false_listing_gone(
        self,
    ) -> None:
        """Financial sensor unavailable when listing disappeared."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {}
        res_coordinator.last_update_success = True
        listings_coordinator = MagicMock()
        listings_coordinator.data = {"other": MagicMock()}

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        desc = RESERVATION_FINANCIAL_DESCRIPTIONS[0]
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=desc,
        )
        assert sensor.available is False

    def test_native_value_none_when_money_none(
        self,
    ) -> None:
        """native_value returns None when no money data."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {
            "listing-001": [
                _make_reservation(
                    res_id="r1",
                    status="checked_in",
                    money=None,
                ),
            ],
        }
        listings_coordinator = MagicMock()

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        desc = RESERVATION_FINANCIAL_DESCRIPTIONS[0]
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=desc,
        )
        assert sensor.native_value is None

    def test_money_none_when_data_none(
        self,
    ) -> None:
        """_money returns None when coordinator data is None."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = None
        listings_coordinator = MagicMock()

        # The money sensors are a legacy-only surface
        # since the v3 default flip (FR-045).
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        desc = RESERVATION_FINANCIAL_DESCRIPTIONS[0]
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=desc,
        )
        assert sensor._money is None


class TestEdgeCaseSameDayTurnover:
    """Tests for same-day turnover edge cases (FR-018)."""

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
    async def test_same_day_turnover_picks_active(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Same-day turnover selects checked_in as primary."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(
                res_id="r-outgoing",
                status="checked_out",
                check_in=_rel(-4, 15),
                check_out=_rel(0, 11),
            ),
            _make_reservation(
                res_id="r-incoming",
                status="checked_in",
                check_in=_rel(0, 15),
                check_out=_rel(4, 11),
            ),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "checked_in"
        assert state.attributes["reservation_id"] == "r-incoming"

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
    async def test_same_day_turnover_upcoming_has_others(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Same-day turnover includes all confirmed/checked_in."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(
                res_id="r-active",
                status="checked_in",
                check_in=_rel(0, 15),
                check_out=_rel(4, 11),
            ),
            _make_reservation(
                res_id="r-next",
                status="confirmed",
                check_in=_rel(4, 15),
                check_out=_rel(7, 11),
            ),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "checked_in"
        upcoming = state.attributes["upcoming_reservations"]
        assert len(upcoming) == 2
        assert upcoming[0]["reservation_id"] == "r-active"
        assert upcoming[0]["status"] == "checked_in"
        assert upcoming[1]["reservation_id"] == "r-next"
        assert upcoming[1]["status"] == "confirmed"


class TestEdgeCaseMissingOptionalFields:
    """Tests for missing optional fields handled gracefully (FR-019)."""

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
    async def test_guest_with_partial_fields(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Guest with phone=None and email=None shows None."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="r1",
            status="checked_in",
            guest=GuestyGuest(
                full_name="Jane Doe",
                phone=None,
                email=None,
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.attributes["guest_name"] == "Jane Doe"
        assert state.attributes["guest_phone"] is None
        assert state.attributes["guest_email"] is None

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
    async def test_missing_financial_data(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Reservation with money=None is handled gracefully."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="r1",
            status="checked_in",
            money=None,
            note=None,
            confirmation_code=None,
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "checked_in"
        assert state.attributes["confirmation_code"] is None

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
    async def test_all_optional_fields_none(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Reservation with all optional fields None is valid."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="r1",
            status="confirmed",
            guest=None,
            money=None,
            note=None,
            confirmation_code=None,
            check_in_local=None,
            check_out_local=None,
            planned_arrival=None,
            planned_departure=None,
            nights_count=None,
            guests_count=None,
            source=None,
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "awaiting_checkin"
        assert state.attributes["guest_name"] is None
        assert state.attributes["guest_phone"] is None
        assert state.attributes["guest_email"] is None
        assert state.attributes["confirmation_code"] is None
        assert state.attributes["source"] is None


class TestEdgeCaseSingleListingReservations:
    """Tests for reservation edge cases within a single listing."""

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
    async def test_listing_without_reservations_shows_no_res(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Listing with zero reservations shows no_reservation."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "no_reservation"
        assert state.attributes["reservation_id"] is None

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
    async def test_multiple_reservations_per_listing(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Multiple reservations: highest priority selected."""
        mock_listings.return_value = [sample_listing]
        reservations = [
            _make_reservation(
                res_id="r-past",
                status="checked_out",
                check_in=_rel(-12, 15),
                check_out=_rel(-7, 11),
            ),
            _make_reservation(
                res_id="r-active",
                status="confirmed",
                check_in=_rel(0, 15),
                check_out=_rel(4, 11),
            ),
            _make_reservation(
                res_id="r-future",
                status="confirmed",
                check_in=_rel(31, 15),
                check_out=_rel(35, 11),
            ),
        ]
        mock_reservations.return_value = make_fetch_result(list(reservations))

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        # confirmed has higher priority than checked_out
        assert state.state == "awaiting_checkin"
        upcoming = state.attributes["upcoming_reservations"]
        # Both confirmed reservations now included
        assert len(upcoming) == 2
        assert upcoming[0]["reservation_id"] == "r-active"
        assert upcoming[1]["reservation_id"] == "r-future"


class TestStateTransitionEvents:
    """Integration tests for state change events (FR-015, T030)."""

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
    async def test_confirmed_to_checked_in_fires_event(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """confirmed→checked_in transition fires state_changed."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="r1",
                    status="confirmed",
                ),
            ]
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = "sensor.beach_house_reservation_status"
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "awaiting_checkin"

        # Track state change events
        events: list[Event] = []

        @callback
        def _capture(event: Event) -> None:
            """Capture state_changed events for our entity."""
            if event.data.get("entity_id") == entity_id:
                events.append(event)

        hass.bus.async_listen("state_changed", _capture)

        # Simulate transition: guest checks in
        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="r1",
                    status="checked_in",
                ),
            ]
        )
        coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        await coord.async_refresh()
        await hass.async_block_till_done()

        assert len(events) == 1
        event_data = events[0].data
        assert event_data["old_state"].state == "awaiting_checkin"
        assert event_data["new_state"].state == "checked_in"
        # Verify automation context includes attributes
        new_attrs = event_data["new_state"].attributes
        assert new_attrs["reservation_id"] == "r1"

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
    async def test_checked_in_to_checked_out_fires_event(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """checked_in→checked_out transition fires state_changed."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="r1",
                    status="checked_in",
                ),
            ]
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = "sensor.beach_house_reservation_status"
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "checked_in"

        events: list[Event] = []

        @callback
        def _capture(event: Event) -> None:
            """Capture state_changed events for our entity."""
            if event.data.get("entity_id") == entity_id:
                events.append(event)

        hass.bus.async_listen("state_changed", _capture)

        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="r1",
                    status="checked_out",
                ),
            ]
        )
        coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        await coord.async_refresh()
        await hass.async_block_till_done()

        assert len(events) == 1
        assert events[0].data["old_state"].state == "checked_in"
        assert events[0].data["new_state"].state == "checked_out"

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
    async def test_confirmed_to_canceled_fires_event(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """confirmed→canceled transition fires state_changed."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="r1",
                    status="confirmed",
                ),
            ]
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = "sensor.beach_house_reservation_status"
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "awaiting_checkin"

        events: list[Event] = []

        @callback
        def _capture(event: Event) -> None:
            """Capture state_changed events for our entity."""
            if event.data.get("entity_id") == entity_id:
                events.append(event)

        hass.bus.async_listen("state_changed", _capture)

        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="r1",
                    status="canceled",
                ),
            ]
        )
        coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        await coord.async_refresh()
        await hass.async_block_till_done()

        assert len(events) == 1
        assert events[0].data["old_state"].state == "awaiting_checkin"
        assert events[0].data["new_state"].state == "canceled"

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
    async def test_event_context_includes_guest_attrs(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """State change event includes guest context attributes."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="r1",
                    status="confirmed",
                    guest=GuestyGuest(
                        full_name="Alice Smith",
                        phone="+15550001111",
                        email="alice@example.com",
                    ),
                ),
            ]
        )

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = "sensor.beach_house_reservation_status"
        events: list[Event] = []

        @callback
        def _capture(event: Event) -> None:
            """Capture state_changed events for our entity."""
            if event.data.get("entity_id") == entity_id:
                events.append(event)

        hass.bus.async_listen("state_changed", _capture)

        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="r1",
                    status="checked_in",
                    guest=GuestyGuest(
                        full_name="Alice Smith",
                        phone="+15550001111",
                        email="alice@example.com",
                    ),
                ),
            ]
        )
        coord = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        await coord.async_refresh()
        await hass.async_block_till_done()

        assert len(events) == 1
        new_attrs = events[0].data["new_state"].attributes
        assert new_attrs["guest_name"] == "Alice Smith"
        assert new_attrs["guest_phone"] == "+15550001111"
        assert new_attrs["guest_email"] == "alice@example.com"
        assert new_attrs["reservation_id"] == "r1"


class TestReservationCustomFieldAttributes:
    """Tests for reservation custom_fields in extra_state_attributes."""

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
    async def test_custom_fields_in_attributes(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Reservation custom fields appear in attributes."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-cf",
            status="checked_in",
            custom_fields=MappingProxyType(
                {"cf_door_code": "1234", "cf_wifi_pass": "secret"},
            ),
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        attrs = state.attributes
        assert attrs["custom_fields"] == {
            "cf_door_code": "1234",
            "cf_wifi_pass": "secret",
        }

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
    async def test_empty_custom_fields_in_attributes(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Empty custom fields show empty dict in attributes."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-no-cf",
            status="checked_in",
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        attrs = state.attributes
        assert attrs["custom_fields"] == {}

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
    async def test_no_reservation_custom_fields_empty(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """No reservation shows empty custom_fields."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result([])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        attrs = state.attributes
        assert attrs["custom_fields"] == {}


class TestReservationCFNameResolution:
    """Tests for custom field name resolution in attributes."""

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
    async def test_cf_resolved_to_display_names(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Custom field IDs resolved to display names."""
        cf_defs = [
            GuestyCustomFieldDefinition(
                field_id="cf_door_code",
                name="Door Code",
                field_type="text",
                applicable_to=frozenset({"reservation"}),
                display_name="door_code",
                is_public=False,
                is_required=False,
                options=(),
            ),
        ]
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=cf_defs,
        ):
            mock_listings.return_value = [sample_listing]
            reservation = _make_reservation(
                res_id="res-cf-resolve",
                status="checked_in",
                custom_fields=MappingProxyType(
                    {"cf_door_code": "1234"},
                ),
            )
            mock_reservations.return_value = make_fetch_result([reservation])

            entry = _make_entry()
            entry.add_to_hass(hass)
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

            state = hass.states.get(
                "sensor.beach_house_reservation_status",
            )
            assert state is not None
            attrs = state.attributes
            assert attrs["custom_fields"] == {
                "door_code": "1234",
            }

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
    async def test_cf_unknown_field_uses_id_as_key(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Unknown custom field uses fieldId as key."""
        cf_defs = [
            GuestyCustomFieldDefinition(
                field_id="cf_door_code",
                name="Door Code",
                field_type="text",
                applicable_to=frozenset({"reservation"}),
                display_name="door_code",
                is_public=False,
                is_required=False,
                options=(),
            ),
        ]
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=cf_defs,
        ):
            mock_listings.return_value = [sample_listing]
            reservation = _make_reservation(
                res_id="res-cf-unknown",
                status="checked_in",
                custom_fields=MappingProxyType(
                    {"cf_unknown_field": "mystery"},
                ),
            )
            mock_reservations.return_value = make_fetch_result([reservation])

            entry = _make_entry()
            entry.add_to_hass(hass)
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

            state = hass.states.get(
                "sensor.beach_house_reservation_status",
            )
            assert state is not None
            attrs = state.attributes
            assert attrs["custom_fields"] == {
                "cf_unknown_field": "mystery",
            }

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
    async def test_cf_falls_back_to_name_when_no_display(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """CF with empty display_name uses name as key."""
        cf_defs = [
            GuestyCustomFieldDefinition(
                field_id="cf_region",
                name="Region",
                field_type="text",
                applicable_to=frozenset({"listing"}),
                display_name="",
                is_public=False,
                is_required=False,
                options=(),
            ),
        ]
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=cf_defs,
        ):
            mock_listings.return_value = [sample_listing]
            reservation = _make_reservation(
                res_id="res-cf-nodisp",
                status="checked_in",
                custom_fields=MappingProxyType(
                    {"cf_region": "southeast"},
                ),
            )
            mock_reservations.return_value = make_fetch_result([reservation])

            entry = _make_entry()
            entry.add_to_hass(hass)
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

            state = hass.states.get(
                "sensor.beach_house_reservation_status",
            )
            assert state is not None
            attrs = state.attributes
            assert attrs["custom_fields"] == {
                "Region": "southeast",
            }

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
    async def test_cf_collision_falls_back_to_field_id(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Duplicate display names fall back to fieldId."""
        cf_defs = [
            GuestyCustomFieldDefinition(
                field_id="cf_code_1",
                name="Code",
                field_type="text",
                applicable_to=frozenset({"reservation"}),
                display_name="code",
                is_public=False,
                is_required=False,
                options=(),
            ),
            GuestyCustomFieldDefinition(
                field_id="cf_code_2",
                name="Code Alt",
                field_type="text",
                applicable_to=frozenset({"reservation"}),
                display_name="code",
                is_public=False,
                is_required=False,
                options=(),
            ),
        ]
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=cf_defs,
        ):
            mock_listings.return_value = [sample_listing]
            reservation = _make_reservation(
                res_id="res-cf-dup",
                status="checked_in",
                custom_fields=MappingProxyType(
                    {
                        "cf_code_1": "1234",
                        "cf_code_2": "5678",
                    },
                ),
            )
            mock_reservations.return_value = make_fetch_result([reservation])

            entry = _make_entry()
            entry.add_to_hass(hass)
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

            state = hass.states.get(
                "sensor.beach_house_reservation_status",
            )
            assert state is not None
            attrs = state.attributes
            cf = attrs["custom_fields"]
            assert cf["code"] == "1234"
            assert cf["cf_code_2"] == "5678"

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
    async def test_cf_lookup_returns_none_non_dict_entry(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """CF lookup returns None when entry data is not a dict."""
        cf_defs = [
            GuestyCustomFieldDefinition(
                field_id="cf_door_code",
                name="Door Code",
                field_type="text",
                applicable_to=frozenset({"reservation"}),
                display_name="door_code",
                is_public=False,
                is_required=False,
                options=(),
            ),
        ]
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=cf_defs,
        ):
            mock_listings.return_value = [sample_listing]
            reservation = _make_reservation(
                res_id="res-cf-nondict",
                status="checked_in",
                custom_fields=MappingProxyType(
                    {"cf_door_code": "9999"},
                ),
            )
            mock_reservations.return_value = make_fetch_result([reservation])

            entry = _make_entry()
            entry.add_to_hass(hass)
            await hass.config_entries.async_setup(
                entry.entry_id,
            )
            await hass.async_block_till_done()

            # Save refs before corruption
            original = hass.data[DOMAIN][entry.entry_id]
            res_coord = original["reservations_coordinator"]

            # Corrupt entry data to non-dict
            hass.data[DOMAIN][entry.entry_id] = "bad"

            # Trigger state recalculation
            res_coord.async_set_updated_data(
                {"listing-001": [reservation]},
            )
            await hass.async_block_till_done()

            state = hass.states.get(
                "sensor.beach_house_reservation_status",
            )
            assert state is not None
            attrs = state.attributes
            # No resolution → raw field IDs as keys
            assert attrs["custom_fields"] == {
                "cf_door_code": "9999",
            }

            # Restore for clean teardown
            hass.data[DOMAIN][entry.entry_id] = original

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
    async def test_cf_collision_field_id_equals_display(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Field ID matching another display name gets suffix."""
        cf_defs = [
            GuestyCustomFieldDefinition(
                field_id="cf_a",
                name="A",
                field_type="text",
                applicable_to=frozenset({"reservation"}),
                display_name="code",
                is_public=False,
                is_required=False,
                options=(),
            ),
            GuestyCustomFieldDefinition(
                field_id="code",
                name="Code",
                field_type="text",
                applicable_to=frozenset({"reservation"}),
                display_name="code",
                is_public=False,
                is_required=False,
                options=(),
            ),
        ]
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=cf_defs,
        ):
            mock_listings.return_value = [sample_listing]
            reservation = _make_reservation(
                res_id="res-cf-overlap",
                status="checked_in",
                custom_fields=MappingProxyType(
                    {
                        "cf_a": "AAA",
                        "code": "BBB",
                    },
                ),
            )
            mock_reservations.return_value = make_fetch_result([reservation])

            entry = _make_entry()
            entry.add_to_hass(hass)
            await hass.config_entries.async_setup(
                entry.entry_id,
            )
            await hass.async_block_till_done()

            state = hass.states.get(
                "sensor.beach_house_reservation_status",
            )
            assert state is not None
            cf = state.attributes["custom_fields"]
            assert cf["code"] == "AAA"
            assert cf["code_1"] == "BBB"


# ── Phase 4: projections on the sensor surface (T043, T045, T047) ───


class TestProjectionSensorCompatibility:
    """Tests that projections keep the sensor surface intact."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for setup tests."""
        with patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ):
            yield

    def test_status_priority_table_is_unchanged(self) -> None:
        """Segment-aware state needs no new priority entry."""
        assert _STATUS_PRIORITY == {
            "checked_in": 0,
            "confirmed": 1,
            "checked_out": 2,
            "canceled": 3,
        }

    def test_alteration_never_outranks_a_published_reservation(
        self,
    ) -> None:
        """An alteration cannot displace a published stay (FR-024)."""
        published = _make_reservation(res_id="res-ok", status="confirmed")
        alteration = _make_reservation(
            res_id="res-alt",
            status="alteration",
        )

        selected = _select_reservation([alteration, published])

        assert selected is not None
        assert selected.id == "res-ok"

    def test_state_vocabulary_is_unchanged_for_projections(self) -> None:
        """Projected statuses map to today's state vocabulary."""
        assert _derive_state(None) == "no_reservation"
        states = {
            status: _derive_state(
                _make_reservation(res_id=f"res-{status}", status=status),
            )
            for status in ("confirmed", "checked_in", "checked_out", "canceled")
        }
        assert states == {
            "confirmed": "awaiting_checkin",
            "checked_in": "checked_in",
            "checked_out": "checked_out",
            "canceled": "canceled",
        }
        passthrough = _make_reservation(res_id="res-x", status="inquiry")
        assert _derive_state(passthrough) == "inquiry"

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
    async def test_attribute_keys_unchanged_for_a_projection(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """A projected reservation keeps every attribute key."""
        mock_listings.return_value = [sample_listing]
        now = datetime.now(UTC)
        segments = (
            GuestyStaySegment(
                listing_id="listing-001",
                check_in=now - timedelta(days=1),
                check_out=now + timedelta(days=1),
                check_in_local="2026-06-14",
                check_out_local="2026-06-16",
                guests_count=2,
            ),
            GuestyStaySegment(
                listing_id="listing-002",
                check_in=now + timedelta(days=1),
                check_out=now + timedelta(days=3),
                check_in_local="2026-06-16",
                check_out_local="2026-06-18",
                guests_count=3,
            ),
        )
        reservation = _make_reservation(
            res_id="res-projected",
            status="checked_in",
            check_in=segments[0].check_in,
            check_out=segments[-1].check_out,
            check_in_local="2026-06-14",
            check_out_local="2026-06-18",
            planned_arrival="15:00",
            planned_departure="11:00",
            guests_count=2,
            nights_count=4,
            source="airbnb",
            confirmation_code="CONF-ABC",
            guest=GuestyGuest(
                full_name="Jane Traveller",
                phone="+15551234567",
                email="jane@example.com",
                guest_id="guest-1",
            ),
            custom_fields=MappingProxyType({"cf_a": "A"}),
            stay=segments,
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = hass.states.get(
            "sensor.beach_house_reservation_status",
        )
        assert state is not None
        assert state.state == "checked_in"
        for key in (
            "reservation_id",
            "check_in",
            "check_out",
            "check_in_local",
            "check_out_local",
            "planned_arrival",
            "planned_departure",
            "guest_name",
            "guest_phone",
            "guest_email",
            "confirmation_code",
            "guests_count",
            "nights_count",
            "source",
            "listing_id",
            "upcoming_reservations",
            "custom_fields",
        ):
            assert key in state.attributes
        assert state.attributes["reservation_id"] == "res-projected"
        assert state.attributes["check_in_local"] == "2026-06-14"
        assert state.attributes["check_out_local"] == "2026-06-16"
        assert state.attributes["guests_count"] == 2
        assert state.attributes["nights_count"] == 2


class TestGuestCachePublication:
    """Tests that cached guests reach the sensor (T058)."""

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
        "custom_components.guesty.GuestyApiClient.resolve_guests",
        new_callable=AsyncMock,
        return_value=GuestLookupResult(),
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
    async def test_cached_guest_populates_the_attributes(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_guests: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Guest attributes come from the cache on the v3 path."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="res-v3",
                    status="checked_in",
                    guest=GuestyGuest(guest_id="guest-001"),
                ),
            ],
        )
        mock_guests.return_value = GuestLookupResult(
            guests={
                "guest-001": GuestyGuest(
                    full_name="Ada Lovelace",
                    phone="+15550100",
                    email="ada@example.com",
                    guest_id="guest-001",
                ),
            },
            lookups=1,
        )

        entry = _make_v3_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        attrs = _reservation_attributes(hass)
        assert attrs["guest_name"] == "Ada Lovelace"
        assert attrs["guest_phone"] == "+15550100"
        assert attrs["guest_email"] == "ada@example.com"

    @patch(
        "custom_components.guesty.GuestyApiClient.resolve_guests",
        new_callable=AsyncMock,
        return_value=GuestLookupResult(),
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
    async def test_shared_guest_is_requested_once(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_guests: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """One guest on several stays is looked up once."""
        mock_listings.return_value = [sample_listing]
        guest = GuestyGuest(guest_id="guest-001")
        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="res-a",
                    status="checked_in",
                    guest=guest,
                ),
                _make_reservation(
                    res_id="res-b",
                    status="confirmed",
                    check_in=_rel(6, 15),
                    check_out=_rel(8, 11),
                    guest=guest,
                ),
            ],
        )

        entry = _make_v3_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        mock_guests.assert_awaited_once()
        assert mock_guests.await_args is not None
        assert list(mock_guests.await_args.args[0]) == ["guest-001"]

    @patch(
        "custom_components.guesty.GuestyApiClient.resolve_guests",
        new_callable=AsyncMock,
        return_value=GuestLookupResult(),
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
    async def test_stale_guest_keeps_publishing_during_an_outage(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        mock_guests: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """A lookup outage leaves the known attributes intact."""
        mock_listings.return_value = [sample_listing]
        mock_reservations.return_value = make_fetch_result(
            [
                _make_reservation(
                    res_id="res-v3",
                    status="checked_in",
                    guest=GuestyGuest(guest_id="guest-001"),
                ),
            ],
        )
        mock_guests.return_value = GuestLookupResult(
            guests={
                "guest-001": GuestyGuest(
                    full_name="Ada Lovelace",
                    guest_id="guest-001",
                ),
            },
            failures=1,
        )

        entry = _make_v3_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        attrs = _reservation_attributes(hass)
        assert attrs["guest_name"] == "Ada Lovelace"


def _make_v3_entry() -> MockConfigEntry:
    """Create a config entry selecting the v3 reservation path.

    Returns:
        A MockConfigEntry with ``reservations_api`` set to v3.
    """
    return _make_entry(
        options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3},
    )


def _reservation_attributes(hass: HomeAssistant) -> Mapping[str, Any]:
    """Read the reservation status sensor's attributes.

    Args:
        hass: Home Assistant instance.

    Returns:
        The attribute mapping of the reservation status sensor.
    """
    state = hass.states.get("sensor.beach_house_reservation_status")
    assert state is not None
    return state.attributes


class TestLegacyWriteCountersAreNotAttributes:
    """Routed writes change no sensor attribute key (T131)."""

    @pytest.fixture(autouse=True)
    def _mock_cf_defs(self) -> Generator[None]:
        """Auto-mock custom field definitions for setup tests.

        Yields:
            None, with the definitions call patched.
        """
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
    async def test_attribute_keys_are_unchanged(
        self,
        mock_test: AsyncMock,
        mock_listings: AsyncMock,
        mock_reservations: AsyncMock,
        hass: HomeAssistant,
        sample_listing: object,
    ) -> None:
        """Counters live in diagnostics only, never on an entity."""
        mock_listings.return_value = [sample_listing]
        reservation = _make_reservation(
            res_id="res-fallback",
            status="checked_in",
        )
        mock_reservations.return_value = make_fetch_result([reservation])

        entry = _make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = "sensor.beach_house_reservation_status"
        before = hass.states.get(entity_id)
        assert before is not None
        keys_before = set(before.attributes)

        coordinator = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        coordinator.fallback_served_ids = frozenset({"res-fallback"})
        coordinator.fallback_sourced_ids = frozenset({"res-fallback"})
        coordinator.record_legacy_write("note", "succeeded")
        coordinator.async_update_listeners()
        await hass.async_block_till_done()

        after = hass.states.get(entity_id)
        assert after is not None
        assert set(after.attributes) == keys_before
        assert not [key for key in after.attributes if "legacy" in key]


class TestFinancialSensorDeprecation:
    """The three financial sensors on each path (T086)."""

    _KEYS = (
        "reservation_total",
        "reservation_balance",
        "reservation_currency",
    )
    _ENTITY_IDS = (
        "sensor.beach_house_reservation_total",
        "sensor.beach_house_reservation_balance",
        "sensor.beach_house_reservation_currency",
    )

    @staticmethod
    def _money_reservation() -> GuestyReservation:
        """Build a legacy reservation carrying money values.

        Returns:
            A reservation with a populated money object.
        """
        return _make_reservation(
            res_id="res-fin",
            status="checked_in",
            money=GuestyMoney(
                total_paid=1500.50,
                balance_due=200.00,
                currency="USD",
            ),
        )

    @classmethod
    def _registry_identity(
        cls,
        hass: HomeAssistant,
    ) -> dict[str, tuple[str, str | None, EntityCategory | None]]:
        """Capture the identity of the three financial entities.

        Args:
            hass: Home Assistant instance.

        Returns:
            Unique id, device and category by entity id.
        """
        registry = er.async_get(hass)
        identity: dict[str, tuple[str, str | None, EntityCategory | None]] = {}
        for entity_id in cls._ENTITY_IDS:
            registered = registry.async_get(entity_id)
            assert registered is not None
            identity[entity_id] = (
                registered.unique_id,
                registered.device_id,
                registered.entity_category,
            )
        return identity

    @classmethod
    async def _setup_on(
        cls,
        hass: HomeAssistant,
        path: str,
        listing: GuestyListing,
    ) -> MockConfigEntry:
        """Load an entry pinned to one reservation path.

        Args:
            hass: Home Assistant instance.
            path: The reservation path to run.
            listing: The listing the coordinator publishes.

        Returns:
            The loaded config entry.
        """
        entry = _make_entry(options={CONF_RESERVATIONS_API: path})
        entry.add_to_hass(hass)
        with stub_guesty_network(
            listings=[listing],
            reservations=[cls._money_reservation()],
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        return entry

    @classmethod
    async def _switch_to(
        cls,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        path: str,
        listing: GuestyListing,
    ) -> None:
        """Switch a loaded entry to the other path and reload.

        Args:
            hass: Home Assistant instance.
            entry: The loaded config entry.
            path: The reservation path to switch to.
            listing: The listing the coordinator publishes.
        """
        with stub_guesty_network(
            listings=[listing],
            reservations=[cls._money_reservation()],
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, CONF_RESERVATIONS_API: path},
            )
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

    async def test_legacy_path_still_reports_the_money(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """The rollback target is unchanged (FR-044)."""
        await self._setup_on(hass, RESERVATIONS_API_LEGACY, sample_listing)

        total = hass.states.get(self._ENTITY_IDS[0])
        balance = hass.states.get(self._ENTITY_IDS[1])
        currency = hass.states.get(self._ENTITY_IDS[2])
        assert total is not None
        assert balance is not None
        assert currency is not None
        assert float(total.state) == 1500.50
        assert float(balance.state) == 200.00
        assert currency.state == "USD"

    async def test_v3_path_creates_no_financial_sensor(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """A fresh v3 install never registers them (FR-045)."""
        entry = await self._setup_on(hass, RESERVATIONS_API_V3, sample_listing)

        registry = er.async_get(hass)
        for entity_id in self._ENTITY_IDS:
            assert hass.states.get(entity_id) is None
            assert registry.async_get(entity_id) is None
        assert hass.states.get("sensor.beach_house_reservation_status") is not None
        assert entry.state is ConfigEntryState.LOADED

    async def test_v3_reports_unavailable_after_a_rollback_flip(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """An upgraded entry keeps its ids and goes unavailable."""
        entry = await self._setup_on(
            hass,
            RESERVATIONS_API_LEGACY,
            sample_listing,
        )
        before = self._registry_identity(hass)
        assert all(
            category is EntityCategory.DIAGNOSTIC for _, _, category in before.values()
        )

        await self._switch_to(
            hass,
            entry,
            RESERVATIONS_API_V3,
            sample_listing,
        )

        assert self._registry_identity(hass) == before
        for entity_id in self._ENTITY_IDS:
            state = hass.states.get(entity_id)
            assert state is not None
            assert state.state == STATE_UNAVAILABLE

    async def test_rollback_restores_the_values(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
    ) -> None:
        """Flipping back makes the sensors report again."""
        entry = await self._setup_on(
            hass,
            RESERVATIONS_API_LEGACY,
            sample_listing,
        )
        before = self._registry_identity(hass)
        await self._switch_to(hass, entry, RESERVATIONS_API_V3, sample_listing)
        await self._switch_to(
            hass,
            entry,
            RESERVATIONS_API_LEGACY,
            sample_listing,
        )

        assert self._registry_identity(hass) == before
        total = hass.states.get(self._ENTITY_IDS[0])
        assert total is not None
        assert float(total.state) == 1500.50


_STALE_NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)
_STATUS_ENTITY = "sensor.beach_house_reservation_status"
_TOTAL_ENTITY = "sensor.beach_house_reservation_total"


def _at(days: int, hour: int) -> datetime:
    """Build an instant relative to the frozen ``_STALE_NOW``.

    Args:
        days: Day offset from ``_STALE_NOW``.
        hour: Hour of day, UTC.

    Returns:
        The instant.
    """
    return (_STALE_NOW + timedelta(days=days)).replace(hour=hour)


def _timed(listing: GuestyListing) -> GuestyListing:
    """Give a listing a verified zone and default stay times.

    Args:
        listing: The listing to adjust.

    Returns:
        The listing with verified timing metadata.
    """
    return replace(
        listing,
        timezone="UTC",
        timezone_explicit=True,
        check_in_time="15:00",
        check_out_time="11:00",
    )


class TestStaleReservationDisplay:
    """Last-verified data stays visible and marked stale (T028)."""

    @staticmethod
    def _bookings() -> list[GuestyReservation]:
        """Build a current legacy stay and a future one.

        Returns:
            The two reservations, the current one carrying money.
        """
        return [
            _make_reservation(
                res_id="res-current",
                status="checked_in",
                check_in=_at(-1, 15),
                check_out=_at(2, 11),
                confirmation_code="CONF-CURRENT",
                money=GuestyMoney(
                    total_paid=1500.50,
                    balance_due=200.00,
                    currency="USD",
                ),
            ),
            _make_reservation(
                res_id="res-future",
                status="confirmed",
                check_in=_at(5, 15),
                check_out=_at(7, 11),
                confirmation_code="CONF-FUTURE",
            ),
        ]

    @staticmethod
    async def _setup(hass: HomeAssistant) -> tuple[MockConfigEntry, Any]:
        """Load a legacy entry, which also has the financial sensors.

        Args:
            hass: Home Assistant instance.

        Returns:
            The loaded entry and its reservations coordinator.
        """
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        coordinator = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        return entry, coordinator

    @staticmethod
    async def _fail(hass: HomeAssistant, coordinator: Any) -> None:
        """Run one refresh whose reservation fetch fails.

        Args:
            hass: Home Assistant instance.
            coordinator: The reservations coordinator.
        """
        with patch(
            "custom_components.guesty.GuestyApiClient.get_reservations",
            new_callable=AsyncMock,
            side_effect=GuestyConnectionError("down"),
        ):
            await coordinator.async_refresh()
        await hass.async_block_till_done()

    async def test_failed_refresh_keeps_entities_available_and_stale(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A failure marks, rather than hides, verified data (FR-012)."""
        freezer.move_to(_STALE_NOW)
        with stub_guesty_network(
            listings=[_timed(sample_listing)],
            reservations=self._bookings(),
        ):
            _entry, coordinator = await self._setup(hass)
            before = hass.states.get(_STATUS_ENTITY)
            assert before is not None
            assert before.attributes["stale"] is False
            assert before.attributes["last_verified_at"] is None
            events: list[Event] = []

            @callback
            def _capture(event: Event) -> None:
                """Capture state changes of both stale-marked entities."""
                if event.data.get("entity_id") in (_STATUS_ENTITY, _TOTAL_ENTITY):
                    events.append(event)

            hass.bus.async_listen("state_changed", _capture)
            await self._fail(hass, coordinator)

        assert not coordinator.last_update_success
        state = hass.states.get(_STATUS_ENTITY)
        assert state is not None
        assert state.state == "checked_in"
        assert state.attributes["reservation_id"] == "res-current"
        assert state.attributes["stale"] is True
        assert state.attributes["last_verified_at"] == _STALE_NOW.isoformat()
        assert [
            item["stale"] for item in state.attributes["upcoming_reservations"]
        ] == [True, True]
        total = hass.states.get(_TOTAL_ENTITY)
        assert total is not None
        assert float(total.state) == 1500.50
        assert total.attributes["stale"] is True
        assert total.attributes["last_verified_at"] == _STALE_NOW.isoformat()
        for entity_id in (_STATUS_ENTITY, _TOTAL_ENTITY):
            seen = [
                event.data["new_state"]
                for event in events
                if event.data["entity_id"] == entity_id
            ]
            assert seen
            assert all(
                new_state is not None and new_state.state != STATE_UNAVAILABLE
                for new_state in seen
            )
            assert seen[-1].attributes["stale"] is True

    async def test_consecutive_failures_keep_reprojecting(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A second failure re-projects the same verified data (R10).

        The future stay carries money so that the total, which follows
        the selected stay, re-projects too instead of becoming
        unavailable for lack of a financial field (FR-019).
        """
        freezer.move_to(_STALE_NOW)
        current, future = self._bookings()
        future = replace(
            future,
            money=GuestyMoney(total_paid=900.0, balance_due=0.0, currency="USD"),
        )
        with stub_guesty_network(
            listings=[_timed(sample_listing)],
            reservations=[current, future],
        ):
            _entry, coordinator = await self._setup(hass)
            await self._fail(hass, coordinator)
            first = hass.states.get(_STATUS_ENTITY)
            assert first is not None
            assert first.state == "checked_in"
            assert first.attributes["reservation_id"] == "res-current"
            events: list[Event] = []

            @callback
            def _capture(event: Event) -> None:
                """Capture state changes of both stale-marked entities."""
                if event.data.get("entity_id") in (_STATUS_ENTITY, _TOTAL_ENTITY):
                    events.append(event)

            hass.bus.async_listen("state_changed", _capture)
            freezer.move_to(_at(3, 12))
            await self._fail(hass, coordinator)

        assert not coordinator.last_update_success
        state = hass.states.get(_STATUS_ENTITY)
        assert state is not None
        assert state.state != STATE_UNAVAILABLE
        assert state.attributes["reservation_id"] == "res-future"
        assert state.attributes["stale"] is True
        assert state.attributes["last_verified_at"] == _STALE_NOW.isoformat()
        assert [
            item["reservation_id"] for item in state.attributes["upcoming_reservations"]
        ] == ["res-future"]
        total = hass.states.get(_TOTAL_ENTITY)
        assert total is not None
        assert float(total.state) == 900.0
        assert total.attributes["stale"] is True
        assert total.attributes["last_verified_at"] == _STALE_NOW.isoformat()
        assert any(event.data["entity_id"] == _STATUS_ENTITY for event in events)
        assert all(
            event.data["new_state"] is not None
            and event.data["new_state"].state != STATE_UNAVAILABLE
            for event in events
        )

    async def test_stale_selected_record_is_marked_on_both_entities(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A stale selected record marks both entities (FR-012g).

        The refresh itself was accepted, so there is no refresh-level
        last-verified instant to report.
        """
        freezer.move_to(_STALE_NOW)
        with (
            stub_guesty_network(listings=[_timed(sample_listing)]),
            patch(
                "custom_components.guesty.GuestyApiClient.get_reservations",
                new_callable=AsyncMock,
                return_value=make_fetch_result(
                    self._bookings(),
                    stale_ids=("res-current",),
                ),
            ),
        ):
            _entry, coordinator = await self._setup(hass)

        assert coordinator.last_update_success
        state = hass.states.get(_STATUS_ENTITY)
        assert state is not None
        assert state.attributes["reservation_id"] == "res-current"
        assert state.attributes["stale"] is True
        assert state.attributes["last_verified_at"] is None
        assert {
            item["reservation_id"]: item["stale"]
            for item in state.attributes["upcoming_reservations"]
        } == {"res-current": True, "res-future": False}
        total = hass.states.get(_TOTAL_ENTITY)
        assert total is not None
        assert float(total.state) == 1500.50
        assert total.attributes["stale"] is True
        assert total.attributes["last_verified_at"] is None

    async def test_no_stale_display_without_projection(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """No verified projection means unavailable, never invented."""
        freezer.move_to(_STALE_NOW)
        with stub_guesty_network(
            listings=[_timed(sample_listing)],
            reservations=self._bookings(),
        ):
            _entry, coordinator = await self._setup(hass)
            with patch(
                "custom_components.guesty.coordinator._publish_reservations",
                side_effect=ValueError("bad projection"),
            ):
                await self._fail(hass, coordinator)

        for entity_id in (_STATUS_ENTITY, _TOTAL_ENTITY):
            state = hass.states.get(entity_id)
            assert state is not None
            assert state.state == STATE_UNAVAILABLE

    async def test_accepted_refresh_clears_stale_markers(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Recovery republishes verified data unmarked (FR-012c)."""
        freezer.move_to(_STALE_NOW)
        with stub_guesty_network(
            listings=[_timed(sample_listing)],
            reservations=self._bookings(),
        ):
            _entry, coordinator = await self._setup(hass)
            await self._fail(hass, coordinator)
            await coordinator.async_refresh()
            await hass.async_block_till_done()

        assert coordinator.last_update_success
        state = hass.states.get(_STATUS_ENTITY)
        assert state is not None
        assert state.attributes["stale"] is False
        assert state.attributes["last_verified_at"] is None
        assert [
            item["stale"] for item in state.attributes["upcoming_reservations"]
        ] == [False, False]
        total = hass.states.get(_TOTAL_ENTITY)
        assert total is not None
        assert total.attributes["stale"] is False

    async def test_record_level_staleness_marks_only_that_record(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A fallback-stale record is marked; the refresh is not (FR-012g)."""
        freezer.move_to(_STALE_NOW)
        with (
            stub_guesty_network(listings=[_timed(sample_listing)]),
            patch(
                "custom_components.guesty.GuestyApiClient.get_reservations",
                new_callable=AsyncMock,
                return_value=make_fetch_result(
                    self._bookings(),
                    stale_ids=("res-future",),
                ),
            ),
        ):
            await self._setup(hass)

        state = hass.states.get(_STATUS_ENTITY)
        assert state is not None
        assert state.attributes["reservation_id"] == "res-current"
        assert state.attributes["stale"] is False
        assert state.attributes["last_verified_at"] is None
        assert {
            item["reservation_id"]: item["stale"]
            for item in state.attributes["upcoming_reservations"]
        } == {"res-current": False, "res-future": True}

    def test_unhealthy_coordinator_without_stale_display_is_unavailable(
        self,
    ) -> None:
        """Availability is healthy-or-stale-display, nothing else (R13)."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
            GuestyReservationSensor,
        )

        res_coordinator = MagicMock()
        res_coordinator.data = {
            "listing-001": [
                _make_reservation(
                    status="checked_in",
                    money=GuestyMoney(total_paid=10.0),
                ),
            ],
        }
        res_coordinator.last_update_success = False
        listings_coordinator = MagicMock()
        listings_coordinator.data = {"listing-001": MagicMock()}
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        sensors = [
            GuestyReservationSensor(
                coordinator=res_coordinator,
                listings_coordinator=listings_coordinator,
                listing_id="listing-001",
                entry=entry,
            ),
            GuestyFinancialSensor(
                coordinator=res_coordinator,
                listings_coordinator=listings_coordinator,
                listing_id="listing-001",
                entry=entry,
                description=RESERVATION_FINANCIAL_DESCRIPTIONS[0],
            ),
        ]

        res_coordinator.stale_display_available = False
        assert [sensor.available for sensor in sensors] == [False, False]
        res_coordinator.stale_display_available = True
        assert [sensor.available for sensor in sensors] == [True, True]

    @pytest.mark.parametrize(
        ("case", "expected"),
        [
            ("listing_missing", [False, False]),
            ("listings_data_none", [False, False]),
            ("reservations_data_none", [False, False]),
            ("money_none", [True, False]),
        ],
    )
    def test_stale_display_keeps_other_availability_checks(
        self,
        case: str,
        expected: list[bool],
    ) -> None:
        """A stale display only replaces the coordinator health check (T028).

        Every other availability condition still applies while the
        last refresh failed and the verified snapshot is displayed:
        the listing must be tracked, both coordinators must hold
        data, and a financial sensor needs its money field.
        """
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
            GuestyReservationSensor,
        )

        money = None if case == "money_none" else GuestyMoney(total_paid=10.0)
        res_coordinator = MagicMock()
        res_coordinator.data = {
            "listing-001": [_make_reservation(status="checked_in", money=money)],
        }
        res_coordinator.last_update_success = False
        res_coordinator.stale_display_available = True
        listings_coordinator = MagicMock()
        listings_coordinator.data = {"listing-001": MagicMock()}
        if case == "listing_missing":
            listings_coordinator.data = {"listing-002": MagicMock()}
        elif case == "listings_data_none":
            listings_coordinator.data = None
        elif case == "reservations_data_none":
            res_coordinator.data = None
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        sensors = [
            GuestyReservationSensor(
                coordinator=res_coordinator,
                listings_coordinator=listings_coordinator,
                listing_id="listing-001",
                entry=entry,
            ),
            GuestyFinancialSensor(
                coordinator=res_coordinator,
                listings_coordinator=listings_coordinator,
                listing_id="listing-001",
                entry=entry,
                description=RESERVATION_FINANCIAL_DESCRIPTIONS[0],
            ),
        ]

        assert [sensor.available for sensor in sensors] == expected


class TestExpiryBeforeUpcomingLimit:
    """Expired stays never crowd out a future one (T029, SC-003)."""

    @pytest.mark.parametrize(
        ("shape", "expected_state"),
        [
            ("legacy", "awaiting_checkin"),
            ("single_v3", "awaiting_checkin"),
            ("multi_v3", "awaiting_checkin"),
            ("multi_v3_date_only", "unknown"),
        ],
    )
    @pytest.mark.parametrize("expired_status", ["confirmed", "checked_in"])
    async def test_future_stay_survives_eleven_expired(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
        shape: str,
        expected_state: str,
        expired_status: str,
    ) -> None:
        """Expiry runs before the ten-item upcoming limit.

        A date-only future stay stays an uncertain ``unknown`` with
        its confirmed lifecycle, so it is listed but claims no
        occupancy (FR-004a).
        """
        freezer.move_to(_STALE_NOW)
        spans = [(-25 + 2 * index, -24 + 2 * index) for index in range(11)]
        spans.append((3, 5))
        ids = [f"res-{index:02d}" for index in range(11)] + ["res-future"]
        reservations: list[GuestyReservation] = []
        for res_id, (start, end) in zip(ids, spans, strict=True):
            status = "confirmed" if res_id == "res-future" else expired_status
            if shape == "legacy":
                reservations.append(
                    _make_reservation(
                        res_id=res_id,
                        status=status,
                        check_in=_at(start, 15),
                        check_out=_at(end, 11),
                        confirmation_code=f"CONF-{res_id}",
                    ),
                )
                continue
            segments = [
                GuestyStaySegment(
                    listing_id="listing-001",
                    check_in=None,
                    check_out=None,
                    check_in_local=_at(start, 0).date().isoformat(),
                    check_out_local=_at(end, 0).date().isoformat(),
                    guests_count=2,
                ),
            ]
            if shape.startswith("multi_v3"):
                segments.append(
                    GuestyStaySegment(
                        listing_id="listing-002",
                        check_in=None,
                        check_out=None,
                        check_in_local=_at(end, 0).date().isoformat(),
                        check_out_local=_at(end + 1, 0).date().isoformat(),
                        guests_count=2,
                        raw_position=1,
                    ),
                )
            reservations.append(
                GuestyReservation(
                    id=res_id,
                    listing_id="listing-001",
                    status=status,
                    check_in=None,
                    check_out=None,
                    confirmation_code=f"CONF-{res_id}",
                    check_in_local=segments[0].check_in_local,
                    check_out_local=segments[-1].check_out_local,
                    is_v3=True,
                    raw_stay_count=len(segments),
                    stay=tuple(segments),
                ),
            )
        path = RESERVATIONS_API_LEGACY if shape == "legacy" else RESERVATIONS_API_V3
        listing = _timed(sample_listing)
        if shape == "multi_v3_date_only":
            listing = replace(listing, check_in_time=None, check_out_time=None)
        entry = _make_entry(options={CONF_RESERVATIONS_API: path})
        entry.add_to_hass(hass)
        with stub_guesty_network(
            listings=[listing],
            reservations=reservations,
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-future"
        assert [
            item["reservation_id"] for item in attributes["upcoming_reservations"]
        ] == ["res-future"]
        state = hass.states.get(_STATUS_ENTITY)
        assert state is not None
        assert state.state == expected_state

    async def test_unverified_zone_stays_do_not_starve(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Stays past in every zone free the ten slots (016 US1, SC-001)."""
        freezer.move_to(_STALE_NOW)
        reservations = [
            _date_only_stay(f"res-{index:02d}", "2026-06-12", "2026-06-14")
            for index in range(11)
        ]
        reservations.append(_date_only_stay("res-future", "2026-06-18", "2026-06-20"))
        entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
        entry.add_to_hass(hass)
        with stub_guesty_network(
            listings=[_unverified(sample_listing)],
            reservations=reservations,
        ):
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

        coordinator = hass.data[DOMAIN][entry.entry_id]["reservations_coordinator"]
        rows = coordinator.data["listing-001"]
        assert {r.status for r in rows if r.id != "res-future"} == {"checked_out"}
        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-future"
        assert [
            item["reservation_id"] for item in attributes["upcoming_reservations"]
        ] == ["res-future"]


def _unverified(listing: GuestyListing) -> GuestyListing:
    """Drop a listing's timezone and default stay times.

    Args:
        listing: The listing to adjust.

    Returns:
        The listing without a verified zone, so stays stay date-only.
    """
    return replace(
        listing,
        timezone="UTC",
        timezone_explicit=False,
        check_in_time=None,
        check_out_time=None,
    )


def _date_only_stay(
    res_id: str,
    check_in_local: str,
    check_out_local: str,
    *,
    status: str = "confirmed",
    listing_id: str = "listing-001",
) -> GuestyReservation:
    """Build a single-segment v3 stay carrying local dates only.

    Args:
        res_id: Reservation identifier.
        check_in_local: Listing-local check-in date.
        check_out_local: Listing-local check-out date.
        status: Mapped reservation status.
        listing_id: Listing the stay belongs to.

    Returns:
        The reservation.
    """
    segment = GuestyStaySegment(
        listing_id=listing_id,
        check_in=None,
        check_out=None,
        check_in_local=check_in_local,
        check_out_local=check_out_local,
        guests_count=2,
    )
    return GuestyReservation(
        id=res_id,
        listing_id=listing_id,
        status=status,
        check_in=None,
        check_out=None,
        confirmation_code=f"CONF-{res_id}",
        check_in_local=check_in_local,
        check_out_local=check_out_local,
        is_v3=True,
        raw_stay_count=1,
        stay=(segment,),
    )


async def _setup_v3(
    hass: HomeAssistant,
    listings: list[GuestyListing],
    reservations: list[GuestyReservation],
) -> None:
    """Load a v3 entry over canned listings and reservations.

    Args:
        hass: Home Assistant instance.
        listings: Listings the network stub returns.
        reservations: Reservations the network stub returns.
    """
    entry = _make_entry(options={CONF_RESERVATIONS_API: RESERVATIONS_API_V3})
    entry.add_to_hass(hass)
    with stub_guesty_network(listings=listings, reservations=reservations):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


def _status_of(hass: HomeAssistant, entity_id: str = _STATUS_ENTITY) -> str:
    """Read a reservation status sensor's state.

    Args:
        hass: Home Assistant instance.
        entity_id: The reservation status entity.

    Returns:
        The state string.
    """
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


def _upcoming_ids(attributes: Mapping[str, Any]) -> list[str]:
    """List the reservation IDs of the upcoming attribute.

    Args:
        attributes: The reservation status sensor's attributes.

    Returns:
        The listed reservation IDs, in order.
    """
    return [item["reservation_id"] for item in attributes["upcoming_reservations"]]


class TestPastReservationCutoff:
    """Indeterminate stays are neither upcoming nor preferred (016)."""

    async def test_issue_example(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Only the stay ahead in every zone is upcoming (US2-S1)."""
        freezer.move_to(_STALE_NOW)
        await _setup_v3(
            hass,
            [_unverified(sample_listing)],
            [
                _date_only_stay("res-0614", "2026-06-12", "2026-06-14"),
                _date_only_stay("res-0615", "2026-06-13", "2026-06-15"),
                _date_only_stay("res-0620", "2026-06-18", "2026-06-20"),
            ],
        )

        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-0620"
        assert _status_of(hass) == "unknown"
        assert _upcoming_ids(attributes) == ["res-0620"]

    async def test_indeterminate_only_is_selected(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A lone indeterminate stay is shown but not upcoming (US2-S3)."""
        freezer.move_to(_STALE_NOW)
        await _setup_v3(
            hass,
            [_unverified(sample_listing)],
            [_date_only_stay("res-0615", "2026-06-13", "2026-06-15")],
        )

        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-0615"
        assert attributes["reservation_status"] == "confirmed"
        assert _status_of(hass) == "unknown"
        assert _upcoming_ids(attributes) == []

    async def test_indeterminate_beats_history(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """An indeterminate stay outranks history only (US2-S4)."""
        freezer.move_to(_STALE_NOW)
        await _setup_v3(
            hass,
            [_unverified(sample_listing)],
            [
                _date_only_stay("res-ended", "2026-06-10", "2026-06-12"),
                _date_only_stay(
                    "res-canceled",
                    "2026-06-17",
                    "2026-06-19",
                    status="canceled",
                ),
                _date_only_stay("res-0615", "2026-06-13", "2026-06-15"),
            ],
        )

        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-0615"
        assert _upcoming_ids(attributes) == []

    async def test_candidate_beats_indeterminate_checked_in(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A pending booking outranks an indeterminate check-in (FR-007)."""
        freezer.move_to(_STALE_NOW)
        await _setup_v3(
            hass,
            [_unverified(sample_listing)],
            [
                _date_only_stay(
                    "res-in",
                    "2026-06-13",
                    "2026-06-15",
                    status="checked_in",
                ),
                _date_only_stay("res-next", "2026-06-18", "2026-06-20"),
            ],
        )

        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-next"
        assert _upcoming_ids(attributes) == ["res-next"]

    async def test_early_utc_keeps_pending_stay(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Early in the UTC day today's checkout stays upcoming (US2-S2)."""
        freezer.move_to(_STALE_NOW.replace(hour=2))
        await _setup_v3(
            hass,
            [_unverified(sample_listing)],
            [_date_only_stay("res-0615", "2026-06-13", "2026-06-15")],
        )

        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-0615"
        assert _upcoming_ids(attributes) == ["res-0615"]

    async def test_eleven_indeterminate_do_not_starve(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """Indeterminate stays never use up the ten slots (FR-009)."""
        freezer.move_to(_STALE_NOW)
        reservations = [
            _date_only_stay(f"res-{index:02d}", "2026-06-13", "2026-06-15")
            for index in range(11)
        ]
        reservations.append(_date_only_stay("res-next", "2026-06-18", "2026-06-20"))
        await _setup_v3(hass, [_unverified(sample_listing)], reservations)

        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-next"
        assert _upcoming_ids(attributes) == ["res-next"]

    async def test_verified_and_unverified_listings(
        self,
        hass: HomeAssistant,
        sample_listing: GuestyListing,
        freezer: FrozenDateTimeFactory,
    ) -> None:
        """A verified zone keeps its checkout day upcoming (US4-S3)."""
        freezer.move_to(_STALE_NOW)
        verified = replace(
            _unverified(sample_listing),
            timezone="UTC",
            timezone_explicit=True,
        )
        unverified = replace(
            _unverified(sample_listing),
            id="listing-002",
            title="Lake House",
            nickname="lake",
        )
        await _setup_v3(
            hass,
            [verified, unverified],
            [
                _date_only_stay("res-a", "2026-06-13", "2026-06-15"),
                _date_only_stay(
                    "res-b",
                    "2026-06-13",
                    "2026-06-15",
                    listing_id="listing-002",
                ),
            ],
        )

        attributes = _reservation_attributes(hass)
        assert attributes["reservation_id"] == "res-a"
        assert _upcoming_ids(attributes) == ["res-a"]
        lake = hass.states.get("sensor.lake_house_reservation_status")
        assert lake is not None
        assert lake.attributes["reservation_id"] == "res-b"
        assert _upcoming_ids(lake.attributes) == []

    @pytest.mark.parametrize("with_money", [True, False])
    def test_financial_sensor_follows_selection(self, with_money: bool) -> None:
        """Money sensors read the candidate, not the marked record."""
        from unittest.mock import MagicMock

        from custom_components.guesty.sensor import (
            RESERVATION_FINANCIAL_DESCRIPTIONS,
            GuestyFinancialSensor,
        )

        marked = _make_reservation(
            res_id="res-marked",
            status="unknown",
            reservation_status="checked_in",
            checkout_indeterminate=True,
            money=GuestyMoney(total_paid=999.0, balance_due=0.0, currency="EUR"),
        )
        candidate = _make_reservation(
            res_id="res-candidate",
            status="confirmed",
            check_in=_rel(3, 15),
            check_out=_rel(5, 11),
            money=(
                GuestyMoney(total_paid=100.0, balance_due=10.0, currency="USD")
                if with_money
                else None
            ),
        )
        res_coordinator = MagicMock()
        res_coordinator.data = {"listing-001": [marked, candidate]}
        res_coordinator.last_update_success = True
        listings_coordinator = MagicMock()
        listings_coordinator.data = {"listing-001": MagicMock()}
        entry = _make_entry(
            options={CONF_RESERVATIONS_API: RESERVATIONS_API_LEGACY},
        )
        sensor = GuestyFinancialSensor(
            coordinator=res_coordinator,
            listings_coordinator=listings_coordinator,
            listing_id="listing-001",
            entry=entry,
            description=RESERVATION_FINANCIAL_DESCRIPTIONS[0],
        )

        if with_money:
            assert sensor.available is True
            assert sensor.native_value == 100.0
        else:
            assert sensor.available is False
            assert sensor.native_value is None


class TestSelectionRank:
    """Selection rank and upcoming filter of the marker (016 FR-007)."""

    @staticmethod
    def _record(
        res_id: str,
        status: str,
        *,
        reservation_status: str | None = None,
        marked: bool = False,
    ) -> GuestyReservation:
        """Build a dated record for ranking.

        Args:
            res_id: Reservation identifier.
            status: Published status.
            reservation_status: Source lifecycle, if kept apart.
            marked: Whether the checkout is indeterminate.

        Returns:
            The record.
        """
        return _make_reservation(
            res_id=res_id,
            status=status,
            reservation_status=reservation_status,
            checkout_indeterminate=marked,
        )

    @pytest.mark.parametrize(
        ("other", "winner"),
        [
            (("checked_in", None), "other"),
            (("confirmed", None), "other"),
            (("unknown", "confirmed"), "other"),
            (("checked_out", None), "marked"),
            (("canceled", None), "marked"),
            (("inquiry", None), "marked"),
        ],
    )
    @pytest.mark.parametrize("source", ["confirmed", "checked_in"])
    def test_marked_rank(
        self,
        other: tuple[str, str | None],
        winner: str,
        source: str,
    ) -> None:
        """A marked record ranks after every candidate, before history."""
        marked = self._record(
            "marked",
            "unknown",
            reservation_status=source,
            marked=True,
        )
        rival = self._record("other", other[0], reservation_status=other[1])

        for order in ([marked, rival], [rival, marked]):
            selected = _select_reservation(order)
            assert selected is not None
            assert selected.id == winner

    def test_ties_keep_published_order(self) -> None:
        """Equally ranked marked records keep the published order."""
        first = self._record(
            "first", "unknown", reservation_status="checked_in", marked=True
        )
        second = self._record(
            "second", "unknown", reservation_status="confirmed", marked=True
        )

        for order in ([first, second], [second, first]):
            selected = _select_reservation(order)
            assert selected is not None
            assert selected.id == order[0].id

    def test_upcoming_skips_marked_before_limit(self) -> None:
        """Marked records are filtered before the ten-item limit (FR-009)."""
        marked = [
            self._record(
                f"m{index:02d}", "unknown", reservation_status="confirmed", marked=True
            )
            for index in range(11)
        ]
        pending = self._record("pending", "confirmed")

        upcoming = _build_upcoming([*marked, pending])

        assert [item["reservation_id"] for item in upcoming] == ["pending"]
