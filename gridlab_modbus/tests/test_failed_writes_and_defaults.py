"""
What the model holds after a write that fails, and what initializing the outputs from
their defaults writes; the names a block refuses.
"""

import pytest

from gridlab_modbus.modbus_data_model import Block, InitMode, ModbusData, VarSpec
from gridlab_modbus.modbus_tcp import ModbusInterface, ModbusWritingFailed


class Device(ModbusInterface):
    """Holding registers in a dict; refuses every write when `refuses`."""

    def __init__(self, regs=None, refuses=False):
        self.regs, self.refuses = dict(regs or {}), refuses

    def read_holding_registers(self, address, count, slave=0):
        return [self.regs.get(address + i, 0) for i in range(count)]

    def write_holding_registers(self, address, values, slave=0):
        if self.refuses:
            raise ModbusWritingFailed("refused", exception_code=3)
        self.regs.update({address + i: v for i, v in enumerate(values)})


def model(device, *specs):
    block = Block(storage="holding_register", initial_address=0, direction="output")
    for spec in specs:
        block.add_var(spec)
    data = ModbusData(blocks=[block])
    data.assign_modbus_interface(device)
    return data


@pytest.mark.parametrize("write", [
    lambda data: data.write_var_value("p", 50),
    lambda data: data.set_var_value("p", 50, write_now=True),
])
def test_a_value_is_kept_only_when_its_write_succeeds(write):
    device = Device({0: 7})
    data = model(device, VarSpec("p", "sint16"))
    data.initialize(mode=InitMode.READ_INPUTS_AND_OUTPUTS)
    device.refuses = True
    with pytest.raises(ModbusWritingFailed):
        write(data)
    assert data.get_var_value("p") == 7
    device.refuses = False
    write(data)
    assert data.get_var_value("p") == 50 and device.regs[0] == 50


def test_a_value_set_without_writing_waits_for_sync_write():
    device = Device()
    data = model(device, VarSpec("p", "sint16"))
    data.set_var_value("p", 50)
    assert data.get_var_value("p") == 50 and device.regs == {}
    data.sync_write()
    assert device.regs == {0: 50}


def test_an_output_without_default_keeps_the_value_the_device_holds():
    device = Device({0: 100, 1: 3})
    data = model(device, VarSpec("limit_pct", "uint16"), VarSpec("mode", "uint16", default=1))
    data.initialize(mode=InitMode.INIT_OUTPUTS_FROM_DEFAULTS)
    assert device.regs == {0: 100, 1: 1}


def test_a_default_of_zero_is_written():
    device = Device({0: 1})
    model(device, VarSpec("breaker", "uint16", default=0)).initialize(mode=InitMode.INIT_OUTPUTS_FROM_DEFAULTS)
    assert device.regs == {0: 0}


def test_a_block_refuses_a_name_it_already_has():
    block = Block(storage="input_register", initial_address=10)
    block.add_var(VarSpec("p", "uint16"))
    with pytest.raises(ValueError, match="Duplicate variable name 'p'"):
        block.add_var(VarSpec("p", "float"))
