"""Test summary export: PDF, LaTeX or Markdown (chosen by the file suffix).

PDF:       one self-contained file (summary page + plots).
LaTeX:     <name>/<name>.tex plus its figures as PDF (compile with pdflatex).
Markdown:  <name>/<name>.md plus its figures as PNG.
LaTeX and Markdown go in a folder of their own: they come with figure files,
and compiling the .tex must not overwrite a PDF summary of the same name.
"""
from __future__ import annotations

import datetime as _dt
from pathlib import Path

from .analysis import TEST_TYPES, input_rows, plot, plot_burn_rate, summary_rows

FORMATS = {".pdf": "PDF", ".tex": "LaTeX", ".md": "Markdown"}

SINGLE_BURN_NOTE = (
    "The burn rate law comes from one burn, which only covers a narrow pressure range "
    "(see the fit range). Treat n as indicative; for a reliable law, combine burns at "
    "different Kn (different throat diameters).")


def _title(res: dict, run: dict) -> str:
    name = res.get("motor") or Path(run.get("path", "run")).stem
    return f"{TEST_TYPES.get(res.get('test_type', 'static'), 'Static fire')}: {name}"


def _date(run: dict) -> str:
    stem = Path(run.get("path", "")).stem          # run_YYYYMMDD_HHMMSS
    try:
        d = _dt.datetime.strptime("_".join(stem.split("_")[1:3]), "%Y%m%d_%H%M%S")
        return d.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return _dt.date.today().isoformat()


def _figures(res: dict, run: dict) -> list:
    from matplotlib.figure import Figure
    figs = []
    f = Figure(figsize=(11, 5.5), layout="constrained")
    plot(res, run, fig=f)
    figs.append(("curve", f))
    if res.get("test_type") == "bates":
        f = Figure(figsize=(11, 5.0), layout="constrained")
        plot_burn_rate(res, f)
        figs.append(("burnrate", f))
    return figs


def write_summary(run: dict, res: dict, path: str | Path) -> list[Path]:
    path = Path(path)
    kind = path.suffix.lower()
    if kind not in FORMATS:
        raise ValueError(f"unknown summary format {path.suffix!r} (use .pdf, .tex or .md)")
    if kind != ".pdf" and path.parent.name != path.stem:
        path = path.parent / path.stem / path.name
    path.parent.mkdir(parents=True, exist_ok=True)
    return {".pdf": _pdf, ".tex": _latex, ".md": _markdown}[kind](run, res, path)


# ------------------------------------------------------------------ PDF

def _table_page(run, res):
    from matplotlib.figure import Figure
    fig = Figure(figsize=(8.27, 11.69))                 # A4 portrait
    fig.text(0.07, 0.955, _title(res, run), fontsize=16, weight="bold")
    fig.text(0.07, 0.935, f"{_date(run)}    source: {res.get('file', '')}", fontsize=9,
             color="#555")
    sections = [("Test data", input_rows(res)), ("Results", summary_rows(res))]
    n_tot = sum(len(r) for _, r in sections) + 2 * len(sections)
    top, bottom = 0.91, 0.07 if res.get("test_type") == "bates" else 0.04
    h_row = min(0.022, (top - bottom) / max(n_tot, 1))
    y = top
    for head, rows in sections:
        fig.text(0.07, y - 0.012, head, fontsize=12, weight="bold")
        y -= 0.03
        h = h_row * len(rows)
        ax = fig.add_axes((0.07, y - h, 0.86, h))
        ax.axis("off")
        tbl = ax.table(cellText=[[k, v] for k, v in rows], colWidths=[0.45, 0.55],
                       loc="upper left", cellLoc="left", edges="horizontal")
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(9)
        for (r, c), cell in tbl.get_celld().items():
            cell.set_height(1 / len(rows))
            cell.set_edgecolor("#dddddd")
            if c == 0:
                cell.get_text().set_color("#333")
        y -= h + 0.02
    if res.get("test_type") == "bates" and "n" in res:
        fig.text(0.07, 0.03, SINGLE_BURN_NOTE, fontsize=7.5, color="#555", wrap=True)
    return fig


def _pdf(run, res, path):
    from matplotlib.backends.backend_pdf import PdfPages
    with PdfPages(path) as pdf:
        pdf.savefig(_table_page(run, res))
        for _, f in _figures(res, run):
            pdf.savefig(f)
        d = pdf.infodict()
        d["Title"] = _title(res, run)
    return [path]


# ------------------------------------------------------------------ Markdown

def _markdown(run, res, path):
    out = [path]
    md = [f"# {_title(res, run)}", "", f"{_date(run)} · source `{res.get('file', '')}`", ""]
    for head, rows in (("Test data", input_rows(res)), ("Results", summary_rows(res))):
        md += [f"## {head}", "", "| | |", "|---|---|"]
        md += [f"| {k} | {str(v).replace('|', '/')} |" for k, v in rows]
        md.append("")
    if res.get("test_type") == "bates" and "n" in res:
        md += [f"> {SINGLE_BURN_NOTE}", ""]
    md += ["## Plots", ""]
    for name, f in _figures(res, run):
        img = path.with_name(f"{path.stem}_{name}.png")
        f.savefig(img, dpi=130)
        out.append(img)
        md += [f"![{name}]({img.name})", ""]
    path.write_text("\n".join(md), encoding="utf-8")
    return out


# ------------------------------------------------------------------ LaTeX

_TEX = [("\\", r"\textbackslash{}"), ("&", r"\&"), ("%", r"\%"), ("$", r"\$"), ("#", r"\#"),
        ("_", r"\_"), ("{", r"\{"), ("}", r"\}"), ("~", r"\textasciitilde{}"),
        ("^", r"\textasciicircum{}"),
        ("·", r"$\cdot$"), ("×", r"$\times$"), ("²", r"$^2$"), ("³", r"$^3$"),
        ("ⁿ", r"$^n$"), ("⁻ⁿ", r"$^{-n}$"), ("⁻", r"$^-$"), ("γ", r"$\gamma$"),
        ("–", "--"), ("Ø", r"\O{}"), ("ρ", r"$\rho$"), ("∞", r"$\infty$"),
        ("±", r"$\pm$"), ("μ", r"$\mu$"), ("ε", r"$\varepsilon$"), ("°", r"$^\circ$")]


def tex_escape(s: str) -> str:
    s = str(s)
    # order matters: the backslash first, multi-char sequences before single
    s = s.replace("\\", "\x00")
    s = s.replace("⁻ⁿ", "\x01")
    for a, b in _TEX[1:]:
        if a != "⁻ⁿ":
            s = s.replace(a, b)
    return s.replace("\x00", r"\textbackslash{}").replace("\x01", r"$^{-n}$")


def _latex(run, res, path):
    out = [path]
    L = [r"\documentclass[11pt,a4paper]{article}",
         r"\usepackage[utf8]{inputenc}", r"\usepackage[T1]{fontenc}",
         r"\usepackage[margin=2cm]{geometry}", r"\usepackage{booktabs}",
         r"\usepackage{graphicx}", r"\usepackage{float}",
         r"\begin{document}",
         r"\section*{" + tex_escape(_title(res, run)) + "}",
         tex_escape(f"{_date(run)}, source: {res.get('file', '')}") + r"\\[1em]"]
    for head, rows in (("Test data", input_rows(res)), ("Results", summary_rows(res))):
        L += [r"\subsection*{" + head + "}", r"\begin{tabular}{ll}", r"\toprule"]
        L += [f"{tex_escape(k)} & {tex_escape(v)} \\\\" for k, v in rows]
        L += [r"\bottomrule", r"\end{tabular}"]
    if res.get("test_type") == "bates" and "n" in res:
        L += ["", r"\medskip\noindent\small " + tex_escape(SINGLE_BURN_NOTE) + r"\normalsize"]
    for name, f in _figures(res, run):
        img = path.with_name(f"{path.stem}_{name}.pdf")
        f.savefig(img)
        out.append(img)
        L += [r"\begin{figure}[H]", r"\centering",
              r"\includegraphics[width=\textwidth]{" + img.name + "}", r"\end{figure}"]
    L.append(r"\end{document}")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")
    return out
