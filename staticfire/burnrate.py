"""Combine several BATES characterisation burns into one burn rate law.

One burn only covers a narrow pressure band. Burns at different Kn (other
throat diameters, or grain counts) cover different pressures; together they
give a reliable r = a·Pⁿ:

- Average-point fit: one point per burn (average Pc, web / burn time), the
  classic method. Needs 2 burns, 3+ for an uncertainty.
- Full-curve fit: all the pressure-integral points of every burn
  (each burn weighted equally).

    python -m staticfire.burnrate run1.npz run2.npz run3.npz --summary knsb.pdf
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path

import numpy as np

from . import units
from .analysis import analyze_meta, mean_throat_mm
from .runfile import load_run

POINTS_PER_BURN = 200        # full-curve fit: equal weight for each burn


def fit_power_law(p_mpa, r_mm_s) -> dict | None:
    """Least squares on log r = log a + n log P. Returns a, n, R², the
    standard errors (when there are 3+ points) and the pressure range."""
    p = np.asarray(p_mpa, float)
    r = np.asarray(r_mm_s, float)
    ok = np.isfinite(p) & np.isfinite(r) & (p > 0) & (r > 0)
    p, r = p[ok], r[ok]
    if p.size < 2 or np.ptp(np.log(p)) < 1e-6:
        return None
    x, y = np.log(p), np.log(r)
    n, ln_a = np.polyfit(x, y, 1)
    res = y - (ln_a + n * x)
    ss_res = float((res ** 2).sum())
    ss_tot = float(((y - y.mean()) ** 2).sum())
    out = {"a": float(math.exp(ln_a)), "n": float(n), "points": int(p.size),
           "r2": 1 - ss_res / ss_tot if ss_tot > 0 else float("nan"),
           "p_min": float(p.min()), "p_max": float(p.max())}
    if p.size >= 3:
        s2 = ss_res / (p.size - 2)
        sxx = float(((x - x.mean()) ** 2).sum())
        out["n_se"] = math.sqrt(s2 / sxx)
        out["a_rel_se"] = math.sqrt(s2 * (1 / p.size + x.mean() ** 2 / sxx))  # on ln a
    return out


def burn_row(res: dict) -> dict:
    m = res.get("meta", {})
    return {"file": res.get("file", ""), "name": res.get("motor", ""),
            "propellant": m.get("propellant", ""), "throat_mm": mean_throat_mm(m.get("throat_mm"), m.get("throat_after_mm")),
            "kn_initial": res.get("kn_initial"), "kn_max": res.get("kn_max"),
            "p_avg_mpa": res.get("p_avg_abs_mpa"), "r_avg_mm_s": res.get("burn_rate_avg_mm_s"),
            "a": res.get("a_mm_s_mpa"), "n": res.get("n"),
            "density": res.get("density_g_cm3"), "isp_s": res.get("isp_s"),
            "c_star": res.get("c_star_m_s")}


def combine(results: list[dict], p_min: float | None = None,
            p_max: float | None = None) -> dict:
    """results: analyze() output of BATES runs (with a pressure channel).
    p_min / p_max [MPa, abs] restrict both fits (e.g. one law per pressure
    range, for propellants whose exponent changes with pressure)."""
    burns = [r for r in results if r.get("test_type") == "bates" and r.get("p_avg_abs_mpa")]
    if not burns:
        raise ValueError("no characterisation burns with chamber pressure to combine")

    def in_range(p):
        p = np.asarray(p, float)
        ok = np.ones(p.shape, bool)
        if p_min:
            ok &= p >= p_min
        if p_max:
            ok &= p <= p_max
        return ok

    rows = [burn_row(r) for r in burns]
    pa = np.array([r["p_avg_mpa"] for r in rows], float)
    ra = np.array([r["r_avg_mm_s"] for r in rows], float)
    k = in_range(pa)
    avg_fit = fit_power_law(pa[k], ra[k])

    cp, cr, owner = [], [], []
    for i, res in enumerate(burns):
        br = res.get("_br") or {}
        if "_sel" not in br:
            continue
        sel = br["_sel"] & in_range(br["_p_abs"] / 1e6)
        p, r = br["_p_abs"][sel] / 1e6, br["_r"][sel] * 1000
        if p.size > POINTS_PER_BURN:
            idx = np.linspace(0, p.size - 1, POINTS_PER_BURN).astype(int)
            p, r = p[idx], r[idx]
        cp.append(p)
        cr.append(r)
        owner.append(np.full(p.size, i))
    curve_fit = fit_power_law(np.concatenate(cp), np.concatenate(cr)) if cp else None
    if curve_fit:
        # points along one burn are not independent: a regression error on
        # hundreds of them would look far more certain than it is
        curve_fit.pop("n_se", None)
        curve_fit.pop("a_rel_se", None)

    props = sorted({r["propellant"].strip().lower() for r in rows if r["propellant"]})
    warnings = []
    if len(props) > 1:
        warnings.append("burns of different propellants are combined: "
                        + ", ".join(sorted({r["propellant"] for r in rows if r["propellant"]})))
    if len(burns) < len(results):
        warnings.append(f"{len(results) - len(burns)} run(s) skipped: not a characterisation "
                        "burn, or no chamber pressure")
    if avg_fit is None:
        warnings.append("the average-point fit needs at least 2 burns at different pressures")
    elif avg_fit["points"] < 3:
        warnings.append("only 2 burns: the average-point fit has no uncertainty estimate")
    dens = [r["density"] for r in rows if r["density"]]
    return {"burns": rows, "avg_fit": avg_fit, "curve_fit": curve_fit,
            "p_min": p_min, "p_max": p_max, "warnings": warnings,
            "propellant": ", ".join(sorted({r["propellant"] for r in rows if r["propellant"]})),
            "density_mean": float(np.mean(dens)) if dens else None,
            "density_spread": float(np.ptp(dens)) if len(dens) > 1 else None,
            "_curves": list(zip(cp, cr)), "_results": burns}


def law_text(fit: dict | None) -> str | None:
    if not fit:
        return None
    s = units.law_text(fit["a"], fit["n"])
    if "n_se" in fit:
        s += f"   (n ± {fit['n_se']:.3f})"
    return s


def summary_rows(c: dict) -> list[tuple[str, str]]:
    rows = [("Propellant", c["propellant"] or "-"), ("Burns", str(len(c["burns"])))]
    if c["p_min"] or c["p_max"]:
        top = units.number(c["p_max"], "MPa", 2) if c["p_max"] else "∞"
        rows.append(("Fit pressure range", f"{units.number(c['p_min'] or 0, 'MPa', 2)} – "
                     f"{top} {units.name('MPa')} (abs)"))
    for label, f in (("Average-point fit", c["avg_fit"]), ("Full-curve fit", c["curve_fit"])):
        if f:
            rows += [(label, "r = a·Pⁿ"),
                     ("  a", units.law_a_text(
                         f["a"], f["n"], f["a"] * f["a_rel_se"] if "a_rel_se" in f else None)),
                     ("  n", f"{f['n']:.3f}"
                      + (f" ± {f['n_se']:.3f}" if "n_se" in f else "")),
                     (f"  R² / points / range",
                      f"{f['r2']:.3f} / {f['points']} / "
                      f"{units.number(f['p_min'], 'MPa', 2)}–{units.text(f['p_max'], 'MPa', 2)}")]
    if c["density_mean"]:
        rows.append(("Density (mean)", units.text(c["density_mean"], "g/cm³", 3)
                     + (f"  (spread {units.number(c['density_spread'], 'g/cm³', 3)})" if c["density_spread"] else "")))
    return rows


BURN_COLS = [("name", "Burn", "{}", ""), ("throat_mm", "Throat", "{:.2f}", "mm"),
             ("kn_max", "Kn max", "{:.0f}", ""), ("p_avg_mpa", "P avg", "{:.3f}", "MPa"),
             ("r_avg_mm_s", "r avg", "{:.2f}", "mm/s"), ("a", "a (burn)", "{:.3f}", ""),
             ("n", "n (burn)", "{:.3f}", ""), ("density", "ρ", "{:.3f}", "g/cm³"),
             ("c_star", "c*", "{:.0f}", "m/s")]


def burn_table(c: dict) -> tuple[list[str], list[list[str]]]:
    head = [h + (f" [{units.name(u)}]" if u else "") for _, h, _, u in BURN_COLS]
    body = []
    for r in c["burns"]:
        cells = []
        for k, _, fmt, u in BURN_COLS:
            v = r.get(k)
            if k == "a" and v is not None:       # its unit depends on n
                cells.append(units.law_a_text(v, r["n"]).split(" ")[0])
                continue
            cells.append("-" if v in (None, "") else v if isinstance(v, str)
                         else units.fmt(v, fmt, u))
        if cells[0] == "-":
            cells[0] = Path(r["file"]).stem
        body.append(cells)
    return head, body


def plot(c: dict, fig):
    """Burn rate vs chamber pressure: every burn's curve, the average points
    and both fits."""
    from matplotlib.ticker import LogLocator, ScalarFormatter
    fig.clear()
    ax = fig.add_subplot(111)
    import matplotlib
    cmap = matplotlib.colormaps["tab10"]
    for i, ((p, r), row) in enumerate(zip(c["_curves"], c["burns"])):
        ax.scatter(units.value(p, "MPa"), units.value(r, "mm/s"), s=3, alpha=0.35, color=cmap(i % 10))
        ax.plot(units.value(row["p_avg_mpa"], "MPa"), units.value(row["r_avg_mm_s"], "mm/s"),
                "D", ms=8, color=cmap(i % 10),
                mec="black", mew=0.6, label=row["name"] or Path(row["file"]).stem)
    allp = [row["p_avg_mpa"] for row in c["burns"]] + \
        [float(v) for p, _ in c["_curves"] for v in (p.min(), p.max()) if p.size]
    pp = np.geomspace(min(allp) * 0.8, max(allp) * 1.25, 100)
    for f, style, label in ((c["avg_fit"], "-", "average points"),
                            (c["curve_fit"], "--", "full curves")):
        if f:
            ax.plot(units.value(pp, "MPa"), units.value(f["a"] * pp ** f["n"], "mm/s"), style, color="black", lw=1.4,
                    label=f"{label}: {units.law_text(f['a'], f['n'])}  (R² {f['r2']:.3f})")
    for v in (c["p_min"], c["p_max"]):
        if v:
            ax.axvline(units.value(v, "MPa"), color="#999", lw=0.8, ls=":")
    ax.set_xscale("log")
    ax.set_yscale("log")
    for axis in (ax.xaxis, ax.yaxis):
        fmt = ScalarFormatter()
        fmt.set_scientific(False)
        axis.set_major_formatter(fmt)
        axis.set_minor_locator(LogLocator(subs=(2, 3, 5)))
        axis.set_minor_formatter(fmt)
    ax.set_xlabel(f"Chamber pressure (abs) [{units.name('MPa')}]")
    ax.set_ylabel(f"Burn rate [{units.name('mm/s')}]")
    ax.grid(alpha=0.3, which="both")
    ax.legend(fontsize=8, loc="upper left")
    ax.set_title(f"Burn rate law: {c['propellant'] or 'propellant'}  ({len(c['burns'])} burns)")
    return fig


# ------------------------------------------------------------------ export

def write_combined(c: dict, path: str | Path) -> list[Path]:
    from matplotlib.figure import Figure

    from .summary import tex_escape
    path = Path(path)
    kind = path.suffix.lower()
    if kind not in (".pdf", ".tex", ".md"):
        raise ValueError(f"unknown format {path.suffix!r} (use .pdf, .tex or .md)")
    if kind != ".pdf" and path.parent.name != path.stem:
        path = path.parent / path.stem / path.name
    path.parent.mkdir(parents=True, exist_ok=True)
    title = f"Burn rate characterisation: {c['propellant'] or 'propellant'}"
    rows = summary_rows(c)
    head, body = burn_table(c)
    fig = Figure(figsize=(10, 6), layout="constrained")
    plot(c, fig)
    out = [path]
    if kind == ".pdf":
        from matplotlib.backends.backend_pdf import PdfPages
        page = Figure(figsize=(11.69, 8.27))              # A4 landscape
        page.text(0.05, 0.94, title, fontsize=16, weight="bold")
        ax = page.add_axes((0.05, 0.62, 0.5, 0.28))
        ax.axis("off")
        t = ax.table(cellText=[[k, v] for k, v in rows], colWidths=[0.35, 0.65],
                     loc="upper left", cellLoc="left", edges="horizontal")
        t.auto_set_font_size(False)
        t.set_fontsize(9)
        ax2 = page.add_axes((0.05, 0.12, 0.9, 0.42))
        ax2.axis("off")
        t2 = ax2.table(cellText=body, colLabels=head, loc="upper left", cellLoc="center",
                       edges="horizontal")
        t2.auto_set_font_size(False)
        t2.set_fontsize(8.5)
        if c["warnings"]:
            page.text(0.05, 0.05, "Note: " + "; ".join(c["warnings"]), fontsize=8,
                      color="#a04000", wrap=True)
        with PdfPages(path) as pdf:
            pdf.savefig(page)
            pdf.savefig(fig)
        return out
    img = path.with_name(f"{path.stem}_burnrate.{'pdf' if kind == '.tex' else 'png'}")
    fig.savefig(img, dpi=130)
    out.append(img)
    if kind == ".md":
        md = [f"# {title}", ""]
        md += ["| | |", "|---|---|"] + [f"| {k.strip()} | {v} |" for k, v in rows] + [""]
        md += ["## Burns", "", "| " + " | ".join(head) + " |",
               "|" + "---|" * len(head)] + ["| " + " | ".join(r) + " |" for r in body]
        md += [""] + [f"> Note: {w}" for w in c["warnings"]]
        md += ["", f"![burn rate]({img.name})", ""]
        path.write_text("\n".join(md), encoding="utf-8")
        return out
    L = [r"\documentclass[11pt,a4paper]{article}", r"\usepackage[utf8]{inputenc}",
         r"\usepackage[T1]{fontenc}", r"\usepackage[margin=2cm]{geometry}",
         r"\usepackage{booktabs}", r"\usepackage{graphicx}", r"\usepackage{float}",
         r"\begin{document}", r"\section*{" + tex_escape(title) + "}",
         r"\begin{tabular}{ll}", r"\toprule"]
    L += [f"{tex_escape(k.strip())} & {tex_escape(v)} \\\\" for k, v in rows]
    L += [r"\bottomrule", r"\end{tabular}", "", r"\subsection*{Burns}",
          r"{\small\begin{tabular}{" + "l" + "r" * (len(head) - 1) + "}", r"\toprule",
          " & ".join(tex_escape(h) for h in head) + r" \\", r"\midrule"]
    L += [" & ".join(tex_escape(x) for x in r) + r" \\" for r in body]
    L += [r"\bottomrule", r"\end{tabular}}"]
    for w in c["warnings"]:
        L += ["", r"\medskip\noindent\small Note: " + tex_escape(w) + r"\normalsize"]
    L += [r"\begin{figure}[H]", r"\centering",
          r"\includegraphics[width=\textwidth]{" + img.name + "}", r"\end{figure}",
          r"\end{document}"]
    path.write_text("\n".join(L) + "\n", encoding="utf-8")
    return out


def analyse_files(paths, **opts) -> list[dict]:
    out = []
    for p in paths:
        out.append(analyze_meta(load_run(p), **opts))
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Combine BATES characterisation burns into "
                                             "one burn rate law r = a·P^n")
    ap.add_argument("files", nargs="+", help="run files (.npz/.csv) of characterisation burns")
    ap.add_argument("--p-min", type=float, help="fit only above this Pc [MPa abs]")
    ap.add_argument("--p-max", type=float, help="fit only below this Pc [MPa abs]")
    ap.add_argument("--summary", help="write a summary: a .pdf, .tex or .md path")
    a = ap.parse_args(argv)
    c = combine(analyse_files(a.files), a.p_min, a.p_max)
    for k, v in summary_rows(c):
        print(f"{k:<24}{v}")
    head, body = burn_table(c)
    w = [max(len(x) for x in col) for col in zip(head, *body)]
    for r in [head] + body:
        print("  ".join(x.rjust(n) for x, n in zip(r, w)))
    for msg in c["warnings"]:
        print("note:", msg)
    if a.summary:
        import matplotlib
        matplotlib.use("Agg")
        for f in write_combined(c, a.summary):
            print("wrote", f)


if __name__ == "__main__":
    main()
