"""Unit tests for abstp virtual media player platform."""

from datetime import timedelta
from logging import getLogger
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.media_player.const import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.config_entries import SOURCE_USER, ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_IDLE,
    STATE_OFF,
    STATE_PAUSED,
    STATE_PLAYING,
    STATE_STANDBY,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import ServiceCall, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    restore_state as rs,
)
from homeassistant.helpers.entity_platform import EntityPlatform, PlatformData
from homeassistant.util.dt import utcnow

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity import Entity
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

from custom_components.abstp_controller.api import (
    AbstpApiClient,
    InProgressItem,
    MediaItem,
)
from custom_components.abstp_controller.const import (
    ATTR_CURRENT_TIME,
    ATTR_EPISODE_ID,
    ATTR_ITEM_ID,
    ATTR_PLAYBACK_SPEED,
    ATTR_SPEED,
    CONF_PLAYER_FRIENDLY_NAMES,
    CONF_TARGET_PLAYERS,
    DOMAIN,
    ENTITY_ID_PREFIX_VIRTUAL_PLAYER,
    SERVICE_PLAY,
)
from custom_components.abstp_controller.coordinator import (
    AbstpData,
    AbstpDataUpdateCoordinator,
)
from custom_components.abstp_controller.ha_typing import (
    get_or_create_device,
    update_entity,
)
from custom_components.abstp_controller.media_player import (
    AbstpVirtualMediaPlayer,
    async_setup_entry,
    is_target_player_ready,
)
from custom_components.abstp_controller.services import register_service
from custom_components.abstp_controller.tracker import SessionTracker


class _TypedEntityName(Protocol):
    name: str | None


class _TypedDeviceInfo(Protocol):
    identifiers: set[tuple[str, str]]
    name: str | None
    via_device_id: str | None


class _TestEntityRegistry(Protocol):
    def async_get_or_create(
        self,
        domain: str,
        platform: str,
        unique_id: str,
        **kwargs: object,
    ) -> er.RegistryEntry: ...


def _get_entity_name(entity: Entity) -> str | None:
    return cast("_TypedEntityName", cast("object", entity)).name


def _as_typed_device_info(info: object) -> _TypedDeviceInfo:
    return cast("_TypedDeviceInfo", info)


def _get_or_create_entity(
    registry: er.EntityRegistry,
    domain: str,
    platform: str,
    unique_id: str,
    *,
    config_entry: ConfigEntry,
    device_id: str,
    has_entity_name: bool | None = None,
    original_name: str | None = None,
) -> er.RegistryEntry:
    kwargs: dict[str, object] = {
        "config_entry": config_entry,
        "device_id": device_id,
    }
    if has_entity_name is not None:
        kwargs["has_entity_name"] = has_entity_name
    if original_name is not None:
        kwargs["original_name"] = original_name
    typed_registry = cast("_TestEntityRegistry", cast("object", registry))
    return typed_registry.async_get_or_create(domain, platform, unique_id, **kwargs)


def _seed_restore_state(hass: HomeAssistant, states: list[State]) -> None:
    """Seed HA restore state cache using typed core storage objects."""
    restore_data = rs.async_get(hass)
    restore_data.last_states_by_entity_id.clear()
    restore_data.last_states_by_entity_registry_id.clear()
    now = utcnow()
    for state in states:
        restore_data.last_states_by_entity_id[state.entity_id] = rs.StoredState(
            state,
            None,
            now,
        )


def _mock_service(
    hass: HomeAssistant,
    domain: str,
    service: str,
    raise_exception: Exception | None = None,
) -> list[ServiceCall]:
    """Mock a Home Assistant service and record calls."""
    calls: list[ServiceCall] = []

    async def mock_handler(call: ServiceCall) -> None:
        calls.append(call)
        if raise_exception is not None:
            raise raise_exception

    register_service(hass, domain, service, mock_handler)
    return calls


def _attach_player_to_hass(
    player: AbstpVirtualMediaPlayer,
    hass: HomeAssistant,
) -> None:
    """Attach virtual player to test HomeAssistant instance and platform data."""
    player.hass = hass
    player.platform_data = PlatformData(
        hass,
        domain="media_player",
        platform_name=DOMAIN,
    )
    player.attach_target_listener()
    player.update_state_attributes()


@pytest.mark.parametrize(
    ("target_entity_id", "state_val", "attributes", "expected_ready"),
    [
        ("media_player.living_room", None, {}, False),
        ("media_player.living_room", STATE_UNAVAILABLE, {}, False),
        ("media_player.living_room", STATE_UNKNOWN, {}, False),
        ("media_player.living_room", STATE_PLAYING, {}, True),
        ("media_player.living_room", STATE_IDLE, {}, True),
        ("media_player.yandex_station_1", STATE_IDLE, {}, False),
        (
            "media_player.yandex_station_1",
            STATE_IDLE,
            {"alice_state": "", "assumed_state": True},
            False,
        ),
        (
            "media_player.yandex_station_1",
            STATE_IDLE,
            {"alice_state": "IDLE", "assumed_state": False},
            True,
        ),
    ],
)
def test_is_target_player_ready(
    hass: HomeAssistant,
    target_entity_id: str,
    state_val: str | None,
    attributes: dict[str, object],
    expected_ready: bool,
) -> None:
    """Test target media player readiness check."""
    if state_val is not None:
        hass.states.async_set(target_entity_id, state_val, attributes)

    ready = is_target_player_ready(hass, target_entity_id)
    assert ready is expected_ready


async def test_async_setup_entry_missing_data(hass: HomeAssistant) -> None:
    """Test async_setup_entry returns early when domain data is missing."""
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry"
    hass.data[DOMAIN] = {}

    added: list[Entity] = []

    def add_entities(new: Iterable[Entity], update_before_add: bool = False) -> None:
        _ = update_before_add
        added.extend(new)

    await async_setup_entry(hass, entry, cast("AddEntitiesCallback", add_entities))
    assert len(added) == 0


async def test_async_setup_entry_creates_browser_and_target_facades(
    hass: HomeAssistant,
    mock_books: list[MediaItem],
    mock_podcasts: list[MediaItem],
    mock_in_progress: list[InProgressItem],
) -> None:
    """Test setup creates web browser player and dedicated speaker facades."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"

    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(
        healthy=True,
        books=mock_books,
        podcasts=mock_podcasts,
        in_progress=mock_in_progress,
    )
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry_id = "test_entry_facades"
    entry.entry_id = entry_id
    entry.domain = DOMAIN
    entry.disabled_by = None
    entry.options = {
        CONF_TARGET_PLAYERS: [
            "media_player.bedroom",
            "media_player.living_room",
        ],
        CONF_PLAYER_FRIENDLY_NAMES: {
            "media_player.bedroom": "Custom Bedroom Speaker",
        },
    }
    entry.data = {}

    hass.data[DOMAIN] = {entry_id: {"coordinator": coordinator, "tracker": tracker}}

    hass.states.async_set(
        "media_player.bedroom",
        STATE_IDLE,
        {"friendly_name": "Bedroom Station"},
    )
    hass.states.async_set(
        "media_player.living_room",
        STATE_IDLE,
        {"friendly_name": "Living Room Station"},
    )

    added: list[Entity] = []

    def add_entities(new: Iterable[Entity], update_before_add: bool = False) -> None:
        _ = update_before_add
        added.extend(new)

    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        await async_setup_entry(hass, entry, cast("AddEntitiesCallback", add_entities))
    assert len(added) == 2

    dev_reg = dr.async_get(hass)
    hub_device = dev_reg.async_get_device_by_identifier((DOMAIN, entry_id), entry_id)
    assert hub_device is not None

    bedroom = added[0]
    assert isinstance(bedroom, AbstpVirtualMediaPlayer)
    assert bedroom.entity_id == f"{ENTITY_ID_PREFIX_VIRTUAL_PLAYER}bedroom"
    assert bedroom.unique_id == f"{entry_id}_media_player.bedroom"
    assert bedroom.has_entity_name is True
    assert _get_entity_name(bedroom) is None
    assert bedroom.player_name == "Custom Bedroom Speaker"
    assert bedroom.target_entity_id == "media_player.bedroom"
    assert isinstance(bedroom.device_info, dr.DeviceInfo)
    bedroom_device = _as_typed_device_info(bedroom.device_info)
    assert bedroom_device.identifiers == {(DOMAIN, f"{entry_id}_media_player.bedroom")}
    assert bedroom_device.name == "Custom Bedroom Speaker"
    assert bedroom_device.via_device_id == hub_device.id

    living_room = added[1]
    assert isinstance(living_room, AbstpVirtualMediaPlayer)
    assert living_room.entity_id == f"{ENTITY_ID_PREFIX_VIRTUAL_PLAYER}living_room"
    assert living_room.unique_id == f"{entry_id}_media_player.living_room"
    assert living_room.has_entity_name is True
    assert _get_entity_name(living_room) is None
    assert living_room.player_name == "Living Room Station"
    assert living_room.target_entity_id == "media_player.living_room"
    assert isinstance(living_room.device_info, dr.DeviceInfo)
    living_room_device = _as_typed_device_info(living_room.device_info)
    assert living_room_device.identifiers == {
        (DOMAIN, f"{entry_id}_media_player.living_room")
    }
    assert living_room_device.name == "Living Room Station"
    assert living_room_device.via_device_id == hub_device.id

    registered_bedroom = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{entry_id}_media_player.bedroom"),
        entry_id,
    )
    assert registered_bedroom is not None
    assert registered_bedroom.via_device_id == hub_device.id


async def test_virtual_player_state_uses_configured_name_without_device_prefix(
    hass: HomeAssistant,
) -> None:
    """Test registered virtual player state keeps its configured full name."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    entry = ConfigEntry(
        domain=DOMAIN,
        entry_id="test_entry_name",
        data={},
        options={
            CONF_TARGET_PLAYERS: ["media_player.bedroom"],
            CONF_PLAYER_FRIENDLY_NAMES: {
                "media_player.bedroom": "Test Player",
            },
        },
        discovery_keys=MappingProxyType({}),
        minor_version=1,
        source=SOURCE_USER,
        subentries_data=None,
        title="Test Entry",
        unique_id=None,
        version=1,
    )
    hass.data[DOMAIN] = {
        entry.entry_id: {"coordinator": coordinator, "tracker": tracker}
    }
    hass.states.async_set("media_player.bedroom", STATE_IDLE)

    dev_reg = dr.async_get(hass)
    platform = EntityPlatform(
        hass=hass,
        logger=getLogger(__name__),
        domain="media_player",
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=300),
        entity_namespace=None,
    )
    platform.config_entry = entry

    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        hub_device = get_or_create_device(
            dev_reg,
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name="Audiobookshelf Transcoder Proxy Controller",
        )
        player = AbstpVirtualMediaPlayer(
            coordinator=coordinator,
            tracker=tracker,
            entry=entry,
            target_entity_id="media_player.bedroom",
            friendly_name="Test Player",
            via_device_id=hub_device.id,
        )
        await platform.async_add_entities([player], update_before_add=True)

    state = hass.states.get(player.entity_id)
    assert state is not None
    assert state.state != STATE_UNAVAILABLE
    registry_entry = er.async_get(hass).async_get(player.entity_id)
    assert registry_entry is not None
    assert registry_entry.has_entity_name is True
    assert state.attributes["friendly_name"] == "Test Player"
    assert player.has_entity_name is True
    assert _get_entity_name(player) is None
    assert registry_entry.device_id is not None
    player_device = dev_reg.async_get(registry_entry.device_id)
    assert isinstance(player_device, dr.DeviceEntry)
    assert player_device.name == "Test Player"
    assert player_device.via_device_id == hub_device.id
    assert entry.options[CONF_TARGET_PLAYERS] == ["media_player.bedroom"]
    assert entry.options[CONF_PLAYER_FRIENDLY_NAMES] == {
        "media_player.bedroom": "Test Player",
    }

    old_entity_id = player.entity_id
    player.entity_id = "media_player.abstp_bedroom_renamed"
    player.async_internal_entity_id_changed(old_entity_id)
    restore_data = rs.async_get(hass)
    assert old_entity_id not in restore_data.entities
    assert cast("object", restore_data.entities[player.entity_id]) is player
    player.entity_id = old_entity_id
    player.async_internal_entity_id_changed("media_player.abstp_bedroom_renamed")

    await platform.async_remove_entity(player.entity_id)


async def test_async_setup_entry_cleans_up_orphaned_entities(
    hass: HomeAssistant,
) -> None:
    """Test async_setup_entry removes obsolete entities and player devices."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry_id = "test_entry_cleanup"
    entry.entry_id = entry_id
    entry.domain = DOMAIN
    entry.disabled_by = None
    entry.options = {CONF_TARGET_PLAYERS: ["media_player.active_speaker"]}
    entry.data = {}
    entry.pref_disable_new_entities = False

    hass.data[DOMAIN] = {entry_id: {"coordinator": coordinator, "tracker": tracker}}

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        obsolete_device = get_or_create_device(
            dev_reg,
            config_entry_id=entry_id,
            identifiers={(DOMAIN, f"{entry_id}_media_player.obsolete_speaker")},
            name="Obsolete Speaker",
        )
        old_entry = _get_or_create_entity(
            ent_reg,
            domain="media_player",
            platform=DOMAIN,
            unique_id=f"{entry_id}_media_player.obsolete_speaker",
            config_entry=entry,
            device_id=obsolete_device.id,
        )
    assert ent_reg.async_get(old_entry.entity_id) is not None
    assert dev_reg.async_get(obsolete_device.id) is not None

    added: list[Entity] = []

    def add_entities(new: Iterable[Entity], update_before_add: bool = False) -> None:
        _ = update_before_add
        added.extend(new)

    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        await async_setup_entry(hass, entry, cast("AddEntitiesCallback", add_entities))
    assert ent_reg.async_get(old_entry.entity_id) is None
    assert dev_reg.async_get(obsolete_device.id) is None
    assert (
        dev_reg.async_get_device_by_identifier((DOMAIN, entry_id), entry_id) is not None
    )


async def test_async_setup_entry_updates_existing_entities_registry_properties(
    hass: HomeAssistant,
) -> None:
    """Test async_setup_entry migrates legacy entities to per-player devices."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry_id = "test_entry_sync"
    entry.entry_id = entry_id
    entry.domain = DOMAIN
    entry.disabled_by = None
    entry.options = {
        CONF_TARGET_PLAYERS: ["media_player.living_room"],
        CONF_PLAYER_FRIENDLY_NAMES: {"media_player.living_room": "sb TV"},
    }
    entry.data = {}
    entry.pref_disable_new_entities = False

    hass.data[DOMAIN] = {entry_id: {"coordinator": coordinator, "tracker": tracker}}

    area_reg = ar.async_get(hass)
    living_room_area = area_reg.async_get_or_create("Living Room")

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        hub_device = get_or_create_device(
            dev_reg,
            config_entry_id=entry_id,
            identifiers={(DOMAIN, entry_id)},
            name="Audiobookshelf Transcoder Proxy Controller",
        )
        existing_reg_entry = _get_or_create_entity(
            ent_reg,
            domain="media_player",
            platform=DOMAIN,
            unique_id=f"{entry_id}_media_player.living_room",
            config_entry=entry,
            device_id=hub_device.id,
            has_entity_name=False,
            original_name="Audiobookshelf Transcoder Proxy Controller sb TV",
        )
        _ = update_entity(
            ent_reg,
            existing_reg_entry.entity_id,
            name="Old Override",
            area_id=living_room_area.id,
        )

    added: list[Entity] = []

    def add_entities(new: Iterable[Entity], update_before_add: bool = False) -> None:
        _ = update_before_add
        added.extend(new)

    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        await async_setup_entry(hass, entry, cast("AddEntitiesCallback", add_entities))

    updated_reg_entry = ent_reg.async_get(existing_reg_entry.entity_id)
    assert updated_reg_entry is not None
    assert updated_reg_entry.device_id is not None
    assert updated_reg_entry.device_id != hub_device.id
    player_device = dev_reg.async_get(updated_reg_entry.device_id)
    assert isinstance(player_device, dr.DeviceEntry)
    assert player_device.name == "sb TV"
    assert player_device.via_device_id == hub_device.id
    assert player_device.area_id == living_room_area.id
    assert updated_reg_entry.has_entity_name is True
    assert updated_reg_entry.name is None
    assert updated_reg_entry.original_name is None
    assert updated_reg_entry.area_id is None


async def test_async_setup_entry_updates_existing_player_device_name(
    hass: HomeAssistant,
) -> None:
    """Test setup updates an existing player device name from entry options."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry_id = "test_entry_rename_device"
    entry.entry_id = entry_id
    entry.domain = DOMAIN
    entry.disabled_by = None
    entry.options = {
        CONF_TARGET_PLAYERS: ["media_player.living_room"],
        CONF_PLAYER_FRIENDLY_NAMES: {"media_player.living_room": "sb TV"},
    }
    entry.data = {}
    entry.pref_disable_new_entities = False

    hass.data[DOMAIN] = {entry_id: {"coordinator": coordinator, "tracker": tracker}}

    dev_reg = dr.async_get(hass)
    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        hub_device = get_or_create_device(
            dev_reg,
            config_entry_id=entry_id,
            identifiers={(DOMAIN, entry_id)},
            name="Audiobookshelf Transcoder Proxy Controller",
        )
        existing_device = get_or_create_device(
            dev_reg,
            config_entry_id=entry_id,
            identifiers={(DOMAIN, f"{entry_id}_media_player.living_room")},
            name="Old TV Name",
            via_device_id=hub_device.id,
        )

    added: list[Entity] = []

    def add_entities(new: Iterable[Entity], update_before_add: bool = False) -> None:
        _ = update_before_add
        added.extend(new)

    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        await async_setup_entry(hass, entry, cast("AddEntitiesCallback", add_entities))

    updated_device = dev_reg.async_get(existing_device.id)
    assert isinstance(updated_device, dr.DeviceEntry)
    assert updated_device.name == "sb TV"
    assert updated_device.via_device_id == hub_device.id


@pytest.mark.parametrize(
    ("target_raw_state", "expected_player_state"),
    [
        (STATE_PLAYING, MediaPlayerState.IDLE),
        (STATE_PAUSED, MediaPlayerState.IDLE),
        (STATE_OFF, MediaPlayerState.OFF),
        (STATE_IDLE, MediaPlayerState.IDLE),
        (STATE_STANDBY, MediaPlayerState.IDLE),
        (STATE_UNAVAILABLE, MediaPlayerState.IDLE),
    ],
)
async def test_virtual_player_state_forwarding(
    hass: HomeAssistant,
    target_raw_state: str,
    expected_player_state: MediaPlayerState,
) -> None:
    """Test playback state mapping from target player entity."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_fwd"
    entry.options = {}
    entry.data = {}

    hass.states.async_set("media_player.speaker", target_raw_state)

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    assert player.state == expected_player_state


async def test_virtual_player_target_pause_stops_playback(
    hass: HomeAssistant,
) -> None:
    """Test target pause terminates session and stops target player."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    stop_calls = _mock_service(hass, "media_player", "media_stop")

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_pause_stop"
    entry.options = {}
    entry.data = {}

    target_id = "media_player.station"
    hass.states.async_set(
        target_id,
        STATE_IDLE,
        {"supported_features": int(MediaPlayerEntityFeature.STOP)},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id=target_id,
    )
    _attach_player_to_hass(player, hass)

    tracker.register_session(
        entity_id=target_id,
        session_id="sess_pause_test",
        item_id="book_pause_test",
        episode_id=None,
        speed=1.0,
        initial_position=50.0,
    )

    hass.states.async_set(
        target_id,
        STATE_PLAYING,
        {"supported_features": int(MediaPlayerEntityFeature.STOP)},
    )
    await hass.async_block_till_done()

    player.update_state_attributes()
    playing_state = player.state
    assert playing_state == MediaPlayerState.PLAYING

    hass.states.async_set(
        target_id,
        STATE_PAUSED,
        {"supported_features": int(MediaPlayerEntityFeature.STOP)},
    )
    await hass.async_block_till_done()

    assert player.state == MediaPlayerState.IDLE
    assert len(stop_calls) == 1
    assert stop_calls[0].data.get(ATTR_ENTITY_ID) == target_id


async def test_virtual_player_metadata_with_active_session(
    hass: HomeAssistant,
    mock_books: list[MediaItem],
    mock_podcasts: list[MediaItem],
    mock_in_progress: list[InProgressItem],
) -> None:
    """Test metadata resolution from active session in SessionTracker."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"

    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(
        healthy=True,
        books=mock_books,
        podcasts=mock_podcasts,
        in_progress=mock_in_progress,
    )

    tracker = SessionTracker(hass, client)
    tracker.register_session(
        entity_id="media_player.speaker",
        session_id="sess_123",
        item_id="book_1",
        episode_id=None,
        speed=1.0,
        initial_position=1200.0,
    )

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_meta"
    entry.options = {}
    entry.data = {}

    hass.states.async_set("media_player.speaker", STATE_PLAYING)

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    assert player.media_title == "Dune • Frank Herbert"
    assert player.media_artist == "Narrator Example"
    assert player.media_content_type == MediaType.MUSIC
    assert player.media_duration == 36000
    assert player.media_position is not None
    assert player.entity_picture == "/api/abstp_controller/cover/book_1"
    assert player.media_position_updated_at is not None

    attrs = player.extra_state_attributes
    assert attrs is not None
    assert attrs["target_player"] == "media_player.speaker"
    assert attrs["target_available"] is True
    assert attrs["item_id"] == "book_1"
    assert attrs[ATTR_PLAYBACK_SPEED] == 1.0


async def test_active_session_media_duration_from_in_progress_item(
    hass: HomeAssistant,
    mock_books: list[MediaItem],
    mock_podcasts: list[MediaItem],
    mock_in_progress: list[InProgressItem],
) -> None:
    """Test duration resolution falls back to in-progress items."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"

    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(
        healthy=True,
        books=mock_books,
        podcasts=mock_podcasts,
        in_progress=mock_in_progress,
    )

    tracker = SessionTracker(hass, client)
    tracker.register_session(
        entity_id="media_player.speaker",
        session_id="sess_duration_in_progress",
        item_id="podcast_1",
        episode_id="ep_1",
        speed=1.0,
        initial_position=300.0,
    )

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_meta_in_progress"
    entry.options = {}
    entry.data = {}

    hass.states.async_set("media_player.speaker", STATE_PLAYING)

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    assert player.media_duration == 1800

    _ = await tracker.async_stop_session_for_entity("media_player.speaker")


async def test_idle_virtual_player_syncs_selected_abs_progress(
    hass: HomeAssistant,
    mock_books: list[MediaItem],
    mock_podcasts: list[MediaItem],
    mock_in_progress: list[InProgressItem],
) -> None:
    """Test idle facade retains its item while refreshing progress from ABS."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(
        healthy=True,
        books=mock_books,
        podcasts=mock_podcasts,
        in_progress=mock_in_progress,
    )
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_idle_sync"
    entry.options = {}
    entry.data = {}
    hass.states.async_set(
        "media_player.speaker",
        STATE_PLAYING,
        {"media_position": 17.0, "media_title": "External radio"},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    for attr, value in (("_item_id", "book_1"), ("_attr_media_position", 17)):
        setattr(player, attr, value)
    _attach_player_to_hass(player, hass)

    assert player.state == MediaPlayerState.IDLE
    assert player.media_title == "Dune • Frank Herbert"
    assert player.media_position == 1200
    assert player.media_duration == 36000


async def test_idle_virtual_player_matches_podcast_episode_progress(
    hass: HomeAssistant,
) -> None:
    """Test idle facade updates only the retained podcast episode from ABS."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(
        healthy=True,
        books=[],
        podcasts=[],
        in_progress=[
            InProgressItem(
                id="podcast_1",
                title="Podcast",
                author="Host",
                media_type="podcast",
                current_time=100.0,
                duration=1000.0,
                progress=100.0,
                episode_id="episode_1",
                episode_title="Episode One",
            ),
            InProgressItem(
                id="podcast_1",
                title="Podcast",
                author="Host",
                media_type="podcast",
                current_time=200.0,
                duration=1000.0,
                progress=200.0,
                episode_id="episode_2",
                episode_title="Episode Two",
            ),
        ],
    )
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_episode_sync"
    entry.options = {}
    entry.data = {}
    hass.states.async_set("media_player.speaker", STATE_IDLE)

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    for attr, value in (("_item_id", "podcast_1"), ("_episode_id", "episode_2")):
        setattr(player, attr, value)
    _attach_player_to_hass(player, hass)

    assert player.media_title == "Episode Two"
    assert player.media_position == 200


async def test_virtual_player_metadata_fallback_to_target_entity(
    hass: HomeAssistant,
) -> None:
    """Test metadata fallback to target volume attributes when no session."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"

    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])

    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_fallback"
    entry.options = {}
    entry.data = {}

    hass.states.async_set(
        "media_player.speaker",
        STATE_PLAYING,
        {
            "volume_level": 0.75,
            "is_volume_muted": False,
        },
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    assert player.volume_level == 0.75
    assert player.is_volume_muted is False


async def test_virtual_player_command_forwarding(hass: HomeAssistant) -> None:
    """Test play, pause delegating to stop, seek, volume, and mute commands."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"

    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])

    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_cmds"
    entry.options = {}
    entry.data = {}

    hass.states.async_set(
        "media_player.speaker",
        STATE_PLAYING,
        {"supported_features": int(MediaPlayerEntityFeature.STOP)},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    for attr, val in (("_item_id", "book_1"),):
        setattr(player, attr, val)

    play_calls = _mock_service(hass, "media_player", "media_play")
    stop_calls = _mock_service(hass, "media_player", "media_stop")
    vol_calls = _mock_service(hass, "media_player", "volume_set")
    mute_calls = _mock_service(hass, "media_player", "volume_mute")
    custom_play_calls = _mock_service(hass, DOMAIN, "play")

    await player.async_media_play()
    assert len(custom_play_calls) == 1
    assert custom_play_calls[0].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        ATTR_ITEM_ID: "book_1",
    }
    assert len(play_calls) == 0

    await player.async_media_pause()
    assert len(stop_calls) == 1
    assert stop_calls[0].data == {ATTR_ENTITY_ID: "media_player.speaker"}
    assert player.state == MediaPlayerState.IDLE

    await player.async_media_play_pause()
    assert len(custom_play_calls) == 2
    assert custom_play_calls[1].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        ATTR_ITEM_ID: "book_1",
    }

    await player.async_set_volume_level(0.5)
    assert len(vol_calls) == 1
    assert vol_calls[0].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        "volume_level": 0.5,
    }

    await player.async_mute_volume(True)
    assert len(mute_calls) == 1
    assert mute_calls[0].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        "is_volume_muted": True,
    }

    for attr, val in (("_attr_state", MediaPlayerState.PLAYING),):
        setattr(player, attr, val)
    await player.async_media_seek(600.0)
    assert player.media_position == 600
    assert len(custom_play_calls) == 3
    assert custom_play_calls[2].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        ATTR_ITEM_ID: "book_1",
        ATTR_CURRENT_TIME: 600.0,
    }

    await player.async_play_media("music", "book_42")
    assert len(custom_play_calls) == 4
    assert custom_play_calls[3].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        "item_id": "book_42",
    }


@pytest.mark.parametrize(
    (
        "target_entity_id",
        "item_id",
        "episode_id",
        "position",
        "in_progress",
        "books",
        "expected_calls",
    ),
    [
        (
            "media_player.speaker",
            "item_1",
            "ep_1",
            120.0,
            [],
            [],
            [
                {
                    ATTR_ENTITY_ID: "media_player.speaker",
                    ATTR_ITEM_ID: "item_1",
                    ATTR_EPISODE_ID: "ep_1",
                    ATTR_CURRENT_TIME: 120.0,
                }
            ],
        ),
        (
            "media_player.speaker",
            None,
            None,
            0.0,
            [
                InProgressItem(
                    id="item_prog",
                    title="Progress Book",
                    author="Author",
                    media_type="book",
                    current_time=45.0,
                    duration=100.0,
                    progress=0.45,
                    cover_url=None,
                    episode_id="ep_prog",
                )
            ],
            [],
            [
                {
                    ATTR_ENTITY_ID: "media_player.speaker",
                    ATTR_ITEM_ID: "item_prog",
                    ATTR_EPISODE_ID: "ep_prog",
                    ATTR_CURRENT_TIME: 45.0,
                }
            ],
        ),
        (
            "media_player.speaker",
            None,
            None,
            0.0,
            [],
            [
                MediaItem(
                    id="book_1",
                    title="First Book",
                    author="Author",
                    media_type="book",
                    progress=10.0,
                    duration=200.0,
                )
            ],
            [
                {
                    ATTR_ENTITY_ID: "media_player.speaker",
                    ATTR_ITEM_ID: "book_1",
                    ATTR_CURRENT_TIME: 10.0,
                }
            ],
        ),
        (
            "media_player.speaker",
            None,
            None,
            0.0,
            [],
            [],
            [],
        ),
    ],
)
async def test_virtual_player_media_play_idle_start(
    hass: HomeAssistant,
    target_entity_id: str,
    item_id: str | None,
    episode_id: str | None,
    position: float,
    in_progress: list[InProgressItem],
    books: list[MediaItem],
    expected_calls: list[dict[str, object]],
) -> None:
    """Test async_media_play initiating playback when speaker is idle."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(
        healthy=True, books=books, podcasts=[], in_progress=in_progress
    )
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_idle_play"
    entry.options = {}
    entry.data = {}

    if target_entity_id:
        hass.states.async_set(
            target_entity_id,
            STATE_IDLE,
            {"supported_features": int(MediaPlayerEntityFeature.PLAY_MEDIA)},
        )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id=target_entity_id,
    )
    _attach_player_to_hass(player, hass)

    for name, value in (
        ("_item_id", item_id),
        ("_episode_id", episode_id),
        ("_attr_media_position", int(position) if position else None),
    ):
        setattr(player, name, value)

    custom_play_calls = _mock_service(hass, DOMAIN, SERVICE_PLAY)

    await player.async_media_play()

    assert len(custom_play_calls) == len(expected_calls)
    if expected_calls:
        assert custom_play_calls[0].data == expected_calls[0]


async def test_virtual_player_stop_fallback(hass: HomeAssistant) -> None:
    """Test stop command fallback to pause when target lacks STOP feature."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"

    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])

    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_stop"
    entry.options = {}
    entry.data = {}

    hass.states.async_set(
        "media_player.station",
        STATE_PLAYING,
        {"supported_features": int(MediaPlayerEntityFeature.PAUSE)},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.station",
    )
    _attach_player_to_hass(player, hass)

    pause_calls = _mock_service(hass, "media_player", "media_pause")
    with patch.object(
        tracker, "async_stop_session_for_entity", new_callable=AsyncMock
    ) as mock_stop_tracker:
        await player.async_media_stop()
        assert len(pause_calls) == 1
        assert pause_calls[0].data == {ATTR_ENTITY_ID: "media_player.station"}
        mock_stop_tracker.assert_called_once_with("media_player.station")


async def test_virtual_player_stop_error_handled(hass: HomeAssistant) -> None:
    """Test stop command handles HomeAssistantError without crashing."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])

    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_err"
    entry.options = {}
    entry.data = {}

    hass.states.async_set(
        "media_player.tv",
        STATE_PLAYING,
        {"supported_features": int(MediaPlayerEntityFeature.STOP)},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.tv",
    )
    _attach_player_to_hass(player, hass)

    _ = _mock_service(
        hass,
        "media_player",
        "media_stop",
        raise_exception=HomeAssistantError("Service failed"),
    )
    with patch.object(
        tracker, "async_stop_session_for_entity", new_callable=AsyncMock
    ) as mock_stop:
        await player.async_media_stop()
        mock_stop.assert_called_once_with("media_player.tv")


async def test_virtual_player_library_routing(hass: HomeAssistant) -> None:
    """Test playing player-local library IDs parses book and episode IDs."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_ms"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    custom_play_calls = _mock_service(hass, DOMAIN, "play")

    await player.async_play_media("music", "book/book_99")
    assert len(custom_play_calls) == 1
    assert custom_play_calls[0].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        "item_id": "book_99",
    }

    await player.async_play_media("music", "episode/pod_1/ep_2")
    assert len(custom_play_calls) == 2
    assert custom_play_calls[1].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        "item_id": "pod_1",
        "episode_id": "ep_2",
    }

    await player.async_play_media("music", "in_progress/pod_3/ep_4")
    assert len(custom_play_calls) == 3
    assert custom_play_calls[2].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        "item_id": "pod_3",
        "episode_id": "ep_4",
    }


async def test_virtual_player_browse_media(hass: HomeAssistant) -> None:
    """Test async_browse_media opens the Audiobookshelf library root."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_browse"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    browser = await player.async_browse_media()

    assert browser.title == "Audiobookshelf"
    assert browser.media_content_id == ""
    assert [child.media_content_id for child in browser.children or []] == [
        "continue_listening",
        "audiobooks",
        "podcasts",
    ]


async def test_virtual_player_lifecycle_and_restore(hass: HomeAssistant) -> None:
    """Test state restoration and reactive state change handling."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"

    listeners: list[Callable[[], None]] = []

    def capture_listener(cb: Callable[[], None]) -> MagicMock:
        listeners.append(cb)
        return MagicMock()

    coordinator = MagicMock(spec=AbstpDataUpdateCoordinator)
    coordinator.client = client
    coordinator.last_update_success = True
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    coordinator.async_add_listener = capture_listener

    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_restore"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    _seed_restore_state(
        hass,
        [
            State(
                "media_player.abstp_speaker",
                STATE_PLAYING,
                {
                    "media_title": "Restored Title",
                    "media_artist": "Restored Artist",
                    "item_id": "restored_book_id",
                    ATTR_PLAYBACK_SPEED: 1.75,
                    "volume_level": 0.6,
                    "is_volume_muted": False,
                },
            )
        ],
    )

    await player.async_added_to_hass()
    assert player.media_title == "Restored Title"
    assert player.media_artist == "Restored Artist"
    assert player.volume_level == 0.6
    assert player.is_volume_muted is False
    assert player.extra_state_attributes is not None
    assert player.extra_state_attributes[ATTR_PLAYBACK_SPEED] == 1.75

    with patch.object(player, "async_write_ha_state") as mock_write:
        for listener in listeners:
            listener()
        mock_write.assert_called()

    await player.async_will_remove_from_hass()


def test_extra_restore_state_data_returns_none(hass: HomeAssistant) -> None:
    """Test restore data is handled explicitly via extra_state_restore."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_restore_none"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )

    assert player.extra_restore_state_data is None


async def test_session_stopped_dispatcher_handles_playback(
    hass: HomeAssistant,
    mock_books: list[MediaItem],
    mock_podcasts: list[MediaItem],
    mock_in_progress: list[InProgressItem],
) -> None:
    """Test dispatcher callback refreshes virtual player state on session stop."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    listeners: list[Callable[[], None]] = []

    def capture_listener(cb: Callable[[], None]) -> MagicMock:
        listeners.append(cb)
        return MagicMock()

    coordinator = MagicMock(spec=AbstpDataUpdateCoordinator)
    coordinator.client = client
    coordinator.last_update_success = True
    coordinator.data = AbstpData(
        healthy=True,
        books=mock_books,
        podcasts=mock_podcasts,
        in_progress=mock_in_progress,
    )
    coordinator.async_add_listener = capture_listener

    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_session_stopped"
    entry.options = {}
    entry.data = {}
    hass.states.async_set("media_player.speaker", STATE_PLAYING)

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    _seed_restore_state(hass, [])
    await player.async_added_to_hass()

    with patch.object(player, "async_write_ha_state") as mock_write:
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        async_dispatcher_send(
            hass, f"{DOMAIN}_session_stopped_{player.target_entity_id}"
        )
        await hass.async_block_till_done()

    mock_write.assert_called()

    await player.async_will_remove_from_hass()


async def test_media_play_includes_speed_and_position(
    hass: HomeAssistant,
) -> None:
    """Test async_media_play passes configured speed and current position."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_play_speed"
    entry.options = {}
    entry.data = {}
    hass.states.async_set("media_player.speaker", STATE_IDLE)

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)
    for attr, val in (
        ("_item_id", "book_1"),
        ("_playback_speed", 1.5),
        ("_attr_media_position", 77),
    ):
        setattr(player, attr, val)

    custom_play_calls = _mock_service(hass, DOMAIN, SERVICE_PLAY)

    await player.async_media_play()

    assert custom_play_calls[0].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        ATTR_ITEM_ID: "book_1",
        ATTR_SPEED: 1.5,
        ATTR_CURRENT_TIME: 77.0,
    }


async def test_media_play_pause_stops_while_playing(hass: HomeAssistant) -> None:
    """Test play_pause delegates to stop when player is already playing."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_play_pause"
    entry.options = {}
    entry.data = {}

    hass.states.async_set(
        "media_player.speaker",
        STATE_PLAYING,
        {"supported_features": int(MediaPlayerEntityFeature.STOP)},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)
    for attr, val in (("_attr_state", MediaPlayerState.PLAYING),):
        setattr(player, attr, val)

    stop_calls = _mock_service(hass, "media_player", "media_stop")
    with patch.object(tracker, "async_stop_session_for_entity", new_callable=AsyncMock):
        await player.async_media_play_pause()

    assert len(stop_calls) == 1
    assert stop_calls[0].data == {ATTR_ENTITY_ID: "media_player.speaker"}
    assert player.state == MediaPlayerState.IDLE


async def test_media_stop_uses_session_position(hass: HomeAssistant) -> None:
    """Test stop uses estimated session position when session is active."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_stop_session"
    entry.options = {}
    entry.data = {}

    hass.states.async_set(
        "media_player.talker",
        STATE_PLAYING,
        {"supported_features": int(MediaPlayerEntityFeature.STOP)},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.talker",
    )
    _attach_player_to_hass(player, hass)
    tracker.register_session(
        entity_id="media_player.talker",
        session_id="sess_stop_pos",
        item_id="book_1",
        episode_id=None,
        speed=1.0,
        initial_position=30.0,
    )

    stop_session_mock = AsyncMock(return_value=True)
    client.async_stop_session = stop_session_mock
    with patch.object(tracker, "estimate_current_position", return_value=91.0):
        await player.async_media_stop()

    assert player.media_position == 91
    stop_session_mock.assert_awaited_once_with("sess_stop_pos")


async def test_media_stop_uses_stored_position_without_session(
    hass: HomeAssistant,
) -> None:
    """Test stop falls back to stored media position when no session exists."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_stop_stored"
    entry.options = {}
    entry.data = {}

    hass.states.async_set(
        "media_player.talker",
        STATE_PLAYING,
        {"supported_features": int(MediaPlayerEntityFeature.STOP)},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.talker",
    )
    _attach_player_to_hass(player, hass)
    for attr, val in (("_attr_media_position", 33),):
        setattr(player, attr, val)

    with patch.object(tracker, "async_stop_session_for_entity", new_callable=AsyncMock):
        await player.async_media_stop()

    assert player.media_position == 33


async def test_media_stop_without_stop_or_pause_feature(hass: HomeAssistant) -> None:
    """Test stop still terminates tracker session when target lacks controls."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_stop_none"
    entry.options = {}
    entry.data = {}

    hass.states.async_set(
        "media_player.talker",
        STATE_PLAYING,
        {"supported_features": 0},
    )

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.talker",
    )
    _attach_player_to_hass(player, hass)

    stop_calls = _mock_service(hass, "media_player", "media_stop")
    pause_calls = _mock_service(hass, "media_player", "media_pause")
    with patch.object(
        tracker, "async_stop_session_for_entity", new_callable=AsyncMock
    ) as mock_stop:
        await player.async_media_stop()

    assert len(stop_calls) == 0
    assert len(pause_calls) == 0
    mock_stop.assert_called_once_with("media_player.talker")


async def test_media_stop_missing_target_state_skips_service(
    hass: HomeAssistant,
) -> None:
    """Test stop skips dispatching services when target player state is absent."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_stop_missing_state"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.missing",
    )
    _attach_player_to_hass(player, hass)

    stop_calls = _mock_service(hass, "media_player", "media_stop")
    pause_calls = _mock_service(hass, "media_player", "media_pause")
    with patch.object(
        tracker, "async_stop_session_for_entity", new_callable=AsyncMock
    ) as mock_stop:
        await player.async_media_stop()

    assert len(stop_calls) == 0
    assert len(pause_calls) == 0
    mock_stop.assert_called_once_with("media_player.missing")


async def test_media_seek_with_episode_id(hass: HomeAssistant) -> None:
    """Test seek forwards episode id together with item id."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_seek_episode"
    entry.options = {}
    entry.data = {}
    hass.states.async_set("media_player.speaker", STATE_IDLE)

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)
    for attr, val in (
        ("_item_id", "pod_1"),
        ("_episode_id", "ep_2"),
        ("_attr_state", MediaPlayerState.PLAYING),
    ):
        setattr(player, attr, val)

    custom_play_calls = _mock_service(hass, DOMAIN, SERVICE_PLAY)

    await player.async_media_seek(60.0)

    assert custom_play_calls[-1].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        ATTR_ITEM_ID: "pod_1",
        ATTR_EPISODE_ID: "ep_2",
        ATTR_CURRENT_TIME: 60.0,
    }


async def test_media_seek_forwards_to_media_seek_without_item(
    hass: HomeAssistant,
) -> None:
    """Test seek falls back to generic media_seek when no item is selected."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_seek_forward"
    entry.options = {}
    entry.data = {}
    hass.states.async_set("media_player.speaker", STATE_IDLE)

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    seek_calls = _mock_service(hass, "media_player", "media_seek")

    await player.async_media_seek(25.0)

    assert seek_calls[0].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        "seek_position": 25.0,
    }


async def test_play_media_includes_speed(hass: HomeAssistant) -> None:
    """Test tracking-play media call passes configured playback speed."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_play_media_speed"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)
    for attr, val in (("_playback_speed", 2.0),):
        setattr(player, attr, val)

    custom_play_calls = _mock_service(hass, DOMAIN, SERVICE_PLAY)

    await player.async_play_media("music", "in_progress/book_9/ep_7")

    assert custom_play_calls[0].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        ATTR_ITEM_ID: "book_9",
        ATTR_EPISODE_ID: "ep_7",
        ATTR_SPEED: 2.0,
    }


async def test_play_media_resolves_media_source(hass: HomeAssistant) -> None:
    """Test external media-source URLs are resolved and forwarded to target."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_ms_resolve"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    resolved = MagicMock()
    resolved.url = "http://audio.example.com/stream.mp3"
    resolved.mime_type = "audio/mpeg"
    with (
        patch(
            "custom_components.abstp_controller.media_player.media_source.is_media_source_id",
            return_value=True,
        ),
        patch(
            "custom_components.abstp_controller.media_player.media_source.async_resolve_media",
            new_callable=AsyncMock,
            return_value=resolved,
        ),
    ):
        play_media_calls = _mock_service(hass, "media_player", "play_media")
        await player.async_play_media("music", "media-source://audio/stream")

    assert play_media_calls[0].data == {
        ATTR_ENTITY_ID: "media_player.speaker",
        "media_content_id": "http://audio.example.com/stream.mp3",
        "media_content_type": "audio/mpeg",
    }


@pytest.mark.parametrize(
    "raw_targets",
    [
        "media_player.bedroom",
        42,
    ],
)
async def test_async_setup_entry_handles_non_list_targets(
    hass: HomeAssistant,
    raw_targets: object,
) -> None:
    """Test setup normalizes string targets and ignores unsupported types."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    tracker = SessionTracker(hass, client)

    entry = MagicMock(spec=ConfigEntry)
    entry_id = "test_entry_non_list_targets"
    entry.entry_id = entry_id
    entry.domain = DOMAIN
    entry.disabled_by = None
    entry.options = {CONF_TARGET_PLAYERS: raw_targets}
    entry.data = {}

    hass.data[DOMAIN] = {entry_id: {"coordinator": coordinator, "tracker": tracker}}
    hass.states.async_set("media_player.bedroom", STATE_IDLE)

    added: list[Entity] = []

    def add_entities(new: Iterable[Entity], update_before_add: bool = False) -> None:
        _ = update_before_add
        added.extend(new)

    with patch.object(hass.config_entries, "async_get_entry", return_value=entry):
        await async_setup_entry(hass, entry, cast("AddEntitiesCallback", add_entities))

    if isinstance(raw_targets, str):
        assert len(added) == 1
        assert isinstance(added[0], AbstpVirtualMediaPlayer)
        assert added[0].target_entity_id == "media_player.bedroom"
    else:
        assert len(added) == 0


async def test_restore_numeric_attributes_and_episode_id(
    hass: HomeAssistant,
) -> None:
    """Test restore path accepts numeric duration, position, and episode id."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"
    listeners: list[Callable[[], None]] = []

    def capture_listener(cb: Callable[[], None]) -> MagicMock:
        listeners.append(cb)
        return MagicMock()

    coordinator = MagicMock(spec=AbstpDataUpdateCoordinator)
    coordinator.client = client
    coordinator.last_update_success = True
    coordinator.data = AbstpData(healthy=True, books=[], podcasts=[])
    coordinator.async_add_listener = capture_listener

    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_restore_numeric"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    _seed_restore_state(
        hass,
        [
            State(
                player.entity_id,
                STATE_PLAYING,
                {
                    "media_duration": 100.5,
                    "media_position": 42.0,
                    ATTR_ITEM_ID: "item_xyz",
                    ATTR_EPISODE_ID: "ep_restored",
                    ATTR_PLAYBACK_SPEED: 1.25,
                },
            )
        ],
    )
    await player.async_added_to_hass()

    assert player.media_duration == 100
    assert player.media_position == 42
    assert player.extra_state_attributes is not None
    assert player.extra_state_attributes["episode_id"] == "ep_restored"
    assert player.extra_state_attributes["item_id"] == "item_xyz"

    await player.async_will_remove_from_hass()


async def test_extra_state_attributes_include_series_metadata(
    hass: HomeAssistant,
) -> None:
    """Test extra state attributes expose series and sequence when available."""
    client = MagicMock(spec=AbstpApiClient)
    client.base_url = "http://abstp.example.com:8099"

    coordinator = AbstpDataUpdateCoordinator(hass, client)
    coordinator.data = AbstpData(
        healthy=True,
        books=[
            MediaItem(
                id="book_series_1",
                title="Dune Messiah",
                author="Frank Herbert",
                media_type="book",
                series="Dune",
                series_id="ser_1",
                sequence="2",
                sequence_num=2.0,
                duration=30000.0,
            )
        ],
        podcasts=[],
        in_progress=[
            InProgressItem(
                id="book_series_in_progress",
                title="Children of Dune",
                author="Frank Herbert",
                media_type="book",
                current_time=500.0,
                duration=32000.0,
                progress=500.0,
                series="Dune",
                series_id="ser_1",
                sequence="3",
                sequence_num=3.0,
            )
        ],
    )
    tracker = SessionTracker(hass, client)
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "test_entry_series"
    entry.options = {}
    entry.data = {}

    player = AbstpVirtualMediaPlayer(
        coordinator=coordinator,
        tracker=tracker,
        entry=entry,
        target_entity_id="media_player.speaker",
    )
    _attach_player_to_hass(player, hass)

    for name, value in (
        ("_item_id", "book_series_in_progress"),
        ("_episode_id", None),
    ):
        setattr(player, name, value)
    player.update_state_attributes()
    attrs = player.extra_state_attributes
    assert attrs is not None
    assert attrs["series"] == "Dune"
    assert attrs["sequence"] == "3"

    for name, value in (
        ("_item_id", "book_series_1"),
        ("_episode_id", None),
    ):
        setattr(player, name, value)
    player.update_state_attributes()
    attrs = player.extra_state_attributes
    assert attrs is not None
    assert attrs["series"] == "Dune"
    assert attrs["sequence"] == "2"

    for name, value in (("_item_id", None),):
        setattr(player, name, value)
    player.update_state_attributes()
    attrs = player.extra_state_attributes
    assert attrs is not None
    assert "series" not in attrs
    assert "sequence" not in attrs
