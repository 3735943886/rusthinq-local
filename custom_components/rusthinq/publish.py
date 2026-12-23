"""The appliances on Home Assistant's MQTT broker, for IL consumers elsewhere (such as the IL Device app of Homey).

Off unless the entry's `CONF_PUBLISH_MQTT` option is on. What the in-process transport carries is published to the broker
of Home Assistant's `mqtt` integration under the same topics, and the commands other consumers publish there
(`<prefix>/<device>/<prop>/set`) go into the transport, where `client.ManagementClient` takes them as it takes this
integration's own. The topics retained on the broker are stored, so that one that goes away is cleared there even if the
broker is unreachable then, or Home Assistant restarts in between. The daemon keeps no broker of its own (`[external_mqtt]` stays out of `config.toml`), so there are no
credentials to store.

A descriptor's `label` is the name a person calls the device (il.md): the name given to it in Home Assistant if there is
one, else what `client` put there, its name in the LG account.

The topics are those the daemon publishes to a broker of its own, so a descriptor is on `<prefix>/<device>/descriptor`
(il-mqtt.md, implementation extensions). The connection is Home Assistant's, whose Last Will is not ours to set: if
Home Assistant is cut off without stopping, the presence stays `online`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components import mqtt
from homeassistant.core import Event, HassJob, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from ildevice_ha.core.topics import descriptor_id
from ildevice_ha.mqtt_transport import HaMqttTransport

from .client import SOURCE
from .const import DOMAIN

if TYPE_CHECKING:
    from collections.abc import Callable, Container, Coroutine

    from ildevice_ha.core.memory import InProcessTransport
    from ildevice_ha.core.transport import Message

_LOGGER = logging.getLogger(__name__)

STOP_TIMEOUT = 5
"""Seconds to wait for the broker to take the last publications when the entry stops."""


STORAGE_VERSION = 1
SAVE_DELAY = 1


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, str]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.published")


def _connected(hass: HomeAssistant) -> bool:
    if not mqtt.mqtt_config_entry_enabled(hass):
        return False
    try:
        return mqtt.is_connected(hass)
    except KeyError:  # enabled, but not set up
        return False


def presence_topic(prefix: str) -> str:
    return f"{prefix}/_producer/{SOURCE}"


def _stage(topic: str, prefix: str) -> int:
    """When a topic is cleared: the values, then the descriptors (il-mqtt.md M-11), then the presence."""
    if topic == presence_topic(prefix):
        return 2
    return 0 if descriptor_id(topic, prefix) is None else 1


async def _clear(broker: HaMqttTransport, topics: dict[str, str], kept: Container[str] = ()) -> None:
    """Clear on the broker the `topics` (with their prefixes) that are not in `kept`, and drop those that were cleared.

    A descriptor waits until every value of its device is cleared, and a presence until everything under its prefix is:
    a value without a descriptor would stay unseen, and a device without a presence would seem to be reachable.

    Home Assistant only logs a missing acknowledgement, and ignores a negative one (MQTT 5): a removal the broker
    refuses that way counts as done."""
    def under(base: str, before: int) -> bool:
        return any(t.startswith(f"{base}/") and t not in kept and _stage(t, p) < before for t, p in topics.items())

    async def clear(topic: str) -> None:
        if topic in kept:  # published again meanwhile
            return
        prefix = topics.pop(topic)  # now, not once acknowledged: it may be published again before that
        try:
            await broker.publish(topic, "", qos=1, retain=True)
        except BaseException as err:
            topics.setdefault(topic, prefix)
            if not isinstance(err, HomeAssistantError):
                raise
            _LOGGER.debug("could not clear %s: %s", topic, err)

    for stage in range(3):
        due = []
        for topic, prefix in topics.items():
            if topic in kept or _stage(topic, prefix) != stage:
                continue
            base = prefix if stage == 2 else f"{prefix}/{descriptor_id(topic, prefix)}"
            if stage == 0 or not under(base, stage):
                due.append(topic)
        await asyncio.gather(*(clear(topic) for topic in due))


class MqttPublisher:
    def __init__(self, hass: HomeAssistant, entry_id: str, transport: InProcessTransport, prefix: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._transport = transport
        self._prefix = prefix
        self._broker = HaMqttTransport(hass)
        self._connected = False
        self._unsubscribe: list[Callable[[], None]] = []
        self._taking_commands = False
        self._sending: set[asyncio.Task] = set()
        self._store = _store(hass, entry_id)
        self._topics: dict[str, str] = {}
        """The topics retained on the broker by this publisher, now or before a restart, with the prefix they are under
        (a reset can change it)."""
        self._clearing = asyncio.Lock()

    async def start(self) -> None:
        """Follow the broker's connection, now or whenever the MQTT integration is there: neither a missing nor an
        unreachable broker holds up the appliances."""
        hass = self._hass
        if not mqtt.mqtt_config_entry_enabled(hass):
            _LOGGER.warning("the MQTT integration is not available; the appliances are not published to MQTT")
        self._topics = await self._store.async_load() or {}
        # One by one, so that `async_stop` undoes a start that fails halfway.
        self._unsubscribe.append(mqtt.async_subscribe_connection_status(hass, self._on_connection))
        self._unsubscribe.append(hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._on_device_updated))
        # Before Home Assistant's stop event, on which `mqtt` disconnects.
        self._unsubscribe.append(
            hass.async_add_shutdown_job(HassJob(self._shut_down, f"{DOMAIN} mqtt publisher stop")))
        self._unsubscribe.append(await self._transport.subscribe(f"{self._prefix}/#", self._on_publication))
        if not self._connected and _connected(hass):
            self._on_connection(True)

    async def _shut_down(self) -> None:
        await asyncio.sleep(0)  # `async_stop` removes this job, and Home Assistant is iterating over its jobs
        await self.async_stop()

    async def async_stop(self) -> None:
        """Say that rusthinq is gone, then stop. The retained topics stay, as those of any producer that is offline."""
        if not self._unsubscribe:
            return
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        self._taking_commands = False
        self._send(presence_topic(self._prefix), "offline", True)
        if self._sending:
            await asyncio.wait(set(self._sending), timeout=STOP_TIMEOUT)
        for task in (late := set(self._sending)):
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
        await self._store.async_save(self._topics)

    # ---- to the broker -------------------------------------------------------------------

    def _is_command(self, topic: str) -> bool:
        parts = topic[len(self._prefix) + 1:].split("/")
        return len(parts) == 3 and parts[2] == "set"

    @callback
    def _on_publication(self, msg: Message) -> None:
        # A replay of what is retained is left to `_on_connection`.
        if not msg.retain and not self._is_command(msg.topic):
            self._send(msg.topic, msg.payload, msg.topic in self._transport.retained or msg.payload in ("", b""))

    @callback
    def _on_connection(self, connected: bool) -> None:
        """Publish everything again whenever the broker connects: it may have lost its retained topics, and what
        changed while it was unreachable was not sent (il-mqtt.md M-17)."""
        self._connected = connected
        if connected:
            if not self._taking_commands:
                self._taking_commands = True
                self._hass.async_create_task(self._take_commands(), f"{DOMAIN} mqtt commands", eager_start=True)
            self._track(self._clear_vanished())
            for topic, msg in list(self._transport.retained.items()):
                self._send(topic, msg.payload, True)

    @callback
    def _on_device_updated(self, event: Event) -> None:
        if "name_by_user" not in event.data.get("changes", {}):
            return
        device = dr.async_get(self._hass).async_get(event.data["device_id"])
        ids = {ident for domain, ident in device.identifiers if domain == DOMAIN} if device is not None else set()
        for topic, msg in list(self._transport.retained.items()):
            if descriptor_id(topic, self._prefix) in ids:
                self._send(topic, msg.payload, True)

    def _named(self, topic: str, payload: str | bytes) -> str | bytes:
        """A descriptor with the device's name in Home Assistant, if the user gave it one, as its label."""
        if (device_id := descriptor_id(topic, self._prefix)) is None or not payload:
            return payload
        devices = dr.async_entries_for_config_entry(dr.async_get(self._hass), self._entry_id)
        name = next((d.name_by_user for d in devices if (DOMAIN, device_id) in d.identifiers), None)
        if not name:
            return payload
        try:
            document = json.loads(payload)
        except ValueError:
            return payload
        if not isinstance(document, dict):
            return payload
        return json.dumps({**document, "label": name}, ensure_ascii=False)

    @callback
    def _send(self, topic: str, payload: str | bytes, retain: bool) -> None:
        """Publish in the order of the calls: the task runs up to handing the message to the MQTT client at once."""
        if not self._connected:
            return
        if retain and payload in ("", b""):
            self._track(self._clear_vanished())
            return
        if retain and topic not in self._topics:
            self._topics[topic] = self._prefix
            self._store.async_delay_save(self._data, SAVE_DELAY)
        self._track(self._publish(topic, self._named(topic, payload), retain))

    @callback
    def _track(self, coro: Coroutine[Any, Any, None]) -> None:
        task = self._hass.async_create_task(coro, f"{DOMAIN} mqtt publish", eager_start=True)
        if not task.done():
            self._sending.add(task)
            task.add_done_callback(self._sending.discard)

    def _data(self) -> dict[str, str]:
        return dict(self._topics)

    async def _publish(self, topic: str, payload: str | bytes, retain: bool) -> None:
        try:
            await self._broker.publish(topic, payload, qos=1, retain=retain)
        except HomeAssistantError as err:
            _LOGGER.debug("could not publish %s: %s", topic, err)

    async def _clear_vanished(self) -> None:
        """Clear what the transport no longer retains. What fails is tried again with the next one that goes away, and
        on the next connection."""
        async with self._clearing:
            if self._topics.keys() <= self._transport.retained.keys():
                return
            await _clear(self._broker, self._topics, self._transport.retained)
            self._store.async_delay_save(self._data, SAVE_DELAY)

    # ---- from the broker -----------------------------------------------------------------

    async def _take_commands(self) -> None:
        try:
            unsubscribe = await self._broker.subscribe(f"{self._prefix}/+/+/set", self._on_command)
        except HomeAssistantError as err:
            self._taking_commands = False  # again on the next connection
            _LOGGER.warning("could not subscribe to the commands on MQTT: %s", err)
        else:
            if self._unsubscribe:
                self._unsubscribe.append(unsubscribe)
            else:  # stopped while subscribing
                unsubscribe()

    async def _on_command(self, msg: Message) -> None:
        # A retained command would be carried out again at every start (il-mqtt.md M-9). Once stopped, none is taken: a
        # reload of the MQTT integration moves the subscription to its new client, where unsubscribing does not reach.
        if self._taking_commands and not msg.retain and not msg.topic[len(self._prefix) + 1:].startswith("_"):
            await self._transport.publish(msg.topic, msg.payload, qos=1)


async def async_clear(hass: HomeAssistant, entry_id: str, *, forget: bool = False) -> None:
    """Clear what an unloaded entry left retained on the broker: consumers then withdraw the devices.

    What could not be cleared stays stored, for the publisher to clear if the option is turned on again; `forget` drops
    it, for an entry that is removed."""
    store = _store(hass, entry_id)
    left = await store.async_load() or {}
    if left and _connected(hass):
        await _clear(HaMqttTransport(hass), left)
    if left:
        _LOGGER.warning("retained topics could not be cleared from the MQTT broker: %s", ", ".join(sorted(left)))
    if left and not forget:
        await store.async_save(left)
    else:
        await store.async_remove()
