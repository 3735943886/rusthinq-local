"""LG ThinQ appliances through rusthinq, without an MQTT broker.

Home Assistant runs the rusthinq daemon (`embedded.EmbeddedDaemon`); its management API feeds an in-process IL
transport (`client.ManagementClient`), and an ildevice-homeassistant hub embedded on that transport turns the IL
devices into entities registered under this integration. That hub is the `ildevice_ha` package of
ildevice-homeassistant (manifest `requirements`); the IL device integration itself need not be installed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

# The platform modules, and `ildevice_ha.entity` (the hub's entity classes, which import the Home Assistant component
# of each platform), load with this module, in the import executor job that loads the integration. Otherwise forwarding
# the entry imports them in the import executor, behind every other integration's imports while Home Assistant starts.
# `test_the_platform_modules_load_with_the_integration` keeps this list equal to `PLATFORMS`.
import ildevice_ha.entity  # noqa: F401
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.loader import async_get_integration
from ildevice_ha.attach import build_hub
from ildevice_ha.const import CONF_AUTO_ADD, CONF_IL_PREFIX
from ildevice_ha.core.memory import InProcessTransport

from . import (  # noqa: F401
    alarm_control_panel,
    binary_sensor,
    button,
    climate,
    cover,
    event,
    fan,
    humidifier,
    image,
    light,
    lock,
    number,
    panel,
    select,
    sensor,
    siren,
    switch,
    text,
    time,
    vacuum,
    valve,
)
from .client import ManagementClient, ManagementError
from .const import (
    CONF_HTTPS_PORT,
    CONF_MODE,
    CONF_MQTT_PORT,
    CONF_PREFIX,
    CONF_PUBLISH_MQTT,
    CONF_SETTINGS,
    CONF_THINQ1_HTTPS_PORT,
    CONF_THINQ1_PORT,
    DEFAULT_PORTS,
    DOMAIN,
    MODE_EMBEDDED,
    PLATFORMS,
)
from .embedded import DaemonError, EmbeddedDaemon, PortsUnavailable, ports_issue
from .publish import MqttPublisher, async_clear
from .retained import RetainedStore
from .status import DeviceStatus

if TYPE_CHECKING:
    from ildevice_ha.hub import IlHub


@dataclass
class RusthinqData:
    hub: IlHub
    client: ManagementClient
    daemon: EmbeddedDaemon
    status: DeviceStatus
    publisher: MqttPublisher | None


type RusthinqConfigEntry = ConfigEntry[RusthinqData]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    integration = await async_get_integration(hass, DOMAIN)
    await panel.async_setup(hass, str(integration.version))
    return True


def daemon_ports(data) -> dict[str, int]:
    """The appliance-facing ports of an embedded entry, by listener name."""
    ports = {**DEFAULT_PORTS, **{k: v for k, v in data.items() if k in DEFAULT_PORTS}}
    return {"https": ports[CONF_HTTPS_PORT], "mqtt": ports[CONF_MQTT_PORT],
            "thinq1_https": ports[CONF_THINQ1_HTTPS_PORT], "thinq1": ports[CONF_THINQ1_PORT]}


RETIRED_ENTITIES = (
    # The "Drivers" update entity of 0.1.2 and earlier; drivers now move with integration releases.
    ("update", "scripts"),
    # The "Download backup" button of 0.1.3 and earlier: it posted a signed download link in a persistent
    # notification, which every user sees. The backup now comes from an admin-only page (`panel.py`).
    ("button", "backup"),
)


RETIRED_DEVICE_ENTITIES = (
    # Each device's "Driver" problem sensor of 0.1.6rc5 and earlier: it could not tell a missing driver from a failed
    # one. It is now an enum sensor with the same unique id (`status.Driver`).
    ("binary_sensor", "rusthinq-driver"),
)


def _remove_retired_entities(hass: HomeAssistant, entry: RusthinqConfigEntry) -> None:
    registry = er.async_get(hass)
    for platform, suffix in RETIRED_ENTITIES:
        if entity_id := registry.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}-{suffix}"):
            registry.async_remove(entity_id)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if any(entity.domain == platform and entity.unique_id.endswith(f"-{suffix}")
               for platform, suffix in RETIRED_DEVICE_ENTITIES):
            registry.async_remove(entity.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: RusthinqConfigEntry) -> bool:
    """Start the daemon, the hub and the management client, then forward the platforms. A failure to start raises
    `ConfigEntryNotReady`, which Home Assistant retries with backoff and shows.

    While Home Assistant starts, every integration queues its imports on the one import executor thread: on a NanoPi
    R5C, importing `ildevice_ha` and `rusthinq` here waited about 40 s, and with those at module level, forwarding the
    platforms waited about 30 s instead, for this integration's platform modules. All of them load with the
    integration now (above, and `embedded`).
    """
    if entry.data.get(CONF_MODE) != MODE_EMBEDDED:
        raise ConfigEntryError(
            "Connecting to a rusthinq that runs elsewhere is no longer supported: delete this entry and use that "
            "rusthinq's external MQTT with ildevice-homeassistant, or move it in with \"Restore from a backup\""
        )
    prefix = entry.data[CONF_PREFIX]
    daemon = EmbeddedDaemon(hass, ports=daemon_ports(entry.data), prefix=prefix, settings=entry.data.get(CONF_SETTINGS))
    try:
        await daemon.async_start()
    except DaemonError as err:
        await daemon.async_stop()
        if isinstance(err, PortsUnavailable):
            ports_issue(hass, err.problems)
        raise ConfigEntryNotReady(str(err)) from err
    ports_issue(hass, None)
    _remove_retired_entities(hass, entry)

    client: ManagementClient | None = None

    async def stop(_event: Event) -> None:
        # Home Assistant does not unload entries when it stops. The client first: once the daemon is gone, its
        # reconnect loop would try again on Home Assistant's HTTP session, which closes right after this event.
        if client is not None:
            await client.stop()
        await daemon.async_stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop))

    transport = InProcessTransport()
    # Every device of a rusthinq is the user's own appliance: add it, never offer it (ildevice's offers would go to
    # the ildevice domain, not this one).
    hub = build_hub(hass, {CONF_IL_PREFIX: prefix, CONF_AUTO_ADD: True}, transport, DOMAIN, entry.entry_id)
    retained = RetainedStore(hass, entry.entry_id, transport, prefix)
    await retained.async_restore()
    client = ManagementClient(async_get_clientsession(hass), daemon.url, transport, prefix, headers=daemon.headers)
    entry.async_on_unload(await retained.start(client))
    status = DeviceStatus(hass, entry, client)
    entry.async_on_unload(status.start())
    publisher = None
    if entry.options.get(CONF_PUBLISH_MQTT):
        publisher = MqttPublisher(hass, entry.entry_id, transport, prefix)
    entry.runtime_data = RusthinqData(hub, client, daemon, status, publisher)
    try:
        # Before the platforms: the hub and `DeviceStatus` hold their entities until each platform is registered.
        await hub.async_start()
        await client.start()
        if publisher is not None:
            await publisher.start()
    except Exception as err:
        if publisher is not None:
            await publisher.async_stop()
        await client.stop()
        await hub.async_stop()
        await daemon.async_stop()
        raise ConfigEntryNotReady(f"could not start: {err}") from err
    # Last, as Home Assistant expects, so a failure above never leaves platforms set up.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RusthinqConfigEntry) -> bool:
    data = entry.runtime_data
    await data.client.stop()
    if data.publisher is not None:
        await data.publisher.async_stop()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await data.hub.async_stop()
    await data.daemon.async_stop()
    return unloaded


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: RusthinqConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Deleting an appliance forgets it in rusthinq too, and clears what is retained of it. One that is connected
    would come right back, so it is refused until the appliance is off or gone. The rusthinq device stays."""
    devices = {ident for domain, ident in device_entry.identifiers if domain == DOMAIN}
    if entry.entry_id in devices or entry.state is not ConfigEntryState.LOADED:
        return False
    client = entry.runtime_data.client
    if not client.connected.is_set():
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_connected")
    name = device_entry.name_by_user or device_entry.name or ", ".join(sorted(devices))
    for device in devices:
        if (client.devices.get(device) or {}).get("online"):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="device_online",
                                     translation_placeholders={"name": name})
    for device in devices:
        if device in client.devices:
            try:
                await client.forget(device)
            except ManagementError as err:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="forget_failed",
                                         translation_placeholders={"name": name, "error": str(err)}) from err
        await client.clear(device)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: RusthinqConfigEntry) -> None:
    await async_clear(hass, entry.entry_id, forget=True)
    await RetainedStore.async_remove(hass, entry.entry_id)
