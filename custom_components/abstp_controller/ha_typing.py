"""Typed boundaries for Home Assistant APIs affected by Sentinel typing."""

from enum import Enum
from typing import TYPE_CHECKING, Final, Protocol, cast

from homeassistant.components import media_source
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

if TYPE_CHECKING:
    import logging
    from collections.abc import Mapping
    from datetime import timedelta

    from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er


class UnsetType(Enum):
    """Sentinel type for omitted optional Home Assistant keyword arguments."""

    UNSET = 0


UNSET: Final = UnsetType.UNSET


class _DeviceRegistry(Protocol):
    """Typed boundary for DeviceRegistry methods using HA's Undefined sentinel."""

    def async_get_or_create(
        self,
        *,
        config_entry_id: str,
        identifiers: set[tuple[str, str]],
        name: str,
        **kwargs: object,
    ) -> dr.DeviceEntry:
        """Create or retrieve a device entry."""
        ...

    def async_update_device(
        self,
        device_id: str,
        **kwargs: object,
    ) -> dr.DeviceEntry | None:
        """Update fields of an existing device entry."""
        ...


class _EntityRegistry(Protocol):
    """Typed boundary for EntityRegistry methods using HA's Undefined sentinel."""

    def async_update_entity(
        self,
        entity_id: str,
        **kwargs: object,
    ) -> er.RegistryEntry:
        """Update fields of an existing entity registry entry."""
        ...


class _ResolveMediaFn(Protocol):
    """Typed boundary for resolving media-source identifiers."""

    async def __call__(
        self,
        hass: HomeAssistant,
        media_content_id: str,
        target_media_player: str | None = None,
    ) -> media_source.PlayMedia:
        """Resolve a media-source identifier into a playable media descriptor."""
        ...


class _ConfigEntriesManager(Protocol):
    """Typed boundary for updating config entry options."""

    def async_update_entry(
        self,
        entry: ConfigEntry,
        *,
        options: Mapping[str, object],
    ) -> bool:
        """Persist updated options on a config entry."""
        ...


class _ReconfigureFlow(Protocol):
    """Typed boundary for config flow reconfigure updates."""

    def async_update_reload_and_abort(
        self,
        entry: ConfigEntry,
        *,
        unique_id: str,
        data_updates: Mapping[str, object],
    ) -> ConfigFlowResult:
        """Update config entry data, reload it, and abort the flow."""
        ...


class _CoordinatorWithConfigEntry(Protocol):
    """Typed boundary for reading a coordinator's config_entry attribute."""

    config_entry: ConfigEntry | None


if TYPE_CHECKING:

    class CoordinatorBase[T](DataUpdateCoordinator[T]):
        """Typed DataUpdateCoordinator base omitting HA's Undefined sentinel."""

        def __init__(
            self,
            hass: HomeAssistant,
            logger: logging.Logger,
            *,
            name: str,
            update_interval: timedelta,
        ) -> None:
            """Initialize a DataUpdateCoordinator instance."""
            _ = (hass, logger, name, update_interval)
            object.__init__(self)

else:
    CoordinatorBase = DataUpdateCoordinator


def get_or_create_device(
    registry: dr.DeviceRegistry,
    *,
    config_entry_id: str,
    identifiers: set[tuple[str, str]],
    name: str,
    manufacturer: str | UnsetType = UNSET,
    model: str | UnsetType = UNSET,
    via_device_id: str | UnsetType | None = UNSET,
    configuration_url: str | UnsetType | None = UNSET,
) -> dr.DeviceEntry:
    """Create or retrieve a device while omitting unspecified optional arguments."""
    kwargs: dict[str, object] = {}
    if manufacturer is not UNSET:
        kwargs["manufacturer"] = manufacturer
    if model is not UNSET:
        kwargs["model"] = model
    if via_device_id is not UNSET:
        kwargs["via_device_id"] = via_device_id
    if configuration_url is not UNSET:
        kwargs["configuration_url"] = configuration_url
    typed_registry = cast("_DeviceRegistry", cast("object", registry))
    return typed_registry.async_get_or_create(
        config_entry_id=config_entry_id,
        identifiers=identifiers,
        name=name,
        **kwargs,
    )


def update_device(
    registry: dr.DeviceRegistry,
    device_id: str,
    *,
    area_id: str | UnsetType | None = UNSET,
) -> dr.DeviceEntry | None:
    """Update a device entry while omitting unspecified optional arguments."""
    kwargs: dict[str, object] = {}
    if area_id is not UNSET:
        kwargs["area_id"] = area_id
    typed_registry = cast("_DeviceRegistry", cast("object", registry))
    return typed_registry.async_update_device(device_id, **kwargs)


def update_entity(
    registry: er.EntityRegistry,
    entity_id: str,
    *,
    area_id: str | UnsetType | None = UNSET,
    device_id: str | UnsetType | None = UNSET,
    has_entity_name: bool | UnsetType = UNSET,
    name: str | UnsetType | None = UNSET,
    original_name: str | UnsetType | None = UNSET,
) -> er.RegistryEntry:
    """Update an entity registry entry while omitting unspecified optional arguments."""
    kwargs: dict[str, object] = {}
    if area_id is not UNSET:
        kwargs["area_id"] = area_id
    if device_id is not UNSET:
        kwargs["device_id"] = device_id
    if has_entity_name is not UNSET:
        kwargs["has_entity_name"] = has_entity_name
    if name is not UNSET:
        kwargs["name"] = name
    if original_name is not UNSET:
        kwargs["original_name"] = original_name
    typed_registry = cast("_EntityRegistry", cast("object", registry))
    return typed_registry.async_update_entity(entity_id, **kwargs)


async def async_resolve_media(
    hass: HomeAssistant,
    media_content_id: str,
    target_media_player: str | None = None,
) -> media_source.PlayMedia:
    """Resolve a media-source URI through the typed media_source module boundary."""
    resolve_fn = cast("_ResolveMediaFn", vars(media_source)["async_resolve_media"])
    return await resolve_fn(hass, media_content_id, target_media_player)


def update_config_entry_options(
    hass: HomeAssistant,
    entry: ConfigEntry,
    options: Mapping[str, object],
) -> bool:
    """Update config entry options through the typed config_entries boundary."""
    manager = cast("_ConfigEntriesManager", cast("object", hass.config_entries))
    return manager.async_update_entry(entry, options=options)


def update_reload_and_abort(
    flow: ConfigFlow,
    entry: ConfigEntry,
    *,
    unique_id: str,
    data_updates: Mapping[str, object],
) -> ConfigFlowResult:
    """Update and reload a config entry through the typed ConfigFlow boundary."""
    typed_flow = cast("_ReconfigureFlow", cast("object", flow))
    return typed_flow.async_update_reload_and_abort(
        entry,
        unique_id=unique_id,
        data_updates=data_updates,
    )


def get_coordinator_config_entry[T](
    coordinator: DataUpdateCoordinator[T],
) -> ConfigEntry | None:
    """Read a coordinator's config entry through a typed boundary."""
    typed_coordinator = cast("_CoordinatorWithConfigEntry", cast("object", coordinator))
    return typed_coordinator.config_entry
