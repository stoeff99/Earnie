"""MQTT carrier: settings validation, inbound routing, status publish (fake client, no broker)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from integrations import ehal_mqtt
from settings.config_loaders import load_ehal_params
from settings.mqtt_settings import (
    DISABLED,
    MqttSettings,
    mqtt_block_from_settings,
    parse_mqtt_block,
)

_SETTINGS = MqttSettings(
    enabled=True,
    host="192.168.1.20",
    port=1883,
    username="loxberry",
    password="test-pass",
    topic_prefix="earnie",
)


# --- settings ---------------------------------------------------------------------------


def test_no_block_means_disabled():
    assert parse_mqtt_block(None, password="") == DISABLED


def test_full_block_roundtrips_without_password():
    settings = parse_mqtt_block(
        {
            "enabled": True,
            "host": " 10.0.0.5 ",
            "port": "1884",
            "username": "u",
            "topic_prefix": "home/earnie",
        },
        password="pw",
    )
    assert settings == MqttSettings(True, "10.0.0.5", 1884, "u", "pw", "home/earnie")
    block = mqtt_block_from_settings(settings)
    assert "password" not in block
    assert parse_mqtt_block(block, password="pw") == settings


@pytest.mark.parametrize(
    "block, message",
    [
        ({"enabled": True}, "host fehlt"),
        ({"enabled": "yes", "host": "h"}, "true oder false"),
        ({"enabled": True, "host": "h", "port": 0}, "zwischen 1 und 65535"),
        ({"enabled": True, "host": "h", "port": "abc"}, "Zahl"),
        ({"enabled": True, "host": "h", "topic_prefix": "earnie/#"}, "Platzhalter"),
        ({"enabled": True, "host": "h", "topic_prefix": "/earnie"}, "führenden"),
        ({"enabled": True, "host": "h", "topic_prefix": ""}, "nicht leer"),
        ("broker", "Objekt"),
    ],
)
def test_invalid_blocks_fail_loud(block, message):
    with pytest.raises(ValueError, match=message):
        parse_mqtt_block(block, password="")


def test_disabled_block_may_omit_host():
    settings = parse_mqtt_block({"enabled": False, "port": 1883}, password="")
    assert settings.enabled is False
    assert settings.host == ""


def test_config_loader_exposes_mqtt_keys(monkeypatch):
    monkeypatch.setenv("EHAL_MQTT_PASSWORD", "secret")
    params = load_ehal_params(
        {"ehal": {"mqtt": {"enabled": True, "host": "broker", "port": 8883}}}
    )
    assert params["EHAL_MQTT_ENABLED"] is True
    assert params["EHAL_MQTT_HOST"] == "broker"
    assert params["EHAL_MQTT_PORT"] == 8883
    assert params["EHAL_MQTT_TOPIC_PREFIX"] == "earnie"


def test_config_loader_rejects_enabled_without_host():
    with pytest.raises(ValueError, match="host fehlt"):
        load_ehal_params({"ehal": {"mqtt": {"enabled": True}}})


# --- inbound ----------------------------------------------------------------------------


@pytest.fixture
def inbox(monkeypatch):
    calls: list[tuple[str, str, str]] = []

    def _record(ehal_id, raw, peer="", **_kw):
        calls.append((ehal_id, raw, peer))
        return "ok"

    monkeypatch.setattr("runtime_store.ehal_push_inbox.record_push", _record)
    return calls


def test_telemetry_topic_goes_to_push_inbox(inbox):
    result = ehal_mqtt.handle_inbound(
        "earnie",
        "earnie/telemetry/ess.haus.sens_ess_soc",
        b" 54.5 ",
        "mqtt:broker:1883",
    )
    assert result == "ok"
    assert inbox == [("ess.haus.sens_ess_soc", "54.5", "mqtt:broker:1883")]


def test_heartbeat_records_hub_callback(inbox, monkeypatch):
    peers: list[str] = []
    monkeypatch.setattr(
        "runtime_store.loxone_callback_status.record_loxone_callback", peers.append
    )
    ehal_mqtt.handle_inbound("earnie", "earnie/telemetry/heartbeat_smarthome", b"1", "mqtt:b:1")
    assert peers == ["mqtt:b:1"]


def test_request_optimize_queues_early_run(inbox, monkeypatch):
    from integrations import ehal_request_http

    ehal_request_http.clear_optimize_request()
    result = ehal_mqtt.handle_inbound("earnie", "earnie/request_optimize", b"", "mqtt:b:1")
    assert result == "ok"
    assert ehal_request_http.consume_optimize_request() is True
    assert inbox == [("request_optimize", "1", "mqtt:b:1")]


def test_foreign_topic_is_ignored(inbox):
    assert ehal_mqtt.handle_inbound("earnie", "other/telemetry/x", b"1", "p") == "unknown_topic"
    assert inbox == []


def test_rejected_push_is_reported(monkeypatch):
    monkeypatch.setattr(
        "runtime_store.ehal_push_inbox.record_push", lambda *_a, **_k: "bad_id"
    )
    assert ehal_mqtt.handle_inbound("earnie", "earnie/telemetry/bad id", b"1", "p") == "bad_id"


# --- outbound ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, text",
    [(2.5, "2.5"), (0.0, "0"), (1730000000, "1730000000"), (-1.25, "-1.25"), (0.1234567, "0.123457")],
)
def test_format_value(value, text):
    assert ehal_mqtt.format_value(value) == text


def test_status_messages_include_json_and_one_topic_per_key():
    messages = ehal_mqtt.status_messages("earnie", {"heartbeat_earnie": 100, "ess.haus.set_ess_mode": 2.0})
    assert messages[0][0] == "earnie/status"
    assert json.loads(messages[0][1]) == {"heartbeat_earnie": 100, "ess.haus.set_ess_mode": 2.0}
    assert messages[1:] == [
        ("earnie/setpoint/ess.haus.set_ess_mode", "2"),
        ("earnie/setpoint/heartbeat_earnie", "100"),
    ]


class _FakeClient:
    def __init__(self, client_id: str) -> None:
        self.client_id = client_id
        self.published: list[tuple[str, str, int, bool]] = []
        self.subscribed: list = []
        self.unsubscribed: list = []
        self.will = None
        self.credentials = None
        self.connected_to = None
        self.loop_running = False

    def username_pw_set(self, username, password):
        self.credentials = (username, password)

    def will_set(self, topic, payload, qos=0, retain=False):
        self.will = (topic, payload, qos, retain)

    def reconnect_delay_set(self, min_delay, max_delay):
        pass

    def connect_async(self, host, port, keepalive):
        self.connected_to = (host, port)

    def loop_start(self):
        self.loop_running = True

    def loop_stop(self):
        self.loop_running = False

    def subscribe(self, topics):
        self.subscribed.append(topics)

    def unsubscribe(self, topics):
        self.unsubscribed.append(topics)

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))

    def disconnect(self):
        pass


_OK = SimpleNamespace(is_failure=False)
class _Refused:
    is_failure = True

    def __str__(self) -> str:
        return "Not authorized"


_REFUSED = _Refused()


@pytest.fixture
def carrier(tmp_path, monkeypatch):
    monkeypatch.setattr(ehal_mqtt, "_link_status_path", lambda: str(tmp_path / "mqtt.json"))
    status = {"heartbeat_earnie": 1, "ess.haus.set_ess_mode": 0.0}
    clients: list[_FakeClient] = []

    def _factory(client_id):
        clients.append(_FakeClient(client_id))
        return clients[-1]

    instance = ehal_mqtt.EhalMqttCarrier(
        _SETTINGS,
        client_factory=_factory,
        status_builder=lambda: dict(status),
        interval_s=3600,
    )
    instance.start()
    yield SimpleNamespace(carrier=instance, client=clients[0], status=status)
    instance.stop()


def test_start_sets_login_will_and_connects_async(carrier):
    client = carrier.client
    assert client.credentials == ("loxberry", "test-pass")
    assert client.will == ("earnie/availability", "offline", 1, True)
    assert client.connected_to == ("192.168.1.20", 1883)
    assert client.loop_running is True
    assert carrier.carrier.is_connected() is False


def test_nothing_is_published_before_connect(carrier):
    assert carrier.carrier.publish_status_once() == 0
    assert carrier.client.published == []


def test_connect_subscribes_announces_and_publishes_full_status(carrier):
    carrier.carrier._on_connect(carrier.client, None, None, _OK, None)
    client = carrier.client
    assert client.subscribed == [[("earnie/telemetry/#", 0), ("earnie/request_optimize", 0)]]
    topics = [p[0] for p in client.published]
    assert topics == [
        "earnie/availability",
        "earnie/status",
        "earnie/setpoint/ess.haus.set_ess_mode",
        "earnie/setpoint/heartbeat_earnie",
    ]
    assert all(retain for *_rest, retain in client.published)
    assert ehal_mqtt.load_link_status()["connected"] is True


def test_only_changed_values_are_republished(carrier):
    carrier.carrier._on_connect(carrier.client, None, None, _OK, None)
    carrier.client.published.clear()
    carrier.status["heartbeat_earnie"] = 2
    sent = carrier.carrier.publish_status_once()
    assert sent == 2
    assert [p[0] for p in carrier.client.published] == [
        "earnie/status",
        "earnie/setpoint/heartbeat_earnie",
    ]


def test_reconnect_republishes_everything(carrier):
    carrier.carrier._on_connect(carrier.client, None, None, _OK, None)
    carrier.carrier._on_disconnect(carrier.client, None, None, "lost", None)
    assert carrier.carrier.is_connected() is False
    carrier.client.published.clear()
    carrier.carrier._on_connect(carrier.client, None, None, _OK, None)
    assert len(carrier.client.published) == 4


def test_refused_connect_is_recorded_and_publishes_nothing(carrier, tmp_path):
    carrier.carrier._on_connect(carrier.client, None, None, _REFUSED, None)
    assert carrier.carrier.is_connected() is False
    assert carrier.client.published == []
    status = json.loads((tmp_path / "mqtt.json").read_text(encoding="utf-8"))
    assert status["connected"] is False
    assert status["error"] == "Not authorized"


def test_disconnect_after_refusal_keeps_the_refusal_reason(carrier, tmp_path):
    carrier.carrier._on_connect(carrier.client, None, None, _REFUSED, None)
    carrier.carrier._on_disconnect(carrier.client, None, None, "Unspecified error", None)
    status = json.loads((tmp_path / "mqtt.json").read_text(encoding="utf-8"))
    assert status["error"] == "Not authorized"


def test_message_callback_routes_to_inbox(carrier, inbox):
    msg = SimpleNamespace(topic="earnie/telemetry/sens_temperature_outside", payload=b"7.5")
    carrier.carrier._on_message(carrier.client, None, msg)
    assert inbox == [("sens_temperature_outside", "7.5", "mqtt:192.168.1.20:1883")]


def test_stop_announces_offline(carrier):
    carrier.carrier._on_connect(carrier.client, None, None, _OK, None)
    carrier.carrier.stop()
    assert carrier.client.published[-1] == ("earnie/availability", "offline", 1, True)
    assert carrier.client.loop_running is False


def test_start_ehal_mqtt_skips_when_disabled():
    assert ehal_mqtt.start_ehal_mqtt(DISABLED) is None


def test_start_ehal_mqtt_skips_in_shadow_mode(monkeypatch):
    monkeypatch.setattr("runtime_store.shadow.mode.is_shadow_mode", lambda: True)
    assert ehal_mqtt.start_ehal_mqtt(_SETTINGS) is None


# --- probe ------------------------------------------------------------------------------


class _ProbeClient(_FakeClient):
    def __init__(self, client_id, *, reason=_OK, fail=None):
        super().__init__(client_id)
        self._reason = reason
        self._fail = fail
        self.on_connect = None

    def connect(self, host, port, keepalive):
        if self._fail is not None:
            raise self._fail

    def loop_start(self):
        super().loop_start()
        self.on_connect(self, None, None, self._reason, None)


def test_probe_success():
    assert ehal_mqtt.probe_broker(_SETTINGS, client_factory=_ProbeClient) is None


def test_probe_refused():
    error = ehal_mqtt.probe_broker(
        _SETTINGS, client_factory=lambda cid: _ProbeClient(cid, reason=_REFUSED)
    )
    assert error == "Broker hat die Verbindung abgelehnt: Not authorized"


def test_probe_unreachable():
    error = ehal_mqtt.probe_broker(
        _SETTINGS,
        client_factory=lambda cid: _ProbeClient(cid, fail=ConnectionRefusedError("refused")),
    )
    assert error.startswith("Broker 192.168.1.20:1883 nicht erreichbar")


# --- external price feed ---------------------------------------------------------------------


def test_price_topic_and_tariff_belong_together():
    from settings.mqtt_settings import parse_mqtt_block

    collect_only = parse_mqtt_block({"price_topic": "ekz/ems/tariffs/intervals"}, password="")
    assert (collect_only.price_topic, collect_only.price_tariff_id) == ("ekz/ems/tariffs/intervals", "")
    with pytest.raises(ValueError, match="price_topic fehlt"):
        parse_mqtt_block({"price_tariff_id": "user_ekz"}, password="")
    with pytest.raises(ValueError, match="Platzhalter"):
        parse_mqtt_block({"price_topic": "ekz/#", "price_tariff_id": "user_ekz"}, password="")
    parsed = parse_mqtt_block(
        {"price_topic": " ekz/ems/tariffs/intervals ", "price_tariff_id": "user_ekz"}, password=""
    )
    assert (parsed.price_topic, parsed.price_tariff_id) == ("ekz/ems/tariffs/intervals", "user_ekz")
    with pytest.raises(ValueError, match="price_export_tariff_id"):
        parse_mqtt_block({"price_export_tariff_id": "user_ekz_in"}, password="")


def test_price_feed_is_subscribed_and_stored(tmp_path, monkeypatch):
    from dataclasses import replace

    from data import external_prices

    monkeypatch.setattr(ehal_mqtt, "_link_status_path", lambda: str(tmp_path / "mqtt.json"))
    stored: list[bytes] = []
    monkeypatch.setattr(external_prices, "ingest_ekz_payload", stored.append)
    settings = replace(
        _SETTINGS, price_topic="ekz/ems/tariffs/intervals", price_tariff_id="user_ekz"
    )
    client = _FakeClient("x")
    instance = ehal_mqtt.EhalMqttCarrier(
        settings, client_factory=lambda _cid: client, status_builder=dict, interval_s=3600
    )
    instance.start()
    try:
        instance._on_connect(client, None, None, _OK, None)
        assert ("ekz/ems/tariffs/intervals", 0) in client.subscribed[0]
        instance._on_message(
            None, None, SimpleNamespace(topic="ekz/ems/tariffs/intervals", payload=b"{}")
        )
    finally:
        instance.stop()
    assert stored == [b"{}"]


def test_bad_price_message_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    from dataclasses import replace

    monkeypatch.setattr(ehal_mqtt, "_link_status_path", lambda: str(tmp_path / "mqtt.json"))
    monkeypatch.setattr(
        "data.external_prices._store_path", lambda: str(tmp_path / "prices.json")
    )
    settings = replace(_SETTINGS, price_topic="ekz/x", price_tariff_id="user_ekz")
    instance = ehal_mqtt.EhalMqttCarrier(settings, client_factory=_FakeClient, interval_s=3600)
    instance._on_message(None, None, SimpleNamespace(topic="ekz/x", payload=b"not json"))
    assert "price feed on ekz/x rejected" in caplog.text


# --- foreign topic mapping (ehal.mqtt.topic_map) -------------------------------------------

_TESLA_SOC = "ioBroker/tesla-motors/0/VIN/charge_state/battery_level"


def test_topic_map_roundtrips():
    parsed = parse_mqtt_block(
        {"topic_map": [{"topic": f" {_TESLA_SOC} ", "ehal_id": " ev.e_auto.sens_evcs_soc_act "}]},
        password="",
    )
    assert dict(parsed.topic_map) == {_TESLA_SOC: "ev.e_auto.sens_evcs_soc_act"}
    block = mqtt_block_from_settings(parsed)
    assert block["topic_map"] == [{"topic": _TESLA_SOC, "ehal_id": "ev.e_auto.sens_evcs_soc_act"}]
    assert parse_mqtt_block(block, password="") == parsed


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([{"topic": _TESLA_SOC}], "beide nötig"),
        ([{"topic": "ioBroker/#", "ehal_id": "ev.e_auto.sens_evcs_soc_act"}], "Platzhalter"),
        ([{"topic": "earnie/x", "ehal_id": "ev.e_auto.sens_evcs_soc_act"}], "Earnie-Präfix"),
        ([{"topic": "ekz/prices", "ehal_id": "ev.e_auto.sens_evcs_soc_act"}], "Topic der Preise"),
        ([{"topic": _TESLA_SOC, "ehal_id": "set_ess_active_power"}], "kein lesbares"),
        (
            [
                {"topic": _TESLA_SOC, "ehal_id": "ev.e_auto.sens_evcs_soc_act"},
                {"topic": _TESLA_SOC, "ehal_id": "ev.e_auto.get_evcs_limit_soc"},
            ],
            "doppelt",
        ),
        (
            [
                {"topic": _TESLA_SOC, "ehal_id": "ev.e_auto.sens_evcs_soc_act"},
                {"topic": "other/soc", "ehal_id": "ev.e_auto.sens_evcs_soc_act"},
            ],
            "schon ein Topic",
        ),
        ({"x": "y"}, "Liste"),
    ],
)
def test_topic_map_rejects_bad_rows(rows, message):
    with pytest.raises(ValueError, match=message):
        parse_mqtt_block({"price_topic": "ekz/prices", "topic_map": rows}, password="")


def test_topic_map_reaches_runtime_config():
    params = load_ehal_params(
        {"ehal": {"mqtt": {"topic_map": [{"topic": _TESLA_SOC, "ehal_id": "ev.e_auto.sens_evcs_soc_act"}]}}}
    )
    assert params["EHAL_MQTT_TOPIC_MAP"] == {_TESLA_SOC: "ev.e_auto.sens_evcs_soc_act"}


def test_mapped_topic_is_subscribed_and_recorded(inbox, tmp_path, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(ehal_mqtt, "_link_status_path", lambda: str(tmp_path / "mqtt.json"))
    settings = replace(_SETTINGS, topic_map={_TESLA_SOC: "ev.e_auto.sens_evcs_soc_act"})
    client = _FakeClient("x")
    instance = ehal_mqtt.EhalMqttCarrier(
        settings, client_factory=lambda _cid: client, status_builder=dict, interval_s=3600
    )
    instance.start()
    try:
        instance._on_connect(client, None, None, _OK, None)
        assert (_TESLA_SOC, 0) in client.subscribed[0]
        instance._on_message(None, None, SimpleNamespace(topic=_TESLA_SOC, payload=b"56"))
    finally:
        instance.stop()
    assert inbox == [("ev.e_auto.sens_evcs_soc_act", "56", "mqtt:192.168.1.20:1883")]


def test_rejected_mapped_value_is_logged(monkeypatch, caplog):
    from dataclasses import replace

    monkeypatch.setattr(
        "runtime_store.ehal_push_inbox.record_push", lambda *_a, **_k: "bad_value"
    )
    settings = replace(_SETTINGS, topic_map={_TESLA_SOC: "ev.e_auto.sens_evcs_soc_act"})
    instance = ehal_mqtt.EhalMqttCarrier(settings, client_factory=_FakeClient, interval_s=3600)
    instance._on_message(None, None, SimpleNamespace(topic=_TESLA_SOC, payload=b"{\"val\":56}"))
    assert f"rejected (bad_value): topic={_TESLA_SOC}" in caplog.text


def test_mapped_topic_without_number_is_warned_once(inbox, caplog):
    from dataclasses import replace

    settings = replace(_SETTINGS, topic_map={_TESLA_SOC: "ev.e_auto.sens_evcs_soc_act"})
    instance = ehal_mqtt.EhalMqttCarrier(settings, client_factory=_FakeClient, interval_s=3600)
    for payload in (b'{"val":56}', b'{"val":57}', b"58", b'{"val":59}'):
        instance._on_message(None, None, SimpleNamespace(topic=_TESLA_SOC, payload=payload))
    assert caplog.text.count("sends no plain number") == 2
    assert [raw for _id, raw, _peer in inbox] == ['{"val":56}', '{"val":57}', "58", '{"val":59}']


# --- saved settings apply without a daemon restart ----------------------------------------

_WEATHER = "Weather/cur/sr"


def test_new_mapped_topic_is_subscribed_on_the_running_session(carrier, inbox):
    from dataclasses import replace

    instance, client = carrier.carrier, carrier.client
    instance._on_connect(client, None, None, _OK, None)
    added, removed = instance.apply_topics(replace(_SETTINGS, topic_map={_WEATHER: "sens_solar_radiation"}))
    assert (added, removed) == ([_WEATHER], [])
    assert client.subscribed[-1] == [(_WEATHER, 0)]
    assert client.unsubscribed == []
    instance._on_message(None, None, SimpleNamespace(topic=_WEATHER, payload=b"35"))
    assert inbox == [("sens_solar_radiation", "35", "mqtt:192.168.1.20:1883")]


def test_removed_mapped_topic_is_unsubscribed_and_no_longer_recorded(inbox, tmp_path, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(ehal_mqtt, "_link_status_path", lambda: str(tmp_path / "mqtt.json"))
    client = _FakeClient("x")
    instance = ehal_mqtt.EhalMqttCarrier(
        replace(_SETTINGS, topic_map={_WEATHER: "sens_solar_radiation"}),
        client_factory=lambda _cid: client,
        status_builder=dict,
        interval_s=3600,
    )
    instance.start()
    try:
        instance._on_connect(client, None, None, _OK, None)
        assert instance.apply_topics(_SETTINGS) == ([], [_WEATHER])
        assert client.unsubscribed == [[_WEATHER]]
        instance._on_message(None, None, SimpleNamespace(topic=_WEATHER, payload=b"35"))
    finally:
        instance.stop()
    assert inbox == []  # not a telemetry topic any more → ignored


def test_topics_saved_while_disconnected_are_subscribed_on_connect(carrier):
    from dataclasses import replace

    instance, client = carrier.carrier, carrier.client
    instance.apply_topics(replace(_SETTINGS, topic_map={_WEATHER: "sens_solar_radiation"}))
    assert client.subscribed == []
    instance._on_connect(client, None, None, _OK, None)
    assert (_WEATHER, 0) in client.subscribed[0]


def test_apply_topics_refuses_broker_changes(carrier):
    from dataclasses import replace

    with pytest.raises(ValueError, match="reconnect"):
        carrier.carrier.apply_topics(replace(_SETTINGS, host="192.168.1.21"))


@pytest.fixture
def fake_carriers(tmp_path, monkeypatch):
    """``start_ehal_mqtt`` builds carriers on fake clients; the module carrier is reset."""
    monkeypatch.setattr(ehal_mqtt, "_link_status_path", lambda: str(tmp_path / "mqtt.json"))
    clients: list[_FakeClient] = []

    def _factory(client_id):
        clients.append(_FakeClient(client_id))
        return clients[-1]

    real = ehal_mqtt.EhalMqttCarrier
    monkeypatch.setattr(
        ehal_mqtt,
        "EhalMqttCarrier",
        lambda settings: real(settings, client_factory=_factory, status_builder=dict, interval_s=3600),
    )
    ehal_mqtt.stop_ehal_mqtt()
    yield clients
    ehal_mqtt.stop_ehal_mqtt()


def test_refresh_resubscribes_topics_and_reconnects_for_broker_changes(fake_carriers):
    from dataclasses import replace

    first = ehal_mqtt.start_ehal_mqtt(_SETTINGS)
    assert ehal_mqtt.refresh_ehal_mqtt(_SETTINGS) == ehal_mqtt.REFRESH_UNCHANGED

    mapped = replace(_SETTINGS, topic_map={_WEATHER: "sens_solar_radiation"})
    assert ehal_mqtt.refresh_ehal_mqtt(mapped) == ehal_mqtt.REFRESH_TOPICS
    assert ehal_mqtt._carrier is first and first.settings == mapped
    assert len(fake_carriers) == 1

    moved = replace(mapped, host="192.168.1.21")
    assert ehal_mqtt.refresh_ehal_mqtt(moved) == ehal_mqtt.REFRESH_RESTARTED
    assert ehal_mqtt._carrier is not first
    assert fake_carriers[0].loop_running is False
    assert fake_carriers[1].connected_to == ("192.168.1.21", 1883)

    assert ehal_mqtt.refresh_ehal_mqtt(replace(moved, enabled=False)) == ehal_mqtt.REFRESH_STOPPED
    assert ehal_mqtt._carrier is None
    assert ehal_mqtt.refresh_ehal_mqtt(moved) == ehal_mqtt.REFRESH_STARTED
    assert len(fake_carriers) == 3


def test_refresh_without_carrier_and_disabled_does_nothing(fake_carriers):
    assert ehal_mqtt.refresh_ehal_mqtt(DISABLED) == ehal_mqtt.REFRESH_UNCHANGED
    assert fake_carriers == []


def test_config_watch_applies_only_after_a_file_changed(caplog):
    stamps = [(1.0, 1.0)]
    applied: list[MqttSettings] = []
    loads = [_SETTINGS]

    def _load():
        value = loads[0]
        if isinstance(value, Exception):
            raise value
        return value

    watch = ehal_mqtt.MqttConfigWatch(
        load=_load,
        mtimes=lambda: stamps[0],
        apply=lambda s: applied.append(s) or ehal_mqtt.REFRESH_TOPICS,
    )
    assert watch.check_once() is None
    stamps[0] = (2.0, 1.0)
    assert watch.check_once() == ehal_mqtt.REFRESH_TOPICS
    assert applied == [_SETTINGS]
    assert watch.check_once() is None

    loads[0] = ValueError("ehal.mqtt.port muss eine Zahl sein")
    stamps[0] = (3.0, 1.0)
    assert watch.check_once() is None
    assert "MQTT settings changed but not applied: ehal.mqtt.port" in caplog.text
    assert applied == [_SETTINGS]


@pytest.mark.parametrize(
    ("dotenv", "environ", "expected"),
    [
        ("EHAL_MQTT_PASSWORD=from-file\n", "from-env", "from-file"),
        ("OTHER=1\n", "from-env", "from-env"),
        ("EHAL_MQTT_PASSWORD=\n", "from-env", ""),
    ],
)
def test_saved_settings_read_the_files_now(tmp_path, monkeypatch, dotenv, environ, expected):
    import config

    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps({"ehal": {"mqtt": {**mqtt_block_from_settings(_SETTINGS), "topic_map": [
            {"topic": _WEATHER, "ehal_id": "sens_solar_radiation"}
        ]}}}),
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text(dotenv, encoding="utf-8")
    monkeypatch.setattr(config.CONFIG, "config_path", str(cfg))
    monkeypatch.setattr(
        "runtime_store.persist_paths.resolve_dotenv_path", lambda: str(env_file)
    )
    monkeypatch.setenv("EHAL_MQTT_PASSWORD", environ)
    settings = ehal_mqtt.saved_mqtt_settings()
    assert settings.topic_map == {_WEATHER: "sens_solar_radiation"}
    assert settings.password == expected


def test_watched_mtimes_cover_config_and_dotenv(tmp_path, monkeypatch):
    import config

    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config.CONFIG, "config_path", str(cfg))
    monkeypatch.setattr(
        "runtime_store.persist_paths.resolve_dotenv_path", lambda: str(tmp_path / "missing.env")
    )
    stamps = ehal_mqtt._watched_mtimes()
    assert stamps[0] == cfg.stat().st_mtime
    assert stamps[1] is None


def test_config_watch_thread_applies_and_starts_once(monkeypatch):
    import threading

    applied = threading.Event()
    stamps = iter([(1.0,), (2.0,)])
    monkeypatch.setattr(ehal_mqtt, "_watched_mtimes", lambda: next(stamps, (2.0,)))
    monkeypatch.setattr(ehal_mqtt, "saved_mqtt_settings", lambda: _SETTINGS)
    monkeypatch.setattr(ehal_mqtt, "refresh_ehal_mqtt", lambda _s: applied.set() or "topics")
    monkeypatch.setattr(ehal_mqtt, "_watch_thread", None)
    monkeypatch.setattr(ehal_mqtt, "_watch_stop", threading.Event())
    ehal_mqtt.start_mqtt_config_watch(interval_s=0.01)
    try:
        first = ehal_mqtt._watch_thread
        ehal_mqtt.start_mqtt_config_watch(interval_s=0.01)
        assert ehal_mqtt._watch_thread is first
        assert applied.wait(2.0)
    finally:
        ehal_mqtt._watch_stop.set()
        first.join(timeout=2.0)


def test_config_watch_is_not_started_in_shadow_mode(monkeypatch):
    monkeypatch.setattr("runtime_store.shadow.mode.is_shadow_mode", lambda: True)
    monkeypatch.setattr(ehal_mqtt, "_watch_thread", None)
    ehal_mqtt.start_mqtt_config_watch(interval_s=0.01)
    assert ehal_mqtt._watch_thread is None


def test_new_solcast_branch_is_subscribed_with_a_fresh_ingest(carrier, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(ehal_mqtt, "_planning_tz", lambda: __import__("zoneinfo").ZoneInfo("Europe/Zurich"))
    instance, client = carrier.carrier, carrier.client
    instance._on_connect(client, None, None, _OK, None)
    assert instance._solcast is None
    instance.apply_topics(replace(_SETTINGS, pv_solcast={"dach_sued": "solcast/sum"}))
    assert client.subscribed[-1] == [("solcast/sum/+", 0)]
    assert instance._solcast is not None
