"""MQTT carrier for the EHAL push contract (third carrier next to HTTP push / status.json).

Backend-neutral: the hub (Loxone via the LoxBerry MQTT gateway, Home Assistant,
Node-RED, …) talks MQTT instead of HTTP, Earnie's read/write paths stay the same.

Topics under ``<prefix>`` (``ehal.mqtt.topic_prefix``, default ``earnie``):

- ``<prefix>/telemetry/<EHAL-ID>`` (subscribe): plain value, same as
  ``GET /ehal/telemetry/<EHAL-ID>/<value>`` → push inbox.
- ``<prefix>/request_optimize`` (subscribe): any payload queues an early optimize.
- ``<prefix>/status`` (publish, retained): the ``status.json`` payload as JSON.
- ``<prefix>/setpoint/<EHAL-ID>`` (publish, retained): one value per
  ``status.json`` key, for gateways that map one topic to one input.
- ``<prefix>/availability`` (publish, retained): ``online`` / ``offline`` (last will).
- Mapped foreign topics (``ehal.mqtt.topic_map``, e.g. ioBroker states): plain value,
  recorded under the mapped EHAL ID like ``<prefix>/telemetry/<EHAL-ID>``, but marked
  as **on change** (no repeat): the value holds while the session is connected
  (:func:`mqtt_session_connected`, ``docs/dev/mqtt-on-change-topics.md``).
- Solcast branches (``ehal.mqtt.pv_solcast``, e.g. ``solcast/system_1/+``): hourly PV
  forecast of the LoxBerry plugin "PV Solcast NG" → :mod:`data.solcast_forecast`.

Earnie cannot see whether a subscriber consumed a retained message, so a publish
is never counted as a hub fetch; only the hub heartbeat
(``telemetry/heartbeat_smarthome``) records the hub callback, as on HTTP.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from settings.mqtt_settings import MqttSettings

logger = logging.getLogger(__name__)

TOPIC_TELEMETRY = "telemetry"
TOPIC_REQUEST_OPTIMIZE = "request_optimize"
TOPIC_STATUS = "status"
TOPIC_SETPOINT = "setpoint"
TOPIC_AVAILABILITY = "availability"
PAYLOAD_ONLINE = "online"
PAYLOAD_OFFLINE = "offline"
STATUS_INTERVAL_S = 10.0
KEEPALIVE_S = 60
LINK_STATUS_FILENAME = "ehal_mqtt_status.json"

RESULT_OK = "ok"
RESULT_UNKNOWN_TOPIC = "unknown_topic"


def topic(prefix: str, *parts: str) -> str:
    return "/".join((prefix, *parts))


def format_value(value: float | int) -> str:
    """Plain decimal text (no exponent), trailing zeros stripped: ``2.5``, ``0``, ``1730000000``."""
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.6f}".rstrip("0").rstrip(".")


def peer_label(settings: MqttSettings) -> str:
    return f"mqtt:{settings.host}:{settings.port}"


def handle_inbound(prefix: str, msg_topic: str, payload: bytes, peer: str) -> str:
    """Route one received message; returns ``record_push`` result or ``unknown_topic``."""
    from ehal.push_signals import REQUEST_OPTIMIZE_ID
    from runtime_store.ehal_push_inbox import record_push

    text = payload.decode("utf-8", errors="replace").strip()
    if msg_topic == topic(prefix, TOPIC_REQUEST_OPTIMIZE):
        from integrations.ehal_request_http import signal_optimize_request

        signal_optimize_request()
        record_push(REQUEST_OPTIMIZE_ID, "1", peer)
        try:
            from runtime_store.shadow.hooks import record_event

            record_event("trigger:request_optimize")
        except Exception:  # noqa: BLE001 — same as the HTTP path
            pass
        logger.info("MQTT request_optimize received — early optimize queued.")
        return RESULT_OK
    telemetry_root = topic(prefix, TOPIC_TELEMETRY) + "/"
    if not msg_topic.startswith(telemetry_root):
        return RESULT_UNKNOWN_TOPIC
    return record_telemetry(msg_topic[len(telemetry_root):], text, peer, msg_topic)


def record_telemetry(
    ehal_id: str, text: str, peer: str, msg_topic: str, *, publish: str = ""
) -> str:
    """One telemetry value → push inbox (hub units, as from a VO push); logs rejections."""
    from ehal.push_signals import HEARTBEAT_ID
    from runtime_store.ehal_push_inbox import record_push

    result = record_push(ehal_id, text, peer, publish=publish)
    if result in ("ok", "new"):
        if ehal_id == HEARTBEAT_ID:
            from runtime_store.loxone_callback_status import record_loxone_callback

            record_loxone_callback(peer)
        return result
    logger.warning("MQTT telemetry rejected (%s): topic=%s", result, msg_topic)
    return result


def status_messages(prefix: str, payload: Mapping[str, float | int]) -> list[tuple[str, str]]:
    """``(topic, text)`` for the full status JSON and one topic per status key."""
    messages = [
        (topic(prefix, TOPIC_STATUS), json.dumps(dict(payload), sort_keys=True)),
    ]
    for key in sorted(payload):
        messages.append((topic(prefix, TOPIC_SETPOINT, str(key)), format_value(payload[key])))
    return messages


def _link_status_path() -> str:
    from runtime_store.persist_paths import runtime_path

    return runtime_path(LINK_STATUS_FILENAME)


def _write_link_status(doc: dict[str, Any]) -> None:
    """Daemon → UI (separate process): last connect state of the carrier."""
    path = _link_status_path()
    tmp = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("MQTT link status not written: %s", exc)


def mqtt_session_connected() -> bool:
    """True while the broker session is up (carrier in this process, else its status file).

    On-change topics are only trusted while connected: changes sent during an outage are
    lost unless the source retains them.
    """
    with _carrier_lock:
        carrier = _carrier
    if carrier is not None:
        return carrier.is_connected()
    settings = settings_from_config()
    if not settings.enabled:
        return False
    status = load_link_status()
    if not status or status.get("connected") is not True:
        return False
    # A file from an earlier broker setup says nothing about the current one.
    return (
        status.get("host") == settings.host
        and status.get("port") == settings.port
        and status.get("topic_prefix") == settings.topic_prefix
    )


def load_link_status() -> dict[str, Any] | None:
    try:
        with open(_link_status_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def make_paho_client(client_id: str) -> Any:
    import paho.mqtt.client as mqtt

    return mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
    )


def subscription_topics(settings: MqttSettings) -> list[str]:
    """Every topic filter the carrier subscribes for ``settings``, in subscribe order."""
    prefix = settings.topic_prefix
    topics = [topic(prefix, TOPIC_TELEMETRY, "#"), topic(prefix, TOPIC_REQUEST_OPTIMIZE)]
    if settings.price_topic:
        topics.append(settings.price_topic)
    topics.extend(settings.topic_map)
    topics.extend(topic(branch, "+") for branch in sorted(set(settings.pv_solcast.values())))
    return topics


# A change in one of these needs a new broker session; the rest is a re-subscribe.
CONNECTION_FIELDS = ("enabled", "host", "port", "username", "password", "topic_prefix")


def needs_reconnect(old: MqttSettings, new: MqttSettings) -> bool:
    return any(getattr(old, name) != getattr(new, name) for name in CONNECTION_FIELDS)


class EhalMqttCarrier:
    """One broker connection: subscribes telemetry, publishes status every interval."""

    def __init__(
        self,
        settings: MqttSettings,
        *,
        client_factory: Callable[[str], Any] = make_paho_client,
        status_builder: Callable[[], Mapping[str, float | int]] | None = None,
        interval_s: float = STATUS_INTERVAL_S,
    ) -> None:
        self.settings = settings
        self._client_factory = client_factory
        self._status_builder = status_builder
        self._interval_s = float(interval_s)
        self._client: Any = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._connected = False
        self._refused = False
        self._last_sent: dict[str, str] = {}
        # Mapped topics whose last value was no plain number (warned once until one parses).
        self._unparsed_topics: set[str] = set()
        self._solcast_branches = frozenset(settings.pv_solcast.values())
        self._solcast: Any = None

    # --- broker callbacks (paho callback API v2) -------------------------------------------

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties) -> None:
        if getattr(reason_code, "is_failure", False):
            logger.error(
                "MQTT broker %s:%s refused the connection: %s",
                self.settings.host,
                self.settings.port,
                reason_code,
            )
            self._refused = True
            self._record_link(connected=False, error=str(reason_code))
            return
        self._refused = False
        prefix = self.settings.topic_prefix
        subscriptions = [(name, 0) for name in subscription_topics(self.settings)]
        if self._solcast_branches:
            from data.solcast_forecast import SolcastIngest

            # Fresh session: retained values need a same-day last_update again.
            self._solcast = SolcastIngest(tz=_planning_tz())
        client.subscribe(subscriptions)
        client.publish(topic(prefix, TOPIC_AVAILABILITY), PAYLOAD_ONLINE, qos=1, retain=True)
        with self._lock:
            self._connected = True
            # A fresh session gets every value again (retained state may be gone).
            self._last_sent.clear()
        logger.info(
            "MQTT connected to %s:%s (prefix %s)",
            self.settings.host,
            self.settings.port,
            prefix,
        )
        self._record_link(connected=True, error="")
        self.publish_status_once()

    def _on_disconnect(self, _client, _userdata, _flags, reason_code, _properties) -> None:
        with self._lock:
            self._connected = False
        if self._stop.is_set():
            return
        if self._refused:
            # The broker closes a refused session; keep its reason ("Not authorized").
            return
        logger.error(
            "MQTT connection to %s:%s lost (%s) — reconnecting",
            self.settings.host,
            self.settings.port,
            reason_code,
        )
        self._record_link(connected=False, error=str(reason_code))

    def _on_message(self, _client, _userdata, msg) -> None:
        if self.settings.price_topic and str(msg.topic) == self.settings.price_topic:
            self._on_price_message(bytes(msg.payload or b""))
            return
        mapped_id = self.settings.topic_map.get(str(msg.topic))
        try:
            branch, _, name = str(msg.topic).rpartition("/")
            if branch in self._solcast_branches and self._solcast is not None:
                self._solcast.on_message(
                    branch,
                    name,
                    bytes(msg.payload or b"").decode("utf-8", errors="replace"),
                    retained=bool(getattr(msg, "retain", False)),
                )
                return
            if mapped_id is not None:
                self._on_mapped_message(str(msg.topic), mapped_id, bytes(msg.payload or b""))
                return
            handle_inbound(
                self.settings.topic_prefix,
                str(msg.topic),
                bytes(msg.payload or b""),
                peer_label(self.settings),
            )
        except Exception:  # noqa: BLE001 — the paho network thread must keep running
            logger.exception("MQTT message on %s failed", msg.topic)

    def _on_mapped_message(self, msg_topic: str, ehal_id: str, payload: bytes) -> None:
        from runtime_store.loxone_push_parse import parse_push_value

        text = payload.decode("utf-8", errors="replace").strip()
        if parse_push_value(text) is None:
            if msg_topic not in self._unparsed_topics:
                self._unparsed_topics.add(msg_topic)
                logger.warning(
                    "MQTT topic %s (→ %s) sends no plain number: %r", msg_topic, ehal_id, text[:64]
                )
        else:
            self._unparsed_topics.discard(msg_topic)
        from runtime_store.ehal_push_inbox import PUBLISH_ON_CHANGE

        record_telemetry(
            ehal_id, text, peer_label(self.settings), msg_topic, publish=PUBLISH_ON_CHANGE
        )

    def _on_price_message(self, payload: bytes) -> None:
        from data.external_prices import ingest_ekz_payload

        try:
            ingest_ekz_payload(payload)
        except ValueError as exc:
            logger.error("MQTT price feed on %s rejected: %s", self.settings.price_topic, exc)
        except Exception:  # noqa: BLE001 — the paho network thread must keep running
            logger.exception("MQTT price feed on %s failed", self.settings.price_topic)

    # --- lifecycle ------------------------------------------------------------------------

    def start(self) -> None:
        settings = self.settings
        client = self._client_factory(f"earnie-{settings.topic_prefix}-{os.getpid()}")
        if settings.username:
            client.username_pw_set(settings.username, settings.password or None)
        client.will_set(
            topic(settings.topic_prefix, TOPIC_AVAILABILITY),
            PAYLOAD_OFFLINE,
            qos=1,
            retain=True,
        )
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        self._client = client
        self._record_link(connected=False, error="")
        # Async: an unreachable broker must not block daemon start; paho keeps retrying.
        client.connect_async(settings.host, settings.port, keepalive=KEEPALIVE_S)
        client.loop_start()
        self._thread = threading.Thread(
            target=self._publish_loop, name="ehal-mqtt-status", daemon=True
        )
        self._thread.start()
        logger.info(
            "MQTT carrier started: broker %s:%s, prefix %s",
            settings.host,
            settings.port,
            settings.topic_prefix,
        )

    def stop(self) -> None:
        self._stop.set()
        client = self._client
        if client is not None:
            try:
                client.publish(
                    topic(self.settings.topic_prefix, TOPIC_AVAILABILITY),
                    PAYLOAD_OFFLINE,
                    qos=1,
                    retain=True,
                )
                client.disconnect()
            finally:
                client.loop_stop()
        if self._thread is not None:
            self._thread.join(timeout=self._interval_s + 1.0)
        self._record_link(connected=False, error="")

    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def apply_topics(self, new: MqttSettings) -> tuple[list[str], list[str]]:
        """Take over changed topics (mapping, prices, Solcast) on the running session.

        Only for changes that keep the broker session (:func:`needs_reconnect` is False).
        Returns ``(added, removed)`` topic filters. While disconnected the next connect
        subscribes the new set.
        """
        if needs_reconnect(self.settings, new):
            raise ValueError("apply_topics: broker/login/prefix changed — reconnect instead")
        old_topics = subscription_topics(self.settings)
        new_topics = subscription_topics(new)
        added = [name for name in new_topics if name not in old_topics]
        removed = [name for name in old_topics if name not in new_topics]
        branches = frozenset(new.pv_solcast.values())
        if branches and self._solcast is None:
            from data.solcast_forecast import SolcastIngest

            self._solcast = SolcastIngest(tz=_planning_tz())
        # Swap settings before subscribing: retained values may arrive at once.
        self.settings = new
        self._solcast_branches = branches
        self._unparsed_topics.difference_update(removed)
        client = self._client
        if client is not None and self.is_connected():
            if removed:
                client.unsubscribe(removed)
            if added:
                client.subscribe([(name, 0) for name in added])
        return added, removed

    # --- publish --------------------------------------------------------------------------

    def _build_status(self) -> Mapping[str, float | int]:
        if self._status_builder is not None:
            return self._status_builder()
        from integrations.loxone_status_json import build_loxone_status_payload

        return build_loxone_status_payload()

    def publish_status_once(self) -> int:
        """Publish the status JSON plus every changed per-key value; returns topics sent."""
        if not self.is_connected():
            return 0
        sent = 0
        for msg_topic, text in status_messages(self.settings.topic_prefix, self._build_status()):
            with self._lock:
                unchanged = self._last_sent.get(msg_topic) == text
            if unchanged:
                continue
            self._client.publish(msg_topic, text, qos=1, retain=True)
            with self._lock:
                self._last_sent[msg_topic] = text
            sent += 1
        return sent

    def _publish_loop(self) -> None:
        while not self._stop.wait(self._interval_s):
            try:
                self.publish_status_once()
            except Exception:  # noqa: BLE001 — keep publishing on the next tick
                logger.exception("MQTT status publish failed")

    def _record_link(self, *, connected: bool, error: str) -> None:
        _write_link_status(
            {
                "ts": _utc_now(),
                "host": self.settings.host,
                "port": self.settings.port,
                "topic_prefix": self.settings.topic_prefix,
                "connected": connected,
                "error": error,
            }
        )


_carrier: EhalMqttCarrier | None = None
_carrier_lock = threading.Lock()


def _planning_tz():
    from zoneinfo import ZoneInfo

    import config

    return ZoneInfo(config.get_planning_timezone())


def settings_from_config() -> MqttSettings:
    import config

    return MqttSettings(
        enabled=bool(config.get("EHAL_MQTT_ENABLED")),
        host=str(config.get("EHAL_MQTT_HOST") or ""),
        port=int(config.get("EHAL_MQTT_PORT")),
        username=str(config.get("EHAL_MQTT_USERNAME") or ""),
        password=str(config.get("EHAL_MQTT_PASSWORD") or ""),
        topic_prefix=str(config.get("EHAL_MQTT_TOPIC_PREFIX")),
        price_topic=str(config.get("EHAL_MQTT_PRICE_TOPIC") or ""),
        price_tariff_id=str(config.get("EHAL_MQTT_PRICE_TARIFF_ID") or ""),
        price_export_tariff_id=str(config.get("EHAL_MQTT_PRICE_EXPORT_TARIFF_ID") or ""),
        topic_map=dict(config.get("EHAL_MQTT_TOPIC_MAP") or {}),
        pv_solcast=dict(config.get("EHAL_MQTT_PV_SOLCAST") or {}),
    )


def start_ehal_mqtt(settings: MqttSettings | None = None) -> EhalMqttCarrier | None:
    """Start the carrier when ``ehal.mqtt.enabled``; idempotent. Skipped in Shadow Mode."""
    from runtime_store.shadow.mode import is_shadow_mode

    resolved = settings if settings is not None else settings_from_config()
    if not resolved.enabled:
        logger.info("MQTT carrier not configured (ehal.mqtt.enabled=false)")
        return None
    if is_shadow_mode():
        logger.info("Shadow Mode: MQTT carrier not started (%s)", resolved.host)
        return None
    global _carrier
    with _carrier_lock:
        if _carrier is not None:
            return _carrier
        carrier = EhalMqttCarrier(resolved)
        carrier.start()
        _carrier = carrier
    atexit.register(stop_ehal_mqtt)
    return carrier


def stop_ehal_mqtt() -> None:
    global _carrier
    with _carrier_lock:
        carrier = _carrier
        _carrier = None
    if carrier is not None:
        carrier.stop()


REFRESH_UNCHANGED = "unchanged"
REFRESH_TOPICS = "topics"
REFRESH_RESTARTED = "restarted"
REFRESH_STARTED = "started"
REFRESH_STOPPED = "stopped"
CONFIG_WATCH_INTERVAL_S = 5.0


def refresh_ehal_mqtt(settings: MqttSettings) -> str:
    """Bring the running carrier in line with saved ``settings`` (no daemon restart).

    Topic changes (mapping, price topic, Solcast) are re-subscribed on the running
    session; broker, login or prefix changes reconnect; ``enabled`` starts or stops it.
    """
    with _carrier_lock:
        current = _carrier
    if current is None:
        if not settings.enabled:
            return REFRESH_UNCHANGED
        started = start_ehal_mqtt(settings)
        return REFRESH_STARTED if started is not None else REFRESH_UNCHANGED
    if current.settings == settings:
        return REFRESH_UNCHANGED
    if needs_reconnect(current.settings, settings):
        stop_ehal_mqtt()
        if not settings.enabled:
            logger.info("MQTT carrier stopped: ehal.mqtt.enabled is now false")
            return REFRESH_STOPPED
        logger.info(
            "MQTT broker settings changed — reconnecting to %s:%s (prefix %s)",
            settings.host,
            settings.port,
            settings.topic_prefix,
        )
        start_ehal_mqtt(settings)
        return REFRESH_RESTARTED
    added, removed = current.apply_topics(settings)
    logger.info(
        "MQTT topics updated without restart: subscribed %s, unsubscribed %s",
        added or "–",
        removed or "–",
    )
    return REFRESH_TOPICS


def saved_mqtt_settings() -> MqttSettings:
    """``ehal.mqtt`` as saved right now (``config.json`` + ``.env``), not the loaded config.

    The password follows the daemon's load order: ``.env`` wins when it has the key,
    otherwise the process environment (e.g. set by Docker).
    """
    import config
    from runtime_store.dotenv_io import _dotenv_values_safe
    from runtime_store.persist_paths import resolve_dotenv_path
    from settings.mqtt_settings import PASSWORD_ENV, parse_mqtt_block

    with open(config.CONFIG.config_path, encoding="utf-8") as handle:
        raw = json.load(handle)
    ehal = raw.get("ehal") if isinstance(raw, dict) else None
    block = ehal.get("mqtt") if isinstance(ehal, dict) else None
    dotenv = _dotenv_values_safe(resolve_dotenv_path())
    password = dotenv.get(PASSWORD_ENV) if PASSWORD_ENV in dotenv else os.getenv(PASSWORD_ENV)
    return parse_mqtt_block(block, password=str(password or ""))


def _watched_mtimes() -> tuple[float | None, ...]:
    import config
    from runtime_store.persist_paths import resolve_dotenv_path

    stamps: list[float | None] = []
    for path in (config.CONFIG.config_path, resolve_dotenv_path()):
        try:
            stamps.append(os.stat(path).st_mtime)
        except OSError:
            stamps.append(None)
    return tuple(stamps)


class MqttConfigWatch:
    """Applies saved MQTT settings to the running carrier when ``config.json``/``.env`` change."""

    def __init__(
        self,
        *,
        load: Callable[[], MqttSettings] = saved_mqtt_settings,
        mtimes: Callable[[], tuple[float | None, ...]] = _watched_mtimes,
        apply: Callable[[MqttSettings], str] = refresh_ehal_mqtt,
    ) -> None:
        self._load = load
        self._mtimes = mtimes
        self._apply = apply
        self._seen = mtimes()

    def check_once(self) -> str | None:
        """One poll; returns the refresh result, or ``None`` when no file changed."""
        stamps = self._mtimes()
        if stamps == self._seen:
            return None
        self._seen = stamps
        try:
            settings = self._load()
        except (OSError, ValueError) as exc:
            # The running carrier keeps its last valid settings; the UI validates on save.
            logger.error("MQTT settings changed but not applied: %s", exc)
            return None
        return self._apply(settings)


_watch_thread: threading.Thread | None = None
_watch_stop = threading.Event()


def start_mqtt_config_watch(interval_s: float = CONFIG_WATCH_INTERVAL_S) -> None:
    """Daemon: pick up MQTT settings saved in the UI within ``interval_s``; idempotent."""
    global _watch_thread
    from runtime_store.shadow.mode import is_shadow_mode

    if is_shadow_mode() or _watch_thread is not None:
        return
    # Module lookups at start time (not the defaults bound at class definition).
    watch = MqttConfigWatch(load=saved_mqtt_settings, mtimes=_watched_mtimes, apply=refresh_ehal_mqtt)

    def _loop() -> None:
        while not _watch_stop.wait(interval_s):
            try:
                watch.check_once()
            except Exception:  # noqa: BLE001 — keep watching on the next tick
                logger.exception("MQTT settings refresh failed")

    _watch_thread = threading.Thread(target=_loop, name="ehal-mqtt-config-watch", daemon=True)
    _watch_thread.start()


def probe_broker(
    settings: MqttSettings,
    *,
    timeout_s: float = 5.0,
    client_factory: Callable[[str], Any] = make_paho_client,
) -> str | None:
    """Connect once (UI "Verbindung testen"); ``None`` on success, else a German error."""
    done = threading.Event()
    outcome: dict[str, str] = {}

    def _on_connect(_client, _userdata, _flags, reason_code, _properties) -> None:
        if getattr(reason_code, "is_failure", False):
            outcome["error"] = f"Broker hat die Verbindung abgelehnt: {reason_code}"
        done.set()

    client = client_factory(f"earnie-probe-{os.getpid()}")
    if settings.username:
        client.username_pw_set(settings.username, settings.password or None)
    client.on_connect = _on_connect
    try:
        client.connect(settings.host, settings.port, keepalive=10)
    except OSError as exc:
        return f"Broker {settings.host}:{settings.port} nicht erreichbar: {exc}"
    client.loop_start()
    try:
        if not done.wait(timeout_s):
            return f"Keine Antwort vom Broker {settings.host}:{settings.port} innerhalb {timeout_s:g} s."
        return outcome.get("error")
    finally:
        client.disconnect()
        client.loop_stop()
