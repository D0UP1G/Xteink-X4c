"""BlueZ D-Bus GATT Peripheral server (`dbus-fast`) for Xteink X4C RPi Hub.

Exports:
- org.freedesktop.DBus.ObjectManager at /org/bluez/x4c_rpi_hub
- org.bluez.GattService1 (primary) for BLE_SERVICE_UUID
- org.bluez.GattCharacteristic1 (RX write / write-without-response)
- org.bluez.GattCharacteristic1 (TX notify / read)
- org.bluez.LEAdvertisement1 (peripheral advertising local_name + service UUID)

Gracefully returns False from start() when BlueZ, system D-Bus, or dbus-fast is
unavailable (e.g. dev machines and CI).

NOTE: Do NOT enable `from __future__ import annotations` in this module because
`dbus-fast` parses D-Bus type signature strings (`"ay"`, `"a{sv}"`, etc.) directly
from Python function annotations at class definition time.
"""

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional

from .bridge import BleApiBridge
from .framing import (
    BLE_RX_CHAR_UUID,
    BLE_SERVICE_UUID,
    BLE_TX_CHAR_UUID,
    DEFAULT_BLE_NAME,
    MAX_RESPONSE_BYTES,
    MIN_MTU,
    FeedStatus,
    FrameReassembler,
    encode_frames,
)

logger = logging.getLogger(__name__)

APP_PATH = "/org/bluez/x4c_rpi_hub"
SERVICE_PATH = f"{APP_PATH}/service0"
RX_CHAR_PATH = f"{SERVICE_PATH}/char0"
TX_CHAR_PATH = f"{SERVICE_PATH}/char1"
ADV_PATH = f"{APP_PATH}/adv0"

BLUEZ_SERVICE = "org.bluez"
DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
DBUS_PROP_IFACE = "org.freedesktop.DBus.Properties"
GATT_MANAGER_IFACE = "org.bluez.GattManager1"
LE_ADV_MANAGER_IFACE = "org.bluez.LEAdvertisingManager1"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHAR_IFACE = "org.bluez.GattCharacteristic1"
LE_ADV_IFACE = "org.bluez.LEAdvertisement1"

DEFAULT_REASSEMBLY_TIMEOUT_SEC = 10.0
TX_INTER_CHUNK_DELAY_SEC = 0.002


def _unwrap_variant(value: Any) -> Any:
    return getattr(value, "value", value)


class BleGattSessionManager:
    """Transport-agnostic chunk RX/TX state machine shared by BlueZ D-Bus and unit tests."""

    def __init__(
        self,
        bridge: BleApiBridge,
        notify_cb: Callable[[bytes], Awaitable[None]],
        *,
        inter_chunk_delay_sec: float = TX_INTER_CHUNK_DELAY_SEC,
        reassembly_timeout_sec: float = DEFAULT_REASSEMBLY_TIMEOUT_SEC,
    ) -> None:
        self.bridge = bridge
        self._notify_cb = notify_cb
        self._inter_chunk_delay_sec = inter_chunk_delay_sec
        self._reassembly_timeout_sec = reassembly_timeout_sec
        self._reassemblers: dict[str, FrameReassembler] = {}
        self._session_mtus: dict[str, int] = {}
        self._tx_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _get_reassembler(self, session_id: str) -> FrameReassembler:
        r = self._reassemblers.get(session_id)
        if r is None:
            r = FrameReassembler(
                max_payload_bytes=self.bridge.max_req_bytes,
                timeout_sec=self._reassembly_timeout_sec,
            )
            self._reassemblers[session_id] = r
        return r

    def update_mtu(self, session_id: str, mtu: int) -> None:
        if mtu >= MIN_MTU:
            self._session_mtus[session_id] = int(mtu)

    def get_mtu(self, session_id: str) -> int:
        return self._session_mtus.get(session_id, MIN_MTU)

    def on_disconnect(self, session_id: str) -> None:
        self._reassemblers.pop(session_id, None)
        self._session_mtus.pop(session_id, None)
        self.bridge.clear_session(session_id)

    async def handle_rx_chunk(
        self,
        chunk: bytes,
        session_id: str = "default",
        mtu: Optional[int] = None,
    ) -> None:
        """Feed one RX chunk and dispatch complete messages or frame errors."""
        if mtu is not None:
            self.update_mtu(session_id, mtu)

        reassembler = self._get_reassembler(session_id)
        status = reassembler.feed_chunk(chunk)

        if status == FeedStatus.NEED_MORE:
            return
        if status == FeedStatus.ABORTED:
            logger.debug("BLE request aborted (session=%s msg_id=%d)", session_id, reassembler.message_id)
            return
        if status == FeedStatus.ERROR:
            msg_id = reassembler.message_id
            reason = reassembler.error_reason
            logger.warning("BLE frame error (session=%s msg_id=%d): %s", session_id, msg_id, reason)
            if 1 <= msg_id <= 65535:
                err_payload = self.bridge.make_frame_error_response(reason)
                await self._send_framed(msg_id, err_payload, session_id)
            return

        # FeedStatus.COMPLETE
        msg_id = reassembler.message_id
        payload = reassembler.payload
        reassembler.reset()

        resp_payload = await self.bridge.handle_json_message(payload, session_id=session_id)
        await self._send_framed(msg_id, resp_payload, session_id)

    def schedule_rx_chunk(
        self,
        chunk: bytes,
        session_id: str = "default",
        mtu: Optional[int] = None,
    ) -> None:
        """Non-blocking wrapper for D-Bus WriteValue callback."""
        if mtu is not None:
            self.update_mtu(session_id, mtu)

        reassembler = self._get_reassembler(session_id)
        status = reassembler.feed_chunk(chunk)

        if status == FeedStatus.NEED_MORE:
            return
        if status == FeedStatus.ABORTED:
            logger.debug("BLE request aborted (session=%s msg_id=%d)", session_id, reassembler.message_id)
            return
        if status == FeedStatus.ERROR:
            msg_id = reassembler.message_id
            reason = reassembler.error_reason
            logger.warning("BLE frame error (session=%s msg_id=%d): %s", session_id, msg_id, reason)
            if 1 <= msg_id <= 65535:
                err_payload = self.bridge.make_frame_error_response(reason)
                self._spawn(self._send_framed(msg_id, err_payload, session_id))
            return

        msg_id = reassembler.message_id
        payload = reassembler.payload
        reassembler.reset()
        self._spawn(self._dispatch_and_send(msg_id, payload, session_id))

    async def _dispatch_and_send(self, msg_id: int, payload: bytes, session_id: str) -> None:
        resp_payload = await self.bridge.handle_json_message(payload, session_id=session_id)
        await self._send_framed(msg_id, resp_payload, session_id)

    async def _send_framed(self, msg_id: int, payload: bytes, session_id: str) -> None:
        mtu = self.get_mtu(session_id)
        chunks = encode_frames(
            msg_id,
            payload,
            negotiated_mtu=mtu,
            max_payload_bytes=max(MAX_RESPONSE_BYTES, self.bridge.max_resp_bytes),
        )
        async with self._tx_lock:
            for idx, frame in enumerate(chunks):
                await self._notify_cb(frame)
                if idx + 1 < len(chunks) and self._inter_chunk_delay_sec > 0:
                    await asyncio.sleep(self._inter_chunk_delay_sec)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.create_task(self._guarded(coro))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    @staticmethod
    async def _guarded(coro: Awaitable[Any]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Unhandled error in BLE GATT task")

    async def cancel_pending(self) -> None:
        tasks = list(self._bg_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()


class BleGattServer:
    """BlueZ D-Bus GATT Peripheral server wrapping BleApiBridge."""

    def __init__(
        self,
        bridge: BleApiBridge,
        *,
        local_name: str = DEFAULT_BLE_NAME,
        adapter: str = "hci0",
        enabled: bool = True,
    ) -> None:
        self.bridge = bridge
        self.local_name = local_name
        self.adapter = adapter
        self.enabled = enabled
        self._bus: Any = None
        self._running = False
        self._tx_char: Any = None
        self._gatt_mgr: Any = None
        self._adv_mgr: Any = None
        self._notifying = False
        self._session_mgr = BleGattSessionManager(bridge, self._send_tx_notification)

    @property
    def is_running(self) -> bool:
        return self._running

    async def _send_tx_notification(self, frame: bytes) -> None:
        if self._tx_char is None or not self._notifying:
            return
        self._tx_char.set_value(frame)

    def _on_device_props_signal(self, msg: Any) -> None:
        try:
            if (
                msg.interface != DBUS_PROP_IFACE
                or msg.member != "PropertiesChanged"
                or not msg.path
                or not msg.body
                or len(msg.body) < 2
            ):
                return
            iface_name, changed = msg.body[0], msg.body[1]
            if iface_name != DEVICE_IFACE or not isinstance(changed, dict):
                return
            connected_var = changed.get("Connected")
            if connected_var is not None and not bool(_unwrap_variant(connected_var)):
                logger.info("BLE central disconnected: %s", msg.path)
                self._session_mgr.on_disconnect(str(msg.path))
        except Exception:
            logger.debug("Ignored malformed D-Bus PropertiesChanged signal", exc_info=True)

    async def start(self) -> bool:
        """Connect to system D-Bus and register GATT service + LE advertisement."""
        if not self.enabled:
            logger.info("BLE GATT server disabled in config")
            return False
        if self._running:
            return True

        try:
            from dbus_fast import BusType, DBusError, Variant
            from dbus_fast.aio import MessageBus
            from dbus_fast.service import PropertyAccess, ServiceInterface, dbus_property, method
        except ImportError:
            logger.warning("dbus-fast not installed; BLE GATT server unavailable")
            return False

        adapter_path = f"/org/bluez/{self.adapter}"

        try:
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        except (FileNotFoundError, OSError, DBusError) as exc:
            logger.warning("System D-Bus unavailable (%s); BLE GATT server skipped", exc)
            return False

        server = self

        class _GattService(ServiceInterface):
            def __init__(self) -> None:
                super().__init__(GATT_SERVICE_IFACE)

            @dbus_property(access=PropertyAccess.READ, name="UUID")  # type: ignore[misc]
            def uuid(self) -> "s":  # noqa: F821
                return BLE_SERVICE_UUID

            @dbus_property(access=PropertyAccess.READ, name="Primary")  # type: ignore[misc]
            def primary(self) -> "b":  # noqa: F821
                return True

        class _RxCharacteristic(ServiceInterface):
            def __init__(self) -> None:
                super().__init__(GATT_CHAR_IFACE)
                self._last_value = b""

            @dbus_property(access=PropertyAccess.READ, name="UUID")  # type: ignore[misc]
            def uuid(self) -> "s":  # noqa: F821
                return BLE_RX_CHAR_UUID

            @dbus_property(access=PropertyAccess.READ, name="Service")  # type: ignore[misc]
            def service(self) -> "o":  # noqa: F821
                return SERVICE_PATH

            @dbus_property(access=PropertyAccess.READ, name="Flags")  # type: ignore[misc]
            def flags(self) -> "as":  # noqa: F821
                return ["write", "write-without-response"]

            @method()
            def ReadValue(self, options: "a{sv}") -> "ay":  # noqa: F821, N802
                return self._last_value

            @method()
            def WriteValue(self, value: "ay", options: "a{sv}") -> None:  # noqa: F821, N802
                raw = bytes(value)
                self._last_value = raw
                session_id = "default"
                mtu: Optional[int] = None
                if isinstance(options, dict):
                    dev = options.get("device")
                    if dev is not None:
                        session_id = str(_unwrap_variant(dev))
                    mtu_opt = options.get("mtu")
                    if mtu_opt is not None:
                        try:
                            mtu = int(_unwrap_variant(mtu_opt))
                        except (TypeError, ValueError):
                            mtu = None
                server._session_mgr.schedule_rx_chunk(raw, session_id=session_id, mtu=mtu)

        class _TxCharacteristic(ServiceInterface):
            def __init__(self) -> None:
                super().__init__(GATT_CHAR_IFACE)
                self._value = b""

            def set_value(self, data: bytes) -> None:
                self._value = data
                self.emit_properties_changed({"Value": data})

            @dbus_property(access=PropertyAccess.READ, name="UUID")  # type: ignore[misc]
            def uuid(self) -> "s":  # noqa: F821
                return BLE_TX_CHAR_UUID

            @dbus_property(access=PropertyAccess.READ, name="Service")  # type: ignore[misc]
            def service(self) -> "o":  # noqa: F821
                return SERVICE_PATH

            @dbus_property(access=PropertyAccess.READ, name="Flags")  # type: ignore[misc]
            def flags(self) -> "as":  # noqa: F821
                return ["notify", "read"]

            @dbus_property(access=PropertyAccess.READ, name="Notifying")  # type: ignore[misc]
            def notifying(self) -> "b":  # noqa: F821
                return server._notifying

            @dbus_property(access=PropertyAccess.READ, name="Value")  # type: ignore[misc]
            def value(self) -> "ay":  # noqa: F821
                return self._value

            @method()
            def ReadValue(self, options: "a{sv}") -> "ay":  # noqa: F821, N802
                return self._value

            @method()
            def StartNotify(self) -> None:  # noqa: N802
                server._notifying = True
                logger.info("BLE central enabled TX notifications")

            @method()
            def StopNotify(self) -> None:  # noqa: N802
                server._notifying = False
                logger.info("BLE central disabled TX notifications")

        class _Advertisement(ServiceInterface):
            def __init__(self) -> None:
                super().__init__(LE_ADV_IFACE)

            @dbus_property(access=PropertyAccess.READ, name="Type")  # type: ignore[misc]
            def adv_type(self) -> "s":  # noqa: F821
                return "peripheral"

            @dbus_property(access=PropertyAccess.READ, name="ServiceUUIDs")  # type: ignore[misc]
            def service_uuids(self) -> "as":  # noqa: F821
                return [BLE_SERVICE_UUID]

            @dbus_property(access=PropertyAccess.READ, name="LocalName")  # type: ignore[misc]
            def local_name(self) -> "s":  # noqa: F821
                return server.local_name

            @dbus_property(access=PropertyAccess.READ, name="Includes")  # type: ignore[misc]
            def includes(self) -> "as":  # noqa: F821
                return ["tx-power"]

            @method()
            def Release(self) -> None:  # noqa: N802
                logger.info("BlueZ released BLE advertisement")

        class _ObjectManager(ServiceInterface):
            def __init__(self) -> None:
                super().__init__(DBUS_OM_IFACE)

            @method()
            def GetManagedObjects(self) -> "a{oa{sa{sv}}}":  # noqa: F821, N802
                return {
                    SERVICE_PATH: {
                        GATT_SERVICE_IFACE: {
                            "UUID": Variant("s", BLE_SERVICE_UUID),
                            "Primary": Variant("b", True),
                        }
                    },
                    RX_CHAR_PATH: {
                        GATT_CHAR_IFACE: {
                            "UUID": Variant("s", BLE_RX_CHAR_UUID),
                            "Service": Variant("o", SERVICE_PATH),
                            "Flags": Variant("as", ["write", "write-without-response"]),
                        }
                    },
                    TX_CHAR_PATH: {
                        GATT_CHAR_IFACE: {
                            "UUID": Variant("s", BLE_TX_CHAR_UUID),
                            "Service": Variant("o", SERVICE_PATH),
                            "Flags": Variant("as", ["notify", "read"]),
                        }
                    },
                }

        try:
            self._bus = bus
            om = _ObjectManager()
            svc = _GattService()
            rx = _RxCharacteristic()
            tx = _TxCharacteristic()
            adv = _Advertisement()
            self._tx_char = tx

            bus.export(APP_PATH, om)
            bus.export(SERVICE_PATH, svc)
            bus.export(RX_CHAR_PATH, rx)
            bus.export(TX_CHAR_PATH, tx)
            bus.export(ADV_PATH, adv)
            bus.add_message_handler(self._on_device_props_signal)

            introspection = await bus.introspect(BLUEZ_SERVICE, adapter_path)
            proxy = bus.get_proxy_object(BLUEZ_SERVICE, adapter_path, introspection)

            # Best-effort power on adapter
            try:
                adapter_props = proxy.get_interface(DBUS_PROP_IFACE)
                await adapter_props.call_set(ADAPTER_IFACE, "Powered", Variant("b", True))
            except Exception as exc:
                logger.debug("Could not set BlueZ adapter Powered=True: %s", exc)

            gatt_mgr = proxy.get_interface(GATT_MANAGER_IFACE)
            adv_mgr = proxy.get_interface(LE_ADV_MANAGER_IFACE)
            await gatt_mgr.call_register_application(APP_PATH, {})
            await adv_mgr.call_register_advertisement(ADV_PATH, {})

            self._gatt_mgr = gatt_mgr
            self._adv_mgr = adv_mgr
            self._running = True
            logger.info(
                "BLE GATT server active on %s (name=%r, service=%s)",
                self.adapter,
                self.local_name,
                BLE_SERVICE_UUID,
            )
            return True
        except (FileNotFoundError, OSError, DBusError, Exception) as exc:
            logger.warning("Failed to start BlueZ BLE GATT server (%s); continuing HTTP-only", exc)
            await self.stop()
            return False

    async def stop(self) -> None:
        """Unregister BlueZ advertisement/application and disconnect D-Bus."""
        await self._session_mgr.cancel_pending()
        if self._adv_mgr is not None:
            try:
                await self._adv_mgr.call_unregister_advertisement(ADV_PATH)
            except Exception:
                pass
            self._adv_mgr = None
        if self._gatt_mgr is not None:
            try:
                await self._gatt_mgr.call_unregister_application(APP_PATH)
            except Exception:
                pass
            self._gatt_mgr = None
        if self._bus is not None:
            try:
                self._bus.disconnect()
            except Exception:
                pass
            self._bus = None
        self._tx_char = None
        self._notifying = False
        self._running = False
