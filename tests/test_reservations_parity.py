# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Legacy and v3 differential tests for one shared account (T090).

One synthetic account is expressed twice, once in each reservation
generation's payload shape, and published through the real sources
so that the comparison exercises the parsers rather than a mock.
Every entity id, state and attribute key set must match, except for
the three deprecated financial sensors, which are named here
explicitly rather than tolerated by a loose comparison (SC-002,
NFR-003, NFR-004, FR-049).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.guesty.api.const import (
    BASE_URL,
    GUESTS_CRUD_PATH,
    RESERVATIONS_API_LEGACY,
    RESERVATIONS_API_V3,
    RESERVATIONS_ENDPOINT,
    RESERVATIONS_V3_SEARCH_ENDPOINT,
    TOKEN_URL,
)
from custom_components.guesty.api.models import (
    GuestyReservation,
    GuestyStaySegment,
)
from custom_components.guesty.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_RESERVATIONS_API,
    DOMAIN,
)
from custom_components.guesty.identity import (
    CONTINUITY_VERIFIED,
    CandidateHint,
    IdentityBaseline,
    ReservationIdentityGuard,
)
from tests.conftest import (
    FAKE_CLIENT_ID,
    FAKE_CLIENT_SECRET,
    make_fetch_result,
    make_guest_dict,
    make_reservation_dict,
    make_token_response,
    make_v3_reservation,
    make_v3_search_page,
    make_v3_segment,
)

_LISTING_ID = "listing-001"
_GUEST_ID = "guest-001"

# The one declared loss of the v3 migration (FR-043 to FR-049).
FINANCIAL_ENTITY_IDS = (
    "sensor.beach_house_reservation_total",
    "sensor.beach_house_reservation_balance",
    "sensor.beach_house_reservation_currency",
)


def _moment(days: int, hour: int) -> datetime:
    """Build an in-window instant relative to now.

    Args:
        days: Day offset from today.
        hour: Hour of day, UTC.

    Returns:
        The offset instant, in UTC.
    """
    return (datetime.now(UTC) + timedelta(days=days)).replace(
        hour=hour,
        minute=0,
        second=0,
        microsecond=0,
    )


@dataclass(frozen=True)
class _Booking:
    """One booking of the shared fixture account.

    Attributes:
        id: Guesty reservation identifier.
        status: Reservation status, in legacy spelling.
        code: Confirmation code.
        check_in: Arrival instant.
        check_out: Departure instant.
    """

    id: str
    status: str
    code: str
    check_in: datetime
    check_out: datetime


_BOOKINGS: tuple[_Booking, ...] = (
    _Booking(
        id="res-001",
        status="checked_in",
        code="CONF-AAA",
        check_in=_moment(-1, 15),
        check_out=_moment(2, 11),
    ),
    _Booking(
        id="res-002",
        status="confirmed",
        code="CONF-BBB",
        check_in=_moment(4, 15),
        check_out=_moment(7, 11),
    ),
)


def _legacy_results(
    bookings: tuple[_Booking, ...] = _BOOKINGS,
) -> list[dict[str, Any]]:
    """Express the shared account in the legacy payload shape.

    Args:
        bookings: The bookings of the account.

    Returns:
        The ``results`` entries of a legacy reservations page.
    """
    return [
        make_reservation_dict(
            _id=booking.id,
            listingId=_LISTING_ID,
            status=booking.status,
            checkIn=booking.check_in.isoformat(),
            checkOut=booking.check_out.isoformat(),
            checkInDateLocalized=booking.check_in.date().isoformat(),
            checkOutDateLocalized=booking.check_out.date().isoformat(),
            confirmationCode=booking.code,
            guest=make_guest_dict(_id=_GUEST_ID),
        )
        for booking in bookings
    ]


def _v3_results(
    bookings: tuple[_Booking, ...] = _BOOKINGS,
) -> list[dict[str, Any]]:
    """Express the same account in the v3 payload shape.

    Args:
        bookings: The bookings of the account.

    Returns:
        The ``results`` entries of a v3 search page.
    """
    return [
        make_v3_reservation(
            booking.id,
            status=booking.status,
            guest_id=_GUEST_ID,
            confirmationCode=booking.code,
            segments=[
                make_v3_segment(
                    listingId=_LISTING_ID,
                    checkIn=booking.check_in.isoformat(),
                    checkOut=booking.check_out.isoformat(),
                    checkInDateLocalized=(booking.check_in.date().isoformat()),
                    checkOutDateLocalized=(booking.check_out.date().isoformat()),
                ),
            ],
        )
        for booking in bookings
    ]


def _snapshot(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    """Capture every published entity of one config entry.

    Args:
        hass: Home Assistant instance.
        entry: The loaded config entry.

    Returns:
        State and attribute mapping by entity id.
    """
    registry = er.async_get(hass)
    captured: dict[str, Any] = {}
    for registered in er.async_entries_for_config_entry(
        registry,
        entry.entry_id,
    ):
        state = hass.states.get(registered.entity_id)
        captured[registered.entity_id] = {
            "unique_id": registered.unique_id,
            "state": state.state if state else None,
            "attributes": dict(state.attributes) if state else {},
        }
    return captured


async def _publish_on(
    hass: HomeAssistant,
    path: str,
    listing: Any,
    bookings: tuple[_Booking, ...] = _BOOKINGS,
) -> dict[str, Any]:
    """Load the shared account on one path and snapshot it.

    The entry is removed afterwards so that the other path starts
    from an empty entity registry and cannot inherit an entity id.

    Args:
        hass: Home Assistant instance.
        path: The reservation path to publish through.
        listing: The listing the listings coordinator reports.
        bookings: The bookings of the account.

    Returns:
        The snapshot of every entity the path published.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Guesty (test)",
        data={
            CONF_CLIENT_ID: FAKE_CLIENT_ID,
            CONF_CLIENT_SECRET: FAKE_CLIENT_SECRET,
        },
        options={CONF_RESERVATIONS_API: path},
        unique_id=FAKE_CLIENT_ID,
    )
    entry.add_to_hass(hass)
    legacy_page = {
        "results": _legacy_results(bookings),
        "count": len(bookings),
        "limit": 100,
        "skip": 0,
    }
    timing_listing = replace(
        listing,
        timezone="UTC",
        timezone_explicit=True,
        check_in_time="15:00",
        check_out_time="11:00",
    )
    with (
        respx.mock(assert_all_called=False) as router,
        patch(
            "custom_components.guesty.GuestyApiClient.test_connection",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "custom_components.guesty.GuestyApiClient.get_account_id",
            new_callable=AsyncMock,
            return_value="account-001",
        ),
        patch(
            "custom_components.guesty.GuestyApiClient.get_listings",
            new_callable=AsyncMock,
            return_value=[timing_listing],
        ),
        patch(
            "custom_components.guesty.GuestyCustomFieldsClient.get_definitions",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "custom_components.guesty.identity.LegacyReservationSource",
        ) as bootstrap_source,
    ):
        bootstrap_source.return_value.fetch = AsyncMock(
            return_value=make_fetch_result([]),
        )
        router.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json=make_token_response()),
        )
        router.get(f"{BASE_URL}{RESERVATIONS_ENDPOINT}").mock(
            return_value=httpx.Response(200, json=legacy_page),
        )
        router.get(f"{BASE_URL}{RESERVATIONS_V3_SEARCH_ENDPOINT}").mock(
            return_value=httpx.Response(
                200,
                json=make_v3_search_page(_v3_results(bookings)),
            ),
        )
        router.get(
            f"{BASE_URL}{GUESTS_CRUD_PATH.format(guest_id=_GUEST_ID)}",
        ).mock(
            return_value=httpx.Response(
                200,
                json=make_guest_dict(_id=_GUEST_ID),
            ),
        )
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        captured = _snapshot(hass, entry)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    return captured


class TestLegacyV3Parity:
    """One account, two generations, one published result."""

    async def test_entity_ids_differ_only_by_the_financial_three(
        self,
        hass: HomeAssistant,
        sample_listing: Any,
    ) -> None:
        """Nothing else is added, renamed or lost (NFR-003)."""
        on_legacy = await _publish_on(
            hass,
            RESERVATIONS_API_LEGACY,
            sample_listing,
        )
        on_v3 = await _publish_on(hass, RESERVATIONS_API_V3, sample_listing)

        assert set(on_legacy) - set(on_v3) == set(FINANCIAL_ENTITY_IDS)
        assert set(on_v3) - set(on_legacy) == set()

    async def test_states_and_attribute_keys_match(
        self,
        hass: HomeAssistant,
        sample_listing: Any,
    ) -> None:
        """Every surviving entity reads the same (SC-002)."""
        on_legacy = await _publish_on(
            hass,
            RESERVATIONS_API_LEGACY,
            sample_listing,
        )
        on_v3 = await _publish_on(hass, RESERVATIONS_API_V3, sample_listing)

        for entity_id, v3_entity in on_v3.items():
            legacy_entity = on_legacy[entity_id]
            assert v3_entity["unique_id"] == legacy_entity["unique_id"]
            assert v3_entity["state"] == legacy_entity["state"], entity_id
            assert set(v3_entity["attributes"]) == set(
                legacy_entity["attributes"],
            ), entity_id

    async def test_reservation_attributes_match_in_value(
        self,
        hass: HomeAssistant,
        sample_listing: Any,
    ) -> None:
        """The reservation sensor publishes the same booking."""
        on_legacy = await _publish_on(
            hass,
            RESERVATIONS_API_LEGACY,
            sample_listing,
        )
        on_v3 = await _publish_on(hass, RESERVATIONS_API_V3, sample_listing)

        entity_id = "sensor.beach_house_reservation_status"
        legacy_attrs = on_legacy[entity_id]["attributes"]
        v3_attrs = on_v3[entity_id]["attributes"]
        for key in (
            "reservation_id",
            "check_in",
            "check_out",
            "check_in_local",
            "check_out_local",
            "confirmation_code",
            "guest_name",
            "guest_phone",
            "guest_email",
            "guests_count",
            "source",
            "listing_id",
            "upcoming_reservations",
        ):
            assert v3_attrs[key] == legacy_attrs[key], key

    async def test_unknown_v3_timing_does_not_change_write_identity(
        self,
        hass: HomeAssistant,
    ) -> None:
        """A missing interval cannot remap or unconfirm the verified target.

        Updated for feature 013 (research R18): every load revalidates
        the conflict-only evidence, so writes are refused until an
        accepted refresh stores the evidence and the baseline (steps 1
        and 2). One accepted refresh with known timing completes
        before ``refusal_before`` is taken, so the comparison measures
        only the effect of the unknown-timing refresh.
        """
        guard = ReservationIdentityGuard(hass, "entry-parity-identity")
        await guard.async_load()
        await guard.async_store(
            IdentityBaseline(
                path=RESERVATIONS_API_V3,
                continuity=CONTINUITY_VERIFIED,
                bootstrap_attempted=True,
                codes={"CONF-IDENTITY": "res-identity"},
                candidates={
                    "res-identity": CandidateHint(
                        timing_status="known",
                        check_in="2026-01-02T16:00:00+00:00",
                        check_out="2026-01-04T11:00:00+00:00",
                        observed_at="2026-01-01T00:00:00+00:00",
                    ),
                },
            ),
        )
        known = GuestyReservation(
            id="res-identity",
            listing_id=_LISTING_ID,
            status="confirmed",
            check_in=datetime(2026, 1, 2, 16, tzinfo=UTC),
            check_out=datetime(2026, 1, 4, 11, tzinfo=UTC),
            confirmation_code="CONF-IDENTITY",
        )
        assert await guard.async_record_refresh(
            path=RESERVATIONS_API_V3,
            reservations=[known],
            published={},
            comparison=guard.compare([known], RESERVATIONS_API_V3),
            updated=datetime.now(UTC).isoformat(),
            observed_ids={"res-identity"},
        )
        refusal_before = guard.write_refusal("res-identity")
        assert refusal_before is None
        unknown = GuestyReservation(
            id="res-identity",
            listing_id=_LISTING_ID,
            status="confirmed",
            check_in=None,
            check_out=None,
            confirmation_code="CONF-IDENTITY",
            is_v3=True,
            raw_stay_count=1,
            stay=(
                GuestyStaySegment(
                    listing_id=_LISTING_ID,
                    check_in=None,
                    check_out=None,
                    check_in_local="2026-01-02",
                    check_out_local="2026-01-04",
                    raw_position=0,
                ),
            ),
        )
        comparison = guard.compare([unknown], RESERVATIONS_API_V3)
        assert not comparison.is_ambiguous
        assert comparison.matched == 1

        await guard.async_record_refresh(
            path=RESERVATIONS_API_V3,
            reservations=[unknown],
            published={},
            comparison=comparison,
            updated=datetime.now(UTC).isoformat(),
            observed_ids={"res-identity"},
        )

        assert guard.baseline is not None
        assert guard.baseline.codes == {"CONF-IDENTITY": "res-identity"}
        assert guard.baseline.candidates["res-identity"].timing_status == "unknown"
        assert guard.baseline.candidates["res-identity"].check_in is None
        assert guard.write_refusal("res-identity") == refusal_before

    async def test_the_financial_three_exist_only_on_legacy(
        self,
        hass: HomeAssistant,
        sample_listing: Any,
    ) -> None:
        """Their ids are still compared, and named here (FR-049)."""
        on_legacy = await _publish_on(
            hass,
            RESERVATIONS_API_LEGACY,
            sample_listing,
        )
        on_v3 = await _publish_on(hass, RESERVATIONS_API_V3, sample_listing)

        for entity_id in FINANCIAL_ENTITY_IDS:
            assert entity_id in on_legacy
            assert entity_id not in on_v3

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            pytest.param((-5, 15), (-2, 11), id="expired"),
            pytest.param((-3, 15), (0, 11), id="checkout_day_after_time"),
        ],
    )
    async def test_ended_stay_is_history_on_both_paths(
        self,
        hass: HomeAssistant,
        sample_listing: Any,
        freezer: FrozenDateTimeFactory,
        start: tuple[int, int],
        end: tuple[int, int],
    ) -> None:
        """Both paths expire a past confirmed stay alike (FR-004, SC-002)."""
        freezer.move_to(datetime(2026, 6, 15, 12, tzinfo=UTC))
        bookings = (
            _Booking(
                id="res-ended",
                status="confirmed",
                code="CONF-ENDED",
                check_in=_moment(*start),
                check_out=_moment(*end),
            ),
        )
        on_legacy = await _publish_on(
            hass,
            RESERVATIONS_API_LEGACY,
            sample_listing,
            bookings,
        )
        on_v3 = await _publish_on(
            hass,
            RESERVATIONS_API_V3,
            sample_listing,
            bookings,
        )

        entity_id = "sensor.beach_house_reservation_status"
        assert on_legacy[entity_id]["state"] == "checked_out"
        assert on_v3[entity_id]["state"] == on_legacy[entity_id]["state"]
        legacy_attrs = on_legacy[entity_id]["attributes"]
        v3_attrs = on_v3[entity_id]["attributes"]
        for key in (
            "reservation_id",
            "check_in",
            "check_out",
            "check_in_local",
            "check_out_local",
            "timing_status",
            "reservation_status",
            "upcoming_reservations",
        ):
            assert v3_attrs[key] == legacy_attrs[key], key
        assert legacy_attrs["upcoming_reservations"] == []
