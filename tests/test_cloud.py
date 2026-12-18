"""The LG account (options flow, account sensor) and each device's LG bridge controls."""

import asyncio
import base64
from pathlib import Path

import pytest
from conftest import AC, EMBEDDED, StubDaemon
from homeassistant.components.frontend import DATA_PANELS
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.rusthinq as integration
from custom_components.rusthinq import client as client_module
from custom_components.rusthinq import embedded, migrate
from custom_components.rusthinq.config_flow import dns_server_ok
from custom_components.rusthinq.const import DOMAIN, MODE_EMBEDDED


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(client_module, "STATUS_SETTLE", 0.05)


async def eventually(hass, check, timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.02)
            await hass.async_block_till_done()


def entity(hass, platform: str, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)


def state(hass, platform: str, unique_id: str):
    eid = entity(hass, platform, unique_id)
    return hass.states.get(eid) if eid else None


async def setup(hass) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await eventually(hass, lambda: state(hass, "binary_sensor", f"{entry.entry_id}-lg-account"))
    return entry


async def test_signing_in_and_out_through_the_options(hass, air_conditioner):
    entry = await setup(hass)
    account = f"{entry.entry_id}-lg-account"
    assert state(hass, "binary_sensor", account).state == STATE_OFF

    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert menu["menu_options"] == ["login", "settings", "backup", "reset"]
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "login"})
    assert form["step_id"] == "login"
    paste = await hass.config_entries.options.async_configure(form["flow_id"], {"country": " kr "})
    assert paste["step_id"] == "login_complete"
    assert paste["description_placeholders"]["sign_in_url"].startswith("https://kr.m.lgaccount.com/")
    done = await hass.config_entries.options.async_configure(
        paste["flow_id"], {"url": "https://kr.m.lgaccount.com/login/iabClose?code=abc"})
    assert done["type"] == "create_entry"
    assert air_conditioner.cloud_calls == [("login", {"country": "KR"}),
                                           ("login/complete", {"url": "https://kr.m.lgaccount.com/login/iabClose?code=abc"})]
    await eventually(hass, lambda: state(hass, "binary_sensor", account).state == STATE_ON)
    assert state(hass, "binary_sensor", account).attributes["country"] == "KR"

    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert menu["menu_options"] == ["logout", "refresh", "settings", "backup", "reset"]
    confirm = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "logout"})
    done = await hass.config_entries.options.async_configure(confirm["flow_id"], {})
    assert done["type"] == "create_entry"
    await eventually(hass, lambda: state(hass, "binary_sensor", account).state == STATE_OFF)


async def test_reset_clears_state_and_reloads_the_entry(hass, air_conditioner):
    entry = await setup(hass)
    directory = Path(hass.config.path(DOMAIN))
    directory.mkdir(exist_ok=True)
    (directory / "ca.key").write_text("old CA")
    (directory / "devices-v2.json").write_text("old ledger")
    (directory / "bin").mkdir(exist_ok=True)
    (directory / "bin" / "rusthinq").write_text("binary")

    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert "reset" in menu["menu_options"]
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "reset"})
    assert form["step_id"] == "reset"
    warning = await hass.config_entries.options.async_configure(form["flow_id"], {"confirm_reset": False})
    assert warning["errors"] == {"base": "reset_required"}
    done = await hass.config_entries.options.async_configure(warning["flow_id"], {"confirm_reset": True})

    assert done["type"] == "create_entry"
    assert entry.state.value == "loaded"
    assert not (directory / "ca.key").exists()
    assert not (directory / "devices-v2.json").exists()
    assert (directory / "bin" / "rusthinq").read_text() == "binary"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def backup_setup(hass):
    entry = await setup(hass)
    directory = Path(hass.config.path(DOMAIN))
    embedded.ensure_ca(directory)
    (directory / "devices-v2.json").write_text('{"entries":[]}')
    (directory / "config.toml").write_text(
        'ca_key = "ca.key"\nca_certificate = "ca.cert"\ndevice_ledger = "devices-v2.json"\n'
    )
    await hass.async_block_till_done()
    return entry


async def test_an_administrator_downloads_the_backup_over_the_websocket(hass, air_conditioner, hass_ws_client):
    entry = await backup_setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "rusthinq/backup"})
    answer = await ws.receive_json()
    assert answer["success"], answer
    assert answer["result"]["filename"].startswith("rusthinq-backup-")
    assert answer["result"]["filename"].endswith(".tar.gz")
    imported = migrate.read_export(base64.b64decode(answer["result"]["data"]))
    assert set(imported.files) == {"ca.key", "ca.cert", "devices-v2.json"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_only_administrators_get_the_backup(hass, air_conditioner, hass_ws_client, hass_read_only_access_token):
    entry = await backup_setup(hass)
    ws = await hass_ws_client(hass, hass_read_only_access_token)
    await ws.send_json_auto_id({"type": "rusthinq/backup"})
    answer = await ws.receive_json()
    assert not answer["success"]
    assert answer["error"]["code"] == "unauthorized"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_backup_page_is_for_administrators_and_the_options_point_to_it(hass, air_conditioner,
                                                                                 hass_client_no_auth):
    entry = await setup(hass)
    page = hass.data[DATA_PANELS]["rusthinq-backup"]
    assert page.require_admin
    assert page.sidebar_title is None
    module = page.config["_panel_custom"]["module_url"]
    response = await (await hass_client_no_auth()).get(module)
    assert response.status == 200
    assert "rusthinq/backup" in await response.text()

    menu = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "backup"})
    assert result["type"] == "abort"
    assert result["reason"] == "backup"
    assert result["description_placeholders"] == {"page": "/rusthinq-backup"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_backup_stays_reachable_while_rusthinq_is_not_running(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED)
    entry.add_to_hass(hass)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert menu["menu_options"] == ["settings", "backup"]


async def test_the_old_backup_button_is_removed(hass, air_conditioner):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create("button", DOMAIN, f"{entry.entry_id}-backup", config_entry=entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entity(hass, "button", f"{entry.entry_id}-backup") is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_refused_sign_in_says_why(hass, air_conditioner):
    entry = await setup(hass)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "login"})
    paste = await hass.config_entries.options.async_configure(form["flow_id"], {"country": "KR"})
    air_conditioner.cloud_failure = (401, "LG rejected the authorization code")
    again = await hass.config_entries.options.async_configure(paste["flow_id"], {"url": "https://x/login/iabClose"})
    assert again["step_id"] == "login_complete"
    assert again["errors"] == {"base": "cloud_failed"}
    assert again["description_placeholders"]["problem"] == "LG rejected the authorization code"


async def test_the_bridge_switch_enables_and_disables(hass, air_conditioner):
    await setup(hass)
    switch = entity(hass, "switch", f"{AC}-rusthinq-bridge-enabled")
    await eventually(hass, lambda: hass.states.get(switch).state == STATE_ON)
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert air_conditioner.cloud_calls[-1] == ("bridge/disable", {"device": AC, "incarnation": "1"})
    await eventually(hass, lambda: hass.states.get(switch).state == STATE_OFF)
    assert state(hass, "binary_sensor", f"{AC}-rusthinq-bridge").state == STATE_OFF


async def test_pair_and_unpair(hass, air_conditioner):
    air_conditioner.devices[AC].update(name="거실에어컨")
    air_conditioner.account.update(loggedIn=True, country="KR")
    await setup(hass)
    pair, unpair = (entity(hass, "button", f"{AC}-rusthinq-bridge-{a}") for a in ("pair", "unpair"))
    switch = entity(hass, "switch", f"{AC}-rusthinq-bridge-enabled")
    await eventually(hass, lambda: hass.states.get(unpair).state != STATE_UNAVAILABLE)
    assert hass.states.get(pair).state == STATE_UNAVAILABLE  # already paired

    await hass.services.async_call("button", "press", {"entity_id": unpair}, blocking=True)
    await eventually(hass, lambda: hass.states.get(pair).state != STATE_UNAVAILABLE)
    assert hass.states.get(switch).state == STATE_UNAVAILABLE  # nothing to enable without a pairing

    await hass.services.async_call("button", "press", {"entity_id": pair}, blocking=True)
    assert air_conditioner.cloud_calls[-1] == ("bridge/pair", {"device": AC, "incarnation": "1", "alias": "거실에어컨"})
    await eventually(hass, lambda: hass.states.get(switch).state == STATE_OFF)


async def test_pairing_needs_an_lg_account(hass, air_conditioner):
    air_conditioner.devices[AC].update(bridgePaired=False, bridgeEnabled=False, bridged=False)
    await setup(hass)
    pair = entity(hass, "button", f"{AC}-rusthinq-bridge-pair")
    await eventually(hass, lambda: hass.states.get(pair) is not None)
    assert hass.states.get(pair).state == STATE_UNAVAILABLE


async def test_a_refused_bridge_action_raises(hass, air_conditioner):
    await setup(hass)
    switch = entity(hass, "switch", f"{AC}-rusthinq-bridge-enabled")
    await eventually(hass, lambda: hass.states.get(switch).state == STATE_ON)
    air_conditioner.cloud_failure = (409, "Rejected")
    with pytest.raises(HomeAssistantError, match="LG bridge disable failed: Rejected"):
        await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)


DEFAULT_DNS = ["https://1.1.1.1/dns-query", "https://8.8.8.8/dns-query"]


async def save_settings(hass, entry, **advanced):
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "settings"})
    assert form["step_id"] == "settings"
    return form, await hass.config_entries.options.async_configure(form["flow_id"], {"advanced": advanced})


def form_defaults(form) -> dict:
    fields = form["data_schema"].schema["advanced"].schema.schema
    return {str(key): key.default() for key in fields}


async def test_the_bridge_dns_defaults_until_changed_and_a_change_restarts_the_daemon(hass, air_conditioner,
                                                                                    monkeypatch, old_rusthinq):
    started: list = []

    def daemon(hass, *, settings=None, **_):
        started.append(settings)
        return StubDaemon(old_rusthinq.url)

    monkeypatch.setattr(integration, "EmbeddedDaemon", daemon)
    entry = await setup(hass)
    assert started == [None]

    form, done = await save_settings(hass, entry, system_resolver=False, bridge_dns=DEFAULT_DNS)
    assert form_defaults(form) == {"system_resolver": False, "bridge_dns": DEFAULT_DNS}
    assert done["type"] == "create_entry"
    await hass.async_block_till_done()
    assert "settings" not in entry.data
    assert len(started) == 1, "an unchanged form restarts nothing"

    custom = ["https://dns.nextdns.io/abc", " 192.168.1.1:5353 ", "", "[fd00::1]:53"]
    _, done = await save_settings(hass, entry, system_resolver=False, bridge_dns=custom)
    assert done["type"] == "create_entry"
    await eventually(hass, lambda: len(started) == 2 and entry.state.value == "loaded")
    servers = ["https://dns.nextdns.io/abc", "192.168.1.1:5353", "[fd00::1]:53"]
    assert entry.data["settings"] == {"bridge_dns": servers}
    assert started[-1] == {"bridge_dns": servers}

    form, done = await save_settings(hass, entry, system_resolver=True, bridge_dns=servers)
    assert form_defaults(form)["bridge_dns"] == servers
    await eventually(hass, lambda: len(started) == 3 and entry.state.value == "loaded")
    assert entry.data["settings"] == {"bridge_dns": []}

    form, done = await save_settings(hass, entry, system_resolver=False, bridge_dns=DEFAULT_DNS)
    assert form_defaults(form) == {"system_resolver": True, "bridge_dns": DEFAULT_DNS}
    await eventually(hass, lambda: len(started) == 4 and entry.state.value == "loaded")
    assert entry.data["settings"] == {}, "the default is not stored, so the entry follows it"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_bridge_dns_keeps_the_other_imported_settings(hass):
    data = {**EMBEDDED, "settings": {"hostname": "old.lan", "bridge_dns": ["10.0.0.1"]}}
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=data)
    entry.add_to_hass(hass)
    form, done = await save_settings(hass, entry, system_resolver=False, bridge_dns=["10.0.0.2"])
    assert form_defaults(form) == {"system_resolver": False, "bridge_dns": ["10.0.0.1"]}
    assert done["type"] == "create_entry"
    assert entry.data["settings"] == {"hostname": "old.lan", "bridge_dns": ["10.0.0.2"]}


@pytest.mark.parametrize(("servers", "error", "problem"), [
    ([], "bridge_dns_empty", ""),
    (["", "  "], "bridge_dns_empty", ""),
    (["1.1.1.1"] * 9, "bridge_dns_too_many", ""),
    (["1.1.1.1", "dns.google", "https://"], "bridge_dns_invalid", "dns.google, https://"),
])
async def test_a_wrong_bridge_dns_is_refused_in_the_form(hass, servers, error, problem):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MODE_EMBEDDED, data=EMBEDDED)
    entry.add_to_hass(hass)
    _, again = await save_settings(hass, entry, system_resolver=False, bridge_dns=servers)
    assert again["type"] == "form"
    assert again["errors"] == {"base": error}
    assert again["description_placeholders"]["problem"] == problem
    assert "settings" not in entry.data


@pytest.mark.parametrize(("entry", "ok"), [
    ("https://1.1.1.1/dns-query", True),
    ("https://dns.nextdns.io/abc", True),
    ("1.1.1.1", True),
    ("1.1.1.1:5353", True),
    ("2606:4700::1111", True),
    ("[2606:4700::1111]:53", True),
    ("https://", False),
    ("http://1.1.1.1/dns-query", False),
    ("dns.google", False),
    ("1.1.1.1:99999", False),
    ("2606:4700::1111:53x", False),
    ("system", False),
])
def test_bridge_dns_servers_are_checked_as_rusthinq_parses_them(entry, ok):
    assert dns_server_ok(entry) is ok
