"""Migration of sensor unique ids from the advertised name to the address."""

from datetime import timedelta
import logging
from types import MappingProxyType, SimpleNamespace

import attr
import pytest
import pytest_asyncio

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.rd200_ble import async_migrate_unique_ids, new_unique_id
from custom_components.rd200_ble.const import DOMAIN
from custom_components.rd200_ble.sensor import SENSORS_MAPPING_TEMPLATE

ADDRESS = "90:38:0C:59:A5:E6"
KEYS = list(SENSORS_MAPPING_TEMPLATE)


_ENTRIES: dict[str, ConfigEntry] = {}


def _entry(entry_id):
    """Return a real config entry; the registry reads its preferences."""
    return _ENTRIES.setdefault(
        entry_id,
        ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain=DOMAIN,
            entry_id=entry_id,
            minor_version=1,
            options={},
            source="bluetooth",
            subentries_data=None,
            title="RD200",
            unique_id=ADDRESS,
            version=1,
        ),
    )


@pytest_asyncio.fixture
async def hass(tmp_path):
    instance = HomeAssistant(str(tmp_path))
    if hasattr(dr, "async_setup"):
        dr.async_setup(instance)
    await dr.async_load(instance, load_empty=True)
    await er.async_load(instance, load_empty=True)
    # The registry only checks that a linked config entry exists.
    instance.config_entries = SimpleNamespace(async_get_entry=_entry)
    yield instance
    await instance.async_stop()


@pytest.mark.parametrize("key", KEYS)
def test_new_unique_id_maps_every_key(key):
    old = f"FR:HL11RE000399 HL11RE000399_{key}"
    assert new_unique_id(old, ADDRESS, KEYS) == f"{ADDRESS}_{key}"


def test_new_unique_id_prefers_the_longest_key():
    old = "FR:R2 X_radon_uptime_string"
    assert new_unique_id(old, ADDRESS, KEYS) == f"{ADDRESS}_radon_uptime_string"


def test_new_unique_id_leaves_migrated_and_unknown_ids():
    assert new_unique_id(f"{ADDRESS}_radon", ADDRESS, KEYS) is None
    assert new_unique_id("something_else", ADDRESS, KEYS) is None


def _add(registry, unique_id, entry_id="entry1", object_id=None):
    return registry.async_get_or_create(
        "sensor",
        DOMAIN,
        unique_id,
        config_entry=_entry(entry_id),
        suggested_object_id=object_id,
    )


@pytest.mark.asyncio
async def test_migration_keeps_entity_ids(hass):
    registry = er.async_get(hass)
    old = _add(registry, "FR:HL11RE000399 HL11RE000399_radon", object_id="crawlspace_radon")
    peak = _add(registry, "FR:HL11RE000399 HL11RE000399_radon_peak")
    other = _add(registry, "FR:HL11RE000400 X_radon", entry_id="entry2")

    async_migrate_unique_ids(hass, "entry1", ADDRESS)

    assert registry.async_get(old.entity_id).unique_id == f"{ADDRESS}_radon"
    assert old.entity_id == "sensor.crawlspace_radon"
    assert registry.async_get(peak.entity_id).unique_id == f"{ADDRESS}_radon_peak"
    # Another config entry's sensors are left alone.
    assert registry.async_get(other.entity_id).unique_id == "FR:HL11RE000400 X_radon"


@pytest.mark.asyncio
async def test_migration_skips_a_duplicate(hass, caplog):
    registry = er.async_get(hass)
    real = _add(registry, "FR:HL11RE000399 HL11RE000399_radon", object_id="crawlspace_radon")
    stray = _add(registry, "Shelly1PMMiniG3-ECDA3BC22C60 HL11RE000399_radon", object_id="stray_radon")

    with caplog.at_level(logging.WARNING):
        async_migrate_unique_ids(hass, "entry1", ADDRESS)

    # The original, created first, keeps its entity id and takes the new id.
    assert registry.async_get(real.entity_id).unique_id == f"{ADDRESS}_radon"
    assert registry.async_get(stray.entity_id).unique_id == (
        "Shelly1PMMiniG3-ECDA3BC22C60 HL11RE000399_radon"
    )
    assert "delete the duplicate" in caplog.text


@pytest.mark.asyncio
async def test_migration_prefers_the_oldest_copy(hass):
    registry = er.async_get(hass)
    # The registry lists the stray first, but the original is older.
    stray = _add(registry, "ShellyPlugUS-B48A0A1B7144 _radon", object_id="stray_radon")
    real = _add(registry, "FR:HL11RE000399 _radon", object_id="crawlspace_radon")
    registry.entities[real.entity_id] = attr.evolve(
        registry.async_get(real.entity_id),
        created_at=stray.created_at - timedelta(days=30),
    )

    async_migrate_unique_ids(hass, "entry1", ADDRESS)

    assert registry.async_get(real.entity_id).unique_id == f"{ADDRESS}_radon"
    assert registry.async_get(stray.entity_id).unique_id == (
        "ShellyPlugUS-B48A0A1B7144 _radon"
    )


@pytest.mark.asyncio
async def test_migration_is_idempotent(hass):
    registry = er.async_get(hass)
    entity = _add(registry, "FR:HL11RE000399 HL11RE000399_radon")
    async_migrate_unique_ids(hass, "entry1", ADDRESS)
    async_migrate_unique_ids(hass, "entry1", ADDRESS)
    assert registry.async_get(entity.entity_id).unique_id == f"{ADDRESS}_radon"
