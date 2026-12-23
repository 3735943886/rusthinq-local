"""The appliances published to Home Assistant's MQTT broker, and commands taken from it (`publish.py`).

The broker is a stand-in with MQTT's retained messages (`InProcessTransport`), behind the functions of Home Assistant's
`mqtt` integration that `publish.py` and `HaMqttTransport` call."""

import asyncio
import json

import pytest
from conftest import AC, EMBEDDED
from homeassistant.components import mqtt
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from ildevice_ha.core.memory import InProcessTransport
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rusthinq import config_flow, publish
from custom_components.rusthinq.const import DOMAIN, MODE_EMBEDDED

DESCRIPTOR = f"rusthinq/{AC}/descriptor"
PRESENCE = "rusthinq/_producer/rusthinq"
DEFAULT_DNS = ["https://1.1.1.1/dns-query", "https://8.8.8.8/dns-query"]


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    return


class Broker(InProcessTransport):
    def __init__(self) -> None:
        super().__init__(record_published=True)
        self.available = True
        self.connected = True
        self.listeners: list = []
        self.refused: set[str] = set()
        self.acknowledged = asyncio.Event()
        self.acknowledged.set()

    def connection(self, connected: bool) -> None:
        self.connected = connected
        for listener in list(self.listeners):
            listener(connected)

    def value(self, topic: str) -> str | None:
        msg = self.retained.get(topic)
        return None if msg is None else msg.payload


@pytest.fixture
def broker(monkeypatch) -> Broker:
    broker = Broker()

    async def publish(hass, topic, payload, qos=0, retain=False):
        if not broker.connected or topic in broker.refused:
            raise HomeAssistantError("not connected")
        await broker.publish(topic, payload, qos, retain)
        await broker.acknowledged.wait()

    async def subscribe(hass, topic, handler, qos=0, encoding="utf-8"):
        return await broker.subscribe(topic, handler, qos)

    def status(hass, listener):
        broker.listeners.append(listener)
        return lambda: broker.listeners.remove(listener)

    monkeypatch.setattr(mqtt, "async_publish", publish)
    monkeypatch.setattr(mqtt, "async_subscribe", subscribe)
    monkeypatch.setattr(mqtt, "async_subscribe_connection_status", status)
    def is_connected(hass):
        if not broker.available:
            raise KeyError("mqtt")
        return broker.connected

    monkeypatch.setattr(mqtt, "is_connected", is_connected)
    monkeypatch.setattr(mqtt, "mqtt_config_entry_enabled", lambda hass: broker.available)
    monkeypatch.setattr(config_flow, "mqtt_config_entry_enabled", lambda hass: broker.available)
    return broker


async def eventually(hass, check, timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)
            await hass.async_block_till_done()


async def setup(hass, *, publish: bool = True) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED,
                            options={"publish_mqtt": True} if publish else {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def label(broker) -> str | None:
    return json.loads(broker.value(DESCRIPTOR) or "{}").get("label")


async def save(hass, entry, publish: bool):
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "settings"})
    return await hass.config_entries.options.async_configure(
        form["flow_id"],
        {"publish_mqtt": publish, "advanced": {"system_resolver": False, "bridge_dns": DEFAULT_DNS}},
    )


async def test_nothing_is_published_unless_the_option_is_on(hass, air_conditioner, broker):
    entry = await setup(hass, publish=False)
    await eventually(hass, lambda: entry.runtime_data.client.descriptor(AC))
    await hass.async_block_till_done()
    assert broker.published == []
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_appliances_are_retained_on_the_broker_and_follow_changes(hass, air_conditioner, broker):
    entry = await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR) and broker.value(PRESENCE) == "online")
    transport = entry.runtime_data.publisher._transport
    await eventually(hass, lambda: {t: m.payload for t, m in broker.retained.items()}
                     == {t: m.payload for t, m in transport.retained.items()})

    await air_conditioner.output(AC, f"rusthinq/{AC}/target", "22")
    await eventually(hass, lambda: broker.value(f"rusthinq/{AC}/target") == "22")

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert broker.value(PRESENCE) == "offline"
    assert broker.value(DESCRIPTOR), "an unload is not a removal"
    assert broker.listeners == [] and broker._subs == []


async def test_a_command_from_the_broker_reaches_the_driver_once(hass, air_conditioner, broker):
    await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR))
    await broker.publish(f"rusthinq/{AC}/target/set", b"23", 1, False)
    await eventually(hass, lambda: air_conditioner.invokes)
    await hass.async_block_till_done()
    assert [(device, json.loads(body["input"])) for device, body in air_conditioner.invokes] == [
        (AC, {"prop": "target", "value": "23"})]
    assert [t for t, *_ in broker.published if t.endswith("/set")] == [f"rusthinq/{AC}/target/set"], "not echoed"


async def test_a_retained_command_is_not_carried_out(hass, air_conditioner, broker):
    await broker.publish(f"rusthinq/{AC}/target/set", b"23", 1, True)
    await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR))
    await hass.async_block_till_done()
    assert air_conditioner.invokes == []


async def test_this_integrations_own_commands_are_not_published(hass, air_conditioner, broker):
    entry = await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR))
    await entry.runtime_data.publisher._transport.publish(f"rusthinq/{AC}/target/set", "21", qos=1)
    await eventually(hass, lambda: air_conditioner.invokes)
    assert not [t for t, *_ in broker.published if t.endswith("/set")]


async def test_a_reject_is_published_without_being_retained(hass, air_conditioner, broker):
    await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR))
    air_conditioner.devices[AC].update(online=False, generation=None, scriptGeneration=None, mapped=False)
    await air_conditioner.drop_sockets()
    await broker.publish(f"rusthinq/{AC}/target/set", b"23", 1, False)
    await eventually(hass, lambda: [p for p in broker.published if p[0] == f"rusthinq/{AC}/reject"])
    assert [p[3] for p in broker.published if p[0] == f"rusthinq/{AC}/reject"] == [False]


async def test_the_label_is_the_name_in_home_assistant_then_the_lg_name(hass, air_conditioner, broker):
    air_conditioner.devices[AC]["name"] = "서재 에어컨"
    entry = await setup(hass)
    await eventually(hass, lambda: label(broker) == "서재 에어컨")
    registry = dr.async_get(hass)
    device = next(d for d in dr.async_entries_for_config_entry(registry, entry.entry_id)
                  if (DOMAIN, AC) in d.identifiers)
    registry.async_update_device(device.id, name_by_user="Study")
    await eventually(hass, lambda: label(broker) == "Study")

    await air_conditioner.drop_sockets()  # a new presentation keeps it
    await hass.async_block_till_done()
    broker.connection(True)
    await hass.async_block_till_done()
    assert label(broker) == "Study"

    registry.async_update_device(device.id, name_by_user=None)
    await eventually(hass, lambda: label(broker) == "서재 에어컨")


async def test_everything_is_published_again_when_the_broker_reconnects(hass, air_conditioner, broker):
    entry = await setup(hass)
    transport = entry.runtime_data.publisher._transport
    await eventually(hass, lambda: broker.value(f"rusthinq/{AC}/target"))
    broker.connection(False)
    gone = f"rusthinq/{AC}/fan"
    kept_on_broker = dict(broker.retained)
    await transport.publish(gone, "", qos=1, retain=True)
    await transport.publish(f"rusthinq/{AC}/target", "25", qos=1, retain=True)
    await hass.async_block_till_done()
    assert broker.retained == kept_on_broker

    del broker.retained[DESCRIPTOR]  # as a broker that restarted without its retained messages
    broker.connection(True)
    await eventually(hass, lambda: broker.value(DESCRIPTOR))
    await hass.async_block_till_done()
    assert broker.value(f"rusthinq/{AC}/target") == "25"
    assert broker.value(gone) is None


async def test_without_an_mqtt_client_the_appliances_still_work(hass, air_conditioner, broker, caplog):
    broker.available = False
    entry = await setup(hass)
    await eventually(hass, lambda: entry.runtime_data.client.descriptor(AC))
    await eventually(hass, lambda: "not published to MQTT" in caplog.text)
    assert broker.published == []

    broker.available = True  # the MQTT integration is set up later
    broker.connection(True)
    await eventually(hass, lambda: broker.value(DESCRIPTOR) and broker.value(PRESENCE) == "online")
    await broker.publish(f"rusthinq/{AC}/target/set", b"23", 1, False)
    await eventually(hass, lambda: air_conditioner.invokes)
    broker.connection(True)
    await hass.async_block_till_done()
    assert len(broker._subs) == 1, "one command subscription"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert broker._subs == []


async def test_a_removal_the_broker_did_not_take_is_made_up_for(hass, air_conditioner, broker):
    entry = await setup(hass)
    fan = f"rusthinq/{AC}/fan"
    await eventually(hass, lambda: broker.value(fan))
    broker.connected = False  # lost, but the disconnection is not known yet
    await entry.runtime_data.publisher._transport.publish(fan, "", qos=1, retain=True)
    await hass.async_block_till_done()
    assert broker.value(fan)
    broker.connection(True)
    await hass.async_block_till_done()
    assert broker.value(fan) is None


async def test_a_removal_while_the_broker_is_away_survives_a_reload(hass, air_conditioner, broker):
    entry = await setup(hass)
    fan = f"rusthinq/{AC}/fan"
    await eventually(hass, lambda: broker.value(fan) and broker.value(PRESENCE) == "online")
    broker.connection(False)
    await entry.runtime_data.client.clear(AC)
    air_conditioner.devices.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert broker.value(fan) and broker.value(DESCRIPTOR)
    broker.published.clear()
    broker.connection(True)
    await hass.async_block_till_done()
    assert not [t for t in broker.retained if t.startswith(f"rusthinq/{AC}/")]
    assert [t for t, payload, *_ in broker.published if payload == ""][-1] == DESCRIPTOR


async def test_no_command_is_taken_once_stopped(hass, air_conditioner, broker):
    entry = await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR))
    publisher = entry.runtime_data.publisher
    [(_, handler)] = broker._subs  # as the MQTT integration keeps it on its new client after a reload
    sent = []
    await publisher._transport.subscribe("rusthinq/+/+/set", sent.append)
    await publisher.async_stop()
    broker._subs.append(("rusthinq/+/+/set", handler))
    await broker.publish(f"rusthinq/{AC}/target/set", b"23", 1, False)
    await hass.async_block_till_done()
    assert sent == []


async def test_a_value_that_is_not_cleared_keeps_its_descriptor_until_the_next_time(hass, air_conditioner, broker):
    entry = await setup(hass)
    fan = f"rusthinq/{AC}/fan"
    await eventually(hass, lambda: broker.value(fan) and broker.value(PRESENCE) == "online")
    broker.refused = {fan}
    assert (await save(hass, entry, False))["type"] == "create_entry"
    await eventually(hass, lambda: entry.state.value == "loaded" and entry.runtime_data.publisher is None)
    assert set(broker.retained) == {fan, DESCRIPTOR, PRESENCE}
    broker.refused = set()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert broker.retained == {}


@pytest.mark.parametrize("live", [True, False])
async def test_a_descriptor_stays_while_a_value_is_not_cleared(hass, air_conditioner, broker, live):
    entry = await setup(hass)
    fan = f"rusthinq/{AC}/fan"
    await eventually(hass, lambda: broker.value(fan) and broker.value(PRESENCE) == "online")
    if not live:
        broker.connection(False)
    broker.refused = {fan}
    await entry.runtime_data.client.clear(AC)
    if not live:
        broker.connection(True)
    await hass.async_block_till_done()
    assert {t for t in broker.retained if t.startswith(f"rusthinq/{AC}/")} == {DESCRIPTOR, fan}
    broker.refused = set()
    broker.connection(True)
    await hass.async_block_till_done()
    assert not [t for t in broker.retained if t.startswith(f"rusthinq/{AC}/")]


async def test_presence_stays_while_a_descriptor_is_not_cleared(hass, air_conditioner, broker):
    entry = await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR) and broker.value(PRESENCE) == "online")
    broker.refused = {DESCRIPTOR}
    assert (await save(hass, entry, False))["type"] == "create_entry"
    await eventually(hass, lambda: entry.state.value == "loaded" and entry.runtime_data.publisher is None)
    assert {t: m.payload for t, m in broker.retained.items() if t != DESCRIPTOR} == {PRESENCE: "offline"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_topics_left_under_an_earlier_prefix_are_cleared_in_order(hass, hass_storage, air_conditioner, broker):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED, options={"publish_mqtt": True})
    value, descriptor, presence = "a/old/x/target", "a/old/x/descriptor", "a/old/_producer/rusthinq"
    for topic in (presence, descriptor, value):
        await broker.publish(topic, "1", 1, True)
    key = f"rusthinq.{entry.entry_id}.published"
    hass_storage[key] = {"version": 1, "key": key, "data": dict.fromkeys((presence, descriptor, value), "a/old")}
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await eventually(hass, lambda: broker.value(DESCRIPTOR) and broker.value(presence) is None)
    assert [t for t, payload, *_ in broker.published if payload == ""][:3] == [value, descriptor, presence]


async def test_a_value_that_comes_back_at_once_is_kept(hass, air_conditioner, broker):
    entry = await setup(hass)
    fan = f"rusthinq/{AC}/fan"
    await eventually(hass, lambda: broker.value(fan))
    transport = entry.runtime_data.publisher._transport
    await transport.publish(fan, "", qos=1, retain=True)
    await transport.publish(fan, "low", qos=1, retain=True)
    await hass.async_block_till_done()
    assert broker.value(fan) == "low"
    assert fan in entry.runtime_data.publisher._topics


async def test_a_value_that_comes_back_and_goes_before_the_acknowledgement_is_cleared(hass, air_conditioner, broker):
    entry = await setup(hass)
    fan = f"rusthinq/{AC}/fan"
    await eventually(hass, lambda: broker.value(fan))
    await hass.async_block_till_done()
    transport = entry.runtime_data.publisher._transport
    broker.acknowledged.clear()
    for payload in ("", "low", ""):
        await transport.publish(fan, payload, qos=1, retain=True)
    assert broker.value(fan) == "low"
    broker.acknowledged.set()
    await hass.async_block_till_done()
    assert broker.value(fan) is None
    assert fan not in entry.runtime_data.publisher._topics


async def test_a_clear_cut_off_by_a_stop_is_repeated(hass, air_conditioner, broker, monkeypatch):
    monkeypatch.setattr(publish, "STOP_TIMEOUT", 0.01)
    entry = await setup(hass)
    fan = f"rusthinq/{AC}/fan"
    await eventually(hass, lambda: broker.value(fan))
    await hass.async_block_till_done()
    publisher = entry.runtime_data.publisher
    broker.acknowledged.clear()
    await publisher._transport.publish(fan, "", qos=1, retain=True)
    await publisher.async_stop()
    broker.acknowledged.set()
    assert fan in await publisher._store.async_load()


async def test_deleting_an_appliance_clears_its_values_before_its_descriptor(hass, air_conditioner, broker):
    entry = await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR) and broker.value(f"rusthinq/{AC}/target"))
    await hass.async_block_till_done()
    broker.published.clear()
    await entry.runtime_data.client.clear(AC)
    await hass.async_block_till_done()
    cleared = [t for t, payload, *_ in broker.published if payload == ""]
    assert len(cleared) > 1
    assert cleared[-1] == DESCRIPTOR
    assert not [t for t in broker.retained if t.startswith(f"rusthinq/{AC}/")]


async def test_presence_goes_offline_before_mqtt_disconnects(hass, air_conditioner, broker):
    await setup(hass)
    await eventually(hass, lambda: broker.value(PRESENCE) == "online")
    others = []
    from homeassistant.core import HassJob, callback

    hass.async_add_shutdown_job(HassJob(callback(lambda: others.append(1))))
    seen = []
    hass.bus.async_listen_once("homeassistant_stop", lambda _: seen.append(broker.value(PRESENCE)))
    await hass.async_stop(force=True)
    assert seen == ["offline"]
    assert others == [1], "another integration's shutdown job still runs"


async def test_the_option_turns_publishing_on_and_off_and_off_clears_the_broker(hass, air_conditioner, broker):
    entry = await setup(hass, publish=False)
    assert (await save(hass, entry, True))["type"] == "create_entry"
    await eventually(hass, lambda: broker.value(DESCRIPTOR) and broker.value(PRESENCE) == "online")
    assert entry.options == {"publish_mqtt": True}
    assert "settings" not in entry.data

    foreign = "rusthinq/another-daemon/descriptor"
    await broker.publish(foreign, "{}", 1, True)
    assert (await save(hass, entry, False))["type"] == "create_entry"
    await eventually(hass, lambda: entry.state.value == "loaded" and entry.runtime_data.publisher is None)
    assert list(broker.retained) == [foreign]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_option_needs_the_mqtt_integration(hass, broker):
    broker.available = False
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED)
    entry.add_to_hass(hass)
    again = await save(hass, entry, True)
    assert again["errors"] == {"publish_mqtt": "mqtt_missing"}
    assert not entry.options


async def test_removing_the_entry_clears_the_broker(hass, air_conditioner, broker):
    entry = await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR) and broker.value(PRESENCE) == "online")
    broker.published.clear()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert broker.retained == {}
    cleared = [t for t, payload, *_ in broker.published if payload == ""]
    assert cleared[-2:] == [DESCRIPTOR, PRESENCE]


async def test_turning_the_option_off_without_mqtt_says_so(hass, air_conditioner, broker, caplog):
    entry = await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR))
    broker.available = False
    broker.connection(False)
    assert (await save(hass, entry, False))["type"] == "create_entry"
    await eventually(hass, lambda: entry.state.value == "loaded" and entry.runtime_data.publisher is None)
    assert "could not be cleared" in caplog.text
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_publisher_that_cannot_start_stops_the_daemon(hass, air_conditioner, broker, monkeypatch):
    import conftest

    stopped = []

    async def stop(self):
        stopped.append(self)

    async def fail(self):
        raise HomeAssistantError("the store cannot be read")

    monkeypatch.setattr(conftest.StubDaemon, "async_stop", stop)
    monkeypatch.setattr(publish.MqttPublisher, "start", fail)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED, options={"publish_mqtt": True})
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state.value == "setup_retry"
    assert stopped


async def test_a_stop_while_subscribing_to_the_commands_leaves_no_subscription(hass, air_conditioner, broker,
                                                                               monkeypatch):
    gate = asyncio.Event()
    subscribing = asyncio.Event()

    async def subscribe(hass, topic, handler, qos=0, encoding="utf-8"):
        subscribing.set()
        await gate.wait()
        return await broker.subscribe(topic, handler, qos)

    monkeypatch.setattr(mqtt, "async_subscribe", subscribe)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED, options={"publish_mqtt": True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    # Not `eventually`: waiting for Home Assistant's tasks would wait for the subscription held below.
    async with asyncio.timeout(5):
        await subscribing.wait()
    assert await hass.config_entries.async_unload(entry.entry_id)
    gate.set()
    await hass.async_block_till_done()
    assert not [t for t, _ in broker._subs if t == "rusthinq/+/+/set"]


async def test_turning_the_option_off_loads_the_entry_again_whatever_the_clear_raises(hass, air_conditioner, broker,
                                                                                    monkeypatch, caplog):
    entry = await setup(hass)
    await eventually(hass, lambda: broker.value(DESCRIPTOR))

    async def clear(hass, entry_id, *, forget=False):
        raise ValueError("unexpected")

    monkeypatch.setattr(config_flow, "async_clear", clear)
    assert (await save(hass, entry, False))["type"] == "create_entry"
    await eventually(hass, lambda: entry.state.value == "loaded" and entry.runtime_data.publisher is None)
    assert entry.options == {"publish_mqtt": False}
    assert "could not clear the retained topics" in caplog.text
    assert await hass.config_entries.async_unload(entry.entry_id)
