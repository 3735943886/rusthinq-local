"""Constants of the rusthinq integration."""

DOMAIN = "rusthinq"

CONF_MODE = "mode"
MODE_EMBEDDED = "embedded"
"""Home Assistant runs the daemon; the only kind of entry. Entries without `CONF_MODE` were development entries on
a daemon running at `CONF_URL`, which are no longer set up."""

CONF_URL = "url"
"""The management API of the old rusthinq a backup is copied from (`migrate_fetch`)."""
CONF_PREFIX = "prefix"
CONF_HTTPS_PORT = "https_port"
CONF_MQTT_PORT = "mqtt_port"
CONF_THINQ1_HTTPS_PORT = "thinq1_https_port"
CONF_THINQ1_PORT = "thinq1_port"
CONF_SETTINGS = "settings"
"""An imported installation's daemon settings (`migrate.Imported.settings`), kept for every start."""
CONF_ARCHIVE = "archive"
CONF_PUBLISH_MQTT = "publish_mqtt"
"""Option: publish the appliances to Home Assistant's MQTT broker (`publish.py`)."""

DEFAULT_PORTS = {CONF_HTTPS_PORT: 443, CONF_MQTT_PORT: 8883, CONF_THINQ1_HTTPS_PORT: 46030, CONF_THINQ1_PORT: 47878}
"""The appliance-facing listeners, at `config-0.2.sh`'s defaults. Appliances always open HTTPS on 443; another HTTPS
port needs a redirect in front of it. The MQTT port is announced to them, so any free port works."""

DEFAULT_URL = "http://127.0.0.1:44401"
DEFAULT_PREFIX = "rusthinq"
"""rusthinq's `[drivers] topic_prefix`: the IL prefix of its devices and the root of their command topics."""

PLATFORMS = [
    "alarm_control_panel",
    "binary_sensor",
    "button",
    "climate",
    "cover",
    "event",
    "fan",
    "humidifier",
    "image",
    "light",
    "lock",
    "number",
    "select",
    "sensor",
    "siren",
    "switch",
    "text",
    "time",
    "vacuum",
    "valve",
]
"""ildevice's platforms (`ildevice_ha.const.PLATFORMS`); each needs a module here."""
