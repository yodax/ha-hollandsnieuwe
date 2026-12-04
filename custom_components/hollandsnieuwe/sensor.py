"""Sensor platform for the Hollandsnieuwe integration."""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfInformation, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEFAULT_ACCOUNT_NAME, DOMAIN
from .coordinator import HollandsnieuweCoordinator

# Keys line up with api.parse_subscription().
SENSOR_DESCRIPTIONS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="remaining_mb",
        translation_key="remaining_mb",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:signal-4g",
    ),
    SensorEntityDescription(
        key="bundle_size_mb",
        translation_key="bundle_size_mb",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:database",
    ),
    SensorEntityDescription(
        key="data_percentage",
        translation_key="data_percentage",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:percent-circle",
    ),
    SensorEntityDescription(
        key="data_used_mb",
        translation_key="data_used_mb",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:chart-line",
    ),
    SensorEntityDescription(
        key="voice_used_min",
        translation_key="voice_used_min",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:phone",
    ),
    SensorEntityDescription(
        key="sms_used",
        translation_key="sms_used",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:message-text",
    ),
    SensorEntityDescription(
        key="days_to_bundle_refresh",
        translation_key="days_to_bundle_refresh",
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:calendar-refresh",
    ),
    SensorEntityDescription(
        key="bundle_refresh_date",
        translation_key="bundle_refresh_date",
        device_class=SensorDeviceClass.DATE,
        icon="mdi:calendar-sync",
    ),
    SensorEntityDescription(
        key="contract_end_date",
        translation_key="contract_end_date",
        device_class=SensorDeviceClass.DATE,
        icon="mdi:calendar-end",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """One device per mobile subscription; new subscriptions appear on the next poll."""
    coordinator: HollandsnieuweCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        new = [sid for sid in (coordinator.data or {}) if sid not in known]
        if not new:
            return
        known.update(new)
        async_add_entities(
            HollandsnieuweSensor(coordinator, entry, sid, description)
            for sid in new
            for description in SENSOR_DESCRIPTIONS
        )

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class HollandsnieuweSensor(CoordinatorEntity[HollandsnieuweCoordinator], SensorEntity):
    """A single bundle/usage value for one subscription."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HollandsnieuweCoordinator,
        entry: ConfigEntry,
        subscription_id: str,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._subscription_id = subscription_id
        # The subscription id is an opaque portal id, not the phone number. It only
        # lands in the (private) entity/device registries, never in an entity_id.
        self._attr_unique_id = f"{subscription_id}_{description.key}"
        label = (coordinator.data or {}).get(subscription_id, {}).get("label")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subscription_id)},
            name=f"{DEFAULT_ACCOUNT_NAME} {label}" if label else entry.title,
            manufacturer="Hollandsnieuwe",
            model=(coordinator.data or {}).get(subscription_id, {}).get("bundle_name"),
            configuration_url="https://www.hollandsnieuwe.nl/mijn-hollandsnieuwe",
        )

    @property
    def _values(self) -> dict[str, Any] | None:
        return (self.coordinator.data or {}).get(self._subscription_id)

    @property
    def available(self) -> bool:
        return super().available and self._values is not None

    @property
    def native_value(self):
        values = self._values
        return None if values is None else values.get(self.entity_description.key)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        values = self._values
        if values is None or self.entity_description.key != "remaining_mb":
            return None
        return {"buckets": values.get("buckets", [])}
