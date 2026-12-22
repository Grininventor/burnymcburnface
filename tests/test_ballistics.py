import math

import numpy as np
import pytest

from staticfire.analysis import analyze_meta
from staticfire.ballistics import P_ATM, Bates, exit_mach, ideal_cf


def synthetic_bates_run(a_mm=5.0, n=0.35, od=50.0, idd=20.0, ln=80.0, grains=2,
                        throat=11.0, rho=1.80, cstar=900.0, gamma=1.2, fs=1000.0,
                        noise_bar=0.05):
    """A BATES burn with a known burn-rate law r = a Pc^n (Pc absolute,
    MPa -> mm/s), simulated with the chamber mass balance
        dm/dt = rho Ab r - Pc At / c*,   Pc = m R T / Vfree
    (so it has a real pressure rise and blowdown), as a run dict like the
    recorder writes."""
    g = Bates(od, idd, ln, grains)
    at = math.pi * (throat / 2000) ** 2
    a_si = a_mm / 1000 / (1e6 ** n)
    big_g = math.sqrt(gamma) * (2 / (gamma + 1)) ** ((gamma + 1) / (2 * (gamma - 1)))
    rt = (cstar * big_g) ** 2                         # R T of the gas
    v_case = math.pi / 4 * (od / 1000) ** 2 * (grains * ln / 1000) * 1.05
    sub = 10
    dt = 1 / fs / sub
    t_ign = 1.0
    x, m_gas, t, t_out = 0.0, 0.0, 0.0, None
    ts, ps = [], []
    k = 0
    while t_out is None or t < t_out + 0.5:
        vfree = v_case - float(g.volume(x))
        if t < 0.02:                                   # igniter charge fills the case
            m_gas += 0.5e6 * vfree / rt * dt / 0.02
        pg = m_gas * rt / vfree                        # gauge pressure
        pc = P_ATM + pg
        if x < g.web:
            r = a_si * pc ** n
            m_gas += rho * 1000 * float(g.burn_area(x)) * r * dt
            x = min(g.web, x + r * dt)
        elif t_out is None:
            t_out = t
        # choked outflow follows absolute pressure; fades out as it unchokes
        m_gas = max(0.0, m_gas - pc * at / cstar * min(1.0, pg / 0.9e5) * dt)
        if k % sub == 0:
            ts.append(t); ps.append(pc)
        t += dt
        k += 1
    t_burn = np.array(ts) + t_ign
    p_abs = np.array(ps)
    pre = np.arange(0, t_ign, 1 / fs)
    tt = np.concatenate([pre, t_burn])
    p_g = np.concatenate([np.zeros(pre.size), p_abs - P_ATM])
    rng = np.random.default_rng(1)
    p_bar = p_g / 1e5 + rng.normal(0, noise_bar, tt.size)
    thrust = 1.5 * np.clip(p_g, 0, None) * at + rng.normal(0, 0.5, tt.size)
    mass_g = rho * g.v0 * 1e6
    run = {"t": tt, "eng": np.column_stack([thrust, p_bar]),
           "channels": [{"name": "thrust", "unit": "N", "tare": True},
                        {"name": "pressure", "unit": "bar", "tare": True}],
           "events": [{"event": "ignition", "t": t_ign - 0.05}], "path": "synthetic.npz",
           "meta": {"test_type": "bates", "motor": "KNSB-test", "propellant": "KNSB",
                    "grain_od_mm": od, "grain_id_mm": idd, "grain_len_mm": ln,
                    "n_grains": grains, "prop_mass_g": mass_g, "throat_mm": throat,
                    "exit_mm": throat * 2}}
    return run, t_out, mass_g


def test_recovers_known_burn_rate_law():
    run, t_burn, mass = synthetic_bates_run()
    res = analyze_meta(run)
    assert res["a_mm_s_mpa"] == pytest.approx(5.0, rel=0.05)
    assert res["n"] == pytest.approx(0.35, abs=0.03)
    assert res["fit_r2"] > 0.95
    assert res["density_g_cm3"] == pytest.approx(1.80, rel=1e-6)
    assert res["web_mm"] == pytest.approx(15.0)
    # average point: web / burn time
    assert res["burn_rate_avg_mm_s"] == pytest.approx(15.0 / t_burn, rel=0.05)
    assert res["kn_initial"] < res["kn_max"]


def test_static_fire_type_has_no_grain_results():
    run, _, _ = synthetic_bates_run()
    run["meta"]["test_type"] = "static"
    res = analyze_meta(run)
    assert "a_mm_s_mpa" not in res and "density_g_cm3" not in res
    assert res["expansion_ratio"] == pytest.approx(4.0)


def test_nozzle_maths():
    assert exit_mach(1.0, 1.2) == 1.0
    # textbook: eps = 4, gamma 1.2 -> M ~ 2.6 (compare area_ratio inverse)
    m = exit_mach(4.0, 1.2)
    assert 2.4 < m < 2.8
    cf = ideal_cf(4.0, 5e6, 1.2)["cf"]
    assert 1.4 < cf < 1.65
    # synthetic run was built with Cf = 1.5
    run, _, _ = synthetic_bates_run()
    res = analyze_meta(run)
    assert res["cf_avg"] == pytest.approx(1.5, rel=0.03)
    assert 85 < res["nozzle_efficiency_pct"] < 110


def test_bates_geometry():
    g = Bates(50, 20, 80, 2)
    assert g.web == pytest.approx(0.015)
    assert g.v0 == pytest.approx(2 * math.pi / 4 * (0.05 ** 2 - 0.02 ** 2) * 0.08)
    assert g.volume(g.web) == pytest.approx(0.0, abs=1e-12)
    x = g.x_from_burnt_fraction(np.array([0.0, 1.0]))
    assert x[0] == pytest.approx(0) and x[1] == pytest.approx(g.web)
    with pytest.raises(ValueError):
        Bates(20, 30, 80)


def test_summary_formats(tmp_path):
    import matplotlib
    matplotlib.use("Agg")
    from staticfire.summary import tex_escape, write_summary
    run, _, _ = synthetic_bates_run()
    run["path"] = str(tmp_path / "run_20261219_150000.npz")
    run["meta"].update(notes="50% cast & 2_grains #7")
    res = analyze_meta(run)
    pdf = write_summary(run, res, tmp_path / "s.pdf")
    assert pdf[0].read_bytes()[:4] == b"%PDF"
    tex = write_summary(run, res, tmp_path / "s.tex")
    assert tex[0] == tmp_path / "s" / "s.tex"            # own folder, with its figures
    body = tex[0].read_text()
    assert r"50\% cast \& 2\_grains \#7" in body and "s_burnrate.pdf" in body
    assert all(f.exists() for f in tex)
    import shutil
    import subprocess
    if shutil.which("pdflatex"):
        r = subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error",
                            tex[0].name], cwd=tex[0].parent, capture_output=True, timeout=120)
        assert r.returncode == 0, r.stdout[-800:]
    md = write_summary(run, res, tmp_path / "s.md")
    text = md[0].read_text()
    assert "## Test data" in text and "Pressure exponent n" in text and "s_curve.png" in text
    assert tex_escape("a·Pⁿ, mm/s·MPa⁻ⁿ, γ") == r"a$\cdot$P$^n$, mm/s$\cdot$MPa$^{-n}$, $\gamma$"
    with pytest.raises(ValueError):
        write_summary(run, res, tmp_path / "s.docx")


def test_liner_mass_is_subtracted_in_the_form():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6 import QtWidgets
    from staticfire.testinfo import TestInfoForm
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    f = TestInfoForm(require_choice=True)
    assert f.problems() == ["choose the test type"]
    f.type.setCurrentIndex(f.type.findData("bates"))
    f.weighed.setValue(512.4)
    assert f.prop_mass_g() == pytest.approx(512.4)
    f.liner_inc.setChecked(True)
    f.liner.setValue(31.2)
    m = f.get_meta()
    assert m["prop_mass_g"] == pytest.approx(481.2) and m["liner_g"] == 31.2
    g = TestInfoForm()
    g.set_meta(m)
    assert g.get_meta() == m
    assert app is not None


def _burns(throats=(9.0, 11.0, 13.5), **kw):
    out = []
    for i, th in enumerate(throats):
        run, _, _ = synthetic_bates_run(throat=th, **kw)
        run["path"] = f"run_2026121{i}_120000.npz"
        run["meta"]["motor"] = f"B{i + 1} ({th} mm)"
        out.append(analyze_meta(run))
    return out


def test_combined_burns_recover_the_law():
    from staticfire.burnrate import combine
    c = combine(_burns())
    for f in (c["avg_fit"], c["curve_fit"]):
        assert f["a"] == pytest.approx(5.0, rel=0.05)
        assert f["n"] == pytest.approx(0.35, abs=0.02)
    assert c["avg_fit"]["points"] == 3 and "n_se" in c["avg_fit"]
    # three throats span a much wider pressure range than one burn
    assert c["curve_fit"]["p_max"] / c["curve_fit"]["p_min"] > 2.0
    assert c["warnings"] == []


def test_combine_warnings_and_range():
    from staticfire.burnrate import combine
    burns = _burns((9.0, 13.5))
    burns[1]["meta"]["propellant"] = "KNDX"
    static_run, _, _ = synthetic_bates_run()
    static_run["meta"]["test_type"] = "static"
    c = combine(burns + [analyze_meta(static_run)], p_min=0.5)
    text = " ".join(c["warnings"])
    assert "different propellants" in text and "1 run(s) skipped" in text
    assert "no uncertainty" in text
    assert c["curve_fit"]["p_min"] >= 0.5
    assert "n_se" not in c["curve_fit"]
    with pytest.raises(ValueError):
        combine([analyze_meta(static_run)])


def test_combined_exports(tmp_path):
    import matplotlib
    matplotlib.use("Agg")
    from staticfire.burnrate import combine, main, write_combined
    c = combine(_burns())
    assert write_combined(c, tmp_path / "k.pdf")[0].read_bytes()[:4] == b"%PDF"
    tex = write_combined(c, tmp_path / "k.tex")
    assert tex[0].parent.name == "k" and r"\toprule" in tex[0].read_text()
    import shutil
    import subprocess
    if shutil.which("pdflatex"):                    # it must actually compile
        r = subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error",
                            tex[0].name], cwd=tex[0].parent, capture_output=True, timeout=120)
        assert r.returncode == 0, r.stdout[-800:]
    md = write_combined(c, tmp_path / "k.md")[0].read_text()
    assert "| Burn |" in md and "Average-point fit" in md


def test_update_meta_keeps_data(tmp_path):
    from staticfire.runfile import load_run, save_run, update_meta
    t = np.arange(100) / 1000
    v = np.random.default_rng(0).normal(size=(100, 2)).astype("f4")
    p = save_run(tmp_path / "r.npz", t, v, [{"name": "a", "scale": 1.0, "offset_v": 0.0}, {"name": "b", "scale": 1.0, "offset_v": 0.0}],
                 {"motor": "M", "prop_mass_g": 1.0}, [{"event": "x", "t": 0.01}])
    update_meta(p, {"test_type": "bates", "grain_od_mm": 50.0})
    r = load_run(p)
    assert r["meta"] == {"motor": "M", "prop_mass_g": 1.0, "test_type": "bates",
                         "grain_od_mm": 50.0}
    assert np.array_equal(r["volts"], v.astype(float)) and r["events"][0]["event"] == "x"


# ------------------------------------------------------------------ nozzle erosion

def eroding_bates_run(d0=35.0, d1=37.0, a=5.0, n=0.35, rho=1.80, cstar=1450.0, fs=2000.0):
    """A burn whose throat diameter really grows steadily from d0 to d1 [mm]."""
    od, idd, ln, grains = 98.0, 40.0, 120.0, 5
    g = Bates(od, idd, ln, grains)
    t_burn = 5.0
    for _ in range(12):                      # the growth rate depends on the burn time
        x, t, p = 0.0, 0.0, []
        while x < g.web * 0.9999:
            d = d0 + (d1 - d0) * min(t / t_burn, 1)
            at = math.pi * (d / 2000) ** 2
            pc = (rho * 1000 * a * 1e-3 * cstar * float(g.burn_area(x)) / at / 1e6) \
                ** (1 / (1 - n))
            p.append((pc * 1e6, at))
            x += a * pc ** n * 1e-3 / fs
            t += 1 / fs
        t_burn = t
    p, at = np.array(p).T
    pre = np.zeros(int(fs))
    p_g = np.concatenate([pre, p - P_ATM, pre])
    thrust = np.concatenate([pre, 1.5 * (p - P_ATM) * at, pre])
    tt = np.arange(p_g.size) / fs
    return {"t": tt, "eng": np.column_stack([thrust, p_g / 1e5]),
            "channels": [{"name": "thrust", "unit": "N", "tare": True},
                         {"name": "pressure", "unit": "bar", "tare": True}],
            "events": [{"event": "ignition", "t": 0.95}], "path": "eroding.npz",
            "meta": {"test_type": "bates", "motor": "erosion", "grain_od_mm": od,
                     "grain_id_mm": idd, "grain_len_mm": ln, "n_grains": grains,
                     "prop_mass_g": rho * g.v0 * 1e6, "throat_mm": d0, "exit_mm": 70.0}}


def test_steady_erosion_is_followed_through_the_burn():
    run = eroding_bates_run()
    ignored = analyze_meta(run)
    res = analyze_meta(run, {"throat_after_mm": 37.0})
    assert ignored["n"] > 0.45                                 # what erosion does to n
    assert res["n"] == pytest.approx(0.35, abs=0.01)
    assert res["a_mm_s_mpa"] == pytest.approx(5.0, rel=0.02)
    assert res["cf_avg"] == pytest.approx(1.5, rel=0.005)
    # c* and Cf integrate gauge pressure, so c* reads low by about 1 atm / Pc
    gauge = 1 - 0.101325 / res["p_avg_abs_mpa"]
    assert res["c_star_m_s"] == pytest.approx(1450 * gauge, rel=0.01)
    g = Bates(98.0, 40.0, 120.0, 5)
    assert res["kn_initial"] == pytest.approx(g.burn_area(0) / (math.pi * 0.0175 ** 2))
    assert res["kn_final"] == pytest.approx(g.burn_area(g.web) / (math.pi * 0.0185 ** 2))


def test_throat_after_burn_changes_what_depends_on_it():
    from staticfire.analysis import input_rows
    from staticfire.burnrate import burn_row
    run, _, _ = synthetic_bates_run()                      # throat 11 mm, exit 22 mm
    plain = analyze_meta(run)
    res = analyze_meta(run, {"throat_after_mm": 12.0})
    k = (11.5 / 11.0) ** 2
    assert res["throat_mm"] == 11.5
    assert res["c_star_m_s"] == pytest.approx(plain["c_star_m_s"] * k, rel=0.03)
    assert res["cf_avg"] == pytest.approx(plain["cf_avg"] / k, rel=0.03)
    assert res["kn_initial"] == plain["kn_initial"]
    assert res["kn_final"] == pytest.approx(plain["kn_final"] / (12 / 11) ** 2)
    assert res["expansion_ratio"] == pytest.approx((22 / 11.5) ** 2)
    for same in ("total_impulse_ns", "isp_s", "burn_rate_avg_mm_s"):
        assert res[same] == plain[same]
    assert burn_row(res)["throat_mm"] == 11.5 and burn_row(plain)["throat_mm"] == 11.0
    rows = dict(input_rows(res))
    assert rows["Throat diameter before"] == "11.00 mm"
    assert rows["Throat diameter after"] == "12.00 mm"
    assert rows["Throat diameter (average)"] == "11.500 mm"
    assert rows["Throat area change"] == "+19.0 %"
    assert dict(input_rows(plain))["Throat diameter"] == "11.00 mm"
    # 0 = not measured; measuring the same size changes nothing
    assert analyze_meta(run, {"throat_after_mm": 0})["c_star_m_s"] == plain["c_star_m_s"]
    same = analyze_meta(run, {"throat_after_mm": 11.0})
    for k in ("c_star_m_s", "cf_avg", "n", "a_mm_s_mpa", "kn_max"):
        assert same[k] == pytest.approx(plain[k]), k
    # without the first diameter there is nothing to average
    assert "c_star_m_s" not in analyze_meta(run, {"throat_mm": 0, "throat_after_mm": 12.0})


def test_throat_after_burn_in_the_form():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6 import QtWidgets
    from staticfire.testinfo import TestInfoForm
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])   # noqa: F841
    before = TestInfoForm(require_choice=True)             # Test tab: not known yet
    before.type.setCurrentIndex(before.type.findData("static"))
    assert "throat_after_mm" not in before.get_meta()
    assert not before.form.isRowVisible(before.throat_after)
    f = TestInfoForm(after_burn=True)                      # Analysis tab
    f.set_meta({"test_type": "static", "throat_mm": 8.0, "throat_after_mm": 8.5})
    assert f.get_meta()["throat_after_mm"] == 8.5
    assert "8.250 mm" in f.throat_lbl.text() and f.form.isRowVisible(f.throat_lbl)
    f.set_meta({"test_type": "static", "throat_mm": 8.0})  # next run: not measured
    assert f.get_meta()["throat_after_mm"] == 0
    assert not f.form.isRowVisible(f.throat_lbl)


# ------------------------------------------------------------------ black or white graphs

def test_black_background_is_readable_and_white_is_unchanged():
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.colors import to_rgb
    from matplotlib.figure import Figure
    from staticfire.analysis import plot, plot_burn_rate, set_background
    from staticfire.burnrate import combine, plot as plot_combined
    run, _, _ = synthetic_bates_run()
    res = analyze_meta(run)
    burns = _burns()

    def lum(c):
        r, g, b = to_rgb(c)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    for draw in (lambda f: plot(res, run, fig=f), lambda f: plot_burn_rate(res, f),
                 lambda f: plot_combined(combine(burns), f)):
        f, ref = Figure(), Figure()
        FigureCanvasAgg(f), FigureCanvasAgg(ref)
        draw(f)
        labels = [[t.get_text() for t in a.get_legend().get_texts()]
                  for a in f.axes if a.get_legend()]
        set_background(f, True)
        assert lum(f.get_facecolor()[:3]) == 0
        for ax in f.axes:
            for c in [ax.title.get_color(), ax.xaxis.label.get_color(),
                      ax.yaxis.label.get_color(), *(ln.get_color() for ln in ax.lines),
                      *(t.get_color() for t in ax.get_xticklabels())]:
                assert lum(c) > 0.15, c
        assert labels == [[t.get_text() for t in a.get_legend().get_texts()]
                          for a in f.axes if a.get_legend()]
        draw(f)                                        # back to white: same as never black
        set_background(f, False)
        draw(ref)
        f.canvas.draw(), ref.canvas.draw()
        assert (np.asarray(f.canvas.buffer_rgba()) == np.asarray(ref.canvas.buffer_rgba())).all()
