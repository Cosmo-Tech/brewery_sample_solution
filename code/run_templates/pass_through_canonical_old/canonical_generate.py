"""Test rows generated in the run, written as a PostgreSQL CSV file.

Every value is a function of the row's id, 1 to N, so a given N always gives the
same table. Rows are built a batch at a time with numpy and pyarrow, so memory
holds one batch whatever N is, and written with pyarrow's CSV writer: every text
quoted, NULL an empty unquoted field, which is the PostgreSQL CSV that
``save_result_csv_to_table`` reads by default.

``wide_data`` mixes values that vary with the id with values cycled from fixed
lists, chosen for what a CSV transfer can get wrong: NULL apart from an empty
string and from the texts ``NULL`` and ``\\N``, quotes, commas, line breaks,
non-ASCII text, integer extremes, NaN and infinities, numerics wider than a
float, time zone offsets, JSON ``null`` apart from SQL NULL, empty arrays and
NULL elements. ``narrow_data`` is a fact table's shape: five numbers, never NULL.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

BATCH_ROWS = 100_000

Column = Callable[[np.ndarray], pa.Array]

_DAY_2000 = 10_957  # 2000-01-01, in days since 1970-01-01
_MICROS_1990 = 631_152_000_000_000  # 1990-01-01, in microseconds since 1970
_MICROS_PER_DAY = 86_400_000_000
_MICROS_40_YEARS = 14_610 * _MICROS_PER_DAY


def _text(values: np.ndarray) -> pa.Array:
    return pc.cast(pa.array(values), pa.string())


def _join(*parts: pa.Array | str) -> pa.Array:
    """The parts concatenated, row by row; a ``str`` part is the same on every row."""
    return pc.binary_join_element_wise(*parts, "")


def _cycle(ids: np.ndarray, values: list[str | None], step: int = 1) -> pa.Array:
    """``values[(id * step) % len(values)]`` on each row."""
    return pa.array(values, type=pa.string()).take(pa.array((ids * step) % len(values)))


def _nulls(array: pa.Array, ids: np.ndarray, offset: int, every: int = 13) -> pa.Array:
    """``array`` with NULL on the rows where ``(id + offset) % every == 0``."""
    return pc.if_else(pa.array((ids + offset) % every == 0), pa.scalar(None, array.type), array)


def _special(array: pa.Array, ids: np.ndarray, values: list[str], every: int) -> pa.Array:
    """``array`` with ``values[i]`` on the rows where ``id % every == i``."""
    rest = ids % every
    picked = pa.array(values + [None] * (every - len(values)), type=pa.string()).take(pa.array(rest))
    return pc.if_else(pa.array(rest < len(values)), picked, array)


def _integers(values: np.ndarray, ids: np.ndarray, offset: int) -> pa.Array:
    return pa.array(values, mask=(ids + offset) % 13 == 0)


_TEXTS = [
    "plain text",
    "",
    "comma, inside",
    'quote " inside',
    "two\nlines",
    "tab\tinside",
    "unicode é ✓ 漢字 🙂",
    "NULL",
    "\\N",
    "  spaces around  ",
    "back\\slash",
]
_OFFSETS = ["+00", "Z", "+05:30", "-08", "+14", "-03:30"]
_INTERVALS = ["1 year 2 mons 3 days 04:05:06.789", "-1 days +02:03:04", "00:00:00.000001", "P1Y2M3DT4H5M6S"]
_JSON_TAGS = ['"plain"', '"quote \\" and comma ,"', '"unicode é ✓"', "null", '[1, 2.5, {"nested": true}]', "{}"]
_JSON_SPECIAL = ["[]", '"just a string"', "123.456", "null", "true", '{"deep": {"list": [1, null, "x"]}}']
_ARRAYS = {
    "text_array": ["{}", '{plain,"with space","comma,inside","quote\\"inside","back\\\\slash",NULL,"NULL",""}',
                   '{"unicode é ✓","two\nlines"}'],
    "varchar_array": ["{}", "{a,b,c}", '{"x y",NULL}'],
    "smallint_array": ["{1,-32768,32767}", "{}", "{0,NULL}"],
    "bigint_array": ["{9223372036854775807,-9223372036854775808}", "{}", "{0,NULL,42}"],
    "numeric_array": ["{1.5,-0.000000000000000000001,12345678901234567890.123456789}", "{NaN,NULL}", "{}"],
    "real_array": ["{1.5,-2.25,NaN,Infinity,-Infinity}", "{}", "{0,NULL}"],
    "double_array": ["{0.1,1e+308,5e-324,-0}", "{NaN,NULL}", "{}"],
    "boolean_array": ["{t,f,NULL}", "{}", "{true}"],
    "date_array": ["{2000-01-01,1999-12-31}", "{}", "{NULL,2038-01-19}"],
    "time_array": ["{00:00:00,23:59:59.999999}", "{}", "{12:00:00,NULL}"],
    "timestamp_array": ['{"2020-01-01 00:00:00","1970-01-01 12:34:56.789"}', "{}", "{NULL}"],
    "timestamptz_array": ['{"2020-01-01 00:00:00+00","2020-06-01 12:00:00+05:30"}', "{}", "{NULL}"],
    "interval_array": ['{"1 day",-01:02:03}', "{}", '{"1 year 2 mons",NULL}'],
    "uuid_array": ["{00000000-0000-0000-0000-000000000000,ffffffff-ffff-ffff-ffff-ffffffffffff}", "{}", "{NULL}"],
    "jsonb_array": ['{"{\\"a\\": 1}","[1, 2]",NULL}', "{}", '{"\\"text\\"","null"}'],
}
#: The array columns, in the order of the migration.
_ARRAY_COLUMNS = list(_ARRAYS)
_ARRAY_COLUMNS.insert(_ARRAY_COLUMNS.index("smallint_array") + 1, "integer_array")


def _timestamps(ids: np.ndarray) -> pa.Array:
    micros = _MICROS_1990 + (ids * 1_234_567_891) % _MICROS_40_YEARS
    return pa.array(micros, type=pa.int64()).cast(pa.timestamp("us"))


def _numeric(ids: np.ndarray) -> pa.Array:
    fractions = ["0", "5", "000000000000000000001", "12345678901234567890", "999999999999999999999999999999"]
    value = _join(_cycle(ids, ["", "-"]), _text(ids), ".", _cycle(ids, fractions, 3))
    return _nulls(_special(value, ids, ["NaN"], 97), ids, 4)


def _real(ids: np.ndarray) -> pa.Array:
    value = _text((((ids % 100_003) - 50_000) / 7).astype(np.float32))
    return _nulls(_special(value, ids, ["NaN", "Infinity", "-Infinity"], 89), ids, 5)


def _double(ids: np.ndarray) -> pa.Array:
    value = _text(np.where(ids % 2 == 0, ids / 3.0, -ids / 3.0))
    extremes = ["NaN", "Infinity", "-Infinity", "1.7976931348623157e+308", "5e-324", "-0"]
    return _nulls(_special(value, ids, extremes, 83), ids, 6)


def _bigint(ids: np.ndarray) -> pa.Array:
    value = np.where(ids % 2 == 0, ids * 3_037_000_493, -ids * 3_037_000_493)
    value = np.where(ids % 101 == 0, np.iinfo(np.int64).max, value)
    value = np.where(ids % 101 == 1, np.iinfo(np.int64).min, value)
    return _integers(value, ids, 3)


def _timestamptz(ids: np.ndarray) -> pa.Array:
    return _nulls(_join(pc.cast(_timestamps(ids + 7), pa.string()), _cycle(ids, _OFFSETS)), ids, 9)


def _interval(ids: np.ndarray) -> pa.Array:
    value = _join(_text(ids % 1000), " days ", _text(ids % 86_400), " seconds")
    return _nulls(pc.if_else(pa.array(ids % 7 == 0), _cycle(ids // 7, _INTERVALS), value), ids, 10)


def _uuid(ids: np.ndarray) -> pa.Array:
    return _nulls(pa.array([f"00000000-0000-4000-8000-{i:012x}" for i in ids.tolist()]), ids, 11)


def _jsonb(ids: np.ndarray) -> pa.Array:
    value = _join('{"id": ', _text(ids), ', "tag": ', _cycle(ids, _JSON_TAGS), "}")
    return _nulls(pc.if_else(pa.array(ids % 11 == 0), _cycle(ids // 11, _JSON_SPECIAL), value), ids, 12)


def _integer_array(ids: np.ndarray) -> pa.Array:
    value = _join("{", _text(ids), ",NULL,-", _text(ids % 2_147_483_647), "}")
    return _nulls(pc.if_else(pa.array(ids % 5 == 0), pa.scalar("{}"), value), ids, 4, every=17)


def _array(name: str, offset: int) -> Column:
    return lambda ids: _nulls(_cycle(ids, _ARRAYS[name]), ids, offset, every=17)


def _wide_data_columns() -> dict[str, Column]:
    columns: dict[str, Column] = {
        "id": lambda ids: pa.array(ids),
        "text_value": lambda ids: _nulls(_cycle(ids, _TEXTS), ids, 1),
        "varchar_value": lambda ids: _nulls(_join("row ", _text(ids)), ids, 2),
        "smallint_value": lambda ids: _integers((ids * 7919) % 65_536 - 32_768, ids, 3),
        "integer_value": lambda ids: _integers((ids * 2_654_435_761) % 2**32 - 2**31, ids, 4),
        "bigint_value": _bigint,
        "numeric_value": _numeric,
        "real_value": _real,
        "double_value": _double,
        "boolean_value": lambda ids: pa.array(ids % 2 == 0, mask=(ids + 7) % 13 == 0),
        "date_value": lambda ids: _nulls(
            pa.array(_DAY_2000 + (ids * 37) % 36_525, type=pa.int32()).cast(pa.date32()), ids, 8
        ),
        "time_value": lambda ids: _nulls(
            pa.array((ids * 1_000_003_007) % _MICROS_PER_DAY, type=pa.int64()).cast(pa.time64("us")), ids, 9
        ),
        "timestamp_value": lambda ids: _nulls(_timestamps(ids), ids, 10),
        "timestamptz_value": _timestamptz,
        "interval_value": _interval,
        "uuid_value": _uuid,
        "jsonb_value": _jsonb,
    }
    for offset, name in enumerate(_ARRAY_COLUMNS, start=1):
        columns[name] = _integer_array if name == "integer_array" else _array(name, offset)
    return columns


def _narrow_data_columns() -> dict[str, Column]:
    return {
        "id": lambda ids: pa.array(ids),
        "entity_id": lambda ids: pa.array((ids * 7919) % 100_000 + 1, type=pa.int32()),
        "period": lambda ids: pa.array(ids % 3_650 + 1, type=pa.int32()),
        "quantity": lambda ids: pa.array((ids * 2_654_435_761) % 1_000_000),
        "value": lambda ids: pa.array(((ids * 2_654_435_761) % 1_000_000) / 100 + (ids % 7) / 8),
    }


#: The columns of each table, in the order of its migration: name -> values of a batch of ids.
TABLES: dict[str, dict[str, Column]] = {
    "narrow_data": _narrow_data_columns(),
    "wide_data": _wide_data_columns(),
}


def batch(table: str, first: int, last: int) -> pa.RecordBatch:
    """The rows of ids ``first`` to ``last`` of ``table``."""
    ids = np.arange(first, last + 1, dtype=np.int64)
    columns = TABLES[table]
    return pa.record_batch([make(ids) for make in columns.values()], names=list(columns))


def write_csv(
    path: Path, table: str, rows: int, progress: Callable[[int], None] | None = None
) -> int:
    """Write ``rows`` rows of ``table`` to ``path`` as CSV with a header; return its size in bytes.

    ``progress`` is called with the number of rows written after each batch."""
    if table not in TABLES:
        raise ValueError(f"No generator for table '{table}' (tables: {', '.join(TABLES)})")
    schema = batch(table, 1, 1).schema
    with pacsv.CSVWriter(str(path), schema) as writer:
        for first in range(1, rows + 1, BATCH_ROWS):
            last = min(first + BATCH_ROWS - 1, rows)
            writer.write_batch(batch(table, first, last))
            if progress:
                progress(last)
    return path.stat().st_size
