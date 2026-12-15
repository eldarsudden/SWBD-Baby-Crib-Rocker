"""Serialized Bluetooth transport with device-confirmed state."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from bleak import BleakClient, BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .const import CHARACTERISTIC_UUID, DEFAULT_PERSISTENT_CONNECTION, SERVICE_UUID
from .protocol import QUERY, RockerState

_LOGGER = logging.getLogger(__name__)
STATE_TIMEOUT = 10


class SwbdClient:
    """Serialize complete BLE operations; never replay an ambiguous write."""

    def __init__(
        self,
        get_device: Callable[[], BLEDevice | None],
        name: str,
        on_state: Callable[[RockerState], None],
        on_disconnect: Callable[[], None],
        *,
        persistent_connection: bool = DEFAULT_PERSISTENT_CONNECTION,
    ) -> None:
        self._get_device = get_device
        self._name = name
        self._on_state = on_state
        self._on_disconnect = on_disconnect
        self._persistent_connection = persistent_connection
        self._stopped = False
        self._cleanup_required = False
        self._cleanup_task: asyncio.Task[None] | None = None
        self._client: BleakClient | None = None
        self._characteristic: BleakGATTCharacteristic | None = None
        self._lock = asyncio.Lock()
        self._received = asyncio.Event()
        self.state: RockerState | None = None

    def _disconnected(self, client: BleakClient) -> None:
        if client is self._client and not self._cleanup_required:
            self.state = None
            self._received.set()
            self._on_disconnect()

    def _accept(self, data: bytearray) -> None:
        try:
            state = RockerState.parse(data)
        except ValueError:
            _LOGGER.debug("Ignoring invalid SWBD packet: %s", data.hex())
            return
        self.state = state
        self._received.set()
        self._on_state(state)

    async def _connect(self) -> None:
        if self._client:
            if self._client.is_connected and not self._cleanup_required:
                return
            # An unsuccessful release or link loss must be cleaned up before a
            # new session can be allocated.
            await self._close()
        self.state = None
        device = self._get_device()
        if device is None:
            raise BleakError("Rocker is not visible to a connectable Bluetooth adapter")
        client = await establish_connection(
            BleakClientWithServiceCache,
            device,
            self._name,
            disconnected_callback=self._disconnected,
            ble_device_callback=self._get_device,
        )
        self._client = client
        service = client.services.get_service(SERVICE_UUID)
        char = service.get_characteristic(CHARACTERISTIC_UUID) if service else None
        if char is None or not {"write", "write-without-response"}.intersection(char.properties):
            raise BleakError("SWBD writable FFE1 characteristic is missing")
        if not {"notify", "indicate", "read"}.intersection(char.properties):
            raise BleakError("SWBD FFE1 characteristic cannot report state")
        self._characteristic = char
        if {"notify", "indicate"}.intersection(char.properties):

            def notified(sender: BleakGATTCharacteristic, data: bytearray) -> None:
                if client is self._client and client.is_connected and not self._cleanup_required:
                    self._accept(data)

            await client.start_notify(char, notified)

    async def _write(self, packet: bytes) -> None:
        assert self._client is not None and self._characteristic is not None
        await self._client.write_gatt_char(
            self._characteristic,
            packet,
            response="write" in self._characteristic.properties,
        )

    async def _wait_state(self) -> RockerState:
        assert self._client is not None and self._characteristic is not None
        if "read" in self._characteristic.properties:
            self._accept(await self._client.read_gatt_char(self._characteristic))
        async with asyncio.timeout(STATE_TIMEOUT):
            await self._received.wait()
        if not self._client.is_connected or self.state is None:
            raise BleakError("Rocker disconnected before reporting state")
        return self.state

    async def _query(self) -> RockerState:
        self._received.clear()
        await self._write(QUERY)
        return await self._wait_state()

    @asynccontextmanager
    async def _operation(self) -> AsyncIterator[None]:
        """Hold the lock through query, command/readback and any disconnect."""
        async with self._lock:
            if self._stopped:
                raise BleakError("Rocker connection is stopped")
            succeeded = False
            try:
                await self._connect()
                yield
                succeeded = True
            finally:
                if not succeeded or not self._persistent_connection:
                    await self._close()

    async def async_update(self) -> RockerState:
        async with self._operation():
            return await self._query()

    async def async_set_field(self, field: str, value: int | bool) -> RockerState:
        async with self._operation():
            # Refresh first: a physical button may have changed another field.
            state = await self._query()
            packet = state.command(field, value)
            self._received.clear()
            await self._write(packet)
            return await self._wait_state()

    async def _disconnect_backend(self, client: BleakClient) -> None:
        await client.disconnect()
        if client.is_connected:
            raise BleakError("SWBD connection is still active after disconnect")
        self._client = None
        self._cleanup_required = False

    @staticmethod
    def _cleanup_finished(task: asyncio.Task[None]) -> None:
        # Retrieve exceptions even when the caller was cancelled while waiting.
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.debug("Failed to close SWBD connection: %s", error)

    async def _close(self) -> None:
        self._characteristic = None
        self.state = None
        self._received.set()
        if self._client is None:
            return
        # Suppress intentional disconnect callbacks, but keep the owner on
        # cleanup failure so the next operation cannot open a duplicate session.
        self._cleanup_required = True
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._disconnect_backend(self._client))
            self._cleanup_task.add_done_callback(self._cleanup_finished)
        # Cancellation of a command must not abandon the backend release.
        await asyncio.shield(self._cleanup_task)

    async def async_stop(self) -> None:
        self._stopped = True
        async with self._lock:
            await self._close()
