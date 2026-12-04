"""Generate publication-grade vector figures (PDF + SVG) for the RESS manuscript.

Reproducibility & print-legibility invariants:
1. Verifies ``sha256_body`` digests of all five Stage 3 JSON ledgers before plotting;
2. Uses a 6.15-inch canvas width with >= 9.0 pt Matplotlib fonts so scaling to
   ``elsarticle`` ``\\linewidth`` (5.42 in = 390 pt) guarantees >= 7.8 pt rendered
   vector text across all ticks, legends, and bar annotations;
3. Updates ``configs/research/quantitative_figure_manifest.json`` and synchronizes
   ``paper/ress/figures/``.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE_DIR = ROOT / "artifacts" / "evidence" / "cltav_stage3"
OUT_DIR = ROOT / "artifacts" / "publications" / "cltav"
PAPER_FIG_DIR = ROOT / "paper" / "ress" / "figures"
MANIFEST_PATH = ROOT / "configs" / "research" / "quantitative_figure_manifest.json"

DIAGRAMS = (
    ("FIG-CL-TAV-01_architecture", "Isolated UDP experiment architecture"),
    ("FIG-CL-TAV-02_state_machine", "Timing and recovery control flow"),
    ("FIG-CL-TAV-04_algorithm_sequence", "Controller selection and retry sequence"),
)

PALETTE: dict[str, str] = {
    "B-FIXED-EARLY": "#7F7F7F",
    "B-RANDOM": "#BCBD22",
    "B-IG": "#56B4E9",
    "B-RIG": "#0072B2",
    "CL-TAV-MINIMAX": "#E69F00",
    "CL-TAV-UR-FROZEN": "#8C564B",
    "CL-TAV-UR-IG": "#009E73",
    "CL-TAV-UR": "#D55E00",
    "CL-TAV-UR-SWITCH": "#CC79A7",
    "B-OPTIMAL": "#111111",
}

SHORT_LABELS: dict[str, str] = {
    "B-FIXED-EARLY": "Fixed-ES",
    "B-RANDOM": "Random",
    "B-IG": "B-IG",
    "B-RIG": "B-RIG",
    "CL-TAV-MINIMAX": "Minimax",
    "CL-TAV-UR-FROZEN": "UR-Frozen",
    "CL-TAV-UR-IG": "UR-IG",
    "CL-TAV-UR": "CL-TAV-UR",
    "CL-TAV-UR-SWITCH": "UR-Switch",
    "B-OPTIMAL": "B-Optimal",
}


def setup_publication_style() -> None:
    """Configure fonts sized for 5.42-inch elsarticle print column width (>= 7.8 pt printed)."""
    plt.rcParams.update({
        "font.family": "serif",
        "font.serif": ["Times New Roman", "DejaVu Serif", "Liberation Serif"],
        "mathtext.fontset": "stix",
        "font.size": 9.6,
        "axes.titlesize": 10.2,
        "axes.titleweight": "bold",
        "axes.labelsize": 9.6,
        "xtick.labelsize": 9.0,
        "ytick.labelsize": 9.0,
        "legend.fontsize": 9.0,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "grid.linestyle": "--",
        "grid.alpha": 0.35,
        "grid.linewidth": 0.6,
        "savefig.dpi": 600,
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "svg.fonttype": "path",
        "svg.hashsalt": "cltav-ress-rev3",
    })


def load_and_verify_json(path: Path) -> tuple[dict[str, Any], str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    stored = raw.get("sha256_body", "")
    if not stored:
        raise ValueError(f"Missing sha256_body in {path}")
    body = {k: v for k, v in raw.items() if k != "sha256_body"}
    computed = hashlib.sha256(json.dumps(body, indent=2, sort_keys=True).encode("utf-8")).hexdigest()
    if computed != stored:
        raise ValueError(f"SHA-256 mismatch in {path.name}: {computed} != {stored}")
    return raw, stored


def save_dual_vector(fig: plt.Figure, stem: str) -> dict[str, str]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    PAPER_FIG_DIR.mkdir(parents=True, exist_ok=True)
    pdf_path = OUT_DIR / f"{stem}.pdf"
    svg_path = OUT_DIR / f"{stem}.svg"
    fig.savefig(
        pdf_path, format="pdf", bbox_inches="tight", pad_inches=0.04,
        metadata={"CreationDate": None, "ModDate": None},
    )
    fig.savefig(
        svg_path, format="svg", bbox_inches="tight", pad_inches=0.04,
        metadata={"Date": None},
    )
    plt.close(fig)
    shutil.copy2(pdf_path, PAPER_FIG_DIR / f"{stem}.pdf")
    return {
        "pdf": str(pdf_path.relative_to(ROOT)).replace("\\", "/"),
        "svg": str(svg_path.relative_to(ROOT)).replace("\\", "/"),
    }


def plot_fig3_track1_physical_grounding(
    t1: dict[str, Any], netem: dict[str, Any], ress: dict[str, Any]
) -> dict[str, str]:
    """Fig. 4: 3-panel loopback comparison (Exp-R6 Rand. Proxy n=80, Kernel netem n=15, Recoveries)."""
    arms = ["B-FIXED-EARLY", "B-RIG", "CL-TAV-UR"]
    labels = ["Fixed-ES", "B-RIG", "CL-TAV\n-UR"]
    r6 = ress["exp_r6_randomized_loopback"]["summary"]
    t1_aud = ress["track1_full_denominator_audit"]["kernel_netem"]

    fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(6.15, 2.85), dpi=300)
    x = np.arange(len(arms))

    # (a) Exp-R6 Randomized-block 3-process UDP Proxy (16 unseen faults x 5 blocks = 80 runs/arm)
    r6_means = [r6[a]["mean_wall_clock_ms"] for a in arms]
    r6_meds = [r6[a]["median_wall_clock_ms"] for a in arms]
    r6_isos = [r6[a]["isolated_count"] for a in arms]
    r6_n = r6["CL-TAV-UR"]["n_episodes"]
    r6_elo = [max(0.0, r6[a]["mean_wall_clock_ms"] - r6[a]["fault_cluster_ci95_ms"][0]) for a in arms]
    r6_ehi = [max(0.0, r6[a]["fault_cluster_ci95_ms"][1] - r6[a]["mean_wall_clock_ms"]) for a in arms]

    b1 = ax1.bar(
        x, r6_means, width=0.58, yerr=[r6_elo, r6_ehi], capsize=3.0, error_kw={"lw": 0.9},
        color=[PALETTE[a] for a in arms], edgecolor="black", linewidth=0.6, alpha=0.92,
    )
    ax1.scatter(x, r6_meds, color="white", edgecolor="black", s=30, zorder=5, marker="D", label="Median")
    for b, m_v, hi_e, iso_c in zip(b1, r6_means, r6_ehi, r6_isos):
        ax1.text(
            b.get_x() + b.get_width() / 2.0, m_v + hi_e + 55.0,
            f"{m_v:.0f}\n({iso_c}/{r6_n})",
            ha="center", va="bottom", fontsize=9.0,
        )
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels)
    ax1.set_ylabel("Wall-Clock (ms)")
    ax1.set_ylim(0, 3350)
    ax1.set_title("(a) Rand. Proxy (n=80)")
    ax1.legend(loc="upper right", frameon=True, framealpha=0.92, handletextpad=0.3)

    # (b) Linux kernel tc netem loopback cross-check (5 faults x 3 reps = 15 runs/arm)
    k_means = [t1_aud[a]["mean_wall_clock_ms"] for a in arms]
    k_meds = [t1_aud[a]["median_wall_clock_ms"] for a in arms]
    k_isos = [t1_aud[a]["isolated_count"] for a in arms]
    k_n = t1_aud["CL-TAV-UR"]["n_episodes"]
    k_elo = [max(0.0, t1_aud[a]["mean_wall_clock_ms"] - t1_aud[a]["fault_cluster_ci95_ms"][0]) for a in arms]
    k_ehi = [max(0.0, t1_aud[a]["fault_cluster_ci95_ms"][1] - t1_aud[a]["mean_wall_clock_ms"]) for a in arms]

    b2 = ax2.bar(
        x, k_means, width=0.58, yerr=[k_elo, k_ehi], capsize=3.0, error_kw={"lw": 0.9},
        color=[PALETTE[a] for a in arms], edgecolor="black", linewidth=0.6, alpha=0.92,
    )
    ax2.scatter(x, k_meds, color="white", edgecolor="black", s=30, zorder=5, marker="D", label="Median")
    for b, m_v, hi_e, iso_c in zip(b2, k_means, k_ehi, k_isos):
        ax2.text(
            b.get_x() + b.get_width() / 2.0, m_v + hi_e + 18.0,
            f"{m_v:.0f}\n({iso_c}/{k_n})",
            ha="center", va="bottom", fontsize=9.0,
        )
    ax2.set_xticks(x)
    ax2.set_xticklabels(labels)
    ax2.set_ylim(0, 820)
    ax2.set_title("(b) Kernel netem (n=15)")

    # (c) Mean recovery calls per run across both physical backends
    w = 0.36
    rec_r6 = [r6[a]["mean_recovers"] for a in arms]
    rec_k = [t1_aud[a]["mean_recovers"] for a in arms]
    g1 = ax3.bar(
        x - w / 2, rec_r6, width=w, color="#0072B2", edgecolor="black",
        linewidth=0.6, label="Proxy (n=80)",
    )
    g2 = ax3.bar(
        x + w / 2, rec_k, width=w, color="#009E73", edgecolor="black",
        linewidth=0.6, label="netem (n=15)",
    )
    for grp in (g1, g2):
        for b in grp:
            h = b.get_height()
            ax3.text(
                b.get_x() + b.get_width() / 2.0, h + 0.08,
                f"{h:.2f}", ha="center", va="bottom", fontsize=9.0,
            )
    ax3.set_xticks(x)
    ax3.set_xticklabels(labels)
    ax3.set_ylabel("Recoveries / Run")
    ax3.set_ylim(0, 4.85)
    ax3.set_title("(c) Recovery Calls")
    ax3.legend(loc="upper right", frameon=True, framealpha=0.92, handlelength=1.1, handletextpad=0.3)

    fig.tight_layout(w_pad=0.9)
    return save_dual_vector(fig, "FIG-RESS-03_track1_wallclock_netem")


def plot_fig4_heldout_tail_and_optimality(
    t2: dict[str, Any], ress: dict[str, Any]
) -> dict[str, str]:
    """Fig. 5: Held-Out mean + fault-cluster 95% CI + CVaR95 & 8-subset DP comparison."""
    fig, (ax1, ax2) = plt.subplots(
        1, 2, figsize=(6.15, 3.05), dpi=300, gridspec_kw={"width_ratios": [1.34, 1.0]}
    )

    profiles = ["P_HELD_JITTER", "P_HELD_BURST", "P_HELD_HEAVY", "POOLED"]
    prof_labels = ["Jitter", "Burst", "Heavy", "Pooled"]
    arms_a = ["B-FIXED-EARLY", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG", "CL-TAV-UR"]
    arm_legend_a = {
        "B-FIXED-EARLY": "Fixed-ES",
        "B-RIG": "B-RIG (=B-IG)",
        "CL-TAV-MINIMAX": "Minimax",
        "CL-TAV-UR-IG": "UR-IG",
        "CL-TAV-UR": "CL-TAV-UR",
    }
    width = 0.155
    x = np.arange(len(profiles))

    r1_prof = ress["exp_r1_tail_risk"]["per_profile"]
    r1_pool = ress["exp_r1_tail_risk"]["pooled_held_out"]

    for idx, arm in enumerate(arms_a):
        means, err_lo, err_hi, cvars = [], [], [], []
        for p in profiles:
            rec = r1_pool[arm] if p == "POOLED" else r1_prof[p][arm]
            m = rec["mean_ms"]
            lo, hi = rec["fault_cluster_ci95_ms"]
            means.append(m)
            err_lo.append(max(0.0, m - lo))
            err_hi.append(max(0.0, hi - m))
            cvars.append(rec["cvar95_ms"])

        offset = (idx - (len(arms_a) - 1) / 2.0) * width
        ax1.bar(
            x + offset, means, width=width * 0.92,
            yerr=[err_lo, err_hi], capsize=1.6, error_kw={"lw": 0.7},
            color=PALETTE[arm], edgecolor="black", linewidth=0.45,
            label=arm_legend_a[arm],
        )
        ax1.scatter(
            x + offset, cvars, color=PALETTE[arm], edgecolor="black",
            s=24, marker="^", zorder=5,
            label="CVaR$_{0.95}$" if idx == 4 else None,
        )

    ax1.set_xticks(x)
    ax1.set_xticklabels(prof_labels)
    ax1.set_ylabel("Mean & CVaR$_{0.95}$ (ms)")
    ax1.set_ylim(0, 6400)
    ax1.set_title("(a) 16-Fault Held-Out Cost")
    ax1.legend(loc="upper right", ncol=2, frameon=True, framealpha=0.94, columnspacing=0.6, handlelength=1.1)

    dp_data = ress["exp_r1_tail_risk"]["exact_dp_8_subset"]
    dp_arms = ["CL-TAV-MINIMAX", "B-FIXED-EARLY", "B-RIG", "CL-TAV-UR-IG", "CL-TAV-UR", "B-OPTIMAL"]
    dp_means = [dp_data["metrics"][a]["mean_ms"] for a in dp_arms]
    dp_anal = [dp_data["metrics"][a]["analytical_model_ms"] for a in dp_arms]
    y = np.arange(len(dp_arms))

    bars2 = ax2.barh(
        y, dp_means, height=0.56,
        color=[PALETTE[a] for a in dp_arms], edgecolor="black", linewidth=0.55,
    )
    sc_mod = ax2.scatter(
        dp_anal, y, color="white", edgecolor="black", marker="o", s=28, zorder=5,
        label="Dev Model",
    )
    ln_dp = ax2.axvline(
        dp_data["calibrated_bellman_lb_ms"], color="#111111", linestyle=":", linewidth=1.2,
        label=f"DP ({dp_data['calibrated_bellman_lb_ms']:.1f})",
    )
    for b, m_val in zip(bars2, dp_means):
        ax2.text(
            m_val + 28.0, b.get_y() + b.get_height() / 2.0,
            f"{m_val:.0f}", va="center", ha="left", fontsize=9.0,
        )

    ax2.set_yticks(y)
    ax2.set_yticklabels([SHORT_LABELS[a] for a in dp_arms])
    ax2.invert_yaxis()
    ax2.set_ylim(len(dp_arms) + 0.5, -0.5)
    ax2.set_xlabel("Mean Cost (ms)")
    ax2.set_xlim(0, 1720)
    ax2.set_title("(b) 8-Subset vs. Exact DP")
    exec_patch = Patch(facecolor="#D9D9D9", edgecolor="black", linewidth=0.6, label="Executed")
    ax2.legend(handles=[exec_patch, sc_mod, ln_dp], loc="lower right", frameon=True, framealpha=0.92, handlelength=1.2)

    fig.tight_layout(w_pad=1.0)
    return save_dual_vector(fig, "FIG-RESS-04_heldout_tail_optimality")


def plot_fig5_pareto_uncertainty_window(ress: dict[str, Any]) -> dict[str, str]:
    """Fig. 6: True linear kappa_U sweep showing loss rate, correct singleton rate, and mean cost."""
    frontier = ress["exp_r2_pareto_frontier"]["frontier"]
    kappas = [float(row["kappa_u"]) for row in frontier]
    arms = ["B-FIXED-EARLY", "B-RIG", "CL-TAV-UR-FROZEN", "CL-TAV-UR-IG", "CL-TAV-UR"]
    markers = {
        "B-FIXED-EARLY": "s",
        "B-RIG": "o",
        "CL-TAV-UR-FROZEN": "^",
        "CL-TAV-UR-IG": "d",
        "CL-TAV-UR": "*",
    }

    fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(6.15, 2.95), dpi=300)
    xticks = [0.5, 1.5, 2.5, 3.5]

    for arm in arms:
        mis_pct = [row["arms"][arm]["misdiagnosis_rate"] * 100.0 for row in frontier]
        iso_pct = [row["arms"][arm]["isolation_rate"] * 100.0 for row in frontier]
        mean_s = [row["arms"][arm]["mean_ms"] / 1000.0 for row in frontier]
        lw = 1.9 if arm == "CL-TAV-UR" else 1.2
        ms = 7.2 if arm == "CL-TAV-UR" else 4.4
        ls = "-" if arm in ("CL-TAV-UR", "B-RIG") else "--"

        ax1.plot(kappas, mis_pct, marker=markers[arm], markersize=ms, lw=lw, ls=ls, color=PALETTE[arm], label=SHORT_LABELS[arm])
        ax2.plot(kappas, iso_pct, marker=markers[arm], markersize=ms, lw=lw, ls=ls, color=PALETTE[arm])
        ax3.plot(kappas, mean_s, marker=markers[arm], markersize=ms, lw=lw, ls=ls, color=PALETTE[arm])

    ax1.set_xlim(0.35, 3.65)
    ax1.set_xticks(xticks)
    ax1.set_ylim(-0.4, 8.8)
    ax1.set_xlabel("Margin $\\kappa_U$")
    ax1.set_ylabel("Fault Loss (%)")
    ax1.set_title("(a) Candidate Loss")

    ax2.set_xlim(0.35, 3.65)
    ax2.set_xticks(xticks)
    ax2.set_ylim(-4.0, 106.0)
    ax2.set_xlabel("Margin $\\kappa_U$")
    ax2.set_ylabel("Correct Singleton (%)")
    ax2.set_title("(b) Correct Singleton")

    ax3.set_xlim(0.35, 3.65)
    ax3.set_xticks(xticks)
    ax3.set_ylim(0, 11.4)
    ax3.set_xlabel("Margin $\\kappa_U$")
    ax3.set_ylabel("Mean Cost ($10^3$ ms)")
    ax3.set_title("(c) Mean Cost (Cap=180)")

    handles, leg_labels = ax1.get_legend_handles_labels()
    fig.legend(
        handles, leg_labels, loc="upper center", bbox_to_anchor=(0.5, 1.02),
        ncol=5, frameon=True, framealpha=0.95, columnspacing=0.75, handlelength=1.4, handletextpad=0.35,
    )
    fig.tight_layout(rect=(0.0, 0.0, 1.0, 0.88), w_pad=0.85)
    return save_dual_vector(fig, "FIG-RESS-05_pareto_uncertainty_window")


def plot_fig6_priors_and_sensitivity(
    t2: dict[str, Any], ress: dict[str, Any]
) -> dict[str, str]:
    """Fig. 7: 2x2 synthesis — Full-25 Priors, Re-entry/Noise, Disruption Rate, and Mid-Session Divergence."""
    fig, ((ax1, ax2), (ax3, ax4)) = plt.subplots(2, 2, figsize=(6.15, 5.15), dpi=300)

    # (a) Full 25-hypothesis UNMASKED prior regimes (n = 800 each) with cluster 95% CIs
    reg_keys = ["uniform_25_unmasked", "high_normal_25_unmasked", "skewed_25_matched", "skewed_25_misspecified"]
    reg_labels = ["Uniform\n(25 hyp)", "High-Norm\n($p_0$=0.6)", "Skewed\n(Match)", "Skewed\n(Missp.)"]
    regimes = ress["exp_r3_heterogeneous_priors"]["regimes"]
    arms_p = ["B-FIXED-EARLY", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG", "CL-TAV-UR"]
    w = 0.155
    x = np.arange(len(reg_keys))

    for idx, arm in enumerate(arms_p):
        vals, elo, ehi = [], [], []
        for rk in reg_keys:
            rec = regimes[rk]["metrics"][arm]
            m = rec["mean_ms"]
            lo, hi = rec["ci95_ms"]
            vals.append(m)
            elo.append(max(0.0, m - lo))
            ehi.append(max(0.0, hi - m))
        offset = (idx - (len(arms_p) - 1) / 2.0) * w
        ax1.bar(
            x + offset, vals, width=w * 0.92, yerr=[elo, ehi], capsize=1.5, error_kw={"lw": 0.65},
            color=PALETTE[arm], edgecolor="black", linewidth=0.45, label=SHORT_LABELS[arm],
        )
    ax1.set_xticks(x)
    ax1.set_xticklabels(reg_labels)
    ax1.set_ylabel("Mean Cost (ms)")
    ax1.set_ylim(0, 3700)
    ax1.set_title("(a) 25-Hyp. Priors ($n$=800)")
    ax1.legend(loc="upper left", ncol=2, frameon=True, framealpha=0.94, columnspacing=0.6, handlelength=1.1)

    # (b) Cooldown multiplier kappa_rec & re-entry ratio bar{r}_{uk} / bar{c}_t + +/-30% noise
    rec_rows = ress["exp_r4_sensitivity"]["recovery_cost_sensitivity"]
    k_recs = [float(r["kappa_rec"]) for r in rec_rows]
    reentry_ratios = [float(r["reentry_to_cbar_ratio"]) for r in rec_rows]
    for arm in ("B-FIXED-EARLY", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG", "CL-TAV-UR"):
        yv = [r["arms"][arm]["mean_ms"] for r in rec_rows]
        ax2.plot(
            k_recs, yv,
            marker="*" if arm == "CL-TAV-UR" else "o",
            markersize=7.0 if arm == "CL-TAV-UR" else 4.2,
            lw=1.8 if arm == "CL-TAV-UR" else 1.2,
            ls="-" if arm in ("CL-TAV-UR", "B-RIG") else "--",
            color=PALETTE[arm], label=SHORT_LABELS[arm],
        )
    mis = ress["exp_r4_sensitivity"]["calibration_mismatch_pm30"]
    ax2.errorbar(
        [1.0], [mis["perturbed_cltav_ur_mean_of_means_ms"]],
        yerr=[[mis["perturbed_cltav_ur_mean_of_means_ms"] - mis["perturbed_cltav_ur_best_ms"]],
              [mis["perturbed_cltav_ur_worst_ms"] - mis["perturbed_cltav_ur_mean_of_means_ms"]]],
        fmt="D", color="#111111", ecolor="#111111", elinewidth=1.2, capsize=3.5, markersize=4.5, zorder=6,
        label="±30% (10s)",
    )
    ax2.set_xticks(k_recs)
    ax2.set_xticklabels([f"{kr:.1f}\n({rr:.1f}×)" for kr, rr in zip(k_recs, reentry_ratios)])
    ax2.set_xlabel("$\\kappa_{\\mathrm{rec}}$ ($\\bar{r}_{uk}/\\bar{c}_t$)")
    ax2.set_ylabel("Mean Cost (ms)")
    ax2.set_ylim(380, 1920)
    ax2.set_title("(b) Re-Entry Ratio & Noise")
    ax2.legend(loc="upper left", ncol=2, frameon=True, framealpha=0.94, columnspacing=0.6, handlelength=1.2)

    # (c) Target session-disruption multiplier kappa_err sweep
    err_rows = ress["exp_r4_sensitivity"]["disruption_rate_sensitivity"]
    k_errs = [float(r["kappa_err"]) for r in err_rows]
    for arm in ("B-FIXED-EARLY", "B-RIG", "CL-TAV-UR-FROZEN", "CL-TAV-UR-IG", "CL-TAV-UR"):
        yv = [r["arms"][arm]["mean_ms"] for r in err_rows]
        ax3.plot(
            k_errs, yv,
            marker="*" if arm == "CL-TAV-UR" else "o",
            markersize=7.0 if arm == "CL-TAV-UR" else 4.2,
            lw=1.8 if arm == "CL-TAV-UR" else 1.2,
            ls="-" if arm in ("CL-TAV-UR", "B-RIG") else "--",
            color=PALETTE[arm], label=SHORT_LABELS[arm],
        )
    ax3.set_xticks(k_errs)
    ax3.set_xlabel("Abort Multiplier $\\kappa_{\\mathrm{err}}$")
    ax3.set_ylabel("Mean Cost (ms)")
    ax3.set_ylim(320, 1880)
    ax3.set_title("(c) Session-Abort Sweep")
    ax3.legend(loc="upper left", ncol=2, frameon=True, framealpha=0.94, columnspacing=0.6, handlelength=1.2)

    # (d) Initial-state & mid-session trigger divergence (Exp-R5) with 16-fault cluster 95% CIs
    r5 = ress["exp_r5_initial_state_divergence"]["regimes"]
    r5_keys = ["cold_idle_full", "mid_session_full", "passive_alarm_k8"]
    r5_labels = ["Cold IDLE\n(|$H_0$|=25)", "Mid-Sess.\n(INFO/UPL)", "Alarm Set\n(|$H_0$|=8)"]
    arms_d = ["B-IG", "B-RIG", "CL-TAV-UR-IG", "CL-TAV-UR", "CL-TAV-UR-SWITCH"]
    x4 = np.arange(len(r5_keys))
    for idx, arm in enumerate(arms_d):
        vals, elo, ehi = [], [], []
        for rk in r5_keys:
            rec = r5[rk][arm]
            m = rec["mean_ms"]
            lo, hi = rec["fault_cluster_ci95_ms"]
            vals.append(m)
            elo.append(max(0.0, m - lo))
            ehi.append(max(0.0, hi - m))
        offset = (idx - (len(arms_d) - 1) / 2.0) * w
        ax4.bar(
            x4 + offset, vals, width=w * 0.92, yerr=[elo, ehi], capsize=1.5, error_kw={"lw": 0.65},
            color=PALETTE[arm], edgecolor="black", linewidth=0.45, label=SHORT_LABELS[arm],
        )
    sw_mid = r5["mid_session_full"]["CL-TAV-UR-SWITCH"]["post_error_probe_switches"]
    ax4.annotate(
        f"{sw_mid} sw.\n(→IDLE)",
        xy=(1 + 2 * w, r5["mid_session_full"]["CL-TAV-UR-SWITCH"]["fault_cluster_ci95_ms"][1] + 25),
        xytext=(1.78, 980),
        arrowprops=dict(arrowstyle="->", color="#8E2D72", lw=0.95),
        fontsize=9.0, fontweight="bold", color="#7A1F5E", ha="center",
    )
    ax4.set_xticks(x4)
    ax4.set_xticklabels(r5_labels)
    ax4.set_ylabel("Mean Cost (ms)")
    ax4.set_ylim(0, 2380)
    ax4.set_title("(d) Initial-State Divergence")
    ax4.legend(loc="upper right", ncol=2, frameon=True, framealpha=0.94, columnspacing=0.6, handlelength=1.1)

    fig.tight_layout(h_pad=1.25, w_pad=1.0)
    return save_dual_vector(fig, "FIG-RESS-06_priors_sensitivity")


def main() -> int:
    setup_publication_style()

    cal, h_cal = load_and_verify_json(EVIDENCE_DIR / "dev_calibration.json")
    t1, h_t1 = load_and_verify_json(EVIDENCE_DIR / "track1_wallclock_results.json")
    t2, h_t2 = load_and_verify_json(EVIDENCE_DIR / "track2_heldout_results.json")
    ress, h_ress = load_and_verify_json(EVIDENCE_DIR / "ress_extension_results.json")
    netem, h_netem = load_and_verify_json(EVIDENCE_DIR / "track1_netem_crosscheck.json")
    _, h_abl = load_and_verify_json(EVIDENCE_DIR / "ress_component_ablation.json")

    assert t1["gain_vs_rig_pct"] == 57.72
    assert t2["pooled_held_out"]["cltav_ur_gain_pct"]["B-RIG"] == 37.33
    assert ress["exp_r1_tail_risk"]["cltav_ur_tail_gains_pct"]["B-RIG"]["cvar95_pct"] == 40.73
    assert netem["summary"]["CL-TAV-UR"]["retention_rate"] == 1.0

    f3 = plot_fig3_track1_physical_grounding(t1, netem, ress)
    f4 = plot_fig4_heldout_tail_and_optimality(t2, ress)
    f5 = plot_fig5_pareto_uncertainty_window(ress)
    f6 = plot_fig6_priors_and_sensitivity(t2, ress)

    manifest = {
        "schema_version": "1.3",
        "evidence_digest_definition": "sha256_body: SHA-256 of UTF-8 json.dumps(body_without_sha256_body, indent=2, sort_keys=True)",
        "generator": "scripts/plot_ress_figures.py",
        "generator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "matplotlib_version": matplotlib.__version__,
        "plot_randomness": "none; labels and aggregates use frozen observations",
        "target_venue": "Reliability Engineering & System Safety (RESS)",
        "evidence_digests": {
            "dev_calibration.json": h_cal,
            "track1_wallclock_results.json": h_t1,
            "track2_heldout_results.json": h_t2,
            "ress_extension_results.json": h_ress,
            "ress_component_ablation.json": h_abl,
            "track1_netem_crosscheck.json": h_netem,
        },
        "figures": [
            *[
                {
                    "figure_id": stem.split("_", 1)[0],
                    "title": title,
                    "generator": "draw.io Desktop CLI --crop --border 4",
                    "paths": {
                        ext: (OUT_DIR / f"{stem}.{ext}").relative_to(ROOT).as_posix()
                        for ext in ("drawio", "pdf", "svg")
                    },
                }
                for stem, title in DIAGRAMS
            ],
            {
                "figure_id": "FIG-RESS-03",
                "title": "Physical Loopback Wall-Clock, Correct Singleton Isolation, Cluster CIs, and Recovery Calls",
                "paths": f3,
                "source_artifacts": [
                    "track1_wallclock_results.json",
                    "track1_netem_crosscheck.json",
                    "ress_extension_results.json",
                ],
            },
            {
                "figure_id": "FIG-RESS-04",
                "title": "16-Fault Held-Out Cost/CVaR95 with Fault-Cluster CIs and 8-Hypothesis Exact Bellman Comparison",
                "paths": f4,
                "source_artifacts": ["track2_heldout_results.json", "ress_extension_results.json"],
            },
            {
                "figure_id": "FIG-RESS-05",
                "title": "Linear Uncertainty-Margin Sweep Showing Candidate Loss, Correct Singleton Rate, and Mean Cost",
                "paths": f5,
                "source_artifacts": ["ress_extension_results.json"],
            },
            {
                "figure_id": "FIG-RESS-06",
                "title": "Sensitivity to Unmasked 25-Hypothesis Priors, Re-Entry Cost & Noise, Session-Abort Rate, and Initial State",
                "paths": f6,
                "source_artifacts": ["track2_heldout_results.json", "ress_extension_results.json"],
            },
        ],
    }
    for figure_number, item in enumerate(manifest["figures"], start=1):
        item["manuscript_figure"] = figure_number
        item["status"] = "CANDIDATE"
        item["asset_sha256"] = {
            ext: hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
            for ext, rel in item["paths"].items()
        }
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_bytes((json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    print("[Stage 4.1] Generated 4 upgraded RESS vector figures (PDF + SVG) and updated manifest:")
    for item in manifest["figures"]:
        print(f"  {item['figure_id']}: {item['paths']['pdf']} | {item['paths']['svg']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
