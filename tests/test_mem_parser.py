"""T-SICI extraction in parser/mem_parser.py: EXTRA VARIABLES lines first,
the ``!T-SICIvISI(%RMT)(Parallel)`` waveform block when there are none."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from parser.mem_parser import parse_mem_file

_HEADER = """\
 Name:              \tSNBR-146 REGISTRY
 Date:              \t23/7/25
 Stim/record:       \tR->L
 Muscle:            \tFDI
 Subject type:      \tControl

  DERIVED EXCITABILITY VARIABLES

 17.\t53\tAge (years)

  EXTRA VARIABLES (add here as required, e.g. Potassium = 4.5)

RMT200 = 51.8
"""

_TSICI_LINES = """\
T-SICI(70%)1.0ms = 12.1
T-SICI(70%)1.5ms = -3.1
T-SICI(70%)2ms = 20.6
T-SICI(70%)2.5ms = -10.7
T-SICI(70%)3.0ms = 0.5
T-SICI(70%)3.5ms = -1.6
T-SICI(70%)1-3.5ms = 3
T-SICI(70%)2-3ms = 3.5
T-SICI(70%)2.5-3.5ms = -3.9
"""

_TSICI_BLOCK = """\
!T-SICIvISI(%RMT)(Parallel)
6\t200\t70\tLogRegress\t(n=10)
1\t112.1\t+/-1.6
1.5\t96.9\t+/-1.1
2\t120.6\t+/-3.5
2.5\t89.3\t+/-1.7
3\t100.5\t+/-1.2
3.5\t98.4\t+/-1.3

"""

_TSICF_BLOCK = """\
!T-SICFvISI(%RMT)(Parallel)
3\t200\t70\tLogRegress
1\t97.2
1.3\t80.9
1.6\t93.1

"""

_EXPECTED = {
    "T_SICI_1.0ms": 112.1, "T_SICI_1.5ms": 96.9, "T_SICI_2ms": 120.6,
    "T_SICI_2.5ms": 89.3, "T_SICI_3.0ms": 100.5, "T_SICI_3.5ms": 98.4,
}


def _write(tmp_path, *, lines: str = "", waveforms: str = "") -> Path:
    path = tmp_path / "SNBR-146-TH3C50723A.MEM"
    path.write_text(
        _HEADER + lines + "\n\n  EXTRA WAVEFORMS\n\n" + waveforms,
        encoding="utf-8",
    )
    return path


def _tsici(record: dict) -> dict:
    return {k: v for k, v in record.items()
            if k.startswith("T_SICI_") and k.endswith("ms") and v is not None}


def test_block_is_used_when_the_lines_are_absent(tmp_path):
    record = parse_mem_file(_write(tmp_path, waveforms=_TSICI_BLOCK + _TSICF_BLOCK))

    assert _tsici(record) == pytest.approx(_EXPECTED)
    assert record["T_SICI_avg"] == pytest.approx(sum(_EXPECTED.values()) / 6)
    assert record["T_SICI_isi_n"] == 2  # six ISIs, as from the lines
    # The block's neighbour is still read as its own protocol.
    assert record["T_SICF_1.0ms"] == pytest.approx(97.2)


def test_block_and_lines_give_the_same_values(tmp_path):
    from_lines = parse_mem_file(_write(tmp_path, lines=_TSICI_LINES))
    from_block = parse_mem_file(_write(tmp_path, waveforms=_TSICI_BLOCK))

    assert _tsici(from_lines) == pytest.approx(_tsici(from_block))
    assert from_lines["T_SICI_avg"] == pytest.approx(from_block["T_SICI_avg"])


def test_lines_win_over_the_block(tmp_path):
    differing_block = _TSICI_BLOCK.replace("112.1", "150.0").replace(
        "3.5\t98.4", "3.5\t98.4\n4\t130.0"
    )
    record = parse_mem_file(
        _write(tmp_path, lines=_TSICI_LINES, waveforms=differing_block)
    )

    assert _tsici(record) == pytest.approx(_EXPECTED)
    assert record["T_SICI_4ms"] is None


def test_an_empty_block_leaves_tsici_blank(tmp_path):
    empty = "!T-SICIvISI(%RMT)(Parallel)\n0\t200\t70\tLogRegress\n\n"
    record = parse_mem_file(_write(tmp_path, waveforms=empty))

    assert _tsici(record) == {}
    assert record["T_SICI_avg"] is None
    assert record["T_SICI_isi_n"] is None


def test_block_isis_outside_the_schema_are_ignored(tmp_path):
    block = _TSICI_BLOCK.replace("3.5\t98.4\t+/-1.3", "3.5\t98.4\t+/-1.3\n10\t140.0")
    record = parse_mem_file(_write(tmp_path, waveforms=block))

    assert _tsici(record) == pytest.approx(_EXPECTED)
