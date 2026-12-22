"""Nozzle and BATES-grain maths for the analysis.

Units inside this module are SI unless a name says otherwise (…_mm, …_mpa).

BATES grain: a cylinder with a central core, outside inhibited (liner/case),
burning on the core and on both ends. With web regression x (from every
burning surface at once), each grain has
    core diameter  d = ID + 2x
    length         L' = L - 2x
    burning area   Ab = pi d L' + 2 * pi/4 (OD^2 - d^2)
    remaining vol  V  = pi/4 (OD^2 - d^2) L'
and it burns out when x reaches the web = min((OD - ID)/2, L/2).
"""
from __future__ import annotations

import math

import numpy as np

P_ATM = 101_325.0


# ------------------------------------------------------------------ nozzle

def area_ratio(mach: float, gamma: float) -> float:
    g = gamma
    return (1 / mach) * ((2 / (g + 1)) * (1 + (g - 1) / 2 * mach ** 2)) ** ((g + 1) / (2 * (g - 1)))


def exit_mach(eps: float, gamma: float) -> float:
    """Supersonic exit Mach number for expansion ratio eps (bisection)."""
    if eps <= 1.0:
        return 1.0
    lo, hi = 1.0, 50.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if area_ratio(mid, gamma) < eps:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def ideal_cf(eps: float, pc_abs: float, gamma: float = 1.2, pa: float = P_ATM) -> dict:
    """Ideal thrust coefficient of a conical-free (1-D) nozzle at chamber
    pressure pc_abs [Pa] and ambient pa, with frozen gamma."""
    g = gamma
    m = exit_mach(eps, g)
    pe_pc = (1 + (g - 1) / 2 * m ** 2) ** (-g / (g - 1))
    mom = math.sqrt(2 * g ** 2 / (g - 1) * (2 / (g + 1)) ** ((g + 1) / (g - 1))
                    * (1 - pe_pc ** ((g - 1) / g)))
    pe = pe_pc * pc_abs
    cf = mom + (pe - pa) / pc_abs * eps
    # optimum expansion for this pc (pe = pa), for reference
    return {"cf": cf, "exit_mach": m, "pe_pa": pe}


# ------------------------------------------------------------------ BATES grain

class Bates:
    def __init__(self, od_mm: float, id_mm: float, length_mm: float, n: int = 1):
        if not (od_mm > id_mm >= 0 and length_mm > 0 and n >= 1):
            raise ValueError("grain needs OD > ID >= 0, length > 0 and at least 1 grain")
        self.od, self.id, self.len = od_mm / 1000, id_mm / 1000, length_mm / 1000
        self.n = int(n)
        self.web = min((self.od - self.id) / 2, self.len / 2)

    def _d_l(self, x):
        x = np.clip(np.asarray(x, float), 0, self.web)
        return self.id + 2 * x, self.len - 2 * x

    def volume(self, x=0.0):
        d, l = self._d_l(x)
        return self.n * math.pi / 4 * (self.od ** 2 - d ** 2) * l

    def burn_area(self, x=0.0):
        d, l = self._d_l(x)
        return self.n * (math.pi * d * l + 2 * math.pi / 4 * (self.od ** 2 - d ** 2))

    @property
    def v0(self) -> float:
        return float(self.volume(0.0))

    def x_from_burnt_fraction(self, phi: np.ndarray) -> np.ndarray:
        """Web regression for a burnt volume fraction phi (0..1)."""
        xs = np.linspace(0, self.web, 2001)
        burnt = 1 - self.volume(xs) / self.v0          # monotonic 0 -> 1
        return np.interp(np.clip(phi, 0, 1), burnt, xs)


def burn_rate_analysis(t: np.ndarray, p_gauge_pa: np.ndarray, grain: Bates,
                       gauge: bool = True, fit_range=(0.10, 0.90),
                       smooth_s: float = 0.05, throat_area=None, p_atm: float = P_ATM) -> dict:
    """Burn rate from one BATES burn, two ways.

    1. Average point: r = web / burn time, at the average chamber pressure.
    2. Pressure-integral method: with constant c*, the propellant burnt so far
       is proportional to the integral of pressure. That gives the burnt
       volume, then the web regression x(t) through the BATES geometry, then
       r(t) = dx/dt against P(t), fitted to r = a P^n over the middle of the
       burn (fit_range of the burnt fraction, avoiding ignition and tail-off).
    t, p over the burn window only. throat_area: the throat area at each t (any unit)
    if the nozzle eroded; a constant throat drops out of the method.
    """
    p_abs = p_gauge_pa + (p_atm if gauge else 0.0)
    # mass flow = Pc At / c* with Pc ABSOLUTE (choked throat). Inside the burn
    # window (above a few % of peak) the throat is choked; integrating gauge
    # pressure instead biases n by ~+0.08 at 2 MPa.
    pg = np.clip(p_abs, 0, None)
    if throat_area is not None:
        pg = pg * throat_area
    cum = np.concatenate([[0.0], np.cumsum(0.5 * (pg[1:] + pg[:-1]) * np.diff(t))])
    out: dict = {}
    t_burn = float(t[-1] - t[0])
    out["web_mm"] = grain.web * 1000
    out["burn_time_s"] = t_burn
    p_avg_abs = float(np.sum(0.5 * (p_abs[1:] + p_abs[:-1]) * np.diff(t)) / t_burn) \
        if t_burn > 0 else float("nan")
    out["p_avg_abs_mpa"] = p_avg_abs / 1e6
    out["r_avg_mm_s"] = grain.web * 1000 / t_burn if t_burn > 0 else float("nan")
    if cum[-1] <= 0:
        return out
    phi = cum / cum[-1]
    x = grain.x_from_burnt_fraction(phi)
    dt = float(np.median(np.diff(t)))
    k = max(1, int(round(smooth_s / dt)))
    xs = np.convolve(x, np.ones(k) / k, mode="same") if k > 1 else x
    r = np.gradient(xs, t)                        # m/s
    sel = (phi >= fit_range[0]) & (phi <= fit_range[1]) & (r > 0) & (p_abs > 1.2 * p_atm)
    # drop the convolution edges
    sel[:k] = False
    sel[-k:] = False
    out["_t"], out["_p_abs"], out["_r"], out["_x"], out["_phi"], out["_sel"] = \
        t, p_abs, r, x, phi, sel
    if sel.sum() < 10:
        return out
    lp, lr = np.log(p_abs[sel] / 1e6), np.log(r[sel] * 1000)   # MPa, mm/s
    n, ln_a = np.polyfit(lp, lr, 1)
    pred = ln_a + n * lp
    ss_res = float(((lr - pred) ** 2).sum())
    ss_tot = float(((lr - lr.mean()) ** 2).sum())
    out["n"] = float(n)
    out["a_mm_s_mpa"] = float(math.exp(ln_a))
    out["fit_r2"] = 1 - ss_res / ss_tot if ss_tot > 0 else float("nan")
    out["fit_p_range_mpa"] = (float(p_abs[sel].min() / 1e6), float(p_abs[sel].max() / 1e6))
    return out
