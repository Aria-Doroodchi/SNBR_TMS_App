"""What one ``.MEM`` file says was *done* in a session, for the REDCap TMS Testing form.

The TMS Values form holds the measured numbers; the TMS Testing form (``tt_*``)
records the session itself: which protocols ran, how many cycles and which ISI
menu, which exploratory measures were tried, which thresholds were tracked, the
Qtrac file name and the operator. Most of that is in the file but not in the
DataFrame, so the REDCap export reads it here, on demand, the way the cycle
counts are read (``parser.cycle_counts``). Nothing is persisted.

Everything is read from three places:

* the header (``Operator:``, ``Comments:``, the acquisition token in the name);
* the EXTRA VARIABLES section (``RMT50 =``, ``T-SICI(70%)1.0ms =``,
  ``CSPs-80(ms) =``, the ``*-NCross`` run counters);
* the EXTRA WAVEFORMS block markers (``!T-SICIvISI(%RMT)(Parallel)``,
  ``!T-SICIvCS(%RMT)``, ``!T-LICIvISI(%RMT)(Parallel)``, ``!TMS-SRF(%MSO)``,
  ``!AWISZUS(%RMT)``) and their descriptor line.

A protocol counts as run when its block holds at least one point or its run
counter is present: Qtrac lists an empty waveform (``0\t200\t70\tLogRegress``)
for a protocol it never computed, which is not a run. Parsers return plain
dicts, never DataFrames.
"""

from __future__ import annotations

import re
from pathlib import Path

from parser._common import read_source_lines, to_float
from parser.cycle_counts import mem_cycle_counts
from parser.xlsx_parser import acquisition_token

CORE_MEASURES = ("T_SICI", "T_SICF", "A_SICI", "A_SICF", "CSP")

# Exploratory measures the file can witness. The AB test is named only in the
# operator's comment; A-SICI 200 / tracked / hybrid variants and AMT are not
# distinguishable in the export and are never claimed.
EXPLORATORY_T_SICI_VS_CS = "T_SICI_vs_CS"
EXPLORATORY_A_SICI_VS_CS = "A_SICI_vs_CS"
EXPLORATORY_T_LICI = "T_LICI"
EXPLORATORY_A_LICI = "A_LICI"
EXPLORATORY_SRF = "SRF"
EXPLORATORY_AB = "AB"
EXPLORATORY_RMT_ONLY = "RMT_only"

_SECTION_EXTRA_VARS = "EXTRA VARIABLES"
_SECTION_WAVEFORMS = "EXTRA WAVEFORMS"

_CORE_LINES = {
    "T_SICI": re.compile(r"^T-SICI\(70%\)[\d.]+ms\s*="),
    "A_SICI": re.compile(r"^A-SICI\(70%\)[\d.]+ms\s*="),
    "CSP": re.compile(r"^CSP[se]-\d+\(ms\)\s*="),
}
_CORE_RUN_COUNTERS = {
    "T_SICI": "T-SICIp-NCross",
    "T_SICF": "T-SICFp-NCross",
    "A_SICI": "A-SICI-NCross",
    "A_SICF": "A-SICF-NCross",
}
_CORE_BLOCKS = {
    "T_SICI": ("!T-SICIvISI(%RMT)(Parallel)",),
    "T_SICF": ("!T-SICFvISI(%RMT)(Parallel)",),
    "A_SICI": ("!A-SICIvISI(rel)", "!A-SICIvISI(abs)"),
    "A_SICF": ("!A-SICFvISI(rel)", "!A-SICFvISI(abs)"),
    "CSP": ("!TMS-CSP(%RMT)", "!TMS-CSP(%MSO)"),
}
_VS_CS_BLOCKS = {
    EXPLORATORY_T_SICI_VS_CS: "!T-SICIvCS(%RMT)",
    EXPLORATORY_A_SICI_VS_CS: "!A-SICIvCS(rel)",
}
_LICI_BLOCKS = {
    EXPLORATORY_T_LICI: "!T-LICIvISI(%RMT)(Parallel)",
    EXPLORATORY_A_LICI: "!A-LICIvISI(rel)",
}
_SRF_BLOCK = "!TMS-SRF(%MSO)"
_AWISZUS_BLOCK = "!AWISZUS(%RMT)"

_RMT_LINE = re.compile(r"^RMT(50|200|1000)\s*=")
_AB_WORD = re.compile(r"\bAB\b", re.IGNORECASE)
_AB_ISI = re.compile(r"(\d+(?:\.\d+)?)\s*MS\b", re.IGNORECASE)
_RUN_COUNTER = re.compile(r"^([A-Za-z\-]+)-NCross\s*=\s*(\d+)")


def _header_value(stripped: str, prefix: str) -> str:
    return stripped[len(prefix):].strip()


def _blocks(lines: list[str]) -> dict[str, tuple[str, list[str]]]:
    """``{marker: (descriptor line, data lines)}`` for every EXTRA WAVEFORMS block."""
    out: dict[str, tuple[str, list[str]]] = {}
    marker: str | None = None
    descriptor: str | None = None
    data: list[str] = []
    in_waveforms = False
    for raw in lines:
        stripped = raw.strip()
        if not in_waveforms:
            if _SECTION_WAVEFORMS in stripped:
                in_waveforms = True
            continue
        if stripped.startswith("!"):
            if marker is not None and marker not in out:
                out[marker] = (descriptor or "", data)
            marker, descriptor, data = stripped.split("\t")[0].strip(), None, []
            continue
        if marker is None or not stripped:
            continue
        if descriptor is None:
            descriptor = stripped
        else:
            data.append(stripped)
    if marker is not None and marker not in out:
        out[marker] = (descriptor or "", data)
    return out


def _descriptor_fields(descriptor: str) -> list[str]:
    return [f for f in re.split(r"\s+", descriptor.strip()) if f]


def _first_column(data: list[str]) -> list[float]:
    values: list[float] = []
    for line in data:
        first = to_float(line.split("\t")[0].strip())
        if first is not None:
            values.append(first)
    return values


def protocol_facts(lines: list[str], filename: str = "") -> dict:
    """The session facts held in *lines* (one ``.MEM``); see the module docstring.

    Returns::

        {
          "token": "TP3C60818B" or None,     # acquisition token from *filename*
          "operator": "LP" or None,
          "comment": "...",
          "core": {"T_SICI", "CSP", ...},    # protocols that ran
          "cycles": {"T_SICI": 10, ...},     # from parser.cycle_counts
          "rmt": {50, 200, 1000} subset,     # thresholds tracked
          "awiszus": bool,                   # a Best-PEST (Awiszus) estimation block
          "exploratory": {name: detail},     # see EXPLORATORY_* (detail: ISI(s) or True)
        }
    """
    stripped_lines = [line.strip() for line in lines]
    operator: str | None = None
    comment = ""
    core: set[str] = set()
    rmt: set[int] = set()
    section = "header"
    for stripped in stripped_lines:
        if _SECTION_EXTRA_VARS in stripped:
            section = "extra"
            continue
        if _SECTION_WAVEFORMS in stripped:
            break
        if not stripped:
            continue
        if section == "header":
            if stripped.startswith("Operator:"):
                operator = _header_value(stripped, "Operator:") or None
            elif stripped.startswith("Comments:") and not comment:
                comment = _header_value(stripped, "Comments:")
            continue
        match = _RMT_LINE.match(stripped)
        if match:
            rmt.add(int(match.group(1)))
        for measure, pattern in _CORE_LINES.items():
            if pattern.match(stripped):
                core.add(measure)
        counter = _RUN_COUNTER.match(stripped)
        if counter and int(counter.group(2)) > 0:
            for measure, name in _CORE_RUN_COUNTERS.items():
                if stripped.startswith(name):
                    core.add(measure)

    blocks = _blocks(lines)
    for measure, markers in _CORE_BLOCKS.items():
        if any(len(blocks.get(m, ("", []))[1]) > 0 for m in markers):
            core.add(measure)

    exploratory: dict = {}
    for name, marker in _VS_CS_BLOCKS.items():
        if marker in blocks and blocks[marker][1]:
            # The ISI is the last number of the descriptor, before the method:
            # "5	200	2.5	LogRegress" (T-SICI) / "4	1000	200	2.5	Geometric".
            numbers = [to_float(f) for f in _descriptor_fields(blocks[marker][0])]
            numbers = [n for n in numbers if n is not None]
            isi = numbers[-1] if len(numbers) > 2 else None
            exploratory[name] = isi if isi is not None and 0 < isi <= 30 else True
    for name, marker in _LICI_BLOCKS.items():
        if marker in blocks and blocks[marker][1]:
            exploratory[name] = _first_column(blocks[marker][1])
    if _SRF_BLOCK in blocks and blocks[_SRF_BLOCK][1]:
        exploratory[EXPLORATORY_SRF] = True
    if _AB_WORD.search(comment):
        exploratory[EXPLORATORY_AB] = [
            float(v) for v in _AB_ISI.findall(comment)
        ]
    awiszus = _AWISZUS_BLOCK in blocks and bool(blocks[_AWISZUS_BLOCK][1])
    if (rmt or awiszus) and not core and not exploratory:
        exploratory[EXPLORATORY_RMT_ONLY] = True

    return {
        "token": acquisition_token(filename) if filename else None,
        "operator": operator,
        "comment": comment,
        "core": core,
        "cycles": mem_cycle_counts(lines),
        "rmt": rmt,
        "awiszus": awiszus,
        "exploratory": exploratory,
    }


def read_protocol_facts(path: str | Path) -> dict | None:
    """:func:`protocol_facts` of one file, or ``None`` if it cannot be read."""
    path = Path(path)
    try:
        lines = read_source_lines(path)
    except OSError:
        return None
    return protocol_facts(lines, path.name)
