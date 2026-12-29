
"""
Excel to ModbusData parser.

Allows the users to define a list of registers and their properties in an Excel spreadsheet,
and then parse it into the internal ModbusData representation (`modbus_data_model`)
used by the rest of the code.

Each Modbus area (holding registers, input registers, coils, discrete inputs)
is described in a dedicated worksheet. The parser normalizes the spreadsheet
content, validates addresses and types, and builds Block and VarSpec objects
accordingly.

The resulting ModbusData object can be used directly by the Modbus data model
and synchronization layers.

Although some validation rules are present in the Excel sheets for user convenience
at the time of defining the register specifications, this module intentionally
ignores Excel validation rules.

Optional columns: any sheet may include a 'Periodic' column (TRUE/FALSE, default
TRUE). It maps to Block.periodic — set FALSE for read-once nameplate/status rows
and write-once configuration rows so they are handled at init only and skipped in
the periodic sync loop. Consecutive rows that share direction and Periodic group
into one block, so keep your one-shot rows together.

Register sheets may also include 'Scale ref' and 'Scale mode' columns for a scale
factor supplied by another register (e.g. SunSpec). 'Scale ref' names the register
holding the scale; 'Scale mode' is 'exponent' (physical = raw * 10**sf, default) or
'factor' (physical = raw * sf). These are resolved once during ModbusData.initialize()
and folded into the variable's constant scale_factor, so mark the referenced
scale register Periodic=FALSE (read once at init).

Register sheets may also include a 'Sentinel' column for SunSpec-style "not
implemented" handling (default blank = off). 'auto' (or 'sunspec'/'default') applies
the type-derived sentinel — uint16 0xFFFF, sint16 -32768, uint32/sint32 likewise,
float NaN; an explicit number sets a custom invalid value. A register reading its
sentinel decodes to None instead of a number, and a variable whose 'Scale ref'
source is itself not-implemented also decodes to None.


Register sheets may also include an 'Offset' column (default blank = 0): the
physical value is raw * scale factor + offset, and writes apply the inverse. A
'Word order' column (default blank = 'big') sets the order of the two registers of
a 32-bit integer or float: 'big' is the Modbus convention (high word at the lower
address), 'little' the word-swapped layout some devices use (low word first).


Blank cells: 'Decimal digits' left blank keeps the register's resolution (the decimals
of its scale factor and offset; 6 for a float or a value with a 'Scale ref'). 'Default
value' left blank means no default: initializing the outputs from their defaults leaves
such a register at the value it holds.

'Size (bytes)' is optional and not read, the type gives the size. 'Min value' and 'Max
value' are carried on the VarSpec for the caller to check. The 'string' type exists in
the model (VarSpec) but not in a spreadsheet.


The main function is `parse_modbusdata_from_xls`.

Fabrizio Sossan
"""

from decimal import Decimal
from os import PathLike
from typing import Any, get_args

from openpyxl import load_workbook

from .modbus_data_model import ModbusData, ModbusArea, VarSpec, ValueTypeToConstruct, Block


# Avoid openpyxl's warnings about  Excel validation rules (not used relevant here).
import warnings
warnings.filterwarnings(
    "ignore",
    message="Data Validation extension is not supported and will be removed",
    category=UserWarning,
    module=r"openpyxl\..*",
)


SHEETS = {
    "holding_register": {
        "sheet": "holding registers",
        "cols": ["Address", "Name", "Direction", "Type", "Scale factor", "Unit",
                 "Default value", "Min value", "Max value", "Decimal digits", "Notes"],
        "kind": "register",
        "has_direction": True,
    },
    "input_register": {
        "sheet": "input registers",
        "cols": ["Address", "Name", "Type", "Scale factor", "Unit",
                 "Default value", "Min value", "Max value", "Decimal digits", "Notes"],
        "kind": "register",
        "has_direction": False,
    },
    "coil": {
        "sheet": "coils",
        "cols": ["Address", "Name", "Direction", "Default value", "Notes"],
        "kind": "discrete",
        "has_direction": True,
    },
    "discrete_input": {
        "sheet": "discrete inputs",
        "cols": ["Address", "Name", "Default value", "Notes"],
        "kind": "discrete",
        "has_direction": False,
    },
}


# Optional columns: recognized on any sheet, not required. Spreadsheets that omit
# them stay valid. 'Periodic' maps to Block.periodic (refresh cadence); 'Scale ref'
# and 'Scale mode' map to VarSpec dynamic scaling (register-supplied scale factor);
# 'Sentinel' maps to VarSpec.sentinel ("not implemented" handling); 'Offset' and
# 'Word order' map to VarSpec.offset and VarSpec.word_order. 'Size (bytes)' is not read.
OPTIONAL_COLS = {"Size (bytes)", "Periodic", "Scale ref", "Scale mode", "Sentinel", "Offset", "Word order"}

# Spreadsheet cell values accepted for the optional 'Sentinel' column.
_SENTINEL_AUTO = {"auto", "default", "sunspec", "yes", "true", "1", "y"}
_SENTINEL_OFF = {"false", "no", "n", "0", "off"}

# Spreadsheet cell values accepted for the optional 'Periodic' column.
_PERIODIC_TRUE = {"true", "1", "yes", "y", "periodic", "cyclic", "poll"}
_PERIODIC_FALSE = {"false", "0", "no", "n", "once", "static", "init", "one-shot", "oneshot"}

# Spreadsheet cell values accepted for the optional 'Scale mode' column.
_SCALE_MODE_EXP = {"exponent", "exp", "sunssf", "sf", "pow10"}
_SCALE_MODE_FAC = {"factor", "mul", "multiplier", "gain"}

# Spreadsheet cell values accepted for the optional 'Word order' column.
_WORD_ORDER_BIG = {"big", "high first", "high-low", "msw first", "abcd"}
_WORD_ORDER_LITTLE = {"little", "low first", "low-high", "lsw first", "swapped", "cdab"}


def _coerce_periodic(value) -> bool:
    """
    Coerce a spreadsheet 'Periodic' cell to a bool. Blank/missing defaults to True
    (block synced every cycle); recognized one-shot values map to False.
    """
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(int(value))
    s = str(value).strip().lower()
    if s == "":
        return True
    if s in _PERIODIC_TRUE:
        return True
    if s in _PERIODIC_FALSE:
        return False
    raise ValueError(f"Unrecognized 'Periodic' value: {value!r} (use TRUE/FALSE).")


def _coerce_scale_ref(value) -> str | None:
    """Coerce a spreadsheet 'Scale ref' cell to a variable name or None (blank)."""
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def _coerce_scale_mode(value) -> str:
    """Coerce a spreadsheet 'Scale mode' cell to 'exponent' (default) or 'factor'."""
    if value is None:
        return "exponent"
    s = str(value).strip().lower()
    if s == "" or s in _SCALE_MODE_EXP:
        return "exponent"
    if s in _SCALE_MODE_FAC:
        return "factor"
    raise ValueError(f"Unrecognized 'Scale mode' value: {value!r} (use 'exponent' or 'factor').")


def _coerce_sentinel(value):
    """
    Coerce a spreadsheet 'Sentinel' cell. Blank/off -> None (no handling);
    'auto'/keyword -> 'auto' (VarSpec resolves it to the type-derived SunSpec
    sentinel); an explicit number (e.g. 32767 or 0xFFFF) -> that raw value.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "auto" if value else None
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if s == "" or s.lower() in _SENTINEL_OFF:
        return None
    if s.lower() in _SENTINEL_AUTO:
        return "auto"
    try:
        return int(s, 0)   # explicit value, supports "0xFFFF" / "-32768"
    except ValueError:
        raise ValueError(
            f"Unrecognized 'Sentinel' value: {value!r} (use 'auto', a number, or leave blank)."
        )


def _coerce_offset(value) -> float:
    """Coerce a spreadsheet 'Offset' cell to a number (blank = 0)."""
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError(f"Unrecognized 'Offset' value: {value!r} (use a number).")
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if s == "":
        return 0
    try:
        return float(s)
    except ValueError:
        raise ValueError(f"Unrecognized 'Offset' value: {value!r} (use a number).") from None


def _coerce_word_order(value) -> str:
    """Coerce a spreadsheet 'Word order' cell to 'big' (default: high word first) or 'little' (low word first)."""
    if value is None:
        return "big"
    s = str(value).strip().lower()
    if s == "" or s in _WORD_ORDER_BIG:
        return "big"
    if s in _WORD_ORDER_LITTLE:
        return "little"
    raise ValueError(f"Unrecognized 'Word order' value: {value!r} (use 'big' or 'little').")


# Text cells that mean a blank one.
_BLANK_TEXT = {"", "#N/A", "#NA", "<NA>", "N/A", "NA", "n/a", "NaN", "nan", "NULL", "null", "None"}

# Columns of numbers. Text that spells a number ("0.1") is taken as one there.
_NUMERIC_COLS = {"Address", "Scale factor", "Default value", "Min value", "Max value", "Decimal digits", "Offset", "Sentinel"}

# Decimals kept when 'Decimal digits' is blank and the scale factor does not tell them.
_DEFAULT_DECIMALS = 6


def _cell_value(cell) -> Any:
    """A cell's value: None when blank or an Excel error, an int for a whole number (Excel stores 5 as 5.0)."""
    value = cell.value
    if value is None or cell.data_type == "e" or (isinstance(value, str) and value in _BLANK_TEXT):
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _as_numbers(values: list) -> list:
    """
    A column of numbers with one type throughout: ints when every cell holds a whole number,
    floats when one does not or is blank (blanks stay None). So a register's decoded value has
    the same type whichever row it is on. A column holding anything else is left as it is.
    """
    numbers = []
    for value in values:
        if isinstance(value, bool):
            return values
        if isinstance(value, str):
            try:
                value = float(value) if any(c in value for c in ".eE") else int(value)
            except ValueError:
                return values
        if value is not None and not isinstance(value, (int, float)):
            return values
        numbers.append(value)
    if all(isinstance(value, int) for value in numbers):
        return numbers
    return [None if value is None else float(value) for value in numbers]


def _read_sheet(xls_filename: str | PathLike, sheet: str) -> tuple[list, list[dict[str, Any]]]:
    """The column names (first row) and the rows of a worksheet, as {column: value}, a blank cell None."""
    book = load_workbook(xls_filename, read_only=True, data_only=True, keep_links=False)
    try:
        if sheet not in book.sheetnames:
            raise ValueError(f"Worksheet named '{sheet}' not found in '{xls_filename}'.")
        worksheet = book[sheet]
        worksheet.reset_dimensions()    # some writers store a wrong extent, which read-only mode would trust
        table = [[_cell_value(cell) for cell in row] for row in worksheet.iter_rows()]
    finally:
        book.close()

    for row in table:                   # cells formatted but empty, past the last one filled in
        while row and row[-1] is None:
            row.pop()
    while table and not table[-1]:
        table.pop()
    width = max((len(row) for row in table), default=0)
    if width == 0:
        return [], []
    header, *body = [row + [None] * (width - len(row)) for row in table]
    columns = [list(column) for column in zip(*body)] if body else [[] for _ in header]
    columns = [_as_numbers(column) if name in _NUMERIC_COLS else column for name, column in zip(header, columns)]
    return header, [dict(zip(header, row)) for row in zip(*columns)]


def _decimals(row: dict[str, Any]) -> int:
    """The decimals a register's value is rounded to: its 'Decimal digits', or when blank those its resolution needs."""
    if row["Decimal digits"] is not None:
        return int(row["Decimal digits"])
    if row["Type"] == "float" or _coerce_scale_ref(row.get("Scale ref")) is not None:
        return _DEFAULT_DECIMALS
    steps = (row["Scale factor"], _coerce_offset(row.get("Offset")))
    return max(max(0, -Decimal(str(step)).normalize().as_tuple().exponent) for step in steps if step is not None)


def parse_modbus_area_from_xls(xls_filename: str | PathLike, area: ModbusArea, *, invert_rw: bool = False,
                               register_offset: int = 0) -> list[dict[str, Any]]:
    """
    Parse one Modbus area definition sheet from an excel file: one {column: value} per
    named row, in address order, normalized (types, sizes, decimals, addresses filled in).
    """
    cfg = SHEETS[area]
    sheet = cfg["sheet"]
    expected_cols = cfg["cols"]

    # --------------------------------
    # Validation: ensure that excel file has the expected columns in the expected order, and no extra unnamed columns.
    # --------------------------------
    actual_cols, rows = _read_sheet(xls_filename, sheet)

    unnamed = [i + 1 for i, c in enumerate(actual_cols) if c is None]
    if unnamed:
        raise ValueError(
            f"Sheet '{sheet}' in '{xls_filename}' contains unnamed columns: {unnamed}. "
            f"Please remove extra empty columns."
        )

    # The required columns must match exactly (including order); the optional
    # ones may appear anywhere.
    required_actual = [c for c in actual_cols if c not in OPTIONAL_COLS]

    if required_actual != expected_cols:
        missing = [c for c in expected_cols if c not in required_actual]
        extra = [c for c in required_actual if c not in expected_cols]

        msg = (
            f"Invalid column layout in sheet '{sheet}' of '{xls_filename}'.\n"
            f"Expected required columns (exact order): {expected_cols}\n"
            f"Actual required columns:                 {required_actual}\n"
            f"(Optional columns allowed anywhere: {sorted(OPTIONAL_COLS)})\n"
        )
        if missing:
            msg += f"Missing columns: {missing}\n"
        if extra:
            msg += f"Extra columns:   {extra}\n"

        # Detect “same set but different order”
        if not missing and not extra and len(required_actual) == len(expected_cols):
            msg += "Columns are correct but the order is wrong.\n"

        raise ValueError(msg)

    # Drop unnamed rows
    rows = [row for row in rows if row["Name"] is not None and str(row["Name"]).strip() != ""]

    next_address = 0
    names = set()
    for row in rows:
        name = row["Name"]
        if name in names:
            raise ValueError(f"Duplicate variable name '{name}' in sheet '{sheet}'.")
        names.add(name)

        row["Periodic"] = _coerce_periodic(row.get("Periodic"))
        if cfg["has_direction"] and invert_rw:
            row["Direction"] = {"R": "W", "W": "R"}.get(row["Direction"], row["Direction"])

        # Type, size (in registers, or bits) and decimals
        size = 1
        if cfg["kind"] == "register":
            t = row["Type"] = str(row["Type"]).lower()
            if t == "array":
                raise NotImplementedError("Array types are not currently supported. Please specify individual registers for each array element.")
            if t not in ValueTypeToConstruct:
                raise ValueError(f"Unsupported register type '{t}' for variable '{name}' in sheet '{sheet}'.")
            size = ValueTypeToConstruct[t].sizeof() // 2
            row["Decimal digits"] = _decimals(row)
        row["Size"] = size

        # Address: a blank one follows the row before; no overlaps
        address = next_address if row["Address"] is None else int(row["Address"])
        if address < next_address:
            raise ValueError(f"Address {address} of '{name}' in sheet '{sheet}' must be >= {next_address}: "
                             "it overlaps the row before, or the rows are not in address order.")
        next_address = address + size
        row["Address"] = address + register_offset

    return rows


RW_TO_DIR = {"R": "input", "W": "output"}
FILLER = {
    "holding_register": lambda block, addr: block.add_uint16(f"empty_filler_h{addr}", 0, address=addr),
    "input_register":   lambda block, addr: block.add_uint16(f"empty_filler_r{addr}", 0, address=addr),
    "coil":            lambda block, addr: block.add_bool(f"empty_filler_c{addr}", False, address=addr),
    "discrete_input":  lambda block, addr: block.add_bool(f"empty_filler_d{addr}", False, address=addr),
}


def create_blocks_from_rows(rows: list[dict[str, Any]], area: ModbusArea, fill_gaps: bool = True) -> list[Block]:
    """The blocks of one area, from the rows of parse_modbus_area_from_xls: one per run of rows sharing direction and Periodic."""
    cfg = SHEETS[area]

    blocks: list[Block] = []
    current_block = None
    current_address = None

    for row in rows:
        addr, name = row["Address"], row["Name"]
        direction = RW_TO_DIR[row["Direction"]] if cfg["has_direction"] else "input"

        if (
            current_block is None
            or direction != current_block.direction
            or row["Periodic"] != current_block.periodic
            or (not fill_gaps and current_address < addr)
        ):
            current_block = Block(storage=area, initial_address=addr, direction=direction, periodic=row["Periodic"])
            blocks.append(current_block)
            current_address = addr

        while current_address < addr:   # only with fill_gaps: a gap starts a new block otherwise
            FILLER[area](current_block, current_address)
            current_address += 1

        if cfg["kind"] == "register":
            current_block.add_var(VarSpec(
                name=name,
                value_type=row["Type"],
                default=row["Default value"],
                unit="-" if row["Unit"] is None else row["Unit"],
                decimal_digits=row["Decimal digits"],
                notes="" if row["Notes"] is None else row["Notes"],
                scale_factor=1 if row["Scale factor"] is None else row["Scale factor"],
                scale_ref=_coerce_scale_ref(row.get("Scale ref")),
                scale_mode=_coerce_scale_mode(row.get("Scale mode")),
                sentinel=_coerce_sentinel(row.get("Sentinel")),
                min_val=row["Min value"],
                max_val=row["Max value"],
                offset=_coerce_offset(row.get("Offset")),
                word_order=_coerce_word_order(row.get("Word order")),
            ))
        else:
            default = row["Default value"]
            current_block.add_var(VarSpec(name=name, value_type="bit", default=None if default is None else bool(default),
                                          notes=row["Notes"] if isinstance(row["Notes"], str) else ""))

        current_address = addr + row["Size"]

    return blocks


def parse_modbusdata_from_xls(
        fname: str | PathLike,
        fill_gaps: bool = False,
        invert_rw: bool = False,
        register_offset: int = 0,
    ) -> ModbusData:
    """
    Parse a full Modbus Excel specification file into a ModbusData object.

    This function reads all Modbus area sheets defined in the specification
    (holding registers, input registers, coils, and discrete inputs), converts
    each sheet into Block objects, and aggregates them into a ModbusData
    instance.

    Parameters
    ----------
    fname : str
        Path to the Excel Modbus specification file.
    fill_gaps : bool, optional
        If True, automatically insert filler variables to cover unused address
        ranges so that register maps remain contiguous.
    invert_rw : bool, optional
        If True, swap "R" and "W" directions when parsing the spreadsheet.
        Useful when the spreadsheet describes the device from the opposite
        communication perspective.
    register_offset : int, optional
        Offset to add to all register address values when parsing the spreadsheet.

    Returns
    -------
    ModbusData
        Fully populated ModbusData object containing all parsed blocks.
    """

    data = ModbusData()
    for modbus_area in get_args(ModbusArea):
        rows = parse_modbus_area_from_xls(fname, modbus_area, invert_rw=invert_rw, register_offset=register_offset)
        for block in create_blocks_from_rows(rows, modbus_area, fill_gaps):
            data.add_block(block)
    return data
