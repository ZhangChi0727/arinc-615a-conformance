# CL-TAV-UR: Pricing Resolved Diagnostic Tests Under Timing Ambiguity and Costly Session Recovery

[![Reproducibility DOI](https://img.shields.io/badge/Zenodo%20Reserved%20DOI-10.5281%2Fzenodo.24769182-blue)](https://doi.org/10.5281/zenodo.24769182)
[![Python](https://img.shields.io/badge/Python-3.10%2B%20(pure%20stdlib)-green)](https://www.python.org/)
[![Release](https://img.shields.io/badge/Release-v1.0--ress--submission-orange)](https://github.com/ZhangChi0727/arinc-615a-conformance/releases/tag/v1.0-ress-submission)

Official code, frozen SHA-256 experimental ledgers, IEC 60812 functional FMECA catalog, vector figures, and LaTeX manuscript source for:

> **Pricing resolved diagnostic tests under timing ambiguity and costly session recovery: An ARINC 615A-inspired data-loading study**  
> Chi Zhang\*, Zeyu Ma, Xinsheng Gao (*Shanghai Civil Avionics System Co., Ltd., Shanghai 200241, China*)  
> Submitted to *Reliability Engineering & System Safety* (RESS)

---

## Overview & Architecture

In stateful networked avionics protocols (modeled here after **ARINC 615A-3** Ethernet data loading over UDP/TFTP), a diagnostic probe that splits surviving fault hypotheses evenly can still inflate diagnostic time if network jitter leaves its round-trip timing verdict `INCONCLUSIVE`, or if an upload timeout / target abort triggers `ERROR -> UNKNOWN` session loss requiring an abort reset, cooldown, and re-entry handshake.

**CL-TAV-UR** (*Closed-Loop Timing-Aware Verification with Uncertainty- and Recovery-aware Rollout*) decouples observation gating from session control and prices the expected cost of obtaining a **decisive diagnostic answer** under a repeat-until-resolve (`A-RUR`) model:

```mermaid
flowchart LR
    Planner["cltav/rollout.py<br/>CL-TAV-UR · B-RIG · DP"] <-->|"127.0.0.1 UDP<br/>(zero cross-imports)"| Proxy["src/a615a_sim/<br/>Channel Proxy / WSL2 netem"]
    Proxy <-->|"UDP frames"| Target["src/a615a_sim/arinc615a/<br/>24-Fault + Nominal IUT"]
    Proxy -.->|"Wire tap (post-stop)"| Oracle["Offline Evaluator<br/>Retention · Correct Singleton · CVaR95"]
    Ledgers["artifacts/evidence/cltav_stage3/<br/>6 SHA-256 Sealed Ledgers"] --> Figs["scripts/plot_ress_figures.py<br/>7 Vector Figures + 625 Macros"]
```

---

## Key Empirical Findings (Verified by `check_ress_package.py`)

| Evaluation Track | Scope & Sample Size | `B-RIG` | `CL-TAV-UR` | Key Takeaway |
| :--- | :--- | :---: | :---: | :--- |
| **Exp-R6: Randomized UDP Loopback** | 16 held-out faults × 5 blocks (`80` runs/arm) | `1657.82 ms` (`63/80` isolated) | **`816.65 ms`** (**`80/80`** isolated) | `>= 50.74%` wall-clock reduction (Holm `p = 0.0180`); `0` cap truncations vs. `16/80` |
| **WSL2 `tc netem` Cross-Check** | 5 held-out faults × 3 reps (`15` runs/arm) | `322.49 ms` (`15/15` isolated) | `320.81 ms` (`15/15` isolated) | No detectable difference (`0.52%`, sign-test `p = 1.000`) when aborts are rare |
| **Track 2: Pooled Virtual Suite** | 16 held-out faults × 3 profiles (`1,920` ep/arm) | `927.14 ms` (`CVaR95 3236.27`) | **`581.04 ms`** (**`CVaR95 1918.02`**) | **`-37.33%`** mean, **`-40.73%`** `CVaR95`; `16/1920` (`0.83%`) wrong stops (all on `HEAVY`) |
| **Exp-R7: Ambiguity-Only (`c_t/s`)** | Pooled (`1,920` ep) vs. `U=18 ms` matched (`640` ep) | — | `581.04` vs. `430.20 ms` | `CL-TAV-UR` beats `c_t/s` (`800.52 ms`) under pooled cal.; `c_t/s` (`420.57 ms`) edges `UR` under `U`-matched cal. |
| **Exp-R2: Margin Sweep (`κ_U ∈ [0.5, 3.5]`)** | `P_HELD_HEAVY` delay spikes (`480` ep/point) | collapses at `κ_U >= 1.50` | **`0/480` loss** (`κ_U ∈ [1.0, 3.0]`) | Margin-matched calibration avoids tight probes up to `180`-step truncation at `κ_U = 3.50` |

---

## Repository Structure

```text
├── cltav/                          Pure-stdlib CL-TAV-UR planner, belief-state rollout, and isolated UDP adapter
├── src/a615a_sim/                  Pure-stdlib ARINC 615A-3 target (H00 + 24 faults), UDP impairment proxy, oracle
├── artifacts/
│   ├── evidence/cltav_stage3/      6 SHA-256-sealed JSON ledgers (calibration, Track 1/2, netem, R1–R6, Exp-R7)
│   └── publications/cltav/         7 publication-grade vector figures (.drawio, .pdf, .svg)
├── configs/research/               IEC 60812 functional FMECA catalog + figure SHA-256 manifest
├── scripts/                        Experiment runners, Exp-R7 ablation, figure generator, strict integrity checker
├── tests/unit/                     Offline unit & regression tests (pure stdlib + pytest)
├── paper/ress/                     RESS LaTeX manuscript (main.tex, 625 auto-verified macros, BibTeX, PDF figures)
└── output/ress/Highlights.txt      5 manuscript highlights (<= 80 chars each)
```

---

## Quick Reproduction & Verification

Run all checks from the repository root (Python 3.10+, pure standard library for core verification; `matplotlib` required only to redraw Figs. 4–7; `pytest` for unit tests):

```bash
# 1. Verify all 6 SHA-256 frozen ledgers, 625 LaTeX macros, FMECA catalog, and 7 PDF figures
python scripts/check_ress_package.py

# 2. Report fixed-rule prose word count (RESS-prose-v1)
python scripts/check_ress_package.py --word-count

# 3. Run offline unit & regression tests
python -m pytest tests/unit/ -q

# 4. (Optional) Regenerate quantitative vector figures (Figs. 4-7) from frozen ledgers
python scripts/plot_ress_figures.py
```

To compile the manuscript PDF from `paper/ress/`:

```bash
cd paper/ress
pdflatex main.tex && bibtex main && pdflatex main.tex && pdflatex main.tex
```

---

## Citation & Data Availability

- **Reserved Zenodo DOI:** [`10.5281/zenodo.24769182`](https://doi.org/10.5281/zenodo.24769182) *(to be publicly activated upon publication)*
- **Release Tag:** `v1.0-ress-submission`
- **Corresponding Author:** Chi Zhang (`ChiZhang0727@gmail.com`)
