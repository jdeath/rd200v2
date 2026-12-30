"""The RD200 BLE integration."""
from __future__ import annotations

import asyncio
import dataclasses
from datetime import timedelta
import logging
from typing import Any

from .rd200_ble import RD200BluetoothDeviceData, RD200Device

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM
from bleak_retry_connector import close_stale_connections_by_address

from .const import (
    CONF_KEEP_LAST_VALID_VALUE,
    CONF_MAX_CACHE_AGE_HOURS,
    DEFAULT_KEEP_LAST_VALID_VALUE,
    DEFAULT_MAX_CACHE_AGE_HOURS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    UPDATE_ATTEMPTS,
    UPDATE_RETRY_DELAYS,
)

PLATFORMS: list[Platform] = [Platform.SENSOR]

_LOGGER = logging.getLogger(__name__)


async def _async_read_with_retries(
    hass: HomeAssistant,
    address: str,
    elevation: int | None,
    is_metric: bool,
) -> RD200Device:
    """Read a device, retrying failed BLE reads with a fresh connection.

    BLE backends expose several platform-specific exception types. Retry ordinary
    read errors at this boundary, but let task cancellation propagate. A new
    parser and BLEDevice are used for every attempt so notification state and
    stale device references cannot leak between attempts.
    """
    last_error: Exception | None = None

    for attempt in range(UPDATE_ATTEMPTS):
        try:
            # The device reference can become stale after a disconnect or an
            # adapter/proxy reconnection, so resolve it for every attempt.
            ble_device = bluetooth.async_ble_device_from_address(hass, address)
            if ble_device is None:
                raise RuntimeError("Bluetooth device is not currently available")
            rd200 = RD200BluetoothDeviceData(_LOGGER, elevation, is_metric)
            # The first attempt can use the service cache. Retries must force
            # fresh GATT discovery because some Bleak versions cannot clear it.
            rd200.use_services_cache = attempt == 0
            data = await rd200.update_device(ble_device)
            if not any(value is not None for value in data.sensors.values()):
                raise RuntimeError("No valid sensor data returned")
            return data
        except Exception as err:  # pylint: disable=broad-except
            last_error = err
            # establish_connection can fail before returning a client, so also
            # release any stale connection left by this attempt. Do this even
            # after the final attempt so a failed disconnect is not leaked.
            try:
                await close_stale_connections_by_address(address)
            except Exception as cleanup_err:  # pylint: disable=broad-except
                _LOGGER.debug(
                    "Could not close stale BLE connection for %s: %s",
                    address,
                    cleanup_err,
                )
            if attempt + 1 < UPDATE_ATTEMPTS:
                _LOGGER.debug(
                    "BLE update attempt %d/%d failed for %s: %s; retrying",
                    attempt + 1,
                    UPDATE_ATTEMPTS,
                    address,
                    err,
                )
                await asyncio.sleep(UPDATE_RETRY_DELAYS[attempt])
            else:
                _LOGGER.warning(
                    "BLE update failed for %s after %d attempts: %s",
                    address,
                    UPDATE_ATTEMPTS,
                    err,
                )

    assert last_error is not None
    raise last_error


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up RD200 BLE device from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    address = entry.unique_id

    elevation = hass.config.elevation
    is_metric = hass.config.units is METRIC_SYSTEM
    assert address is not None
    store = Store[dict[str, Any]](hass, 1, f"{DOMAIN}.{entry.entry_id}")
    cached_data = await store.async_load()

    def _cache_enabled() -> bool:
        return entry.options.get(
            CONF_KEEP_LAST_VALID_VALUE, DEFAULT_KEEP_LAST_VALID_VALUE
        )

    def _cache_expired() -> bool:
        if cached_data is None or cached_data.get("last_valid_update") is None:
            return False
        max_age = entry.options.get(
            CONF_MAX_CACHE_AGE_HOURS, DEFAULT_MAX_CACHE_AGE_HOURS
        )
        if not max_age:
            return False
        last_update = dt_util.parse_datetime(cached_data["last_valid_update"])
        return last_update is None or dt_util.utcnow() - last_update > timedelta(
            hours=max_age
        )

    def _cached_device() -> RD200Device | None:
        if cached_data is None:
            return None
        try:
            return RD200Device(**cached_data)
        except (TypeError, ValueError):
            _LOGGER.warning("Ignoring invalid cached data for %s", address)
            return None

    def _stale_cached_device(cached_device: RD200Device) -> RD200Device:
        """Mark every sensor as serving a held-over value."""
        return dataclasses.replace(
            cached_device, stale_keys=list(cached_device.sensors)
        )

    def _unknown_cached_device(cached_device: RD200Device) -> RD200Device:
        return dataclasses.replace(
            cached_device,
            sensors={key: None for key in cached_device.sensors},
        )

    await close_stale_connections_by_address(address)
    
    ble_device = bluetooth.async_ble_device_from_address(hass, address)

    if not ble_device and not (_cache_enabled() and _cached_device()):
        raise ConfigEntryNotReady(f"Could not find RD200 device with address {address}")

    async def _async_update_method() -> RD200Device:
        """Get data from RD200 BLE."""
        nonlocal cached_data

        try:
            data = await _async_read_with_retries(hass, address, elevation, is_metric)
        except Exception as err:
            cached_device = _cached_device()
            if _cache_enabled() and cached_device is not None:
                if _cache_expired():
                    _LOGGER.warning("Cached data for %s has expired", address)
                    return _unknown_cached_device(cached_device)
                _LOGGER.warning("Using cached data for %s after update error: %s", address, err)
                return _stale_cached_device(cached_device)
            raise UpdateFailed(f"Unable to fetch data: {err}") from err

        valid_sensors = {
            key: value for key, value in data.sensors.items() if value is not None
        }
        if not valid_sensors:
            cached_device = _cached_device()
            if _cache_enabled() and cached_device is not None:
                if _cache_expired():
                    return _unknown_cached_device(cached_device)
                _LOGGER.warning("Using cached data for %s after an empty update", address)
                return _stale_cached_device(cached_device)
            return data

        cached_device = _cached_device()
        merged_sensors = cached_device.sensors.copy() if cached_device else {}
        merged_sensors.update(valid_sensors)
        stale_keys = [key for key in merged_sensors if key not in valid_sensors]
        cached_data = dataclasses.asdict(
            dataclasses.replace(
                data,
                name=data.name or (cached_device.name if cached_device else ""),
                identifier=data.identifier
                or (cached_device.identifier if cached_device else ""),
                hw_version=data.hw_version
                or (cached_device.hw_version if cached_device else ""),
                sw_version=data.sw_version
                or (cached_device.sw_version if cached_device else ""),
                last_valid_update=dt_util.utcnow().isoformat(),
                sensors=merged_sensors,
            )
        )
        # stale_keys describes this cycle only; keep it out of the stored payload
        # so the on-disk cache format is unchanged and remains readable by
        # earlier versions.
        cached_data.pop("stale_keys", None)
        await store.async_save(cached_data)

        if _cache_enabled():
            return RD200Device(**cached_data, stale_keys=stale_keys)
        return data

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_method=_async_update_method,
        update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
    )

    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = coordinator

    async_migrate_unique_ids(hass, entry.entry_id, address)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


def new_unique_id(old_unique_id: str, address: str, keys: list[str]) -> str | None:
    """Return the address-based unique id for a name-based one, or None.

    Name-based ids were ``f"{name} {identifier}_{key}"``. Keys contain
    underscores, so match the longest key that the old id ends with.
    """
    if old_unique_id.startswith(f"{address}_"):
        return None
    for key in sorted(keys, key=len, reverse=True):
        if old_unique_id.endswith(f"_{key}"):
            return f"{address}_{key}"
    return None


def async_migrate_unique_ids(hass: HomeAssistant, entry_id: str, address: str) -> None:
    """Move this entry's sensors from name-based to address-based unique ids.

    Entity ids and history stay as they are. A wrong cached name can have left
    two name-based copies of one sensor; the oldest, the original, takes the new
    id, and the newer copy is left for the user to delete.
    """
    from .sensor import SENSORS_MAPPING_TEMPLATE

    keys = list(SENSORS_MAPPING_TEMPLATE)
    registry = er.async_get(hass)
    entries = sorted(
        er.async_entries_for_config_entry(registry, entry_id),
        key=lambda entity_entry: entity_entry.created_at,
    )
    for entity_entry in entries:
        if entity_entry.domain != Platform.SENSOR:
            continue
        new_id = new_unique_id(entity_entry.unique_id, address, keys)
        if new_id is None:
            continue
        if registry.async_get_entity_id(Platform.SENSOR, DOMAIN, new_id):
            _LOGGER.warning(
                "Not migrating %s: %s already exists; delete the duplicate",
                entity_entry.entity_id,
                new_id,
            )
            continue
        registry.async_update_entity(entity_entry.entity_id, new_unique_id=new_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok
