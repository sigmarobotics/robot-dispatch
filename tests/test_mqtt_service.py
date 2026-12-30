import json

from services.mqtt_service import parse_zigbee_message


def test_parse_button_action():
    topic = "zigbee2mqtt/0x00124b00abcdef"
    payload = json.dumps({"action": "single", "battery": 95, "linkquality": 120})
    result = parse_zigbee_message(topic, payload)
    assert result is not None
    assert result["type"] == "button_action"
    assert result["ieee_addr"] == "0x00124b00abcdef"
    assert result["action"] == "single"
    assert result["battery"] == 95


def test_parse_button_action_double_and_long():
    topic = "zigbee2mqtt/0x00124b00abcdef"
    assert parse_zigbee_message(topic, json.dumps({"action": "double"}))["action"] == "double"
    assert parse_zigbee_message(topic, json.dumps({"action": "long"}))["action"] == "long"


def test_parse_empty_action_ignored():
    topic = "zigbee2mqtt/0x00124b00abcdef"
    payload = json.dumps({"action": "", "battery": 95})
    assert parse_zigbee_message(topic, payload) is None


def test_parse_device_joined():
    topic = "zigbee2mqtt/bridge/event"
    payload = json.dumps({
        "type": "device_joined",
        "data": {"friendly_name": "0x00124b00ffffff", "ieee_address": "0x00124b00ffffff"},
    })
    result = parse_zigbee_message(topic, payload)
    assert result is not None
    assert result["type"] == "device_joined"
    assert result["ieee_addr"] == "0x00124b00ffffff"


def test_parse_device_announce():
    topic = "zigbee2mqtt/bridge/event"
    payload = json.dumps({
        "type": "device_announce",
        "data": {"friendly_name": "0x00124b00abcdef", "ieee_address": "0x00124b00abcdef"},
    })
    result = parse_zigbee_message(topic, payload)
    assert result["type"] == "device_announce"


def test_parse_bridge_state_ignored():
    assert parse_zigbee_message("zigbee2mqtt/bridge/state", json.dumps({"state": "online"})) is None


def test_parse_non_action_device_message_ignored():
    topic = "zigbee2mqtt/0x00124b00abcdef"
    payload = json.dumps({"battery": 95, "linkquality": 120})
    assert parse_zigbee_message(topic, payload) is None


def test_parse_non_zigbee_topic_ignored():
    assert parse_zigbee_message("other/topic", json.dumps({"action": "single"})) is None


def test_parse_invalid_json_ignored():
    assert parse_zigbee_message("zigbee2mqtt/0xabc", "not-json") is None
