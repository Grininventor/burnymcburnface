"""Metric or imperial, for what is shown and written in reports.

Everything is measured, stored and calculated in the units of the config (N, bar, mm,
g ...); only the display is converted. Run files, CSV, JSON and .eng files never change.
"""
from __future__ import annotations

import re

_imperial = False

# unit: (factor, imperial unit, decimals to add, most decimals)
_TO_IMPERIAL = {
    "N": (0.2248089, "lbf", 1, 5), "kN": (224.8089, "lbf", -1, 5),
    "N·s": (0.2248089, "lbf·s", 0, 5),
    "bar": (14.503774, "psi", -1, 5), "kPa": (0.14503774, "psi", 1, 5),
    "MPa": (145.03774, "psi", -2, 5),
    "m": (3.2808399, "ft", 0, 1),
    "mm": (1 / 25.4, "in", 2, 4), "cm³": (1 / 16.387064, "in³", 1, 5),
    "g": (1 / 453.59237, "lb", 2, 4), "kg": (2.2046226, "lb", 0, 4),
    "kg/s": (2.2046226, "lb/s", 0, 4), "m/s": (3.2808399, "ft/s", 0, 5),
    "mm/s": (1 / 25.4, "in/s", 2, 4), "g/cm³": (0.036127292, "lb/in³", 2, 5),
}
MPA_TO_PSI = _TO_IMPERIAL["MPa"][0]


def use(system: str) -> None:
    global _imperial
    if system not in ("metric", "imperial"):
        raise ValueError(f"unknown units {system!r}")
    _imperial = system == "imperial"


def imperial() -> bool:
    return _imperial


def name(unit: str) -> str:
    """The unit something is shown in."""
    if unit.lower() in ("degc", "°c"):
        return "°F" if _imperial else "°C"
    if not _imperial:
        return unit
    return _TO_IMPERIAL[unit][1] if unit in _TO_IMPERIAL else unit


def value(x, unit: str):
    """x (a number or an array) in the unit it is shown in."""
    if not _imperial:
        return x
    if unit.lower() in ("degc", "°c"):
        return x * 1.8 + 32
    return x * _TO_IMPERIAL[unit][0] if unit in _TO_IMPERIAL else x


def back(x, unit: str):
    """The reverse of value()."""
    if not _imperial:
        return x
    if unit.lower() in ("degc", "°c"):
        return (x - 32) / 1.8
    return x / _TO_IMPERIAL[unit][0] if unit in _TO_IMPERIAL else x


def decimals(n: int, unit: str) -> int:
    """Decimals giving about the same resolution as n decimals of the metric unit."""
    if not _imperial or unit not in _TO_IMPERIAL:
        return n
    _, _, add, most = _TO_IMPERIAL[unit]
    return max(0, min(most, n + add))


def number(x: float, unit: str, n: int) -> str:
    return f"{value(x, unit):.{decimals(n, unit)}f}"


def text(x: float, unit: str, n: int) -> str:
    return f"{number(x, unit, n)} {name(unit)}"


def fmt(x: float, spec: str, unit: str) -> str:
    """x formatted with a "{:.2f}" made for the metric unit, without the unit."""
    m = re.fullmatch(r"\{:(\+?)\.(\d+)f\}", spec)
    if not m or not _imperial:
        return spec.format(value(x, unit))
    return f"{value(x, unit):{m[1]}.{decimals(int(m[2]), unit)}f}"


# ---- the burn rate law r = a·Pⁿ: the coefficient depends on both units

def law_a(a: float, n: float) -> float:
    """a given for mm/s and MPa."""
    return a / 25.4 * MPA_TO_PSI ** -n if _imperial else a


def law_a_text(a: float, n: float, pm: float | None = None) -> str:
    """With its unit; pm: its standard error."""
    d = 5 if _imperial else 3
    s = f"{law_a(a, n):.{d}f}" + (f" ± {law_a(pm, n):.{d}f}" if pm is not None else "")
    return s + (" in/s·psi⁻ⁿ" if _imperial else " mm/s·MPa⁻ⁿ")


def law_text(a: float, n: float) -> str:
    return f"r = {law_a(a, n):.{5 if _imperial else 3}f}·P^{n:.3f}"
