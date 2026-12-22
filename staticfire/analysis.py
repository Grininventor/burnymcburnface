"""Static-fire analysis: total impulse, Isp, thrust/pressure stats, c*, Cf,
motor classification, plots, RASP .eng export.

    python -m staticfire.analysis run_20261219_101500.npz --prop-g 120 --throat-mm 8
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np

from . import units
from .ballistics import Bates, burn_rate_analysis, ideal_cf
from .runfile import load_run

G0 = 9.80665


def _trapz(y, x):
    return float(np.trapezoid(y, x)) if hasattr(np, "trapezoid") else float(np.trapz(y, x))


def _smooth(y: np.ndarray, n: int) -> np.ndarray:
    if n <= 1:
        return y
    k = np.ones(n) / n
    return np.convolve(y, k, mode="same")


def motor_class(impulse_ns: float) -> str:
    if impulse_ns <= 0:
        return "-"
    if impulse_ns <= 0.3125:
        return "1/8A"
    if impulse_ns <= 0.625:
        return "1/4A"
    if impulse_ns <= 1.25:
        return "1/2A"
    idx = max(0, math.ceil(math.log2(impulse_ns / 2.5)))
    return chr(ord("A") + idx) if idx < 26 else "?"


def class_fraction(impulse_ns: float) -> float:
    """How far into its letter class (0-100 %)."""
    if impulse_ns <= 1.25:
        return 0.0
    upper = 2.5 * 2 ** max(0, math.ceil(math.log2(impulse_ns / 2.5)))
    lower = upper / 2
    return 100 * (impulse_ns - lower) / (upper - lower)


TEST_TYPES = {"static": "Static fire", "bates": "Characterisation burn (BATES)"}


def mean_throat_mm(before: float | None, after: float | None) -> float | None:
    """The average of the throat diameters measured before and after the burn, or the one
    before if it wasn't measured again."""
    if not before:
        return None
    return (before + after) / 2 if after else before


def throat_area_m2(t: np.ndarray, before_mm: float, after_mm: float | None) -> np.ndarray:
    """Throat area during a burn that lasts from t[0] to t[-1]. If the nozzle eroded, its
    diameter is taken to grow steadily from the first measurement to the second."""
    s = (t - t[0]) / (t[-1] - t[0]) if t[-1] > t[0] else np.zeros_like(t)
    d = before_mm + ((after_mm or before_mm) - before_mm) * s
    return math.pi * (d / 1000 / 2) ** 2


def grain_from_meta(meta: dict) -> dict | None:
    if meta.get("test_type") != "bates":
        return None
    try:
        g = {"od_mm": float(meta["grain_od_mm"]), "id_mm": float(meta["grain_id_mm"]),
             "length_mm": float(meta["grain_len_mm"]), "n": int(meta.get("n_grains", 1))}
    except (KeyError, TypeError, ValueError):
        return None
    return g if g["od_mm"] > g["id_mm"] and g["length_mm"] > 0 else None


def analyze_meta(run: dict, meta: dict | None = None, **opts) -> dict:
    """analyze() with the motor / grain data taken from the run's metadata
    (or from `meta`, e.g. edited in the GUI)."""
    meta = dict(run.get("meta", {}), **(meta or {}))
    prop = meta.get("prop_mass_g")
    return analyze(run, prop / 1000 if prop else None, meta.get("throat_mm") or None,
                   throat_after_mm=meta.get("throat_after_mm") or None,
                   exit_mm=meta.get("exit_mm") or None, grain=grain_from_meta(meta),
                   meta=meta, **opts)


def _burn_window(F: np.ndarray, fs: float, threshold_pct: float) -> tuple[int, int, int]:
    """(start, end, peak) indices of the burn: the region above threshold_pct
    of the peak around it, extended through short dips (chuffing)."""
    pk = int(np.argmax(F))
    thr = float(F[pk]) * threshold_pct / 100.0
    above = F >= thr
    i0 = pk
    while i0 > 0 and above[i0 - 1]:
        i0 -= 1
    i1 = pk
    while i1 < len(F) - 1 and above[i1 + 1]:
        i1 += 1
    gap_max = int(0.25 * fs)
    j = i1 + 1
    while j < len(F):
        k = j
        while k < len(F) and not above[k]:
            k += 1
        if k >= len(F) or k - j > gap_max:
            break
        while k < len(F) - 1 and above[k + 1]:
            k += 1
        i1 = k
        j = k + 1
    return i0, i1, pk


def find_channel(run: dict, name: str, unit_hint: str | None = None) -> int | None:
    names = [c["name"] for c in run["channels"]]
    if name in names:
        return names.index(name)
    if unit_hint:
        for i, c in enumerate(run["channels"]):
            if c.get("unit", "").lower() == unit_hint.lower():
                return i
    return None


def analyze(run: dict, prop_mass_kg: float | None = None, throat_mm: float | None = None,
            thrust_channel: str = "thrust", pressure_channel: str = "pressure",
            threshold_pct: float = 5.0, smooth_ms: float = 0.0,
            pressure_unit: str | None = None, exit_mm: float | None = None,
            grain: dict | None = None, gamma: float = 1.2, pressure_gauge: bool = True,
            meta: dict | None = None, throat_after_mm: float | None = None) -> dict:
    throat_before_mm, throat_mm = throat_mm, mean_throat_mm(throat_mm, throat_after_mm)
    t = np.asarray(run["t"], float)
    eng = np.array(run["eng"], float, copy=True)
    for j in range(eng.shape[1]):              # fill samples lost on the link/USB
        bad = ~np.isfinite(eng[:, j])
        if bad.any() and (~bad).sum() >= 2:
            eng[bad, j] = np.interp(t[bad], t[~bad], eng[~bad, j])
    if t.size < 10:
        raise ValueError("run too short to analyse")
    meta = meta if meta is not None else run.get("meta", {})
    events = run.get("events", [])
    fs = 1.0 / np.median(np.diff(t))

    fi = find_channel(run, thrust_channel, "N")
    if fi is None:
        fi = 0
    t_peak = float(t[np.argmax(eng[:, fi])])

    def trigger(name):
        """Time of the last such event before the peak. Direct mode records until STOP,
        so there can be several: a knock on the stand before the real ignition."""
        ts = [e["t"] for e in events if e.get("event") == name and e.get("t") is not None]
        return max((x for x in ts if x <= t_peak), default=ts[0] if ts else None)
    ign = trigger("ignition")
    # external ignition mode without a sense line: only the thrust trigger is known
    thr_det = trigger("thrust_detected")
    pi = find_channel(run, pressure_channel)

    # ---- zero against the pre-fire baseline
    ref = ign if ign is not None else (thr_det - 0.1 if thr_det is not None else None)
    if ref is not None and ref - t[0] > 0.3:
        base = (t >= max(t[0], ref - 1.5)) & (t < ref - 0.02)
    else:
        base = t < t[0] + 0.5
    baselines = {}
    for j, c in enumerate(run["channels"]):
        if c.get("tare") or j == fi:
            b = float(eng[base, j].mean()) if base.any() else 0.0
            eng[:, j] -= b
            baselines[c["name"]] = b

    n_s = max(1, int(round(smooth_ms * 1e-3 * fs)))
    F = _smooth(eng[:, fi], n_s)
    noise = float(eng[base, fi].std()) if base.any() else 0.0

    # ---- burn window
    i0, i1, pk = _burn_window(F, fs, threshold_pct)
    f_peak = float(F[pk])
    if f_peak <= max(5 * noise, 1e-9):
        raise ValueError("no thrust event found")
    sl = slice(i0, i1 + 1)
    tb, Fb = t[sl], F[sl]
    t_burn = float(tb[-1] - tb[0])

    impulse = _trapz(Fb, tb)
    # also integrate the whole positive curve (some people quote this)
    impulse_all = _trapz(np.clip(F[i0:], 0, None)[: max(1, i1 - i0 + int(0.5 * fs))],
                         t[i0:][: max(1, i1 - i0 + int(0.5 * fs))])
    f_avg = impulse / t_burn if t_burn > 0 else 0.0

    # action time per NAR: 10 % of peak
    a10 = F >= 0.10 * f_peak
    trig = [e["t"] for e in events if e.get("event") in ("ignition", "thrust_detected")
            and e.get("t") is not None]
    if len(trig) > 1:                      # leave out knocks before and after the burn
        a10 &= (t >= max([x for x in trig if x <= t_peak], default=t[0]) - 0.1)
        a10 &= (t < min([x for x in trig if x > t_peak], default=np.inf))
    ia = np.flatnonzero(a10)
    action_time = float(t[ia[-1]] - t[ia[0]]) if ia.size else t_burn

    test_type = meta.get("test_type", "static")
    res: dict = {
        "file": Path(run.get("path", "")).name,
        "motor": meta.get("motor", ""),
        "test_type": test_type,
        "meta": {k: v for k, v in meta.items() if k != "auto"},
        "sample_rate_hz": round(fs, 1),
        "thrust_channel": run["channels"][fi]["name"],
        "thrust_sensor": run["channels"][fi].get("sensor"),
        "threshold_pct": threshold_pct,
        "ignition_cmd_t": ign,
        "burn_start_t": float(tb[0]),
        "burn_end_t": float(tb[-1]),
        "ignition_delay_s": float(tb[0] - ign) if ign is not None else None,
        "burn_time_s": t_burn,
        "action_time_s": action_time,
        "peak_thrust_n": f_peak,
        "time_to_peak_s": float(t[pk] - tb[0]),
        "avg_thrust_n": f_avg,
        "total_impulse_ns": impulse,
        "total_impulse_incl_tail_ns": impulse_all,
        "motor_class": motor_class(impulse),
        "class_pct": round(class_fraction(impulse), 1),
        "designation": f"{motor_class(impulse)}{int(round(f_avg))}",
        "thrust_noise_n": noise,
        "baselines": baselines,
    }

    if throat_before_mm and throat_after_mm:
        res["throat_before_mm"], res["throat_after_mm"] = throat_before_mm, throat_after_mm
        res["throat_mm"] = throat_mm
        res["throat_area_change_pct"] = 100 * ((throat_after_mm / throat_before_mm) ** 2 - 1)
    if prop_mass_kg:
        res["prop_mass_kg"] = prop_mass_kg
        res["isp_s"] = impulse / (prop_mass_kg * G0)
        res["ve_m_s"] = impulse / prop_mass_kg
        res["avg_mdot_kg_s"] = prop_mass_kg / t_burn if t_burn else None
    total_mass_g = meta.get("total_mass_g")
    if total_mass_g:
        res["thrust_to_weight_peak"] = f_peak / (total_mass_g / 1000 * G0)

    to_pa = None
    res["_P"] = _smooth(eng[:, pi], n_s) if pi is not None else None
    if pi is not None:
        c = run["channels"][pi]
        unit = (pressure_unit or c.get("unit", "")).lower()
        to_pa = {"pa": 1.0, "kpa": 1e3, "bar": 1e5, "mpa": 1e6, "psi": 6894.757,
                 "psig": 6894.757, "barg": 1e5}.get(unit)
        P = _smooth(eng[:, pi], n_s)
        Pb = P[sl]
        res["pressure_channel"] = c["name"]
        res["pressure_sensor"] = c.get("sensor")
        res["pressure_unit"] = c.get("unit", "")
        res["peak_pressure"] = float(P.max())
        res["avg_pressure"] = float(_trapz(Pb, tb) / t_burn) if t_burn else 0.0
        res["pressure_integral"] = _trapz(Pb, tb)
        if to_pa and throat_mm:
            at = throat_area_m2(tb, throat_before_mm, throat_after_mm)
            p_at = _trapz(np.clip(Pb, 0, None) * to_pa * at, tb)        # integral of Pc At
            res["throat_mm"] = throat_mm
            res["throat_area_mm2"] = _trapz(at, tb) / t_burn * 1e6 if t_burn else None
            res["cf_avg"] = impulse / p_at if p_at > 0 else None
            if prop_mass_kg:
                res["c_star_m_s"] = p_at / prop_mass_kg
            res["peak_pressure_mpa"] = float(P.max()) * to_pa / 1e6
    # ---- nozzle
    if exit_mm and throat_mm:
        res["exit_mm"] = exit_mm
        res["expansion_ratio"] = (exit_mm / throat_mm) ** 2
        if res.get("cf_avg") and res.get("avg_pressure") and to_pa:
            pc_abs = res["avg_pressure"] * to_pa + (101_325.0 if pressure_gauge else 0.0)
            ideal = ideal_cf(res["expansion_ratio"], pc_abs, gamma)
            res["gamma"] = gamma
            res["cf_ideal"] = ideal["cf"]
            res["nozzle_efficiency_pct"] = 100 * res["cf_avg"] / ideal["cf"]

    # ---- BATES characterisation
    if grain:
        g = Bates(grain["od_mm"], grain["id_mm"], grain["length_mm"], grain.get("n", 1))
        res["grain"] = dict(grain)
        res["web_mm"] = g.web * 1000
        res["grain_volume_cm3"] = g.v0 * 1e6
        if prop_mass_kg:
            res["density_g_cm3"] = prop_mass_kg * 1000 / (g.v0 * 1e6)
        xs = np.linspace(0, g.web, 400)
        progress = xs / g.web                 # time (0..1) at which each web x is reached
        if pi is not None and to_pa:
            P_all = res["_P"]
            j0, j1, _ = _burn_window(P_all, fs, threshold_pct)
            tp = t[j0:j1 + 1]
            br = burn_rate_analysis(
                tp, P_all[j0:j1 + 1] * to_pa, g, gauge=pressure_gauge,
                throat_area=throat_area_m2(tp, throat_before_mm, throat_after_mm)
                if throat_before_mm and throat_after_mm else None)
            if "_x" in br and tp[-1] > tp[0]:
                progress = np.interp(xs, br["_x"], (tp - tp[0]) / (tp[-1] - tp[0]))
            res["pressure_burn_time_s"] = br["burn_time_s"]
            res["p_avg_abs_mpa"] = br["p_avg_abs_mpa"]
            res["burn_rate_avg_mm_s"] = br["r_avg_mm_s"]
            for k in ("a_mm_s_mpa", "n", "fit_r2", "fit_p_range_mpa"):
                if k in br:
                    res[k] = br[k]
            res["_br"] = {k: v for k, v in br.items() if k.startswith("_")}
        else:                            # no pressure: web / thrust burn time only
            res["burn_rate_avg_mm_s"] = g.web * 1000 / t_burn if t_burn else None
        if throat_mm:
            progress[0], progress[-1] = 0.0, 1.0
            kn = g.burn_area(xs) / throat_area_m2(progress, throat_before_mm, throat_after_mm)
            res["kn_initial"], res["kn_max"], res["kn_final"] = \
                float(kn[0]), float(kn.max()), float(kn[-1])
            res["_kn_x"], res["_kn"] = xs, kn

    # arrays for plotting
    res["_t"] = t
    res["_F"] = F
    res["_eng"] = eng
    return res


def public(res: dict) -> dict:
    return {k: v for k, v in res.items() if not k.startswith("_")}


def _fmt(res: dict, k: str, fmt: str, unit: str = ""):
    v = res.get(k)
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return None
    return units.fmt(v, fmt, unit) + (f" {units.name(unit)}" if unit else "")


def input_rows(res: dict) -> list[tuple[str, str]]:
    """What was entered for the test."""
    m = res.get("meta", {})

    def g(k, fmt="{}", unit=""):
        v = m.get(k)
        if v in (None, "", 0, 0.0):
            return None
        return (units.fmt(v, fmt, unit) if not isinstance(v, str) else v) \
            + (f" {units.name(unit)}" if unit else "")
    bates = res.get("test_type") == "bates"
    rows = [("Test type", TEST_TYPES.get(res.get("test_type", "static"), "Static fire")),
            ("Test" if bates else "Motor", g("motor")),
            ("Propellant", g("propellant"))]
    if bates:
        n = m.get("n_grains", 1)
        rows += [("Grains", f"{n} × BATES"),
                 ("Grain OD", g("grain_od_mm", "{:.2f}", "mm")),
                 ("Core ID", g("grain_id_mm", "{:.2f}", "mm")),
                 ("Grain length", g("grain_len_mm", "{:.2f}", "mm"))]
        if m.get("liner_included"):
            rows += [("Weighed mass (with liner)", g("weighed_g", "{:.2f}", "g")),
                     ("Liner mass", g("liner_g", "{:.2f}", "g"))]
    rows += [("Propellant mass", g("prop_mass_g", "{:.2f}", "g")),
             *([("Throat diameter before", g("throat_mm", "{:.2f}", "mm")),
                ("Throat diameter after", g("throat_after_mm", "{:.2f}", "mm")),
                ("Throat diameter (average)", _fmt(res, "throat_mm", "{:.3f}", "mm")),
                ("Throat area change", _fmt(res, "throat_area_change_pct", "{:+.1f}", "%"))]
               if "throat_after_mm" in res else
               [("Throat diameter", g("throat_mm", "{:.2f}", "mm"))]),
             ("Exit diameter", g("exit_mm", "{:.2f}", "mm")),
             ("Thrust sensor", res.get("thrust_sensor")),
             ("Pressure sensor", res.get("pressure_sensor")),
             ("Notes", g("notes"))]
    return [(k, v) for k, v in rows if v]


def summary_rows(res: dict) -> list[tuple[str, str]]:
    """Results. (Name kept for compatibility: the station table uses it.)"""
    f = lambda k, fmt, unit="": _fmt(res, k, fmt, unit)   # noqa: E731
    pu = res.get("pressure_unit", "")
    rows = [
        ("Designation", res.get("designation")),
        ("Total impulse", f("total_impulse_ns", "{:.2f}", "N·s")),
        ("Class fill", f("class_pct", "{:.0f}", "%")),
        ("Specific impulse", f("isp_s", "{:.1f}", "s")),
        ("Exhaust velocity (eff.)", f("ve_m_s", "{:.0f}", "m/s")),
        ("Peak thrust", f("peak_thrust_n", "{:.1f}", "N")),
        ("Average thrust", f("avg_thrust_n", "{:.1f}", "N")),
        ("Burn time", f("burn_time_s", "{:.3f}", "s")),
        ("Action time (10 %)", f("action_time_s", "{:.3f}", "s")),
        ("Time to peak", f("time_to_peak_s", "{:.3f}", "s")),
        ("Ignition delay", f("ignition_delay_s", "{:.3f}", "s")),
        ("Avg mass flow", f("avg_mdot_kg_s", "{:.4f}", "kg/s")),
        ("Peak pressure", f("peak_pressure", "{:.2f}", pu)),
        ("Avg pressure", f("avg_pressure", "{:.2f}", pu)),
        ("c*", f("c_star_m_s", "{:.0f}", "m/s")),
        ("Expansion ratio Ae/At", f("expansion_ratio", "{:.2f}")),
        ("Cf (measured, avg)", f("cf_avg", "{:.3f}")),
        ("Cf (ideal, γ = {:.2f})".format(res.get("gamma", 1.2)), f("cf_ideal", "{:.3f}")),
        ("Nozzle efficiency", f("nozzle_efficiency_pct", "{:.1f}", "%")),
        ("Peak T/W (motor)", f("thrust_to_weight_peak", "{:.1f}")),
    ]
    if res.get("test_type") == "bates":
        pr = res.get("fit_p_range_mpa")
        rows += [
            ("Propellant density", f("density_g_cm3", "{:.3f}", "g/cm³")),
            ("Grain volume", f("grain_volume_cm3", "{:.2f}", "cm³")),
            ("Web thickness", f("web_mm", "{:.2f}", "mm")),
            ("Kn initial / max / final",
             "{:.0f} / {:.0f} / {:.0f}".format(res["kn_initial"], res["kn_max"], res["kn_final"])
             if "kn_initial" in res else None),
            ("Burn time (pressure)", f("pressure_burn_time_s", "{:.3f}", "s")),
            ("Avg chamber pressure (abs)", f("p_avg_abs_mpa", "{:.3f}", "MPa")),
            ("Avg burn rate (web / time)", f("burn_rate_avg_mm_s", "{:.2f}", "mm/s")),
            ("Burn rate coefficient a (r = a·Pⁿ)",
             units.law_a_text(res["a_mm_s_mpa"], res["n"]) if "n" in res else None),
            ("Pressure exponent n", "{:.3f}".format(res["n"]) if "n" in res else None),
            ("Fit R² / pressure range", "{:.3f}  ({}–{})".format(
                res["fit_r2"], units.number(pr[0], "MPa", 2), units.text(pr[1], "MPa", 2))
             if pr else None),
        ]
    return [(k, v) for k, v in rows if v is not None]


# ------------------------------------------------------------------ outputs

# the plots are drawn for white paper; these are the same colours, readable on black
DARK = {"#c0392b": "#ff6b5a", "#2471a3": "#5dade2", "#7d3c98": "#c39bd3",
        "#d68910": "#f5b041", "#bbbbbb": "#666666", "#000000": "#ffffff", "#999999": "#aaaaaa"}


def set_background(fig, black: bool) -> None:
    """Call after drawing: recolours a figure for a black screen background. (White is
    how the figures are drawn, so for white only the paper itself is reset.)"""
    from matplotlib.colors import to_hex
    paper = "black" if black else "white"
    fig.set_facecolor(paper)
    if not black:
        return
    ink = "#e6e6e6"

    def new(c, default=None):
        return DARK.get(to_hex(c), default or c)
    for ax in fig.axes:
        ax.set_facecolor(paper if ax.patch.get_visible() else "none")
        ax.title.set_color(ink)
        ax.tick_params(which="both", colors=ink)
        for sp in ax.spines.values():
            sp.set_color("#808080")
        for lb in (ax.xaxis.label, ax.yaxis.label):
            c = to_hex(lb.get_color())
            lb.set_color(ink if c == "#000000" else new(c))
        for ln in ax.lines:
            ln.set_color(new(ln.get_color()))
            ln.set_markeredgecolor(new(ln.get_markeredgecolor()))
            ln.set_markerfacecolor(new(ln.get_markerfacecolor()))
        for tx in ax.texts:
            tx.set_color(ink)
        for co in ax.collections:
            fc = co.get_facecolor()
            if len(fc) == 1 and to_hex(fc[0]) in DARK:
                co.set_color(DARK[to_hex(fc[0])])
        for pa in ax.patches:                    # the shaded burn time
            pa.set_facecolor(new(pa.get_facecolor()))
            pa.set_edgecolor("none")
            pa.set_alpha(0.18)
        lg = ax.get_legend()
        if lg is not None:                       # its samples copy the old colours
            h, names = lg.legend_handles, [x.get_text() for x in lg.get_texts()]
            size, loc = lg.get_texts()[0].get_fontsize(), lg._loc
            src = {a.get_label(): a for x in fig.axes
                   for a in (*x.lines, *x.collections, *x.patches)}
            lg = ax.legend([src.get(n, k) for n, k in zip(names, h)], names, loc=loc,
                           fontsize=size, facecolor="#1a1a1a", edgecolor="#808080")
            for x in lg.get_texts():
                x.set_color(ink)


def plot(res: dict, run: dict, path: str | Path | None = None, fig=None):
    import matplotlib
    if path is not None and fig is None:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    t, F, P = res["_t"], units.value(res["_F"], "N"), res["_P"]
    pu = res.get("pressure_unit", "")
    if P is not None:
        P = units.value(P, pu)
    t0 = res["burn_start_t"]
    pad = max(0.5, 0.3 * res["burn_time_s"])
    m = (t >= t0 - pad) & (t <= res["burn_end_t"] + pad)
    own = fig is None
    if own:
        fig = plt.figure(figsize=(14, 6.5), dpi=110, layout="constrained")
    fig.clear()
    if own:   # report: plot on the left, results table on the right
        gs = fig.add_gridspec(1, 2, width_ratios=[3, 1])
        ax = fig.add_subplot(gs[0])
        tax = fig.add_subplot(gs[1])
        tax.axis("off")
        rows = summary_rows(res)
        tbl = tax.table(cellText=[[v] for _, v in rows], rowLabels=[k for k, _ in rows],
                        loc="center", colWidths=[0.75])
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(9)
        tbl.scale(1, 1.35)
    else:
        ax = fig.add_subplot(111)
    ax.plot(t[m] - t0, F[m], color="#c0392b", lw=1.4, label="Thrust")
    ax.axvspan(0, res["burn_time_s"], color="#c0392b", alpha=0.08,
               label=f"Burn ({res['threshold_pct']:.0f} % of peak)")
    ax.set_xlabel("Time from burn start [s]")
    ax.set_ylabel(f"Thrust [{units.name('N')}]", color="#c0392b")
    ax.grid(alpha=0.3)
    ax.axhline(units.value(res["avg_thrust_n"], "N"), color="#c0392b", ls="--", lw=0.8, alpha=0.6,
               label=f"Avg {units.text(res['avg_thrust_n'], 'N', 1)}")
    if P is not None:
        ax2 = ax.twinx()
        ax2.plot(t[m] - t0, P[m], color="#2471a3", lw=1.0, alpha=0.8, label="Pressure")
        ax2.set_ylabel(f"Pressure [{units.name(pu)}]", color="#2471a3")
        ax2.set_ylim(bottom=min(0, float(P[m].min())))
        h2, l2 = ax2.get_legend_handles_labels()
    else:
        h2, l2 = [], []
    ax.set_ylim(bottom=min(0, float(F[m].min())))
    h1, l1 = ax.get_legend_handles_labels()
    ax.legend(h1 + h2, l1 + l2, loc="upper right", fontsize=9)
    title = res.get("motor") or res.get("file", "")
    ax.set_title(f"{title}   {res['designation']}   "
                 f"It = {units.text(res['total_impulse_ns'], 'N·s', 1)}"
                 + (f"   Isp = {res['isp_s']:.1f} s" if res.get("isp_s") else ""))
    if path is not None:
        fig.savefig(path)
        if own:
            plt.close(fig)
    return fig


def plot_burn_rate(res: dict, fig):
    """Characterisation burn: r vs Pc with the fitted law, and Kn / Pc vs time."""
    fig.clear()
    br = res.get("_br") or {}
    ax1, ax2 = fig.subplots(1, 2)
    if "_r" in br:
        sel = br["_sel"]
        p = units.value(br["_p_abs"] / 1e6, "MPa")
        r = units.value(br["_r"] * 1000, "mm/s")
        ok = np.isfinite(r) & (r > 0)
        ax1.scatter(p[ok & ~sel], r[ok & ~sel], s=3, color="#bbbbbb",
                    label="start / tail-off (not fitted)")
        ax1.scatter(p[sel], r[sel], s=4, color="#2471a3", label="fitted")
        if "n" in res:
            pp = np.linspace(p[sel].min() * 0.9, p[sel].max() * 1.1, 50)
            ax1.plot(pp, units.law_a(res["a_mm_s_mpa"], res["n"]) * pp ** res["n"], color="#c0392b", lw=1.8,
                     label=units.law_text(res["a_mm_s_mpa"], res["n"]) + "  "
                           f"(R² {res['fit_r2']:.3f})")
        if res.get("p_avg_abs_mpa") and res.get("burn_rate_avg_mm_s"):
            ax1.plot(units.value(res["p_avg_abs_mpa"], "MPa"),
                     units.value(res["burn_rate_avg_mm_s"], "mm/s"), "D", color="#d68910",
                     ms=8, label="average point (web / burn time)")
        ax1.set_xscale("log")
        ax1.set_yscale("log")
        from matplotlib.ticker import LogLocator, ScalarFormatter
        for axis in (ax1.xaxis, ax1.yaxis):
            fmt = ScalarFormatter()
            fmt.set_scientific(False)
            axis.set_major_formatter(fmt)
            axis.set_minor_locator(LogLocator(subs=(2, 3, 5)))
            axis.set_minor_formatter(fmt)
        ax1.set_xlabel(f"Chamber pressure (abs) [{units.name('MPa')}]")
        ax1.set_ylabel(f"Burn rate [{units.name('mm/s')}]")
        ax1.grid(alpha=0.3, which="both")
        ax1.legend(fontsize=8)
        ax1.set_title("Burn rate (pressure-integral method)")
        t = br["_t"] - br["_t"][0]
        ax2.plot(t, p, color="#2471a3", lw=1.2, label="Pc (abs)")
        ax2.set_xlabel("Time from burn start [s]")
        ax2.set_ylabel(f"Chamber pressure [{units.name('MPa')}]", color="#2471a3")
        ax2.grid(alpha=0.3)
        if "_kn" in res and "_x" in br:
            ax3 = ax2.twinx()
            kn = np.interp(br["_x"], res["_kn_x"], res["_kn"])
            ax3.plot(t, kn, color="#7d3c98", lw=1.2, ls="--", label="Kn")
            ax3.set_ylabel("Kn", color="#7d3c98")
        ax2.set_title("Pressure and Kn through the burn")
    else:
        for ax in (ax1, ax2):
            ax.axis("off")
        ax1.text(0.5, 0.5, "No pressure channel: burn rate law needs chamber pressure.\n"
                 "Only the average burn rate (web / burn time) is available.",
                 ha="center", va="center", transform=ax1.transAxes)
    return fig


def export_eng(res: dict, run: dict, path: str | Path, n_points: int = 40) -> Path:
    """RASP .eng thrust curve (OpenRocket / RockSim / thrustcurve.org format)."""
    meta = run.get("meta", {})
    t, F = res["_t"], res["_F"]
    m = (t >= res["burn_start_t"]) & (t <= res["burn_end_t"])
    tb, Fb = t[m] - res["burn_start_t"], np.clip(F[m], 0, None)
    pts = np.linspace(0, tb[-1], n_points)
    fp = np.interp(pts, tb, Fb)
    name = (meta.get("motor") or res["designation"]).replace(" ", "_")
    prop = res.get("prop_mass_kg") or 0.0
    total = (meta.get("total_mass_g") or 0) / 1000 or prop
    lines = [f"; {name} static fire {res.get('file', '')}",
             f"; It={res['total_impulse_ns']:.2f} Ns  Isp={res.get('isp_s', 0):.1f} s",
             f"{name} {meta.get('diameter_mm', 0):.0f} {meta.get('length_mm', 0):.0f} P "
             f"{prop:.4f} {total:.4f} AMATEUR"]
    for ti, fi in zip(pts[1:], fp[1:]):
        lines.append(f"   {ti:.4f} {fi:.2f}")
    lines[-1] = f"   {pts[-1]:.4f} 0.00"
    lines.append(";")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return Path(path)


def write_report(run: dict, res: dict, out_dir: str | Path | None = None) -> dict:
    src = Path(run["path"])
    out = Path(out_dir) if out_dir else src.parent
    out.mkdir(parents=True, exist_ok=True)
    stem = src.stem
    paths = {
        "png": out / f"{stem}_report.png",
        "json": out / f"{stem}_results.json",
        "eng": out / f"{stem}.eng",
        "md": out / f"{stem}_report.md",
    }
    plot(res, run, paths["png"])
    paths["json"].write_text(json.dumps(public(res), indent=2, default=float),
                             encoding="utf-8")
    export_eng(res, run, paths["eng"])
    md = [f"# {TEST_TYPES.get(res.get('test_type', 'static'))}: {res.get('motor') or stem}", "",
          f"Source: `{src.name}`  ", f"Notes: {run.get('meta', {}).get('notes', '')}", "",
          "| Quantity | Value |", "|---|---|"]
    md += [f"| {k} | {v} |" for k, v in input_rows(res) + summary_rows(res)]
    md += ["", f"![thrust curve]({paths['png'].name})", ""]
    paths["md"].write_text("\n".join(md), encoding="utf-8")
    return {k: str(v) for k, v in paths.items()}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(
        description="Analyse a static fire or BATES characterisation run. Motor / grain "
                    "data come from the run file; the options override them.")
    ap.add_argument("file", help=".npz run file (or exported .csv)")
    ap.add_argument("--prop-g", type=float, help="propellant mass in grams")
    ap.add_argument("--throat-mm", type=float, help="nozzle throat diameter in mm")
    ap.add_argument("--throat-after-mm", type=float,
                    help="throat diameter measured after the burn (erosion)")
    ap.add_argument("--exit-mm", type=float, help="nozzle exit diameter in mm")
    ap.add_argument("--bates", nargs=4, type=float, metavar=("OD", "ID", "LEN", "N"),
                    help="characterisation burn: BATES grain OD, core ID, length [mm], count")
    ap.add_argument("--thrust", default="thrust")
    ap.add_argument("--pressure", default="pressure")
    ap.add_argument("--threshold", type=float, default=5.0, help="burn threshold, %% of peak")
    ap.add_argument("--smooth-ms", type=float, default=0.0)
    ap.add_argument("--gamma", type=float, default=1.2)
    ap.add_argument("--out", help="output directory (default: next to the file)")
    ap.add_argument("--summary", help="also write a summary: a .pdf, .tex or .md path")
    a = ap.parse_args(argv)
    run = load_run(a.file)
    meta: dict = {}
    if a.prop_g is not None:
        meta["prop_mass_g"] = a.prop_g
    if a.throat_mm is not None:
        meta["throat_mm"] = a.throat_mm
    if a.throat_after_mm is not None:
        meta["throat_after_mm"] = a.throat_after_mm
    if a.exit_mm is not None:
        meta["exit_mm"] = a.exit_mm
    if a.bates:
        od, idd, ln, n = a.bates
        meta.update(test_type="bates", grain_od_mm=od, grain_id_mm=idd, grain_len_mm=ln,
                    n_grains=int(n))
    res = analyze_meta(run, meta, thrust_channel=a.thrust, pressure_channel=a.pressure,
                       threshold_pct=a.threshold, smooth_ms=a.smooth_ms, gamma=a.gamma)
    for k, v in input_rows(res) + [("", "")] + summary_rows(res):
        print(f"{k:<30}{v}")
    paths = write_report(run, res, a.out)
    print("\nwrote:", *paths.values(), sep="\n  ")
    if a.summary:
        from .summary import write_summary
        for f in write_summary(run, res, a.summary):
            print(f"  {f}")


if __name__ == "__main__":
    main()
