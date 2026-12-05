# run_depletion.py — explained bit by bit

`run_depletion.py` runs an OpenMC depletion (burnup) calculation on the core defined in `model.py`, for a sequence of **burn events** (a power level held for a number of days), and writes the **nuclide inventory of the fuel in many units**.

This README follows the script from top to bottom.

---

## 1. What you need

| Item | Notes |
|---|---|
| OpenMC 0.15.x | Written against 0.15.3. Needs `openmc.deplete`, so the compiled OpenMC library must be installed. |
| `model.py` | The core model, in the same folder (or set `MODEL_FILE`). |
| PWR depletion chain | e.g. `chain_endfb71_pwr.xml`. Set `CHAIN_FILE`. |
| Cross-section library | Set `OPENMC_CROSS_SECTIONS`, or set `CROSS_SECTIONS` in the script. |
| `numpy`, `pandas` | Installed with OpenMC. |
| `openpyxl` | Optional. Only for the `inventory.xlsx` workbook. |

Quick start:

```bash
export OPENMC_CROSS_SECTIONS=/path/to/cross_sections.xml
python run_depletion.py
```

> **Status:** the schedule builder, unit conversions, chain parsing and output writing were tested on synthetic data. The transport and depletion run itself needs your OpenMC installation and nuclear data, so check the first run's console output.

---

## 2. The user-parameter block (top of the file)

Everything you normally change is between `USER PARAMETERS` and `END OF USER PARAMETERS`.

### 2.1 Paths

```python
MODEL_FILE     = "model.py"
CHAIN_FILE     = "chain_endfb71_pwr.xml"
CROSS_SECTIONS = None
OUTPUT_DIR     = "depletion_output"
```

- Relative paths are resolved against the folder you launch the script from.
- `CHAIN_FILE = None` falls back to `openmc.config['chain_file']` or the `OPENMC_CHAIN_FILE` environment variable.
- `CROSS_SECTIONS = None` uses `OPENMC_CROSS_SECTIONS` as usual.

### 2.2 `RATED_POWER_MWT`

Rated thermal power (32 MWt). It is only used to convert `power_frac` entries into MW.

### 2.3 `SCENARIOS` — the power/days schedule

A scenario is a named list of burn events that run back to back:

```python
SCENARIOS = {
    "base_case": [
        {"label": "Full power",       "power_MWt": 32.0,  "days": 30.0, "steps": 6},
        {"label": "Reduced power",    "power_frac": 0.50, "days": 30.0, "steps": 3},
        {"label": "Shutdown / decay", "power_MWt": 0.0,   "days": 30.0, "steps": 3},
    ],
}
```

| Key | Meaning |
|---|---|
| `power_MWt` | Total thermal power of the whole core, in MW. |
| `power_frac` | Alternative: fraction of `RATED_POWER_MWT`. Give one of the two. |
| `days` | Duration of the event. Must be greater than 0. |
| `steps` | Number of equal depletion steps in the event. |
| `step_days` | Alternative: maximum step length in days. Steps = ceil(days / step_days). |
| `label` | Free text, copied into the outputs. |

- **Power 0** means decay only (shutdown or cooling). No transport solve is done for those steps.
- **Several scenarios:** add more keys to `SCENARIOS`. Each runs independently in its own sub-folder. The commented `load_follow` example shows the syntax.
- **Step size matters.** Xe-135, I-135 and Sm-149 change within hours to days, so use short steps (1–2 d) in the first full-power event if you care about them.

### 2.4 Report points

```python
REPORT_EVENT_DAYS = [(2, 10.0)]   # 10 days into event 2
REPORT_CUM_DAYS   = [45.0]        # 45 days from the start
```

The **initial state** and the **end of every event** are always report points. These two lists add more. Each one is inserted as a step boundary, so the inventory at that time is exact, not interpolated. A point outside the schedule is ignored with a warning.

### 2.5 Depletion settings

| Setting | Meaning |
|---|---|
| `INTEGRATOR` | `predictor`, `cecm` (default), `cf4`, `celi`, `epc_rk4`, `leqi`, `si_celi`, `si_leqi`. |
| `FISSION_YIELD_MODE` | `constant` (default), `cutoff` or `average`. Controls which fission-yield set produces the fission products. |
| `KEEP_MODEL_TALLIES` | `False` drops the flux-spectrum tally from `model.py` during depletion, which makes each solve faster. |
| `PARTICLES`, `BATCHES`, `INACTIVE` | Override the statistics in `model.py` (10000 / 15 / 3). `None` keeps its values. Depletion normally wants more, e.g. 20000 / 60 / 20. |

### 2.6 Output settings

| Setting | Meaning |
|---|---|
| `ALL_UNITS` | The full list of supported units. Don't edit it. |
| `OUTPUT_UNITS` | The units actually written. Trim it to get smaller files. |
| `FOCUS_NUCLIDES` | Isotopes pulled into `focus_isotopes.csv` and printed to the console. |
| `WIDE_TABLE_POINTS` | `"report"` (default) or `"all"`: which time points become columns in `by_unit/*.csv`. |
| `DROP_ZERO_NUCLIDES` | Drops nuclides that are zero at every time point. |
| `WRITE_EXCEL` | Also writes `inventory.xlsx`. |
| `PRINT_UNIT` | Unit used for the console table of focus isotopes. |

---

## 3. Constants and helpers

- `AVOGADRO`, `EV_TO_J`, `CI_TO_BQ` are the usual physical constants.
- `HM_MIN_Z = 90`: **heavy metal** means Th and above. This defines "tHM" in g/tHM and burnup.
- `ACTINIDE_MIN_Z = 89`: nuclides with Z ≥ 89 are labelled `actinide`.
- `ALL_VIEW = "ALL_FUEL"`: the label for all depletable fuel materials combined.
- `safe_name()` turns a unit into a file name (`atom/b-cm` → `atom_per_b-cm`, `wt%` → `wtpct`).
- `nuclide_info()` returns Z, A, metastable state and element symbol from a name such as `Am242_m1`.
- `point_label()` makes column labels like `t=30d (ev1)`.

---

## 4. Turning the schedule into depletion steps — `build_timeline()`

1. Each event is checked (positive days, valid power) and given a start and end time.
2. Each event is split into equal steps using `steps` or `step_days`.
3. The extra report days from `REPORT_EVENT_DAYS` and `REPORT_CUM_DAYS` are added as extra boundaries. All boundaries are merged, sorted and de-duplicated (rounded to 9 decimals).
4. Each interval takes its power from the event containing its midpoint.

It returns the events, the list of intervals (`t0`, `t1`, `dt`, `power_MWt`, `event`, `label`) and the sorted list of report times.

Example: an event of 30 d with `steps=6` plus a report point at day 12 gives boundaries at 0, 5, 10, **12**, 15, 20, 25, 30.

---

## 5. Running the depletion — `run_scenario()`

Step by step:

1. **Run folder.** Creates `OUTPUT_DIR/<scenario>/` and changes into it. OpenMC's XML files and the results file go there, so your working folder stays clean.
2. **Timeline.** Calls `build_timeline()` and prints the events.
3. **Load the model.** `load_model_module()` imports `model.py` as a module after `openmc.reset_auto_ids()`. `model.py` is not modified. Note that `model.py` exports its XML files when imported. That is harmless here and lands in the run folder.
4. **Make the fuel depletable.** `depletable_fuels()` computes volumes from the numbers in `model.py`:
   - pins per material = (assemblies per side)² × pins per assembly
   - UO₂ pins = 204 − 12 Gd pins = 192 per assembly (all 204 if the Gd toggle is off)
   - pellet volume = π (FUEL_OD_CM/2)² × ACTIVE_LENGTH_CM, about 73.1 cm³ per pin

   That gives roughly 2.25×10⁵ cm³ of UO₂ and 1.40×10⁴ cm³ of UO₂+Gd₂O₃. Each material gets `depletable = True` and `volume = …`. OpenMC needs both to compute atom counts.
5. **Statistics overrides.** Applies `PARTICLES`, `BATCHES` and `INACTIVE` if set.
6. **Model object.** Builds `openmc.Model` from the geometry, materials and settings of `model.py`. The tallies are kept only if `KEEP_MODEL_TALLIES` is true.
7. **Operator.** `dep.CoupledOperator(model, chain_file=…, fission_yield_mode=…)` couples OpenMC transport to the depletion chain.
8. **Integrator.** The chosen integrator receives the list of step lengths, the list of powers in **watts**, and `timestep_units="d"`. Because each step has its own power, a whole schedule runs in one call.
9. **`integrate()`** performs the run and writes `depletion_results.h5`.
10. **Run record.** Writes `run_meta.json` with the events, intervals, report times, chain path and material IDs, names and volumes. This is what lets `--post-only` work later without re-running anything.

Cost: every step with power > 0 needs transport solves (two per step for `cecm`), and a final solve at the end. Zero-power steps need none.

---

## 6. Post-processing — `postprocess()`

This reads `depletion_results.h5` and `run_meta.json` and builds all the tables.

1. **Times and keff.** `Results.get_keff()` gives the time of each saved state (in days) and keff ± σ. Decay-only steps have no transport, so their keff is recorded as 0 and written as `NaN`.
2. **Nuclide list.** All nuclides present in the results, sorted by Z then A.
3. **Atoms.** `Results.get_atoms()` gives the number of atoms of every nuclide in every depletable material at every time point.
4. **Views.** Two kinds of "material view" are built:
   - `ALL_FUEL`: atoms summed over all fuel materials, with the total volume.
   - Each fuel material alone, by name.
5. **Time-point table.** For each saved state:
   - `event` is the event just completed (0 = initial state).
   - `day_in_event` is days since that event started.
   - `power_MWt` is the power during the interval that ended at this time (NaN for the initial state).
   - `burnup_MWd_per_kgHM` is cumulative MWd divided by the initial heavy-metal mass (all fuel).
   - `is_report_point` marks the initial state, event ends and your extra points.
6. **Chain data.** `load_chain_info()` reads the chain file for half-lives, decay energies and the set of nuclides that appear as fission-yield products.
7. **Tables** are built by `build_tables()` (section 7) and written to disk.
8. **Console report.** Prints the summary at report points and the focus isotopes for all fuel in `PRINT_UNIT`.

---

## 7. Unit conversions — `unit_arrays()` and `build_tables()`

Everything is computed from the number of atoms N of a nuclide (A = atomic mass in g/mol, V = volume of the material view, λ = decay constant).

| Unit | Formula |
|---|---|
| `atoms` | N |
| `mol` | N / N_A |
| `g` | mol × A |
| `kg` | g / 1000 |
| `g/tHM` | g / (initial heavy-metal tonnes of that view) |
| `atom/cm3` | N / V |
| `atom/b-cm` | N / V × 10⁻²⁴ |
| `mol/cm3` | mol / V |
| `g/cm3` | g / V |
| `at%` | 100 × N / (N summed over all nuclides of that view) |
| `wt%` | 100 × g / (g summed over all nuclides of that view) |
| `Bq` | λ N |
| `Ci` | Bq / 3.7×10¹⁰ |
| `Bq/cm3` | Bq / V |
| `Ci/tHM` | Ci / (initial tHM) |
| `W` | λ N × (decay energy per decay, eV) × 1.602×10⁻¹⁹ |
| `W/tHM` | W / (initial tHM) |

Points to know:

- **Initial heavy metal** is taken from the t = 0 inventory of nuclides with Z ≥ 90, separately for each view.
- **Nuclides missing from the chain**, or with no half-life there, are treated as stable (zero activity and zero decay heat).
- **Decay heat** is only the heat from radioactive decay, not the fission power.
- **Atomic masses** come from `openmc.data.atomic_mass()`, falling back to the mass number.

### Nuclide groups

Each nuclide gets a `group`:

- `actinide`: Z ≥ 89.
- `fission_product`: a fission-yield product in your chain **and** not present in the fresh fuel. The second condition keeps the initial Gd isotopes from being counted as fission products.
- `other`: everything else (oxygen, initial Gd, activation products).

### Tables built

- **Long table.** One row per (material view, time point, nuclide).
- **Wide tables.** One per unit, with nuclides as rows and time points as columns.
- **Summary.** All fuel combined.
- **Element totals.** Isotopes summed per element at report points.

---

## 8. Output files

Written to `OUTPUT_DIR/<scenario>/`:

| File | Contents |
|---|---|
| `summary.csv` | One row per time point: event, time, power, burnup, keff, `HM_kg`, `U235_kg`, `Pu_kg`, `FP_kg`, `FP_activity_Ci`, `total_activity_Ci`, `decay_heat_kW`. |
| `inventory_long.csv` | Every nuclide × every time point × every unit. |
| `focus_isotopes.csv` | Same columns as the long file, only for `FOCUS_NUCLIDES` at report points. |
| `element_totals.csv` | Isotopes summed per element, at report points, in all units. |
| `by_unit/<unit>.csv` | Wide table per unit. Static columns `material, nuclide, element, Z, A, group`, then one column per time point such as `t=30d (ev1)`. |
| `inventory.xlsx` | Summary, focus isotopes, element totals and one sheet per unit. |
| `depletion_results.h5` | Raw OpenMC results. |
| `run_meta.json` | Record of the schedule, volumes and chain used. |

Columns of `inventory_long.csv`:
`material, step, event, event_label, time_d, day_in_event, power_MWt, burnup_MWd_per_kgHM, is_report_point, nuclide, element, Z, A, group`, followed by one column per unit in `OUTPUT_UNITS`.

Reading the `material` column: `ALL_FUEL` is the combined fuel. The other values are the individual fuel materials (UO₂, and UO₂+Gd₂O₃ if enabled).

---

## 9. Command-line options

| Command | What it does |
|---|---|
| `python run_depletion.py` | Run all scenarios, then post-process. |
| `--scenarios base_case` | Run only the named scenario(s). |
| `--outdir my_results` | Override `OUTPUT_DIR`. |
| `--post-only` | Skip transport. Rebuild all tables from the existing `.h5` and `run_meta.json`. Use it after changing `OUTPUT_UNITS`, `FOCUS_NUCLIDES` and similar. |
| `--show EVENT DAY` | Print the inventory `DAY` days into burn event `EVENT` (0 = initial state). |
| `--nuclides Xe135 I135` | With `--show`: only these nuclides (default: all). |
| `--unit g` | With `--show`: the unit. It must be in `OUTPUT_UNITS`. |
| `--material ALL_FUEL` | With `--show`: which material view. |

Example: `python run_depletion.py --show 2 15 --nuclides Xe135 Sm149 Cs137 --unit atom/b-cm`

`--show` only finds points that were saved. For an arbitrary day, add it to `REPORT_EVENT_DAYS` and re-run. The error message lists the available points.

---

## 10. Worked example

With the default schedule you get 12 steps and report points at 0, 30, 60 and 90 d.

- Event 1: 32 MWt for 30 d, 6 steps of 5 d.
- Event 2: 16 MWt for 30 d, 3 steps of 10 d.
- Event 3: 0 MW for 30 d, 3 steps of 10 d, decay only.

Questions and where to look:

- "Xe-135 in grams at the end of the full-power event": `--show 1 30 --nuclides Xe135 --unit g`.
- "Cs-137 activity after the cooling period": `--show 3 30 --nuclides Cs137 --unit Ci`.
- "Total fission-product mass versus burnup": `summary.csv`, columns `burnup_MWd_per_kgHM` and `FP_kg`.
- "All Xe isotopes together": `element_totals.csv`, rows with `element == Xe`.

---

## 11. Limitations and good practice

- **One region per material.** Each fuel material is depleted as one homogeneous region, so you get the core-average inventory, not pin-by-pin or assembly-by-assembly values.
- **Power normalisation.** The power you set is the total thermal power of the whole core, normalised with OpenMC's default fission-Q method.
- **Rods and boron.** The RCCA toggle in `model.py` does not change the fuel volumes. The model has 0 ppm soluble boron, and power is imposed, so keff in `summary.csv` is whatever the model gives. It is not a controlled critical state.
- **keff noise.** With few particles the keff values are noisy. Increase `PARTICLES` and `BATCHES` for smoother depletion.
- **Chain versus cross sections.** The chain is ENDF/B-VII.1-based. Fission yields and decay data come from the chain, while reaction rates come from your cross-section library.
- **Step size.** Fine steps early in a full-power event matter for Xe-135 and Sm-149 transients.
- **Check the console.** OpenMC prints warnings about nuclides in the chain with no cross-section data. Read them on the first run.

---

## 12. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `No chain file` | Set `CHAIN_FILE` or `openmc.config['chain_file']`. |
| `File not found` | Check the paths. They are relative to where you launched the script. |
| OpenMC cannot find cross sections | Set `OPENMC_CROSS_SECTIONS` or `CROSS_SECTIONS`. |
| Error about a depletable material with no volume | Make sure `model.py` still defines `fuel`, `gd_fuel`, `N_ASSEM_SIDE`, `PINS_PER_ASSEM`, `GD_PINS_PER_ASSEM`, `FUEL_OD_CM` and `ACTIVE_LENGTH_CM`. The script reads these names. |
| `Unknown scenario(s)` | The name given to `--scenarios` is not a key of `SCENARIOS`. |
| `No stored point at event E, day D` | That time is not a step boundary. Add it to `REPORT_EVENT_DAYS` and re-run. |
| `inventory.xlsx` skipped | Install `openpyxl`, or set `WRITE_EXCEL = False`. |
| Focus nuclide "not in results" | It is not in your chain or is always zero. Check the chain content. |
| Run is slow | Reduce `PARTICLES` or `BATCHES`, use fewer steps, or use `INTEGRATOR = "predictor"` (one solve per step instead of two). |
