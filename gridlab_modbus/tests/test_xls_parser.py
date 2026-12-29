"""The Excel register map: blank cells, duplicates, column layout, and the types of the numbers read."""

import subprocess
import sys

import pytest
from openpyxl import Workbook

from gridlab_modbus.modbus_xls_parser import SHEETS, parse_modbusdata_from_xls


@pytest.fixture
def book(tmp_path):
    """book(area, rows, extra columns...) -> the path of a map with these rows ({column: value}) in one area's sheet."""
    def make(area, rows, *extra, drop=()):
        workbook = Workbook()
        workbook.remove(workbook.active)
        for name, cfg in SHEETS.items():
            sheet = workbook.create_sheet(cfg["sheet"])
            columns = [c for c in cfg["cols"] if c not in drop] + (list(extra) if name == area else [])
            sheet.append(columns)
            for row in rows if name == area else ():
                sheet.append([row.get(column) for column in columns])
        path = tmp_path / "map.xlsx"
        workbook.save(path)
        return path
    return make


def reg(name, address=None, type_="uint16", **cells):
    return {"Name": name, "Address": address, "Type": type_, **{k.replace("_", " "): v for k, v in cells.items()}}


def specs(path, **options):
    return dict(parse_modbusdata_from_xls(path, **options).get_var_specs())


def test_a_name_used_twice_is_refused(book):
    path = book("input_register", [reg("a", 0), reg("x", 1), reg("x", 2), reg("power", 3)])
    with pytest.raises(ValueError, match="Duplicate variable name 'x' in sheet 'input registers'"):
        parse_modbusdata_from_xls(path)


@pytest.mark.parametrize("cells, digits", [
    (dict(Scale_factor=0.1), 1),
    (dict(Scale_factor=0.001), 3),
    (dict(Scale_factor=10), 0),
    (dict(), 0),
    (dict(Offset=0.25), 2),
    (dict(type_="float"), 6),
    (dict(Scale_ref="sf"), 6),
    (dict(Scale_factor=0.1, Decimal_digits=0), 0),      # written: kept as written
    (dict(type_="float", Decimal_digits=2), 2),
])
def test_blank_decimal_digits_keep_the_resolution(book, cells, digits):
    path = book("input_register", [reg("v", 0, **cells)], "Offset", "Scale ref")
    assert specs(path)["v"].decimal_digits == digits


def test_a_blank_default_is_no_default(book):
    path = book("holding_register", [reg("a", 0, Direction="W"), reg("b", 1, Direction="W", Default_value=0)])
    found = specs(path)
    assert found["a"].default is None and found["b"].default == 0
    path = book("coil", [{"Name": "c", "Address": 0, "Direction": "W"},
                         {"Name": "d", "Address": 1, "Direction": "W", "Default value": 1}])
    found = specs(path)
    assert found["c"].default is None and found["d"].default is True


def test_blank_addresses_follow_and_overlaps_are_named(book):
    model = parse_modbusdata_from_xls(book("input_register", [reg("a", 5, "float"), reg("b"), reg("c", 10)]))
    assert [(b.initial_address, list(b.var_specs)) for b in model.blocks] == [(5, ["a", "b"]), (10, ["c"])]
    with pytest.raises(ValueError, match="Address 6 of 'b' in sheet 'input registers' must be >= 7"):
        parse_modbusdata_from_xls(book("input_register", [reg("a", 5, "float"), reg("b", 6)]))


def test_gaps_filled_directions_inverted_and_addresses_shifted(book):
    path = book("holding_register", [reg("a", 0, Direction="R"), reg("b", 3, Direction="R")])
    (block,) = parse_modbusdata_from_xls(path, fill_gaps=True, invert_rw=True, register_offset=100).blocks
    assert (block.initial_address, block.direction) == (100, "output")
    assert list(block.var_specs) == ["a", "empty_filler_h101", "empty_filler_h102", "b"]


def test_a_column_of_numbers_has_one_type(book):
    """A scale factor of 1 beside a 0.1 is 1.0, so both registers decode to a float; text that spells a number is one."""
    found = specs(book("input_register", [reg("a", 0, Scale_factor=1), reg("b", 1, Scale_factor="0.1")]))
    assert [(type(s.scale_factor), s.scale_factor) for s in found.values()] == [(float, 1.0), (float, 0.1)]
    found = specs(book("input_register", [reg("a", 0, Scale_factor=1), reg("b", 1, Scale_factor=10)]))
    assert [type(s.scale_factor) for s in found.values()] == [int, int]


def test_size_column_is_optional_and_other_columns_are_not(book):
    assert specs(book("input_register", [reg("a", 0)], "Size (bytes)")).keys() == {"a"}
    with pytest.raises(ValueError, match=r"Missing columns: \['Unit'\]"):
        parse_modbusdata_from_xls(book("input_register", [reg("a", 0)], drop=("Unit",)))


def test_a_missing_sheet_is_named(tmp_path):
    Workbook().save(tmp_path / "empty.xlsx")
    with pytest.raises(ValueError, match="Worksheet named 'holding registers' not found"):
        parse_modbusdata_from_xls(tmp_path / "empty.xlsx")


def test_the_parser_does_not_import_pandas():
    code = "import sys, gridlab_modbus.modbus_xls_parser; print('pandas' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "False"
