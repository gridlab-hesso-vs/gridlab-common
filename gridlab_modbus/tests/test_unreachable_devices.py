"""
A device that does not answer, a connection that cannot be made, and a server whose port
cannot be opened: each an error of the caller, in the type it catches.
"""

import socket

import pytest

from gridlab_modbus.modbus_tcp import ModbusReadingFailed, ModbusTCPClient, ModbusTCPServer, ModbusWritingFailed

REQUESTS = [
    (ModbusReadingFailed, lambda c: c.read_holding_registers(5, 2, slave=1)),
    (ModbusReadingFailed, lambda c: c.read_input_registers(5, 2, slave=1)),
    (ModbusReadingFailed, lambda c: c.read_coils(5, 2, slave=1)),
    (ModbusReadingFailed, lambda c: c.read_discrete_inputs(5, 2, slave=1)),
    (ModbusWritingFailed, lambda c: c.write_holding_registers(5, [1, 2], slave=1)),
    (ModbusWritingFailed, lambda c: c.write_holding_register(5, 1, slave=1)),
    (ModbusWritingFailed, lambda c: c.write_coils(5, [True, False], slave=1)),
]


@pytest.fixture
def silent():
    """A port that accepts connections and never answers."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        yield s.getsockname()[1]


def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("failure, request_", REQUESTS)
def test_no_answer_is_a_failed_request(silent, failure, request_):
    client = ModbusTCPClient("127.0.0.1", silent, timeout_s=0.1, retries=0)
    with pytest.raises(failure, match=r"address=5.*slave=1: .*No response received") as info:
        request_(client)
    client.close()
    assert info.value.exception_code is None
    assert type(info.value.__cause__).__name__ == "ModbusIOException"


@pytest.mark.parametrize("failure, request_", REQUESTS)
def test_no_connection_is_a_failed_request(failure, request_):
    with pytest.raises(failure, match="address=5"):
        request_(ModbusTCPClient("127.0.0.1", closed_port(), timeout_s=0.2, retries=0))


def test_a_server_that_started_accepts_connections_at_once():
    server = ModbusTCPServer(host="127.0.0.1", port=closed_port(), blocking=False)
    server.write_holding_registers(3, [42])
    for _ in range(2):      # and again after a stop
        server.start()
        client = ModbusTCPClient("127.0.0.1", server.port, retries=0)
        assert client.open() and client.read_holding_registers(3, 1) == [42]
        client.close()
        server.stop()


@pytest.mark.parametrize("blocking", [False, True])
def test_a_port_in_use_is_raised_by_start(silent, blocking):
    server = ModbusTCPServer(host="127.0.0.1", port=silent, blocking=blocking)
    with pytest.raises(RuntimeError, match=f"cannot listen on 127.0.0.1:{silent}"):
        server.start()
