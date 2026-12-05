#!/usr/bin/env python3
"""
run_depletion.py -- fission-product / actinide inventory depletion for model.py
==============================================================================

Drives openmc.deplete on the core defined in model.py (the Daratha 10 MWe /
32 MWt integral PWR) using your PWR chain file, for a user-defined sequence of
"burn events" (power level x number of days), and writes the nuclide inventory
of the fuel in many units.

How it works
------------
* model.py is imported as a module (nothing is edited in it). Its `fuel` and
  (if MODEL_GD2O3_ABSORBER) `gd_fuel` materials are made depletable and given
  analytic volumes (pin count x pellet volume x active length).
* Each material is depleted as ONE homogeneous region (whole-core average).
  Power is the TOTAL thermal power of the 4x4 core (the model is the full core).
* A scenario is a list of burn events. Power 0 = decay-only (shutdown/cooling).

Usage
-----
    export OPENMC_CROSS_SECTIONS=/path/to/cross_sections.xml
    python run_depletion.py                      # run all scenarios + outputs
    python run_depletion.py --post-only          # re-make tables, no transport
    python run_depletion.py --show 2 15 --nuclides Xe135 I135 Sm149 --unit g
        # -> inventory 15 d into burn event 2 (event 0 = initial state)

Outputs (per scenario, in <OUTPUT_DIR>/<scenario>/)
---------------------------------------------------
    summary.csv                keff, burnup, HM/FP mass, activity, decay heat
    inventory_long.csv         every nuclide x every time point x every unit
    focus_isotopes.csv         FOCUS_NUCLIDES at the report points
    element_totals.csv         isotopes summed per element, at report points
    by_unit/<unit>.csv         wide table (nuclides x time points) per unit
    inventory.xlsx             all of the above in one workbook (needs openpyxl)
    depletion_results.h5       raw OpenMC results;  run_meta.json  run record

Units available (choose in OUTPUT_UNITS)
----------------------------------------
    atoms, mol, g, kg, g/tHM          amount (g/tHM = per tonne initial heavy metal)
    atom/b-cm, atom/cm3, mol/cm3, g/cm3   concentration (per fuel volume)
    at%, wt%                          fraction of the material's total atoms / mass
    Bq, Ci, Bq/cm3, Ci/tHM            activity
    W, W/tHM                          decay heat
"""

import argparse
import importlib.util
import json
import math
import os
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import openmc
import openmc.deplete as dep

# ===========================================================================
# USER PARAMETERS  (edit this block)
# ===========================================================================

# Relative paths are resolved against the directory you launch the script from.
MODEL_FILE     = "model.py"
CHAIN_FILE     = "chain_endfb71_pwr.xml"   # your PWR chain; None -> openmc.config / env
CROSS_SECTIONS = None                      # None -> OPENMC_CROSS_SECTIONS / openmc.config
OUTPUT_DIR     = "depletion_output"

RATED_POWER_MWT = 32.0                     # only used for "power_frac" entries

# --- Burn-event schedules ----------------------------------------------------
# Each scenario = list of events, run back-to-back. Per event:
#     "power_MWt" : total core thermal power in MW        (or "power_frac": fraction of RATED)
#     "days"      : duration of the event in days
#     "steps"     : number of equal depletion steps       (or "step_days": max step length)
#     "label"     : free text (optional)
# power 0 = decay only (no transport solve is done for those steps).
# TIP: the first full-power steps matter for Xe-135 / Sm-149 / I-135 build-up;
#      use short steps (e.g. 1-2 d) if you care about their transient.

SCENARIOS = {
    "burn_1pct_fima": [
        {"label": "30 MW to 1 percent FIMA", "power_MWt": 30.0, "days": 690.0, "steps": 3},
    ],
}

REPORT_CUM_DAYS    = [230.0, 460.0]   # keep the in-between points in focus/--show
INTEGRATOR         = "cecm"
WIDE_TABLE_POINTS  = "all"            # by_unit tables get all 4 time points

# Extra time points that must appear in the output (they are inserted as step
# boundaries). The initial state and the END of every event are always included.
REPORT_EVENT_DAYS = [   # (event number starting at 1, days into that event)
    # (1, 10.0),
    # (3, 5.0),
]


# --- Depletion settings ------------------------------------------------------
# predictor | cecm | cf4 | celi | epc_rk4 | leqi | si_celi | si_leqi
INTEGRATOR          = "cecm"
FISSION_YIELD_MODE  = "constant"   # "constant" | "cutoff" | "average"
KEEP_MODEL_TALLIES  = False        # model.py's flux-spectrum tally slows every transport solve

# Transport statistics override (None = keep what model.py sets: 10000 / 15 / 3).
# For depletion you will usually want more, e.g. 20000 particles, 60 batches, 20 inactive.
PARTICLES = None
BATCHES   = None
INACTIVE  = None

# --- Output settings ---------------------------------------------------------
ALL_UNITS = ["atoms", "mol", "g", "kg", "g/tHM",
             "atom/b-cm", "atom/cm3", "mol/cm3", "g/cm3",
             "at%", "wt%",
             "Bq", "Ci", "Bq/cm3", "Ci/tHM",
             "W", "W/tHM"]
OUTPUT_UNITS = list(ALL_UNITS)     # trim this list to write fewer columns/files

# Isotopes pulled out into focus_isotopes.csv (names not in the results are skipped).
FOCUS_NUCLIDES = ["Xe135", "I135", "Sm149", "Sm151", "Kr85", "Sr90", "Zr95", "Ru106",
                  "I131", "Cs134", "Cs137", "Ba140", "Ce144", "Gd155", "Gd157",
                  "U235", "U236", "U238", "Pu239", "Pu240", "Pu241", "Am241"]

WIDE_TABLE_POINTS  = "report"      # by_unit/*.csv columns: "report" points or "all" steps
DROP_ZERO_NUCLIDES = True          # drop nuclides that are zero at every time point
WRITE_EXCEL        = True
PRINT_UNIT         = "g"           # unit used for the console print of the focus isotopes

# ===========================================================================
# END OF USER PARAMETERS
# ===========================================================================

AVOGADRO = 6.02214076e23
EV_TO_J = 1.602176634e-19
CI_TO_BQ = 3.7e10
HM_MIN_Z = 90          # heavy metal: Th and above (used for g/tHM, burnup)
ACTINIDE_MIN_Z = 89
ALL_VIEW = "ALL_FUEL"  # label for all depletable fuel materials combined

INTEGRATORS = {
    "predictor": "PredictorIntegrator", "cecm": "CECMIntegrator",
    "cf4": "CF4Integrator", "celi": "CELIIntegrator",
    "epc_rk4": "EPCRK4Integrator", "leqi": "LEQIIntegrator",
    "si_celi": "SICELIIntegrator", "si_leqi": "SILEQIIntegrator",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def safe_name(unit):
    return re.sub(r"[^A-Za-z0-9\-]+", "_", unit.replace("%", "pct").replace("/", "_per_"))


def nuclide_info(name):
    """(Z, A, metastable) and element symbol for a GNDS nuclide name."""
    z, a, m = openmc.data.zam(name)
    return z, a, m, openmc.data.ATOMIC_SYMBOL[z]


def point_label(t, event):
    return f"t={t:g}d (initial)" if event == 0 else f"t={t:g}d (ev{event})"


# ---------------------------------------------------------------------------
# Schedule -> list of depletion intervals
# ---------------------------------------------------------------------------
def build_timeline(events, rated_mw, extra_event_days, extra_cum_days):
    """Expand the burn events into depletion intervals.

    Returns (segments, intervals, report_times). Report times (initial state,
    each event end, requested extra days) are guaranteed to be step boundaries.
    """
    segs, t = [], 0.0
    for k, ev in enumerate(events, start=1):
        days = float(ev["days"])
        if days <= 0:
            raise ValueError(f"event {k}: 'days' must be > 0")
        if "power_MWt" in ev:
            p = float(ev["power_MWt"])
        elif "power_frac" in ev:
            p = float(ev["power_frac"]) * rated_mw
        else:
            raise ValueError(f"event {k}: give 'power_MWt' or 'power_frac'")
        if p < 0:
            raise ValueError(f"event {k}: power must be >= 0")
        if ev.get("step_days"):
            n = max(1, math.ceil(days / float(ev["step_days"]) - 1e-9))
        else:
            n = max(1, int(ev.get("steps", 1)))
        segs.append(dict(event=k, label=ev.get("label", f"event {k}"),
                         t0=t, t1=t + days, power_MWt=p, n_steps=n))
        t += days
    total = t

    edges = [0.0]
    for s in segs:
        edges += list(np.linspace(s["t0"], s["t1"], s["n_steps"] + 1))

    report = {0.0} | {round(s["t1"], 9) for s in segs}
    extra = []
    for k, d in extra_event_days:
        k = int(k)
        if not 1 <= k <= len(segs):
            print(f"  [warn] REPORT_EVENT_DAYS: no event {k}; ignored")
            continue
        s = segs[k - 1]
        if not 0 < d <= s["t1"] - s["t0"] + 1e-9:
            print(f"  [warn] REPORT_EVENT_DAYS: day {d} is outside event {k}; ignored")
            continue
        extra.append(s["t0"] + d)
    for d in extra_cum_days:
        if 0 < d <= total + 1e-9:
            extra.append(float(d))
        else:
            print(f"  [warn] REPORT_CUM_DAYS: {d} d is outside 0-{total:g} d; ignored")
    edges += extra
    report |= {round(x, 9) for x in extra}

    edges = np.unique(np.round(edges, 9))
    intervals = []
    for a, b in zip(edges[:-1], edges[1:]):
        mid = 0.5 * (a + b)
        s = next(s for s in segs if s["t0"] <= mid < s["t1"])
        intervals.append(dict(t0=float(a), t1=float(b), dt=float(b - a),
                              power_MWt=s["power_MWt"], event=s["event"],
                              label=s["label"]))
    return segs, intervals, sorted(report)


# ---------------------------------------------------------------------------
# Model loading and depletion run
# ---------------------------------------------------------------------------
def load_model_module(path):
    openmc.reset_auto_ids()
    spec = importlib.util.spec_from_file_location("core_model", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)   # note: model.py writes its XML files on import
    return mod


def depletable_fuels(m):
    """[(material, volume_cm3)] from the pin counts in model.py."""
    n_assem = m.N_ASSEM_SIDE ** 2
    n_gd = m.GD_PINS_PER_ASSEM if m.MODEL_GD2O3_ABSORBER else 0
    n_uo2 = m.PINS_PER_ASSEM - n_gd
    v_pin = math.pi * (m.FUEL_OD_CM / 2.0) ** 2 * m.ACTIVE_LENGTH_CM
    fuels = [(m.fuel, n_assem * n_uo2 * v_pin)]
    if n_gd:
        fuels.append((m.gd_fuel, n_assem * n_gd * v_pin))
    return fuels


def run_scenario(name, events, cfg):
    run_dir = cfg["outdir"] / name
    run_dir.mkdir(parents=True, exist_ok=True)
    os.chdir(run_dir)

    segs, intervals, report = build_timeline(
        events, RATED_POWER_MWT, REPORT_EVENT_DAYS, REPORT_CUM_DAYS)

    print(f"\n=== Scenario '{name}': {len(segs)} events, {len(intervals)} steps, "
          f"{segs[-1]['t1']:g} d total ===")
    for s in segs:
        print(f"  event {s['event']}: {s['label']:<18} {s['power_MWt']:8.3f} MWt "
              f"x {s['t1'] - s['t0']:g} d  ({s['t0']:g} -> {s['t1']:g} d)")

    m = load_model_module(cfg["model"])
    fuels = depletable_fuels(m)
    for mat, vol in fuels:
        mat.depletable = True
        mat.volume = vol
        print(f"  depletable: {mat.name}  id={mat.id}  V={vol:,.1f} cm3")

    if PARTICLES:
        m.settings.particles = int(PARTICLES)
    if BATCHES:
        m.settings.batches = int(BATCHES)
    if INACTIVE is not None:
        m.settings.inactive = int(INACTIVE)

    model = openmc.Model(geometry=m.geometry, materials=m.materials,
                         settings=m.settings,
                         tallies=m.tallies if KEEP_MODEL_TALLIES else openmc.Tallies())

    operator = dep.CoupledOperator(model, chain_file=str(cfg["chain"]),
                                   fission_yield_mode=FISSION_YIELD_MODE)
    integrator_cls = getattr(dep, INTEGRATORS[INTEGRATOR.lower()])
    integrator = integrator_cls(
        operator,
        [iv["dt"] for iv in intervals],
        power=[iv["power_MWt"] * 1.0e6 for iv in intervals],   # W
        timestep_units="d",
    )
    integrator.integrate()

    meta = dict(
        scenario=name, chain_file=str(cfg["chain"]), integrator=INTEGRATOR,
        rated_power_MWt=RATED_POWER_MWT, segments=segs, intervals=intervals,
        report_times=report,
        materials=[dict(id=str(mat.id), name=mat.name, volume_cm3=float(vol))
                   for mat, vol in fuels],
    )
    (run_dir / "run_meta.json").write_text(json.dumps(meta, indent=2))
    return run_dir


# ---------------------------------------------------------------------------
# Unit conversion (pure numpy; atoms array is (n_times, n_nuclides))
# ---------------------------------------------------------------------------
def unit_arrays(N, vol, amu, lam, edecay_ev, hm_mask):
    mol = N / AVOGADRO
    g = mol * amu
    hm_t = (g[0] * hm_mask).sum() / 1.0e6            # initial heavy metal, tonnes
    hm_t = hm_t if hm_t > 0 else np.nan
    act = N * lam                                     # Bq
    heat = act * edecay_ev * EV_TO_J                  # W
    with np.errstate(invalid="ignore", divide="ignore"):
        at_pct = 100.0 * N / N.sum(axis=1, keepdims=True)
        wt_pct = 100.0 * g / g.sum(axis=1, keepdims=True)
    return {
        "atoms": N, "mol": mol, "g": g, "kg": g / 1.0e3, "g/tHM": g / hm_t,
        "atom/b-cm": N / vol * 1.0e-24, "atom/cm3": N / vol,
        "mol/cm3": mol / vol, "g/cm3": g / vol,
        "at%": at_pct, "wt%": wt_pct,
        "Bq": act, "Ci": act / CI_TO_BQ, "Bq/cm3": act / vol,
        "Ci/tHM": act / CI_TO_BQ / hm_t,
        "W": heat, "W/tHM": heat / hm_t,
    }


def load_chain_info(chain_path, nuclides):
    """Decay constant [1/s], decay energy [eV/decay], and fission-yield product set."""
    chain = dep.Chain.from_xml(str(chain_path))
    lam = np.zeros(len(nuclides))
    edec = np.zeros(len(nuclides))
    for i, n in enumerate(nuclides):
        if n in chain:
            c = chain[n]
            if c.half_life:
                lam[i] = math.log(2.0) / c.half_life
                edec[i] = c.decay_energy or 0.0
    products = set()
    for c in chain.nuclides:
        products.update(getattr(c.yield_data, "products", ()))
    return lam, edec, products


def atomic_mass_amu(name, a):
    try:
        m = openmc.data.atomic_mass(name)
        if m:
            return float(m)
    except Exception:
        pass
    return float(a)


# ---------------------------------------------------------------------------
# Build all tables from atoms(t) -- independent of OpenMC IO so it is testable
# ---------------------------------------------------------------------------
def build_tables(tp, nuclides, atoms_by_view, volumes, lam, edec, fp_products, units):
    names = np.array(nuclides)
    zaw = [nuclide_info(n) for n in nuclides]
    Z = np.array([x[0] for x in zaw])
    A = np.array([x[1] for x in zaw])
    elem = np.array([x[3] for x in zaw])
    amu = np.array([atomic_mass_amu(n, x[1]) for n, x in zip(nuclides, zaw)])
    hm_mask = Z >= HM_MIN_Z

    # fission product = a fission-yield product that was NOT in the fresh fuel
    initial = atoms_by_view[ALL_VIEW][0] > 0
    fp_mask = np.array([n in fp_products for n in nuclides]) & ~initial
    group = np.where(Z >= ACTINIDE_MIN_Z, "actinide",
                     np.where(fp_mask, "fission_product", "other"))

    T = len(tp)
    wide_steps = (tp.index[tp["is_report_point"]].tolist()
                  if WIDE_TABLE_POINTS == "report" else tp.index.tolist())
    wide_labels = [point_label(tp.at[s, "time_d"], tp.at[s, "event"]) for s in wide_steps]

    long_parts, wide_parts, arr_all = [], {u: [] for u in units}, None
    for view, N in atoms_by_view.items():
        arr = unit_arrays(N, volumes[view], amu, lam, edec, hm_mask)
        if view == ALL_VIEW:
            arr_all = arr
        keep = (N.max(axis=0) > 0) if DROP_ZERO_NUCLIDES else np.ones(len(names), bool)
        idx = np.flatnonzero(keep)
        order = idx[np.lexsort((A[idx], Z[idx]))]          # sort by Z then A
        if len(order) == 0:
            continue

        df = pd.DataFrame({
            "material": view,
            "step": np.repeat(tp.index.to_numpy(), len(order)),
            "nuclide": np.tile(names[order], T),
            "element": np.tile(elem[order], T),
            "Z": np.tile(Z[order], T),
            "A": np.tile(A[order], T),
            "group": np.tile(group[order], T),
        })
        for u in units:
            df[u] = arr[u][:, order].ravel()
        long_parts.append(df)

        static = pd.DataFrame({"material": view, "nuclide": names[order],
                               "element": elem[order], "Z": Z[order], "A": A[order],
                               "group": group[order]})
        for u in units:
            cols = {lab: arr[u][s, order] for s, lab in zip(wide_steps, wide_labels)}
            wide_parts[u].append(pd.concat([static, pd.DataFrame(cols)], axis=1))

    tp_cols = ["event", "event_label", "time_d", "day_in_event", "power_MWt",
               "burnup_MWd_per_kgHM", "keff", "keff_sd", "is_report_point"]
    long_df = pd.concat(long_parts, ignore_index=True)
    long_df = long_df.merge(tp[tp_cols].reset_index(names="step"), on="step")
    lead = ["material", "step", "event", "event_label", "time_d", "day_in_event",
            "power_MWt", "burnup_MWd_per_kgHM", "is_report_point",
            "nuclide", "element", "Z", "A", "group"]
    long_df = long_df[lead + list(units)]
    wide = {u: pd.concat(p, ignore_index=True) for u, p in wide_parts.items()}

    # --- summary (all fuel combined) ---
    kg, Ci, W = arr_all["kg"], arr_all["Ci"], arr_all["W"]
    u235 = np.flatnonzero(names == "U235")
    summary = tp.reset_index(names="step").copy()
    summary["HM_kg"] = kg[:, hm_mask].sum(axis=1)
    summary["U235_kg"] = kg[:, u235].sum(axis=1)
    summary["Pu_kg"] = kg[:, Z == 94].sum(axis=1)
    summary["FP_kg"] = kg[:, fp_mask].sum(axis=1)
    summary["FP_activity_Ci"] = Ci[:, fp_mask].sum(axis=1)
    summary["total_activity_Ci"] = Ci.sum(axis=1)
    summary["decay_heat_kW"] = W.sum(axis=1) / 1.0e3

    # --- element totals at report points ---
    rp = long_df[long_df["is_report_point"]]
    elements = (rp.groupby(["material", "step", "element", "Z"], sort=False)[list(units)]
                .sum().reset_index().sort_values(["material", "step", "Z"]))
    elements = elements.merge(tp[tp_cols[:5]].reset_index(names="step"), on="step")
    elements = elements[["material", "step", "event", "event_label", "time_d",
                         "day_in_event", "element", "Z"] + list(units)]
    return long_df, wide, summary, elements


# ---------------------------------------------------------------------------
# Post-processing: read depletion_results.h5 -> tables on disk
# ---------------------------------------------------------------------------
def postprocess(run_dir):
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "run_meta.json").read_text())
    res = dep.Results(str(run_dir / "depletion_results.h5"))

    times, k = res.get_keff(time_units="d")
    intervals, segs = meta["intervals"], meta["segments"]
    if len(times) != len(intervals) + 1:
        print(f"  [warn] results has {len(times)} points, expected {len(intervals) + 1}")

    nuclides = sorted(res[0].index_nuc, key=lambda n: nuclide_info(n)[:3])
    mat_ids = [m["id"] for m in meta["materials"]]
    atoms = {}
    for mid in mat_ids:
        cols = [res.get_atoms(mid, n, "atoms", "d")[1] for n in nuclides]
        atoms[mid] = np.vstack(cols).T                       # (n_times, n_nuclides)

    atoms_by_view = {ALL_VIEW: sum(atoms.values())}
    volumes = {ALL_VIEW: sum(m["volume_cm3"] for m in meta["materials"])}
    for m in meta["materials"]:
        atoms_by_view[m["name"]] = atoms[m["id"]]
        volumes[m["name"]] = m["volume_cm3"]

    lam, edec, fp_products = load_chain_info(meta["chain_file"], nuclides)
    units = [u for u in OUTPUT_UNITS if u in ALL_UNITS]

    # time-point table
    rows = []
    cum_mwd = 0.0
    report = set(round(t, 9) for t in meta["report_times"])
    seg_by_event = {s["event"]: s for s in segs}
    for i, t in enumerate(times):
        if i == 0:
            ev, lab, die, pw = 0, "initial", 0.0, np.nan
        else:
            iv = intervals[i - 1]
            cum_mwd += iv["power_MWt"] * iv["dt"]
            ev, lab, pw = iv["event"], iv["label"], iv["power_MWt"]
            die = t - seg_by_event[ev]["t0"]
        kk, sd = (k[i, 0], k[i, 1]) if k[i, 0] > 0 else (np.nan, np.nan)
        rows.append(dict(event=ev, event_label=lab, time_d=float(t),
                         day_in_event=float(die), power_MWt=pw,
                         cum_MWd=cum_mwd, keff=kk, keff_sd=sd,
                         is_report_point=round(float(t), 9) in report or i == 0))
    tp = pd.DataFrame(rows)
    tp.index.name = "step"

    hm_mask = np.array([nuclide_info(n)[0] >= HM_MIN_Z for n in nuclides])
    amu = np.array([atomic_mass_amu(n, nuclide_info(n)[1]) for n in nuclides])
    hm_kg = (atoms_by_view[ALL_VIEW][0] * amu * hm_mask).sum() / AVOGADRO / 1.0e3
    tp["burnup_MWd_per_kgHM"] = tp["cum_MWd"] / hm_kg if hm_kg > 0 else np.nan
    print(f"  initial heavy metal: {hm_kg:,.1f} kg")

    long_df, wide, summary, elements = build_tables(
        tp, nuclides, atoms_by_view, volumes, lam, edec, fp_products, units)

    focus = long_df[long_df["nuclide"].isin(FOCUS_NUCLIDES) & long_df["is_report_point"]]
    missing = [n for n in FOCUS_NUCLIDES if n not in set(long_df["nuclide"])]
    if missing:
        print(f"  [note] focus nuclides not in results / always zero: {missing}")

    # --- write ---
    summary.to_csv(run_dir / "summary.csv", index=False)
    long_df.to_csv(run_dir / "inventory_long.csv", index=False)
    focus.to_csv(run_dir / "focus_isotopes.csv", index=False)
    elements.to_csv(run_dir / "element_totals.csv", index=False)
    (run_dir / "by_unit").mkdir(exist_ok=True)
    for u, w in wide.items():
        w.to_csv(run_dir / "by_unit" / f"{safe_name(u)}.csv", index=False)

    if WRITE_EXCEL:
        try:
            with pd.ExcelWriter(run_dir / "inventory.xlsx") as xw:
                summary.to_excel(xw, sheet_name="summary", index=False)
                focus.to_excel(xw, sheet_name="focus_isotopes", index=False)
                elements.to_excel(xw, sheet_name="element_totals", index=False)
                for u, w in wide.items():
                    w.to_excel(xw, sheet_name=safe_name(u)[:31], index=False)
        except ImportError:
            print("  [note] openpyxl not installed -> skipped inventory.xlsx")

    # --- console report ---
    show = summary[summary["is_report_point"]][
        ["event", "event_label", "time_d", "power_MWt", "burnup_MWd_per_kgHM", "keff",
         "HM_kg", "FP_kg", "total_activity_Ci", "decay_heat_kW"]]
    print("\n  Summary at report points:")
    print(show.to_string(index=False, float_format=lambda x: f"{x:.5g}"))
    if PRINT_UNIT in units:
        f = focus[focus["material"] == ALL_VIEW]
        if len(f):
            tab = f.assign(point=[point_label(t, e) for t, e in zip(f["time_d"], f["event"])]
                           ).pivot_table(index="nuclide", columns="point",
                                         values=PRINT_UNIT, sort=False)
            tab = tab[sorted(tab.columns, key=lambda c: float(c[2:].split("d")[0]))]
            print(f"\n  Focus isotopes, all fuel, [{PRINT_UNIT}]:")
            print(tab.to_string(float_format=lambda x: f"{x:.4e}"))
    print(f"\n  Tables written to {run_dir}")


# ---------------------------------------------------------------------------
# --show EVENT DAY : look up the inventory at one burn event / day
# ---------------------------------------------------------------------------
def show_point(run_dir, event, day, nuclides, unit, material):
    df = pd.read_csv(Path(run_dir) / "inventory_long.csv")
    if unit not in df.columns:
        sys.exit(f"unit '{unit}' not in inventory_long.csv; available: "
                 f"{[c for c in df.columns if c in ALL_UNITS]}")
    sel = df[(df["event"] == int(event)) & (np.isclose(df["day_in_event"], day, atol=1e-6))
             & (df["material"] == material)]
    if sel.empty:
        pts = (df[df["material"] == material][["event", "day_in_event"]]
               .drop_duplicates().to_string(index=False))
        sys.exit(f"No stored point at event {int(event)}, day {day:g}. "
                 f"Add it to REPORT_EVENT_DAYS and re-run. Available points:\n{pts}")
    if nuclides:
        sel = sel[sel["nuclide"].isin(nuclides)]
    t = sel["time_d"].iloc[0]
    print(f"\nEvent {int(event)} ({sel['event_label'].iloc[0]}), day {day:g} "
          f"(cumulative {t:g} d), material: {material}, unit: {unit}")
    print(sel[["nuclide", "group", unit]].to_string(index=False,
                                                    float_format=lambda x: f"{x:.6e}"))


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Depletion / fission-product inventory for model.py")
    ap.add_argument("--post-only", action="store_true", help="skip transport, rebuild tables")
    ap.add_argument("--scenarios", nargs="*", help="subset of scenario names")
    ap.add_argument("--outdir", help=f"override OUTPUT_DIR ({OUTPUT_DIR})")
    ap.add_argument("--show", nargs=2, type=float, metavar=("EVENT", "DAY"),
                    help="print inventory at DAY days into burn event EVENT (0 = initial)")
    ap.add_argument("--nuclides", nargs="*", help="nuclides for --show (default: all)")
    ap.add_argument("--unit", default="g", help="unit for --show")
    ap.add_argument("--material", default=ALL_VIEW, help="material view for --show")
    args = ap.parse_args()

    launch = Path.cwd()
    absp = lambda p: (Path(p) if Path(p).is_absolute() else launch / p).resolve()

    chain = CHAIN_FILE or openmc.config.get("chain_file") or os.environ.get("OPENMC_CHAIN_FILE")
    if not chain:
        sys.exit("No chain file: set CHAIN_FILE or openmc.config['chain_file'].")
    cfg = dict(model=absp(MODEL_FILE), chain=absp(chain),
               outdir=absp(args.outdir or OUTPUT_DIR))
    if CROSS_SECTIONS:
        openmc.config["cross_sections"] = str(absp(CROSS_SECTIONS))

    names = args.scenarios or list(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        sys.exit(f"Unknown scenario(s) {unknown}; defined: {list(SCENARIOS)}")

    if args.show:
        show_point(cfg["outdir"] / names[0], args.show[0], args.show[1],
                   args.nuclides, args.unit, args.material)
        return

    if not args.post_only:
        for p in (cfg["model"], cfg["chain"]):
            if not p.exists():
                sys.exit(f"File not found: {p}")

    for name in names:
        run_dir = cfg["outdir"] / name
        if args.post_only:
            os.chdir(launch)
        else:
            run_dir = run_scenario(name, SCENARIOS[name], cfg)
        print(f"\n--- Post-processing '{name}' ---")
        postprocess(run_dir)
        os.chdir(launch)


if __name__ == "__main__":
    main()
