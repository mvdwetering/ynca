from collections.abc import Generator
from contextlib import contextmanager
import socket
import threading
import time
from unittest import mock

import pytest
import serialx

from ynca.communication.connection import YncaConnection
from ynca.communication.protocol import YncaProtocol, YncaProtocolStatus
from ynca.errors import YncaConnectionError, YncaConnectionFailed

from .mock_serialx import MockSerial

SHORT_DELAY = 0.5


@contextmanager
def active_connection(
    serial_mock: MockSerial,
    delay_after_close: float = SHORT_DELAY,
    communication_log_size: int = 0,
) -> Generator[YncaConnection, None, None]:
    serial_mock.stub(
        receive_bytes=b"@SYS:MODELNAME=?\r\n",
        send_bytes=b"@SYS:MODELNAME=TESTMODEL\r\n",
    )  # Keep alive

    try:
        connection = YncaConnection.create_from_serial_url(serial_mock.port)
        connection.connect(communication_log_size=communication_log_size)
        yield connection
    finally:
        # Need to make sure messages actually got sent by the thread
        # on the other side of the queue.
        # Don't know how to check properly so just delay a bit :/
        # Note that delay depends on amount of commands sent because of the 100ms command spacing
        time.sleep(delay_after_close)
        connection.close()


def test_close_uninitialized() -> None:
    connection = YncaConnection("dummy")
    assert not connection.connected
    connection.close()
    assert not connection.connected


def test_connect(mock_serial: MockSerial) -> None:
    keep_alive = mock_serial.stub(
        receive_bytes=b"@SYS:MODELNAME=?\r\n",
        send_bytes=b"@SYS:MODELNAME=TESTMODEL\r\n",
    )

    connection = YncaConnection(mock_serial.port)
    connection.connect()
    assert connection.connected
    assert connection.num_commands_sent == 0

    # Need to make sure messages actually got sent by the thread :/
    time.sleep(SHORT_DELAY)

    connection.close()
    assert not connection.connected
    assert connection.num_commands_sent == 0

    # Double keep alive test intended because device can eat first one
    assert keep_alive.calls == 2


def test_connect_invalid_port() -> None:
    connection = YncaConnection("invalid")
    with pytest.raises(YncaConnectionError):
        connection.connect()


def test_connect_runtime_error(mock_serial: MockSerial) -> None:
    with mock.patch(
        "ynca.communication.connection.serialx.serial_for_url",
        side_effect=RuntimeError("Runtime error"),
    ):
        connection = YncaConnection(mock_serial.port)
        with pytest.raises(YncaConnectionFailed):
            connection.connect()


def test_reader_start_failure_cleans_up() -> None:
    serial_port = mock.MagicMock()
    write_attempted = threading.Event()
    sender_threads: list[threading.Thread] = []
    disconnect_callback = mock.MagicMock()
    connection = YncaConnection("dummy_port")

    def write(_data: bytes) -> int:
        sender_threads.append(threading.current_thread())
        write_attempted.set()
        return len(_data)

    def fail_reader_start() -> None:
        assert write_attempted.wait(timeout=2)
        raise RuntimeError

    serial_port.write.side_effect = write
    with (
        mock.patch(
            "ynca.communication.connection.serialx.serial_for_url",
            return_value=serial_port,
        ),
        mock.patch(
            "ynca.communication.connection._ReaderThread.start",
            side_effect=fail_reader_start,
        ),
        pytest.raises(YncaConnectionFailed),
    ):
        connection.connect(disconnect_callback=disconnect_callback)

    assert not connection.connected
    serial_port.close.assert_called_once()
    disconnect_callback.assert_not_called()
    assert sender_threads
    assert not sender_threads[0].is_alive()
    connection.close()


def test_sender_start_failure_cleans_up() -> None:
    serial_port = mock.MagicMock()
    disconnect_callback = mock.MagicMock()
    connection = YncaConnection("dummy_port")

    with (
        mock.patch(
            "ynca.communication.connection.serialx.serial_for_url",
            return_value=serial_port,
        ),
        mock.patch(
            "ynca.communication.protocol.threading.Thread.start",
            side_effect=RuntimeError,
        ),
        pytest.raises(YncaConnectionFailed),
    ):
        connection.connect(disconnect_callback=disconnect_callback)

    assert not connection.connected
    serial_port.close.assert_called_once()
    disconnect_callback.assert_not_called()
    connection.close()

    def no_data(_buffer: bytearray, *, timeout: float | None = None) -> int:
        time.sleep(min(timeout or 0.01, 0.01))
        return 0

    serial_port.readinto.side_effect = no_data
    with mock.patch(
        "ynca.communication.connection.serialx.serial_for_url", return_value=serial_port
    ):
        try:
            connection.connect(disconnect_callback=disconnect_callback)
            assert connection.connected
        finally:
            connection.close()
    assert serial_port.close.call_count == 2
    disconnect_callback.assert_not_called()


def test_reconnect_closes_previous_port() -> None:
    serial_ports = [mock.MagicMock(), mock.MagicMock()]

    def no_data(_buffer: bytearray, *, timeout: float | None = None) -> int:
        time.sleep(min(timeout or 0.01, 0.01))
        return 0

    for serial_port in serial_ports:
        serial_port.readinto.side_effect = no_data

    with mock.patch(
        "ynca.communication.connection.serialx.serial_for_url", side_effect=serial_ports
    ):
        connection = YncaConnection("dummy_port")
        try:
            connection.connect()
            connection.connect()

            serial_ports[0].close.assert_called_once()
        finally:
            connection.close()


def test_reconnect_preserves_disconnect_callback() -> None:
    disconnect_event = threading.Event()
    fail_second_read = threading.Event()
    serial_ports = [mock.MagicMock(), mock.MagicMock()]
    connection = YncaConnection("dummy_port")

    def no_data(_buffer: bytearray, *, timeout: float | None = None) -> int:
        time.sleep(min(timeout or 0.01, 0.01))
        return 0

    def fail_read(_buffer: bytearray, *, timeout: float | None = None) -> int:
        fail_second_read.wait(timeout=max(timeout or 0, 5.0))
        raise serialx.SerialException

    serial_ports[0].readinto.side_effect = no_data
    serial_ports[1].readinto.side_effect = fail_read

    def close_and_signal() -> None:
        connection.close()
        disconnect_event.set()

    first_callback = mock.MagicMock(side_effect=connection.close)
    second_callback = mock.MagicMock(side_effect=close_and_signal)

    with mock.patch(
        "ynca.communication.connection.serialx.serial_for_url", side_effect=serial_ports
    ):
        try:
            connection.connect(disconnect_callback=first_callback)
            connection.connect(disconnect_callback=second_callback)

            first_callback.assert_not_called()
            fail_second_read.set()

            assert disconnect_event.wait(timeout=2.0)
            assert not connection.connected
        finally:
            connection.close()

    first_callback.assert_not_called()
    second_callback.assert_called_once()


def test_disconnect() -> None:
    disconnect_event = threading.Event()
    disconnect_callback = mock.MagicMock(side_effect=lambda: disconnect_event.set())

    read_should_fail = threading.Event()

    mock_ser = mock.MagicMock()

    def controlled_readinto(_buffer: bytearray, *, timeout: float | None = None) -> int:
        # Block until the test triggers a simulated disconnect, just like a real
        # serial port would block until data arrives or the connection drops.
        read_should_fail.wait(timeout=max(timeout or 0, 5.0))
        msg = "Simulated unexpected disconnect"
        raise serialx.SerialException(msg)

    mock_ser.readinto.side_effect = controlled_readinto

    with mock.patch(
        "ynca.communication.connection.serialx.serial_for_url", return_value=mock_ser
    ):
        connection = YncaConnection("dummy_port")

        try:
            connection.connect(disconnect_callback=disconnect_callback)

            # Trigger the simulated disconnect; controlled_read raises SerialException
            # which the ReaderThread detects and routes to connection_lost().
            read_should_fail.set()

            assert disconnect_event.wait(timeout=2.0), (
                "Disconnect callback not called within timeout"
            )
        finally:
            connection.close()

    assert disconnect_callback.call_count == 1


def test_disconnect_oserror() -> None:
    """OSError from the serial transport must still fire the disconnect callback."""
    disconnect_event = threading.Event()
    disconnect_callback = mock.MagicMock(side_effect=lambda: disconnect_event.set())

    read_should_fail = threading.Event()

    mock_ser = mock.MagicMock()

    def controlled_readinto(_buffer: bytearray, *, timeout: float | None = None) -> int:
        read_should_fail.wait(timeout=max(timeout or 0, 5.0))
        raise OSError(5, "Input/output error")

    mock_ser.readinto.side_effect = controlled_readinto

    with mock.patch(
        "ynca.communication.connection.serialx.serial_for_url", return_value=mock_ser
    ):
        connection = YncaConnection("dummy_port")

        try:
            connection.connect(disconnect_callback=disconnect_callback)
            read_should_fail.set()

            assert disconnect_event.wait(timeout=2.0), (
                "Disconnect callback not called within timeout"
            )
        finally:
            connection.close()

    assert disconnect_callback.call_count == 1


def test_disconnect_callback_can_close_connection() -> None:
    disconnect_event = threading.Event()
    read_should_fail = threading.Event()
    mock_ser = mock.MagicMock()
    connection = YncaConnection("dummy_port")

    def close_connection() -> None:
        connection.close()
        disconnect_event.set()

    disconnect_callback = mock.MagicMock(side_effect=close_connection)

    def controlled_readinto(_buffer: bytearray, *, timeout: float | None = None) -> int:
        read_should_fail.wait(timeout=max(timeout or 0, 5.0))
        raise serialx.SerialException

    mock_ser.readinto.side_effect = controlled_readinto

    with mock.patch(
        "ynca.communication.connection.serialx.serial_for_url", return_value=mock_ser
    ):
        connection.connect(disconnect_callback=disconnect_callback)
        read_should_fail.set()

        assert disconnect_event.wait(timeout=2.0)

    assert not connection.connected
    disconnect_callback.assert_called_once()


@pytest.mark.parametrize(
    "error_type", [serialx.SerialException, serialx.SerialTimeoutException]
)
def test_send_error(error_type: type[Exception]) -> None:
    write_attempted = threading.Event()
    disconnect_event = threading.Event()
    disconnect_callback = mock.MagicMock(side_effect=disconnect_event.set)
    mock_ser = mock.MagicMock()

    def controlled_write(_data: bytes) -> int:
        write_attempted.set()
        raise error_type

    def no_data(_buffer: bytearray, *, timeout: float | None = None) -> int:
        time.sleep(min(timeout or 0.01, 0.01))
        return 0

    mock_ser.write.side_effect = controlled_write
    mock_ser.readinto.side_effect = no_data

    with mock.patch(
        "ynca.communication.connection.serialx.serial_for_url", return_value=mock_ser
    ):
        connection = YncaConnection("dummy_port")
        try:
            connection.connect(disconnect_callback=disconnect_callback)

            assert write_attempted.wait(timeout=2.0)
            assert disconnect_event.wait(timeout=2.0)
            assert not connection.connected
        finally:
            connection.close()

    mock_ser.write.assert_called_once()
    disconnect_callback.assert_called_once()


def test_send_raw(mock_serial: MockSerial) -> None:
    with active_connection(mock_serial) as connection:
        raw_data = mock_serial.stub(receive_bytes=b"RAW DATA", send_bytes=b"")

        connection.raw("RAW DATA")
        assert connection.num_commands_sent == 1

    assert raw_data.calls == 1


def test_send_uses_crlf(mock_serial: MockSerial) -> None:
    with active_connection(mock_serial) as connection:
        mock_serial.stub(receive_bytes=b"RAW DATA", send_bytes=b"")

        connection.raw("RAW DATA")

    assert b"RAW DATA\r\n" in mock_serial.received


def test_send_put(mock_serial: MockSerial) -> None:
    with active_connection(mock_serial) as connection:
        put_data = mock_serial.stub(
            receive_bytes=b"@Subunit:Function=Value\r\n", send_bytes=b""
        )

        connection.put("Subunit", "Function", "Value")
        assert connection.num_commands_sent == 1

    assert put_data.calls == 1


def test_send_get(mock_serial: MockSerial) -> None:
    with active_connection(mock_serial) as connection:
        get_data = mock_serial.stub(
            receive_bytes=b"@Subunit:Function=?\r\n", send_bytes=b""
        )

        connection.get("Subunit", "Function")
        assert connection.num_commands_sent == 1

    assert get_data.calls == 1


def test_peer_disconnect(mock_serial: MockSerial) -> None:
    disconnect_event = threading.Event()
    disconnect_callback = mock.MagicMock(side_effect=disconnect_event.set)
    connection = YncaConnection(mock_serial.port)

    try:
        connection.connect(disconnect_callback=disconnect_callback)
        mock_serial.disconnect_client()

        assert disconnect_event.wait(timeout=2)
        assert not connection.connected
        disconnect_callback.assert_called_once()
    finally:
        connection.close()


def test_peer_disconnect_before_accept() -> None:
    accept_ready = threading.Event()
    release_accept = threading.Event()
    disconnect_event = threading.Event()

    class PausedAcceptMockSerial(MockSerial):
        def _accept(self) -> socket.socket | None:
            accept_ready.set()
            release_accept.wait()
            return super()._accept()

    mock_serial = PausedAcceptMockSerial()
    connection = YncaConnection(mock_serial.port)

    try:
        assert accept_ready.wait(timeout=2)
        mock_serial.disconnect_client()
        release_accept.set()
        connection.connect(disconnect_callback=disconnect_event.set)
        assert disconnect_event.wait(timeout=2)
        assert not connection.connected
    finally:
        release_accept.set()
        connection.close()
        mock_serial.close()


def test_split_response(mock_serial: MockSerial) -> None:
    with active_connection(mock_serial) as connection:
        mock_serial.stub(
            receive_bytes=b"@MAIN:AVAIL=?",
            send_bytes=b"@MAIN:AVAIL=Ready\r\n",
            split_at=5,
        )
        message_callback = mock.MagicMock()
        connection.register_message_callback(message_callback)

        connection.get("MAIN", "AVAIL")

        time.sleep(SHORT_DELAY)
        message_callback.assert_called_once_with(
            YncaProtocolStatus.OK, "MAIN", "AVAIL", "Ready"
        )


def test_message_callbacks(mock_serial: MockSerial) -> None:
    with active_connection(mock_serial) as connection:
        mock_serial.stub(
            receive_bytes=b"@RequestSubunit1:RequestFunction1=?\r\n",
            send_bytes=b"@ResponseSubunit1:ResponseFunction1=ResponseValue1\r\n",
        )
        mock_serial.stub(
            receive_bytes=b"@RequestSubunit2:RequestFunction2=?\r\n",
            send_bytes=b"@ResponseSubunit2:ResponseFunction2=ResponseValue2\r\n",
        )

        # 2 message callbacks registered
        message_callback_1 = mock.MagicMock()
        message_callback_2 = mock.MagicMock()
        connection.register_message_callback(message_callback_1)
        connection.register_message_callback(message_callback_2)

        connection.get("RequestSubunit1", "RequestFunction1")

        time.sleep(SHORT_DELAY)
        assert message_callback_1.call_count == 1
        assert message_callback_2.call_count == 1
        call_args_1 = mock.call(
            YncaProtocolStatus.OK,
            "ResponseSubunit1",
            "ResponseFunction1",
            "ResponseValue1",
        )
        assert message_callback_1.call_args == call_args_1
        assert message_callback_2.call_args == call_args_1

        # Unregister message callback 1, duplicate register message callback 2
        connection.unregister_message_callback(message_callback_1)
        connection.register_message_callback(message_callback_2)

        connection.get("RequestSubunit2", "RequestFunction2")

        time.sleep(SHORT_DELAY)
        assert message_callback_1.call_count == 1
        assert message_callback_2.call_count == 2
        assert message_callback_2.call_args == mock.call(
            YncaProtocolStatus.OK,
            "ResponseSubunit2",
            "ResponseFunction2",
            "ResponseValue2",
        )

        # Unregister message callback too many times
        connection.unregister_message_callback(message_callback_1)


def test_protocol_status(mock_serial: MockSerial) -> None:
    with active_connection(mock_serial) as connection:
        # Undefined response
        mock_serial.stub(
            receive_bytes=b"@Subunit:Function=Undefined\r\n",
            send_bytes=b"@UNDEFINED\r\n",
        )

        # Restricted response
        mock_serial.stub(
            receive_bytes=b"@Subunit:Function=Restricted\r\n",
            send_bytes=b"@RESTRICTED\r\n",
        )

        message_callback = mock.MagicMock()
        connection.register_message_callback(message_callback)

        connection.put("Subunit", "Function", "Undefined")
        time.sleep(SHORT_DELAY)
        assert message_callback.call_args == mock.call(
            YncaProtocolStatus.UNDEFINED, mock.ANY, mock.ANY, mock.ANY
        )

        connection.put("Subunit", "Function", "Restricted")
        time.sleep(SHORT_DELAY)
        assert message_callback.call_args == mock.call(
            YncaProtocolStatus.RESTRICTED, mock.ANY, mock.ANY, mock.ANY
        )


def test_get_communication_log_items(mock_serial: MockSerial) -> None:
    with active_connection(mock_serial, communication_log_size=5) as connection:
        time.sleep(SHORT_DELAY)
        logitems = connection.get_communication_log_items()
        assert len(logitems) == 4  # Send en received keep-alive

        connection.get("Subunit", "Function")
        time.sleep(SHORT_DELAY)
        logitems = connection.get_communication_log_items()
        assert len(logitems) == 5  # 1 dropped out due to size limit


def test_keep_alive(mock_serial: MockSerial) -> None:
    # Tweak the internal keep-alive interval to keep test short
    YncaProtocol.KEEP_ALIVE_INTERVAL = 2  # type: ignore[attr-defined]

    with active_connection(mock_serial, communication_log_size=100) as connection:
        message_callback = mock.MagicMock()
        connection.register_message_callback(message_callback)

        time.sleep(SHORT_DELAY)
        logitems = connection.get_communication_log_items()
        assert len(logitems) == 4  # Send en received keep-alive are logged

        time.sleep(2)
        logitems = connection.get_communication_log_items()
        assert len(logitems) == 6  # 1 additional keep alive pair

        # Keep alives do not generate message callbacks
        assert message_callback.call_count == 0

        # Manual sending of MODELNAME (which is internal keep alive)
        # must still work as expected
        connection.get("SYS", "MODELNAME")
        time.sleep(SHORT_DELAY)
        assert message_callback.call_args == mock.call(
            YncaProtocolStatus.OK, "SYS", "MODELNAME", "TESTMODEL"
        )


def test_keep_alive_without_response_disconnects(mock_serial: MockSerial) -> None:
    # No stub, so the keep-alive never gets a response
    disconnected = threading.Event()

    with mock.patch.object(YncaProtocol, "KEEP_ALIVE_INTERVAL", 0.5):
        connection = YncaConnection(mock_serial.port)
        connection.connect(disconnect_callback=disconnected.set)
        try:
            assert connection.connected
            assert disconnected.wait(5)
            assert not connection.connected
        finally:
            connection.close()
