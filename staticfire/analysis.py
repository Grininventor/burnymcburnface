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
            pressure_unit: str | None = None) -> dict:
    t = np.asarray(run["t"], float)
    eng = np.array(run["eng"], float, copy=True)
    for j in range(eng.shape[1]):              # fill samples lost on the link/USB
        bad = ~np.isfinite(eng[:, j])
        if bad.any() and (~bad).sum() >= 2:
            eng[bad, j] = np.interp(t[bad], t[~bad], eng[~bad, j])
    if t.size < 10:
        raise ValueError("run too short to analyse")
    meta = run.get("meta", {})
    events = run.get("events", [])
    fs = 1.0 / np.median(np.diff(t))

    ign = next((e["t"] for e in events if e.get("event") == "ignition"), None)
    # external ignition mode without a sense line: only the thrust trigger is known
    thr_det = next((e["t"] for e in events if e.get("event") == "thrust_detected"), None)

    fi = find_channel(run, thrust_channel, "N")
    if fi is None:
        fi = 0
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
    pk = int(np.argmax(F))
    f_peak = float(F[pk])
    if f_peak <= max(5 * noise, 1e-9):
        raise ValueError("no thrust event found")
    thr = f_peak * threshold_pct / 100.0
    above = F >= thr
    i0 = pk
    while i0 > 0 and above[i0 - 1]:
        i0 -= 1
    i1 = pk
    while i1 < len(F) - 1 and above[i1 + 1]:
        i1 += 1
    # extend through short dips (chuffing) but stop at long gaps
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
    ia = np.flatnonzero(a10)
    action_time = float(t[ia[-1]] - t[ia[0]]) if ia.size else t_burn

    res: dict = {
        "file": Path(run.get("path", "")).name,
        "motor": meta.get("motor", ""),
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

    if prop_mass_kg:
        res["prop_mass_kg"] = prop_mass_kg
        res["isp_s"] = impulse / (prop_mass_kg * G0)
        res["ve_m_s"] = impulse / prop_mass_kg
        res["avg_mdot_kg_s"] = prop_mass_kg / t_burn if t_burn else None
    total_mass_g = meta.get("total_mass_g")
    if total_mass_g:
        res["thrust_to_weight_peak"] = f_peak / (total_mass_g / 1000 * G0)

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
            at = math.pi * (throat_mm / 1000 / 2) ** 2
            p_int_pa = _trapz(np.clip(Pb, 0, None), tb) * to_pa
            res["throat_mm"] = throat_mm
            res["throat_area_mm2"] = at * 1e6
            res["cf_avg"] = impulse / (p_int_pa * at) if p_int_pa > 0 else None
            if prop_mass_kg:
                res["c_star_m_s"] = p_int_pa * at / prop_mass_kg
            res["peak_pressure_mpa"] = float(P.max()) * to_pa / 1e6
    # arrays for plotting
    res["_t"] = t
    res["_F"] = F
    res["_P"] = _smooth(eng[:, pi], n_s) if pi is not None else None
    res["_eng"] = eng
    return res


def public(res: dict) -> dict:
    return {k: v for k, v in res.items() if not k.startswith("_")}


def summary_rows(res: dict) -> list[tuple[str, str]]:
    def f(k, fmt, unit=""):
        v = res.get(k)
        return None if v is None else (fmt.format(v) + (f" {unit}" if unit else ""))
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
        ("Propellant mass", f("prop_mass_kg", "{:.4f}", "kg")),
        ("Avg mass flow", f("avg_mdot_kg_s", "{:.4f}", "kg/s")),
        ("Peak pressure", f("peak_pressure", "{:.2f}", res.get("pressure_unit", ""))),
        ("Avg pressure", f("avg_pressure", "{:.2f}", res.get("pressure_unit", ""))),
        ("c*", f("c_star_m_s", "{:.0f}", "m/s")),
        ("Cf (avg)", f("cf_avg", "{:.3f}")),
        ("Peak T/W (motor)", f("thrust_to_weight_peak", "{:.1f}")),
        ("Thrust sensor", res.get("thrust_sensor")),
        ("Pressure sensor", res.get("pressure_sensor")),
    ]
    return [(k, v) for k, v in rows if v is not None]


# ------------------------------------------------------------------ outputs

def plot(res: dict, run: dict, path: str | Path | None = None, fig=None):
    import matplotlib
    if path is not None and fig is None:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    t, F, P = res["_t"], res["_F"], res["_P"]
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
    ax.set_ylabel("Thrust [N]", color="#c0392b")
    ax.grid(alpha=0.3)
    ax.axhline(res["avg_thrust_n"], color="#c0392b", ls="--", lw=0.8, alpha=0.6,
               label=f"Avg {res['avg_thrust_n']:.1f} N")
    if P is not None:
        ax2 = ax.twinx()
        ax2.plot(t[m] - t0, P[m], color="#2471a3", lw=1.0, alpha=0.8, label="Pressure")
        ax2.set_ylabel(f"Pressure [{res.get('pressure_unit', '')}]", color="#2471a3")
        ax2.set_ylim(bottom=min(0, float(P[m].min())))
        h2, l2 = ax2.get_legend_handles_labels()
    else:
        h2, l2 = [], []
    ax.set_ylim(bottom=min(0, float(F[m].min())))
    h1, l1 = ax.get_legend_handles_labels()
    ax.legend(h1 + h2, l1 + l2, loc="upper right", fontsize=9)
    title = res.get("motor") or res.get("file", "")
    ax.set_title(f"{title}   {res['designation']}   It = {res['total_impulse_ns']:.1f} N·s"
                 + (f"   Isp = {res['isp_s']:.1f} s" if res.get("isp_s") else ""))
    if path is not None:
        fig.savefig(path)
        if own:
            plt.close(fig)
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
    Path(path).write_text("\n".join(lines) + "\n")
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
    paths["json"].write_text(json.dumps(public(res), indent=2, default=float))
    export_eng(res, run, paths["eng"])
    md = [f"# Static fire report: {res.get('motor') or stem}", "",
          f"Source: `{src.name}`  ", f"Notes: {run.get('meta', {}).get('notes', '')}", "",
          "| Quantity | Value |", "|---|---|"]
    md += [f"| {k} | {v} |" for k, v in summary_rows(res)]
    md += ["", f"![thrust curve]({paths['png'].name})", ""]
    paths["md"].write_text("\n".join(md))
    return {k: str(v) for k, v in paths.items()}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Analyse a static fire run")
    ap.add_argument("file", help=".npz run file (or exported .csv)")
    ap.add_argument("--prop-g", type=float, help="propellant mass in grams")
    ap.add_argument("--throat-mm", type=float, help="nozzle throat diameter in mm")
    ap.add_argument("--thrust", default="thrust")
    ap.add_argument("--pressure", default="pressure")
    ap.add_argument("--threshold", type=float, default=5.0, help="burn threshold, %% of peak")
    ap.add_argument("--smooth-ms", type=float, default=0.0)
    ap.add_argument("--out", help="output directory (default: next to the file)")
    a = ap.parse_args(argv)
    run = load_run(a.file)
    meta = run.get("meta", {})
    prop = a.prop_g if a.prop_g is not None else meta.get("prop_mass_g")
    throat = a.throat_mm if a.throat_mm is not None else meta.get("throat_mm")
    res = analyze(run, prop / 1000 if prop else None, throat, a.thrust, a.pressure,
                  a.threshold, a.smooth_ms)
    for k, v in summary_rows(res):
        print(f"{k:<26}{v}")
    paths = write_report(run, res, a.out)
    print("\nwrote:", *paths.values(), sep="\n  ")


if __name__ == "__main__":
    main()
