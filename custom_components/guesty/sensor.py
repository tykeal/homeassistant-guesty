# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Sensor platform for Guesty listings and reservations."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from custom_components.guesty.api.models import (
    GuestyListing,
    GuestyMoney,
    GuestyReservation,
)
from custom_components.guesty.const import DOMAIN, RESERVATIONS_API_V3
from custom_components.guesty.entity import GuestyEntity

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from custom_components.guesty.coordinator import (
        ListingsCoordinator,
        ReservationsCoordinator,
    )

_LOGGER = logging.getLogger(__name__)

# Priority order for reservation status selection (FR-006)
_STATUS_PRIORITY: dict[str, int] = {
    "checked_in": 0,
    "confirmed": 1,
    "checked_out": 2,
    "canceled": 3,
}


@dataclass(frozen=True, kw_only=True)
class GuestyListingSensorEntityDescription(SensorEntityDescription):
    """Describe a Guesty listing sensor with a value function.

    Attributes:
        value_fn: Callable extracting the sensor value from a listing.
    """

    value_fn: Callable[[GuestyListing], StateType]


LISTING_SENSOR_DESCRIPTIONS: tuple[GuestyListingSensorEntityDescription, ...] = (
    GuestyListingSensorEntityDescription(
        key="status",
        translation_key="listing_status",
        device_class=SensorDeviceClass.ENUM,
        options=["active", "inactive", "archived"],
        entity_category=None,
        value_fn=lambda listing: listing.status,
    ),
    GuestyListingSensorEntityDescription(
        key="name",
        translation_key="listing_name",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.title,
    ),
    GuestyListingSensorEntityDescription(
        key="nickname",
        translation_key="listing_nickname",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.nickname,
    ),
    GuestyListingSensorEntityDescription(
        key="address",
        translation_key="listing_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: (
            listing.address.formatted() if listing.address else None
        ),
    ),
    GuestyListingSensorEntityDescription(
        key="property_type",
        translation_key="listing_property_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.property_type,
    ),
    GuestyListingSensorEntityDescription(
        key="room_type",
        translation_key="listing_room_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.room_type,
    ),
    GuestyListingSensorEntityDescription(
        key="listing_type",
        translation_key="listing_listing_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.listing_type,
    ),
    GuestyListingSensorEntityDescription(
        key="bedrooms",
        translation_key="listing_bedrooms",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.bedrooms,
    ),
    GuestyListingSensorEntityDescription(
        key="bathrooms",
        translation_key="listing_bathrooms",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.bathrooms,
    ),
    GuestyListingSensorEntityDescription(
        key="accommodates",
        translation_key="listing_accommodates",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.accommodates,
    ),
    GuestyListingSensorEntityDescription(
        key="timezone",
        translation_key="listing_timezone",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.timezone,
    ),
    GuestyListingSensorEntityDescription(
        key="check_in_time",
        translation_key="listing_check_in_time",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.check_in_time,
    ),
    GuestyListingSensorEntityDescription(
        key="check_out_time",
        translation_key="listing_check_out_time",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: listing.check_out_time,
    ),
    GuestyListingSensorEntityDescription(
        key="tags",
        translation_key="listing_tags",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda listing: ", ".join(listing.tags),
    ),
)


@dataclass(frozen=True, kw_only=True)
class GuestyFinancialSensorEntityDescription(SensorEntityDescription):
    """Describe a financial sensor with a value extraction function.

    Attributes:
        value_fn: Callable extracting the value from GuestyMoney.
    """

    value_fn: Callable[[GuestyMoney], StateType]


RESERVATION_FINANCIAL_DESCRIPTIONS: tuple[
    GuestyFinancialSensorEntityDescription, ...
] = (
    GuestyFinancialSensorEntityDescription(
        key="reservation_total",
        translation_key="reservation_total",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda money: money.total_paid,
    ),
    GuestyFinancialSensorEntityDescription(
        key="reservation_balance",
        translation_key="reservation_balance",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda money: money.balance_due,
    ),
    GuestyFinancialSensorEntityDescription(
        key="reservation_currency",
        translation_key="reservation_currency",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda money: money.currency,
    ),
)


def create_custom_field_description(
    field_id: str,
    display_name: str | None = None,
    seen_slugs: dict[str, int] | None = None,
) -> GuestyListingSensorEntityDescription:
    """Create a sensor description for a Guesty custom field.

    Uses ``field_id`` for the stable entity key/unique_id and
    ``display_name`` only for the human-facing sensor name.

    Args:
        field_id: The custom field ID used for value lookup and
            as stable entity key.
        display_name: Human-readable name for display. Falls back
            to field_id when None or empty.
        seen_slugs: Tracks slug usage to disambiguate collisions.

    Returns:
        A description whose key is ``custom_{slugified_field_id}``
        and whose ``value_fn`` extracts the specific field.
    """
    name = display_name or field_id
    slug = slugify(field_id)
    if seen_slugs is not None:
        count = seen_slugs.get(slug, 0)
        seen_slugs[slug] = count + 1
        if count > 0:
            slug = f"{slug}_{count}"

    def _value_fn(listing: GuestyListing) -> StateType:
        """Extract the custom field value from the listing."""
        return listing.custom_fields.get(field_id)

    return GuestyListingSensorEntityDescription(
        key=f"custom_{slug}",
        translation_key="listing_custom_field",
        name=name,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_value_fn,
    )


class GuestyListingSensor(GuestyEntity, SensorEntity):
    """Sensor entity for a Guesty listing attribute.

    Uses the description's ``value_fn`` to extract the native
    value from the listing in the coordinator's data dict.

    Attributes:
        entity_description: The sensor entity description.
    """

    entity_description: GuestyListingSensorEntityDescription

    def __init__(
        self,
        coordinator: ListingsCoordinator,
        listing_id: str,
        entry: ConfigEntry,
        description: GuestyListingSensorEntityDescription,
    ) -> None:
        """Initialize the listing sensor.

        Args:
            coordinator: The listings coordinator.
            listing_id: The Guesty listing ID.
            entry: The config entry.
            description: The sensor entity description.
        """
        super().__init__(coordinator, listing_id, entry)
        self.entity_description = description
        self._attr_unique_id = f"{entry.unique_id}_{listing_id}_{description.key}"

    @property
    def native_value(self) -> StateType:
        """Return the sensor value from the listing.

        Returns:
            The sensor state value, or None if listing unavailable.
        """
        listing = self._listing
        if listing is None:
            return None
        return self.entity_description.value_fn(listing)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes including the listing ID.

        Returns:
            Dictionary with listing_id attribute.
        """
        return {"listing_id": self._listing_id}

    @property
    def available(self) -> bool:
        """Return True only when the listing is present and not disappeared.

        Combines the parent coordinator health check with listing-level
        presence: the entity is unavailable if the coordinator itself is
        unhealthy, the listing ID is absent from coordinator data, or the
        listing ID is in the coordinator's disappeared set.

        Returns:
            True when the listing is available, False otherwise.
        """
        if not super().available:
            return False
        if self.coordinator.data is None:
            return False
        if self._listing_id in self.coordinator.disappeared_listing_ids:
            return False
        return self._listing_id in self.coordinator.data


def _select_reservation(
    reservations: list[GuestyReservation],
) -> GuestyReservation | None:
    """Select the highest-priority reservation per FR-006.

    Priority: checked_in > confirmed > checked_out > canceled.
    Unknown statuses are treated as lowest priority but still
    returned when they are the only reservation. A stay whose
    checkout may already have passed in an unverified timezone ranks
    after every confirmed or checked-in candidate and before history
    (016 FR-007). Equally ranked records keep the published order.

    Args:
        reservations: Sorted list of reservations for a listing.

    Returns:
        The highest-priority reservation, or None if empty.
    """
    if not reservations:
        return None

    best: GuestyReservation | None = None
    best_rank = (len(_STATUS_PRIORITY) + 1, 0)

    for reservation in reservations:
        if reservation.checkout_indeterminate:
            rank = (_STATUS_PRIORITY["confirmed"], 1)
        else:
            priority_status = reservation.reservation_status or reservation.status
            rank = (
                _STATUS_PRIORITY.get(priority_status, len(_STATUS_PRIORITY)),
                0,
            )
        if rank < best_rank:
            best = reservation
            best_rank = rank

    return best


def _derive_state(reservation: GuestyReservation | None) -> str:
    """Derive sensor state string from the selected reservation.

    Maps ``confirmed`` status to ``awaiting_checkin`` per FR-006.
    Unknown statuses are passed through as-is per FR-025, with
    an informational log for observability.

    Args:
        reservation: The selected reservation, or None.

    Returns:
        The sensor state string.
    """
    if reservation is None:
        return "no_reservation"
    if reservation.status == "confirmed":
        return "awaiting_checkin"
    if reservation.status not in _STATUS_PRIORITY:
        _LOGGER.info(
            "Unrecognized reservation status '%s' for %s",
            reservation.status,
            reservation.id,
        )
    return reservation.status


def _build_attributes(
    reservation: GuestyReservation | None,
    all_reservations: list[GuestyReservation],
    listing_id: str,
    cf_field_lookup: Callable[[str], str] | None = None,
    *,
    stale: bool = False,
    last_verified_at: datetime | None = None,
    stale_ids: Collection[str] = frozenset(),
) -> dict[str, Any]:
    """Build extra_state_attributes for the reservation sensor.

    ``stale`` is true while the whole display is the last verified
    snapshot of a failed refresh, or when the selected record itself
    could only be served stale; ``last_verified_at`` is set only in
    the first case (FR-012, FR-012g).

    Args:
        reservation: The selected reservation, or None.
        all_reservations: All reservations for upcoming list.
        listing_id: The Guesty listing ID.
        cf_field_lookup: Optional callable that maps a fieldId to
            a human-readable display name.
        stale: Whether the display is a stale snapshot.
        last_verified_at: When that snapshot was accepted.
        stale_ids: Records served stale by the last accepted refresh.

    Returns:
        Dictionary of extra state attributes.
    """
    verified_at = last_verified_at.isoformat() if last_verified_at else None
    if reservation is None:
        return {
            "reservation_id": None,
            "check_in": None,
            "check_out": None,
            "check_in_local": None,
            "check_out_local": None,
            "timing_status": "unknown",
            "reservation_status": None,
            "planned_arrival": None,
            "planned_departure": None,
            "guest_name": None,
            "guest_phone": None,
            "guest_email": None,
            "confirmation_code": None,
            "guests_count": None,
            "nights_count": None,
            "source": None,
            "listing_id": listing_id,
            "upcoming_reservations": [],
            "custom_fields": {},
            "stale": stale,
            "last_verified_at": verified_at,
        }

    guest = reservation.guest
    upcoming = _build_upcoming(all_reservations, stale=stale, stale_ids=stale_ids)

    return {
        "reservation_id": reservation.id,
        "check_in": (
            reservation.check_in.isoformat()
            if reservation.check_in is not None
            else None
        ),
        "check_out": (
            reservation.check_out.isoformat()
            if reservation.check_out is not None
            else None
        ),
        "check_in_local": reservation.check_in_local,
        "check_out_local": reservation.check_out_local,
        "timing_status": reservation.timing_status,
        "reservation_status": reservation.reservation_status,
        "planned_arrival": reservation.planned_arrival,
        "planned_departure": reservation.planned_departure,
        "guest_name": guest.full_name if guest else None,
        "guest_phone": guest.phone if guest else None,
        "guest_email": guest.email if guest else None,
        "confirmation_code": reservation.confirmation_code,
        "guests_count": reservation.guests_count,
        "nights_count": reservation.nights_count,
        "source": reservation.source,
        "listing_id": listing_id,
        "upcoming_reservations": upcoming,
        "custom_fields": _resolve_custom_fields(
            dict(reservation.custom_fields),
            cf_field_lookup,
        ),
        "stale": stale or reservation.id in stale_ids,
        "last_verified_at": verified_at,
    }


def _resolve_custom_fields(
    raw_cf: dict[str, str],
    cf_field_lookup: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Resolve custom field IDs to human-readable names.

    When multiple fieldIds resolve to the same display name,
    subsequent duplicates fall back to fieldId. If that also
    collides, a numeric suffix is appended.

    Args:
        raw_cf: Dict mapping fieldId to value.
        cf_field_lookup: Optional callable mapping fieldId to name.

    Returns:
        Dict with resolved names as keys if lookup available.
    """
    if not cf_field_lookup or not raw_cf:
        return raw_cf
    resolved: dict[str, str] = {}
    used_keys: set[str] = set()
    for field_id, value in raw_cf.items():
        key = cf_field_lookup(field_id)
        if key in used_keys:
            key = field_id
        base_key = key
        suffix = 1
        while key in used_keys:
            key = f"{base_key}_{suffix}"
            suffix += 1
        used_keys.add(key)
        resolved[key] = value
    return resolved


def _build_upcoming(
    reservations: list[GuestyReservation],
    *,
    stale: bool = False,
    stale_ids: Collection[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Build upcoming reservations list, limited to 10 (FR-009).

    Includes all reservations with ``confirmed`` or ``checked_in``
    status (i.e., actually upcoming or active, not past), including
    the currently selected reservation. Expired stays were already
    published as ``checked_out`` without a source lifecycle, so they
    can never use up the limit (FR-004c, SC-003). A stay whose
    checkout may already have passed in an unverified timezone is
    not upcoming either, and is skipped before the limit (016
    FR-009).

    Args:
        reservations: All reservations for this listing.
        stale: Whether the display is a stale snapshot.
        stale_ids: Records served stale by the last accepted refresh.

    Returns:
        List of upcoming reservation summary dicts.
    """
    _UPCOMING_STATUSES = {"confirmed", "checked_in"}
    upcoming: list[dict[str, Any]] = []
    for res in reservations:
        lifecycle_status = res.reservation_status or res.status
        if lifecycle_status not in _UPCOMING_STATUSES or res.checkout_indeterminate:
            continue
        upcoming.append(
            {
                "reservation_id": res.id,
                "guest_name": (res.guest.full_name if res.guest else None),
                "check_in": (
                    res.check_in.isoformat() if res.check_in is not None else None
                ),
                "check_out": (
                    res.check_out.isoformat() if res.check_out is not None else None
                ),
                "check_in_local": res.check_in_local,
                "check_out_local": res.check_out_local,
                "timing_status": res.timing_status,
                "status": res.status,
                "reservation_status": res.reservation_status,
                "stale": stale or res.id in stale_ids,
            }
        )
        if len(upcoming) >= 10:
            break
    return upcoming


def _coordinator_available(coordinator: ReservationsCoordinator) -> bool:
    """Return whether reservation entities may show coordinator data.

    A healthy coordinator qualifies, and so does a failed one that is
    displaying its re-projected verified snapshot; with nothing
    verified to show the entity is unavailable (R13).

    Args:
        coordinator: The reservations coordinator.

    Returns:
        True when the coordinator's data may be displayed.
    """
    return bool(coordinator.last_update_success or coordinator.stale_display_available)


def _stale_display(
    coordinator: ReservationsCoordinator,
) -> tuple[bool, datetime | None]:
    """Return whether the display is stale, and since when verified.

    Args:
        coordinator: The reservations coordinator.

    Returns:
        The stale flag and the snapshot's acceptance time, if stale.
    """
    if coordinator.stale_display_available is not True:
        return False, None
    return True, coordinator.last_verified_at


def _build_listing_device_info(
    listings_coordinator: ListingsCoordinator,
    listing_id: str,
) -> DeviceInfo | None:
    """Build DeviceInfo linking to the listing device.

    Shared by reservation and financial sensors to keep
    device attachment logic in a single place.

    Args:
        listings_coordinator: The listings coordinator.
        listing_id: The Guesty listing ID.

    Returns:
        DeviceInfo with listing identifiers, or None.
    """
    if listings_coordinator.data is None:
        return None
    listing = listings_coordinator.data.get(listing_id)
    if listing is None:
        return None
    return DeviceInfo(
        identifiers={(DOMAIN, listing.id)},
        name=listing.title,
        manufacturer="Guesty",
        model=listing.property_type or "Listing",
    )


class GuestyReservationSensor(
    CoordinatorEntity["ReservationsCoordinator"],
    SensorEntity,
):
    """Sensor entity for reservation status on a listing.

    Uses priority selection to determine the current occupancy
    state and exposes rich attributes for the selected reservation.

    Attributes:
        _listing_id: The Guesty listing ID.
        _listings_coordinator: Reference for device_info.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM

    _BASE_OPTIONS: ClassVar[list[str]] = [
        "no_reservation",
        "awaiting_checkin",
        "checked_in",
        "checked_out",
        "canceled",
    ]

    def __init__(
        self,
        coordinator: ReservationsCoordinator,
        listings_coordinator: ListingsCoordinator,
        listing_id: str,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the reservation status sensor.

        Args:
            coordinator: The reservations coordinator.
            listings_coordinator: The listings coordinator.
            listing_id: The Guesty listing ID.
            entry: The config entry.
        """
        super().__init__(coordinator)
        self._listing_id = listing_id
        self._listings_coordinator = listings_coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.unique_id}_{listing_id}_reservation_status"
        self._attr_translation_key = "reservation_status"

    @property
    def options(self) -> list[str]:
        """Return valid state options, including unknown statuses.

        Derives the current status directly from the selected
        reservation to avoid duplicating work performed by
        ``native_value`` and its info-level logging for unknown
        statuses.

        Returns:
            List of valid state option strings.
        """
        selected = _select_reservation(self._reservations)
        if selected is None:
            return list(self._BASE_OPTIONS)
        status = selected.status
        mapped = "awaiting_checkin" if status == "confirmed" else status
        if mapped not in self._BASE_OPTIONS:
            return [*self._BASE_OPTIONS, mapped]
        return list(self._BASE_OPTIONS)

    @property
    def native_value(self) -> StateType:
        """Return the reservation status state string.

        Returns:
            The derived reservation state.
        """
        reservations = self._reservations
        selected = _select_reservation(reservations)
        return _derive_state(selected)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return rich attributes for the selected reservation.

        Returns:
            Dictionary of reservation attributes.
        """
        reservations = self._reservations
        selected = _select_reservation(reservations)
        stale, last_verified_at = _stale_display(self.coordinator)
        return _build_attributes(
            selected,
            reservations,
            self._listing_id,
            self._cf_field_lookup,
            stale=stale,
            last_verified_at=last_verified_at,
            stale_ids=self.coordinator.stale_reservation_ids,
        )

    @property
    def _cf_field_lookup(
        self,
    ) -> Callable[[str], str] | None:
        """Return a callable that resolves fieldId to display name.

        Uses the CF definitions coordinator from the sensor's own
        config entry to resolve field IDs to human-readable names.

        Returns:
            A lookup callable, or None if unavailable.
        """
        if self.hass is None:
            return None
        domain_data = self.hass.data.get(DOMAIN, {})
        entry_data = domain_data.get(self._entry.entry_id)
        if not isinstance(entry_data, dict):
            return None
        cf_coordinator = entry_data.get("cf_coordinator")
        if not cf_coordinator or not cf_coordinator.data:
            return None

        def _lookup(
            field_id: str,
            _coord: Any = cf_coordinator,
        ) -> str:
            """Resolve fieldId to display name."""
            field_def = _coord.get_field(field_id)
            if field_def:
                return str(
                    field_def.display_name or field_def.name,
                )
            return field_id

        return _lookup

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return device info linking to the listing device.

        Returns:
            DeviceInfo with listing identifiers.
        """
        return _build_listing_device_info(
            self._listings_coordinator,
            self._listing_id,
        )

    @property
    def available(self) -> bool:
        """Return True when coordinator data is displayable and listing exists.

        Checks reservation coordinator health, or a displayed stale
        snapshot after a failed refresh (R13), and whether the
        listing is still tracked by the listings coordinator, to
        avoid false state-change events on disappeared listings.

        Returns:
            True when the sensor should be available.
        """
        if not _coordinator_available(self.coordinator):
            return False
        if self.coordinator.data is None:
            return False
        # Also check listing is still tracked
        listings_data = self._listings_coordinator.data
        if listings_data is None:
            return False
        return self._listing_id in listings_data

    @property
    def _reservations(self) -> list[GuestyReservation]:
        """Return the reservations for this listing.

        Returns:
            List of reservations, or empty list.
        """
        if self.coordinator.data is None:
            return []
        return self.coordinator.data.get(self._listing_id, [])


class GuestyFinancialSensor(
    CoordinatorEntity["ReservationsCoordinator"],
    SensorEntity,
):
    """Diagnostic sensor exposing reservation financial data.

    Uses priority selection to find the current reservation and
    extracts a single financial field via the description's
    ``value_fn``. Shows unavailable when no reservation or no
    financial data exists (FR-019).

    Attributes:
        _listing_id: The Guesty listing ID.
        _listings_coordinator: Reference for device_info.
        entity_description: The financial sensor description.
    """

    _attr_has_entity_name = True

    entity_description: GuestyFinancialSensorEntityDescription

    def __init__(
        self,
        coordinator: ReservationsCoordinator,
        listings_coordinator: ListingsCoordinator,
        listing_id: str,
        entry: ConfigEntry,
        description: GuestyFinancialSensorEntityDescription,
    ) -> None:
        """Initialize the financial sensor.

        Args:
            coordinator: The reservations coordinator.
            listings_coordinator: The listings coordinator.
            listing_id: The Guesty listing ID.
            entry: The config entry.
            description: The financial sensor description.
        """
        super().__init__(coordinator)
        self._listing_id = listing_id
        self._listings_coordinator = listings_coordinator
        self.entity_description = description
        self._attr_unique_id = f"{entry.unique_id}_{listing_id}_{description.key}"
        self._attr_translation_key = description.translation_key

    @property
    def native_value(self) -> StateType:
        """Return the financial value from the selected reservation.

        Returns:
            The financial sensor value, or None.
        """
        money = self._money
        if money is None:
            return None
        return self.entity_description.value_fn(money)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the listing ID and the value's staleness.

        Returns:
            Dictionary with listing_id, stale and last_verified_at.
        """
        stale, last_verified_at = _stale_display(self.coordinator)
        selected = _select_reservation(self._reservations)
        return {
            "listing_id": self._listing_id,
            "stale": stale
            or (
                selected is not None
                and selected.id in self.coordinator.stale_reservation_ids
            ),
            "last_verified_at": (
                last_verified_at.isoformat() if last_verified_at else None
            ),
        }

    @property
    def available(self) -> bool:
        """Return True only when the specific financial field exists.

        Checks coordinator health or a displayed stale snapshot
        (R13), data presence, listing existence, reservation
        presence, money data, and the specific field value so
        partial payloads show unavailable rather than unknown
        (FR-019).

        Returns:
            True when the financial field value is available.
        """
        if not _coordinator_available(self.coordinator):
            return False
        if self.coordinator.data is None:
            return False
        listings_data = self._listings_coordinator.data
        if listings_data is None:
            return False
        if self._listing_id not in listings_data:
            return False
        money = self._money
        if money is None:
            return False
        return self.entity_description.value_fn(money) is not None

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return device info linking to the listing device.

        Returns:
            DeviceInfo with listing identifiers.
        """
        return _build_listing_device_info(
            self._listings_coordinator,
            self._listing_id,
        )

    @property
    def _reservations(self) -> list[GuestyReservation]:
        """Return the reservations for this listing.

        Returns:
            List of reservations, or empty list.
        """
        if self.coordinator.data is None:
            return []
        return self.coordinator.data.get(self._listing_id, [])

    @property
    def _money(self) -> GuestyMoney | None:
        """Return the money data from the selected reservation.

        Returns:
            GuestyMoney from the selected reservation, or None.
        """
        selected = _select_reservation(self._reservations)
        if selected is None:
            return None
        return selected.money


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Guesty sensors from a config entry.

    Creates listing sensors and reservation status sensors for each
    listing. Registers coordinator listeners for runtime discovery.

    Args:
        hass: Home Assistant instance.
        entry: The config entry.
        async_add_entities: Callback to add entities.
    """
    coordinator: ListingsCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    res_coordinator: ReservationsCoordinator = hass.data[DOMAIN][entry.entry_id][
        "reservations_coordinator"
    ]
    entry_data = hass.data[DOMAIN][entry.entry_id]

    # FR-045: the v3 generation carries no reservation financial
    # data, so the three sensors fed by it are not created at all.
    # Registry entries left by an earlier release are deliberately
    # not removed: Home Assistant then reports them `unavailable`
    # under their existing entity ids, and a flip back to the legacy
    # path restores them without risking a `_2` suffix on the
    # dashboards this deprecation is meant to protect (FR-048).
    financial_deprecated = res_coordinator.reservations_path == RESERVATIONS_API_V3

    known_ids: set[str] = set()
    known_cf_keys: dict[str, set[str]] = {}
    seen_slugs_per_listing: dict[str, dict[str, int]] = {}

    def _resolve_cf_display_name(field_id: str) -> str:
        """Resolve a custom field ID to a display name.

        Uses the CF definitions coordinator when available.

        Args:
            field_id: The raw custom field ID.

        Returns:
            Human-readable display name, or field_id as fallback.
        """
        cf_coordinator = entry_data.get("cf_coordinator")
        if cf_coordinator and cf_coordinator.data:
            field_def = cf_coordinator.get_field(field_id)
            if field_def:
                return str(
                    field_def.display_name or field_def.name,
                )
        return field_id

    def _create_sensors(
        listing_ids: set[str],
    ) -> list[GuestyListingSensor | GuestyReservationSensor | GuestyFinancialSensor]:
        """Create sensor entities for the given listing IDs.

        Creates static description sensors, dynamic custom field
        sensors, reservation status sensors, and financial
        diagnostic sensors for each listing.

        Args:
            listing_ids: Set of listing IDs to create sensors for.

        Returns:
            List of new sensor entities.
        """
        entities: list[
            GuestyListingSensor | GuestyReservationSensor | GuestyFinancialSensor
        ] = []
        for listing_id in listing_ids:
            for desc in LISTING_SENSOR_DESCRIPTIONS:
                entities.append(
                    GuestyListingSensor(
                        coordinator=coordinator,
                        listing_id=listing_id,
                        entry=entry,
                        description=desc,
                    )
                )
            # Dynamic custom field sensors
            listing = coordinator.data.get(listing_id) if coordinator.data else None
            if listing:
                seen_slugs = seen_slugs_per_listing.setdefault(
                    listing_id,
                    {},
                )
                cf_keys = known_cf_keys.setdefault(listing_id, set())
                for field_id in sorted(
                    listing.custom_fields,
                    key=lambda n: (slugify(n), n),
                ):
                    cf_keys.add(field_id)
                    cf_desc = create_custom_field_description(
                        field_id,
                        _resolve_cf_display_name(field_id),
                        seen_slugs,
                    )
                    entities.append(
                        GuestyListingSensor(
                            coordinator=coordinator,
                            listing_id=listing_id,
                            entry=entry,
                            description=cf_desc,
                        )
                    )
            # Reservation status sensor
            entities.append(
                GuestyReservationSensor(
                    coordinator=res_coordinator,
                    listings_coordinator=coordinator,
                    listing_id=listing_id,
                    entry=entry,
                )
            )
            # Financial diagnostic sensors
            if financial_deprecated:
                continue
            for fin_desc in RESERVATION_FINANCIAL_DESCRIPTIONS:
                entities.append(
                    GuestyFinancialSensor(
                        coordinator=res_coordinator,
                        listings_coordinator=coordinator,
                        listing_id=listing_id,
                        entry=entry,
                        description=fin_desc,
                    )
                )
        return entities

    def _create_cf_sensors_for_listing(
        listing_id: str,
        new_field_ids: set[str],
    ) -> list[GuestyListingSensor]:
        """Create custom field sensors for newly discovered fields.

        Args:
            listing_id: The listing gaining new custom fields.
            new_field_ids: Field IDs not yet tracked.

        Returns:
            List of new custom field sensor entities.
        """
        entities: list[GuestyListingSensor] = []
        seen_slugs = seen_slugs_per_listing.setdefault(
            listing_id,
            {},
        )
        cf_keys = known_cf_keys.setdefault(listing_id, set())
        for field_id in sorted(
            new_field_ids,
            key=lambda n: (slugify(n), n),
        ):
            cf_keys.add(field_id)
            cf_desc = create_custom_field_description(
                field_id,
                _resolve_cf_display_name(field_id),
                seen_slugs,
            )
            entities.append(
                GuestyListingSensor(
                    coordinator=coordinator,
                    listing_id=listing_id,
                    entry=entry,
                    description=cf_desc,
                )
            )
        return entities

    def _on_coordinator_update() -> None:
        """Handle coordinator data updates for new listings/fields."""
        if coordinator.data is None:
            return

        current_ids = set(coordinator.data.keys())
        new_ids = current_ids - known_ids
        if new_ids:
            _LOGGER.debug(
                "Discovered %d new listing(s): %s",
                len(new_ids),
                new_ids,
            )
            known_ids.update(new_ids)
            async_add_entities(_create_sensors(new_ids))

        # Check existing listings for new custom field keys
        new_cf_entities: list[GuestyListingSensor] = []
        for listing_id in current_ids - new_ids:
            listing = coordinator.data.get(listing_id)
            if listing is None:
                continue
            current_cf = set(listing.custom_fields.keys())
            prev_cf = known_cf_keys.get(listing_id, set())
            new_fields = current_cf - prev_cf
            if new_fields:
                _LOGGER.debug(
                    "Discovered %d new custom field(s) on %s: %s",
                    len(new_fields),
                    listing_id,
                    new_fields,
                )
                new_cf_entities.extend(
                    _create_cf_sensors_for_listing(
                        listing_id,
                        new_fields,
                    )
                )
        if new_cf_entities:
            async_add_entities(new_cf_entities)

    # Initial entity creation
    if coordinator.data:
        initial_ids = set(coordinator.data.keys())
        known_ids.update(initial_ids)
        async_add_entities(_create_sensors(initial_ids))

    # Register listener for runtime discovery and ensure it is removed
    # when the config entry is unloaded.
    entry.async_on_unload(
        coordinator.async_add_listener(_on_coordinator_update),
    )
