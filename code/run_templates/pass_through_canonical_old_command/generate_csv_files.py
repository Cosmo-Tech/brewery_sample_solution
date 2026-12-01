from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path

from canonical_generate import TABLES, write_csv

SAMPLE_ROWS = 1024
COPY_CHUNK_BYTES = 1024 * 1024


def parse_size(size_str: str) -> int:
    """Parse '1GB', '500MB', '10KB', or a byte count."""
    value = str(size_str).strip().upper()
    if value.endswith("GB"):
        return int(float(value[:-2]) * 1024**3)
    if value.endswith("MB"):
        return int(float(value[:-2]) * 1024**2)
    if value.endswith("KB"):
        return int(float(value[:-2]) * 1024)
    return int(value)


def last_complete_record_end(path: Path, limit: int) -> int:
    """Return the last complete CSV record ending within limit bytes."""
    in_quotes = False
    pending_quote = False
    last_end = 0
    offset = 0

    with path.open("rb") as handle:
        while offset < limit:
            chunk = handle.read(min(COPY_CHUNK_BYTES, limit - offset))
            if not chunk:
                break

            for byte in chunk:
                if pending_quote:
                    if byte == 34:  # Escaped quote ("")
                        pending_quote = False
                        offset += 1
                        continue
                    in_quotes = False
                    pending_quote = False

                if byte == 34:
                    if in_quotes:
                        pending_quote = True
                    else:
                        in_quotes = True
                elif byte == 10 and not in_quotes:
                    last_end = offset + 1

                offset += 1

    return last_end


def generate_file(
    filename: str,
    target_size_str: str,
    shape: str,
    folder: str = ".",
) -> Path:
    target_bytes = parse_size(target_size_str)
    tables = {"wide": "wide_data", "narrow": "narrow_data"}

    try:
        table = tables[shape.strip().lower()]
    except KeyError:
        raise ValueError(f"Unknown shape {shape!r}; expected 'wide' or 'narrow'") from None

    if table not in TABLES:
        raise ValueError(f"The canonical generator has no table {table!r}")

    output_dir = Path(folder)
    output_dir.mkdir(parents=True, exist_ok=True)
    filepath = output_dir / filename
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="canonical_csv_probe_") as temp_dir:
        probe = Path(temp_dir) / "probe.csv"
        header_bytes = write_csv(probe, table, 0)

        if target_bytes < header_bytes:
            raise ValueError(
                f"Target size ({target_bytes} bytes) is smaller than the "
                f"CSV header ({header_bytes} bytes)"
            )

        if target_bytes == header_bytes:
            write_csv(filepath, table, 0)
        else:
            sample_bytes = write_csv(probe, table, SAMPLE_ROWS)
            average_row_bytes = (sample_bytes - header_bytes) / SAMPLE_ROWS
            rows = max(
                1,
                math.ceil((target_bytes - header_bytes) / average_row_bytes),
            )

            while True:
                actual_bytes = write_csv(filepath, table, rows)
                if actual_bytes >= target_bytes:
                    end = last_complete_record_end(filepath, target_bytes)
                    with filepath.open("r+b") as handle:
                        handle.truncate(end)
                    break

                rows = max(
                    rows + 1,
                    math.ceil(rows * target_bytes / actual_bytes),
                )

    actual_size = filepath.stat().st_size
    print(f"File:   {filepath}")
    print(f"Table:  {table} ({len(TABLES[table])} columns)")
    print(f"Target: {target_size_str} ({target_bytes:,} bytes)")
    print(
        f"Done! Generated {actual_size / 1024**2:.2f} MB "
        f"in {time.monotonic() - started:.2f}s"
    )
    return filepath


if __name__ == "__main__":
    parameters_path = (
        Path(os.environ["CSM_PARAMETERS_ABSOLUTE_PATH"]) / "parameters.json"
    )
    with parameters_path.open(encoding="utf-8") as handle:
        parameters = {
            item["parameterId"]: item["value"]
            for item in json.load(handle)
        }

    size = parameters.get("csv_file_size", "10MB")
    shape = parameters.get("csv_file_shape", "wide")
    output_folder = os.environ["CSM_OUTPUT_ABSOLUTE_PATH"]

    generate_file(
        "data_output_new_command.csv",
        size,
        shape,
        output_folder,
    )
