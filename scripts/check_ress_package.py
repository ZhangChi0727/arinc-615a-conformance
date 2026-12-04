"""Offline integrity checks for the RESS manuscript package. Does not execute experiments."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from math import comb, isfinite
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
PAPER = ROOT / "paper/ress"
ASSETS = ROOT / "artifacts/publications/cltav"
FIGURES = (
    "FIG-CL-TAV-01_architecture", "FIG-CL-TAV-02_state_machine",
    "FIG-CL-TAV-04_algorithm_sequence", "FIG-RESS-03_track1_wallclock_netem",
    "FIG-RESS-04_heldout_tail_optimality", "FIG-RESS-05_pareto_uncertainty_window",
    "FIG-RESS-06_priors_sensitivity",
)
FROZEN = {
    "dev_calibration.json": "28a862315f12915476100ee4f87c21af6261332f3bda0b453ae91a07b1270d25",
    "ress_component_ablation.json": "5e5a9ba00644a6ca16366ce23af1a9ec87b86febf9abe107ed51d9ded8e65ba9",
    "ress_extension_results.json": "9e96393c8ee7431d7938578061cfb04d7f253c65745e7d02f387a66b9764d138",
    "track1_netem_crosscheck.json": "01fba1f6e74d141b0e6e619bc30450aeeae6a7b58e5901af5fffe7e6940cd777",
    "track1_wallclock_results.json": "009984d2bfd8597f8ff905fb5f6b052b43b5705938c7d7dfecac7ac649c49a04",
    "track2_heldout_results.json": "f61b735b744644d44ca83dcc926df5c2fe3f5b56308672b0107d9e90588e6e40",
}


def check_fmeca(ledger_path=None, table_path=None) -> None:
    """Compare the qualitative ledger with the in-tree source and its printed projection.

    Only deterministic target replies are inspected; no sockets, channels, or episodes run.
    """
    def need(condition, detail):
        if not condition:
            raise ValueError(f"FMECA mismatch: {detail}")

    src = ROOT / "src"
    no_pyc = sys.dont_write_bytecode
    sys.path.insert(0, str(src))
    try:
        sys.dont_write_bytecode = True
        from a615a_sim.arinc615a import catalog, target
    finally:
        sys.dont_write_bytecode = no_pyc
        sys.path.pop(0)
    ledger = json.loads((ledger_path or ROOT / "configs/research/cltav_functional_fmeca.json").read_bytes(),
                        object_pairs_hook=unique_keys)
    hashes = {}
    for module in (catalog, target):
        path = src / "a615a_sim/arinc615a" / (module.__name__.rsplit(".", 1)[-1] + ".py")
        need(Path(module.__file__).resolve() == path.resolve(), f"non-workspace module {module.__name__}")
        hashes[path.relative_to(ROOT).as_posix()] = hashlib.sha256(path.read_text(encoding="utf-8").encode()).hexdigest()
    need(ledger["sources"]["definitionSha256LF"] == hashes, "catalog/target source hash")

    specs, probes = catalog.FAULT_CATALOG, catalog.PROBE_DEFINITIONS
    rows = ledger["records"]
    need(isinstance(rows, list) and all(isinstance(r, dict) for r in rows)
         and len(rows) == len(specs) == len(set(s.fid for s in specs)) == 25
         and [r["id"] for r in rows] == [s.fid for s in specs], "ordered 25-hypothesis catalog")
    modes = ("IDLE", "INFO_READY", "UPLOAD_ACTIVE")
    probe_ids = [p.tid.split("_", 1)[0] for p in probes]
    need(len(probes) == len(set(probe_ids)) == 36 and ledger["probeIndex"] == [
        dict(id=pid, tid=p.tid, operation=p.operation, requiredMode=modes[p.mode], style=p.style)
        for p, pid in zip(probes, probe_ids)], "probe catalog")

    categories = ("OMISSION_DROP", "TIMING_OVERRUN", "SEMANTIC_CORRUPTION", "SESSION_LOCKUP_ABORT")
    grid = {s.family: {a: [] for a in categories} for s in specs if s.split != "NORMAL"}
    flagged = target._SESSION_DISRUPTING_FAULTS
    elevated, timing = [], []
    signatures = {pid: [] for pid in probe_ids}
    roles = {"NORMAL": "Dev nominal reference", "DEV": "Dev fault", "HELD_OUT": "Held-Out fault"}
    for spec, row in zip(specs, rows):
        fid = spec.fid
        flag = fid in flagged
        need((row["phase"], row["sourceSplit"], row["catalogDescription"]) ==
             (spec.family, spec.split, spec.description), f"{fid} phase/split/description")
        need(row["calibrationRole"] == roles[spec.split], f"{fid} calibration role")
        need(row["sessionDisruptingSetMember"] is flag, f"{fid} disruption membership")
        hits, upl, conservative, delays, channels = [], [], [], {}, set()
        core = target.Arinc615aTargetCore(fid, seed=0)
        for probe, pid in zip(probes, probe_ids):
            core.state = modes[probe.mode]
            reply = core.handle_request(target.OP_FIND_REQ if probe.mode == 0 else target.OP_TFTP_RRQ,
                                        {"seq": 1, "op": probe.operation}, stochastic=False)
            bad, late = not reply.payload["protocol_ok"], reply.proc_delay_ms > probe.deadline_ms
            if not (bad or late):
                continue
            hits.append(pid)
            signatures[pid].append(fid)
            channels.add("CONTENT_RULE" if bad else "TIMING_INTERVAL")
            if late:
                delays[pid] = reply.proc_delay_ms - probe.nominal_proc_ms
            if probe.mode == 2 and probe.style == "COMPOSITE_TIGHT" and flag:
                upl.append(pid)
            if probe.mode == 2 and probe.style == "CONSERVATIVE" and fid in {"H23", "H24"}:
                conservative.append(pid)
        need(row["idealDetectingProbes"] == hits and row.get("extraProcessingTimeMs", {}) == delays
             and (channels or {"NOMINAL_REFERENCE"}) == {row["primaryDetectionChannel"]},
             f"{fid} ideal signature/channel/delay")
        need((row["eligibleElevatedUploadCompositeProbes"], row["eligibleConservativeAbortProbes"]) ==
             (upl, conservative), f"{fid} eligible upload disruption probes")
        if upl:
            elevated.append(fid)
        if delays:
            timing.append(fid)
        if spec.split == "NORMAL":
            need(row["archetype"] is None and not hits, f"{fid} nominal control")
        else:
            kind = row["archetype"]
            need(kind in categories and bool(delays) == (kind == "TIMING_OVERRUN"), f"{fid} primary archetype")
            grid[spec.family][kind].append(fid)
        severity = ("S3_HIGH" if upl else "S1_LOW" if not hits or
                    (spec.family == "F1_FIND" and not delays and not flag) else "S2_MODERATE")
        need(row["qualitativeSeverity"] == severity, f"{fid} qualitative effect tier")
    for row in rows:
        dedicated = [pid for pid in row["idealDetectingProbes"] if signatures[pid] == [row["id"]]]
        need(dedicated == ([] if row["dedicatedProbe"] is None else [row["dedicatedProbe"]]),
             f"{row['id']} dedicated probe")
    expected = dict(faultCount=24, referenceCount=1, probeCount=len(probes), phaseByPrimaryArchetype=grid,
                    nonemptyPhaseArchetypeCells=sum(bool(v) for g in grid.values() for v in g.values()),
                    possiblePhaseArchetypeCells=len(grid)*len(categories), flaggedFaults=sorted(flagged),
                    flaggedWithEligibleElevatedUploadComposite=elevated,
                    flaggedWithoutEligibleElevatedUploadComposite=sorted(flagged-set(elevated)),
                    ordinaryTimingSignatures=timing, ordinaryContentSignatureCount=24-len(timing))
    need(ledger["coverage"] == expected, "coverage summary")

    table = (table_path or PAPER / "fmeca_table.tex").read_text(encoding="utf-8")
    table = re.sub(r"(?<!\\)%[^\n]*", "", table)
    need(table.count(r"\label{tab:catalog}") == 1 and r"\cite{iec60812}" in table, "table label/reference")
    headers = re.findall(r"(?m)^\s*Function\s*&(.+?)\s*\\\\\s*$", table)
    need(len(headers) == 1 and [x.strip() for x in headers[0].split("&")] ==
         ["Omission", "Timing overrun", "Semantic error", "Lockup or abort"], "table column meanings")
    # Compare full cells, not just numbers: bold encodes Dev and stars encode flagged IDs.
    cells = {}
    for line in table.splitlines():
        match = re.match(r"^\s*(F[1-5])\s+[^&]+&(.+?)\s*\\\\\s*$", line)
        if match:
            need(match[1] not in cells, f"duplicate table row {match[1]}")
            cells[match[1]] = [x.strip() for x in match[2].split("&")]
    def printed(fid):
        label = r"\textbf{" + fid[1:] + "}" if fid in catalog.DEV_FAULT_IDS else fid[1:]
        return label + ("$^{*}$" if fid in flagged else "")
    need(cells == {family.split("_", 1)[0]: [", ".join(map(printed, g[a])) or "---" for a in categories]
                   for family, g in grid.items()}, "printed phase/archetype cells, split, or stars")
    totals = re.findall(r"(?m)^\s*Faults\s*&(.+?)\s*\\\\\s*$", table)
    need(len(totals) == 1 and [x.strip() for x in totals[0].split("&")] ==
         [str(sum(len(g[a]) for g in grid.values())) for a in categories], "printed column totals")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique_keys(pairs):
    row = {}
    for key, value in pairs:
        require(key not in row, f"duplicate JSON key: {key}")
        row[key] = value
    return row


def frozen_evidence():
    evidence = {}
    for filename, expected in FROZEN.items():
        payload = json.loads((ROOT / "artifacts/evidence/cltav_stage3" / filename).read_bytes(),
                             object_pairs_hook=unique_keys)
        stored = payload.pop("sha256_body")
        derived = hashlib.sha256(json.dumps(payload, indent=2, sort_keys=True).encode()).hexdigest()
        require(stored == derived == expected, f"frozen body mismatch: {filename}")
        evidence[filename] = payload
    ext = evidence["ress_extension_results.json"]
    require(ext["schema_version"] == "3.0", "expected extension schema 3.0")
    require(ext["calibration_sha256_body"] == FROZEN["dev_calibration.json"], "extension calibration identity")
    return evidence


def render_values(metrics, evidence):
    """One canonical reader/renderer for generation and read-only verification."""
    lines = ["% Frozen ledger values. Auto-generated from metric-map.json; do not hand-edit."]
    for macro, item in metrics.items():
        require(re.fullmatch(r"[A-Za-z]+", macro), f"invalid LaTeX macro name: {macro}")
        require(set(item) == {"file", "path", "op", "fmt"} and item["file"] in evidence,
                f"{macro}: invalid metric source")
        keys = item["path"]
        require(isinstance(keys, list) and keys, f"{macro}: empty/invalid path")
        value = evidence[item["file"]]
        for key in keys:
            if isinstance(value, list):
                require(type(key) is int and 0 <= key < len(value), f"{macro}: invalid array index {key}")
            else:
                require(isinstance(value, dict) and isinstance(key, str) and key in value,
                        f"{macro}: missing field {key}")
            value = value[key]
        op, fmt = item["op"], item["fmt"]
        if op == "percent":
            require(type(value) in (int, float) and 0 <= value <= 1, f"{macro}: percentage needs a fraction")
            value *= 100
        elif op in ("length", "length_minus_one"):
            require(isinstance(value, (list, dict)), f"{macro}: expected a collection")
            if op == "length_minus_one":
                require(isinstance(value, list) and value.count("H00_NORMAL") == 1, f"{macro}: nominal case")
            value = len(value) - int(op == "length_minus_one")
        else:
            require(op == "identity", f"{macro}: unknown operation {op}")
        if fmt == "s":
            require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9.+-]+", value),
                    f"{macro}: unsafe text metric")
        else:
            require(type(value) in (int, float) and isfinite(value) and re.fullmatch(r"d|g|\.\d{1,2}f", fmt),
                    f"{macro}: invalid numeric metric or format")
        lines.append(r"\newcommand{" + "\\" + macro + "}{" + format(value, fmt) + "}")
    return "\n".join(lines) + "\n"


def check_metric_roles(metrics):
    """Do not let a map edit silently swap identically formatted scientific endpoints."""
    def bound(name, *path):
        row = metrics.get(name, {})
        require(row.get("file") == "ress_extension_results.json" and row.get("path") == list(path)
                and row.get("op") == "identity", f"{name}: wrong semantic metric binding")

    for short, arm in (("Ur","CL-TAV-UR"),("Rig","B-RIG"),("Fixed","B-FIXED-EARLY")):
        for suffix, field in (("Isolated","isolated_count"), ("SingletonStops","online_singleton_stop_count"),
                              ("WallMeanMs","mean_wall_clock_ms"), ("ScaledMeanMs","scaled_nominal_equiv_mean_ms")):
            bound("Loopback"+short+suffix, "exp_r6_randomized_loopback","summary",arm,field)
        for suffix, field in (("IncPct","inc_step_pct"), ("TotalInc","total_inc"), ("TotalSteps","total_steps")):
            bound("Netem"+short+suffix, "track1_full_denominator_audit","kernel_netem",arm,field)
    for short, field in (("HolmP","fault_wilcoxon_holm_p"),("SignP","episode_sign_test_p"),
                         ("PairedWins","episode_ur_faster"),("Gain","gain_pct"),("SavingMs","mean_saving_ms")):
        bound("LoopbackVsRig"+short,"exp_r6_randomized_loopback","paired_inference","B-RIG",field)
    for short, group in (("Uniform","uniform_25_unmasked"), ("HighNormal","high_normal_25_unmasked"),
                         ("SkewMatched","skewed_25_matched"), ("SkewMismatched","skewed_25_misspecified")):
        bound("PriorFull"+short+"Gain","exp_r3_heterogeneous_priors","regimes",group,"cltav_ur_gain_pct","B-RIG")
    for macro, contrast in (("MidIgMinusRig","big_minus_brig"),("MidUrMinusSwitch","ur_minus_switch")):
        for i, end in enumerate(("CiLo","CiHi")):
            bound(macro+end,"exp_r5_initial_state_divergence","regimes","mid_session_full","paired_comparisons",
                  contrast,"cluster_ci95_diff_ms",i)


def values_from(evidence):
    metrics = json.loads((PAPER / "metric-map.json").read_bytes(), object_pairs_hook=unique_keys)
    check_metric_roles(metrics)
    return render_values(metrics, evidence)


def read_manuscript():
    """Expand only the RESS package's explicit, repository-local TeX inputs."""
    allowed = {"results_values", "fmeca_table", "related_comparison"}
    seen = set()

    def visit(name):
        require(name not in seen, f"repeated TeX input: {name}")
        seen.add(name)
        path = (PAPER / (name + ".tex")).resolve()
        require(path.parent == PAPER.resolve(), f"unsafe TeX input: {name}")
        source = re.sub(r"(?<!\\)%[^\n]*", "", path.read_text(encoding="utf-8"))

        def expand(m):
            child = m[1].removesuffix(".tex")
            require(child in allowed, f"undeclared TeX input: {m[1]}")
            return visit(child)
        return re.sub(r"\\(?:input|include)\s*\{([^}]+)\}", expand, source)
    return visit("main")


def group_at(source, pos):
    while pos < len(source) and source[pos].isspace():
        pos += 1
    require(source[pos:pos+1] == "{", "expected braced TeX argument")
    depth = 1
    for end in range(pos + 1, len(source)):
        if source[end-1] != "\\":
            depth += int(source[end] == "{") - int(source[end] == "}")
        if depth == 0:
            return source[pos+1:end], end + 1
    raise ValueError("unterminated TeX argument")


def prose_word_count(tex):
    """RESS-prose-v1: numbered body only; English prose, not numeric/math tokens."""
    main = tex.split(r"\begin{document}", 1)[1]
    start = re.search(r"\\section\s*\{", main)
    require(start is not None, "numbered manuscript body absent")
    body = re.split(r"\\(?:section\*|appendix\b|bibliographystyle\b|end\{document\})", main[start.start():], 1)[0]
    body = re.sub(r"\\begin\{(table\*?|figure\*?|algorithm\*?|equation\*?|align\*?|gather\*?|displaymath)\}"
                  r".*?\\end\{\1\}", " ", body, flags=re.S)
    # Strip whole arguments, including nested braces in figure captions or section headings.
    commands = re.compile(r"\\(figasset|subsubsection|subsection|section|paragraph|label|(?:eq|page|auto)?ref"
                          r"|cite[A-Za-z]*|url)\*?(?:\[[^\]]*\])*\s*(?=\{)")
    chunks, last = [], 0
    while m := commands.search(body, last):
        chunks.append(body[last:m.start()])
        end = m.end()
        for _ in range(3 if m[1] == "figasset" else 1):
            _, end = group_at(body, end)
        chunks.append(" ")
        last = end
    body = "".join(chunks) + body[last:]
    body = re.sub(r"\\\[.*?\\\]|\\\(.*?\\\)|(?<!\\)\$\$.*?(?<!\\)\$\$|(?<!\\)\$.*?(?<!\\)\$", " ", body, flags=re.S)
    body = re.sub(r"\\(?:begin|end)\{[^}]+\}(?:\[[^\]]*\])?", " ", body)
    body = re.sub(r"\\(ur|rig)\b(?:\{\})?", lambda m: {"ur":"CL-TAV-UR", "rig":"B-RIG"}[m[1]], body)
    body = re.sub(r"\\[A-Za-z@]+\*?(?:\{\})?", " ", body)  # keep visible arguments of \emph, \texttt, etc.
    return len(re.findall(r"(?<![A-Za-z0-9])[A-Za-z]+[A-Za-z0-9]*(?:[-'][A-Za-z0-9]+)*", body))


def check_ledger_relations(evidence):
    """Reconcile independent rows before either generating or accepting manuscript numbers."""
    ext = evidence["ress_extension_results.json"]
    cal = evidence["dev_calibration.json"]
    audit = ext["calibration_and_probe_audit"]
    fr = audit["frozen_dev_calibration"]
    probes = cal["probes"]
    svals = [((1-p["p_err_"+b])*(1-p["p_inc_"+b]), p["tid"], b.upper())
             for p in probes for b in ("pass", "fail")]
    s, tid, b = min(svals)
    require((len(svals), round(s, 6), tid, b) ==
            (fr["total_probe_branches"], fr["min_s_prob"], fr["min_s_probe"], fr["min_s_branch"]),
            "pooled calibration minimum")
    for name, style in (("tight_composite", "COMPOSITE_TIGHT"), ("conservative", "CONSERVATIVE")):
        costs = [p["cost_ms"] for p in probes if p["style"] == style]
        require((round(min(costs), 2), round(max(costs), 2)) ==
                (fr[name+"_cost_ms_min"], fr[name+"_cost_ms_max"]), f"{name}: frozen cost range")
    sw = cal["switch_cost_ms"]
    for k, name in ((1, "info"), (2, "upl")):
        require(round(sw[3][k]-sw[3][0]-sw[0][k], 2) == audit["hub_reset_additivity_audit"][f"gap_{name}_ms"],
                f"{name}: hub residual")
    sweep = ext["exp_r2_pareto_frontier"]
    fits = audit["u_conditioned_dev_calibration_by_kappa"]
    require([r["kappa_u"] for r in fits] == sweep["kappa_values"] and
            all(r["declared_u_ms"] == r["kappa_u"] * sweep["base_u_ms"] and
                r["total_probe_branches"] == len(svals) and 0 < r["min_s_prob"] <= r["median_s_prob"] <= 1
                for r in fits), "U grid / declared margin / calibration support")

    # The virtual ledgers retain aggregates, not complete episode histories.
    # Reconcile their overlapping counts without treating a summary as a raw replay.
    held = set(cal["held_out_faults_excluded"])
    r1 = ext["exp_r1_tail_risk"]
    for arm, per_fault in r1["per_fault_summary"].items():
        pool = r1["pooled_held_out"][arm]
        require(set(per_fault) == held, f"R1/{arm}: incomplete fault population")
        for k in ("n_episodes", "isolated_count", "retained_count", "misdiagnosis_count", "unresolved_cap_count"):
            require(sum(row[k] for row in per_fault.values()) == pool[k] ==
                    sum(by_arm[arm][k] for by_arm in r1["per_profile"].values()), f"R1/{arm}: {k} reconciliation")
    trajectory = r1["trajectory_and_hub_audit"]
    require(trajectory["total_pooled_episodes"] == r1["pooled_held_out"]["B-IG"]["n_episodes"] and
            trajectory["b_ig_vs_b_rig_identical_episodes"] <= trajectory["total_pooled_episodes"] and
            trajectory["ur_post_error_switches"] <= trajectory["ur_total_error_events"],
            "R1 trajectory populations")
    require(len(sweep["frontier"]) == len(fits), "R2 missing margin")
    for point, fit in zip(sweep["frontier"], fits):
        require((point["kappa_u"], point["dev_calibration_min_s"], point["dev_cap_0995_inc_bindings"]) ==
                (fit["kappa_u"], fit["min_s_prob"], fit["cap_0995_inc_binding_count"]), "R2 calibration binding")
        for a, m in point["arms"].items():
            n = len(held)*sweep["episodes_per_fault"]
            require(all(round(m[k+"_count"]/n, 6) == m[rate] for k, rate in
                        (("isolated", "isolation_rate"), ("retained", "retention_rate"), ("misdiagnosis", "misdiagnosis_rate"))),
                    f"R2/{point['kappa_u']}/{a}: denominators")
    r3 = ext["exp_r3_heterogeneous_priors"]["regimes"]
    require(Counter(r["planner_support_size"] for r in r3.values()) == {17:4,25:4}, "R3 design groups")
    for group, r in r3.items():
        m = r["metrics"]
        require((r["dev_faults_masked"] is (r["planner_support_size"] == 17))
                and r["support_size"] == r["planner_support_size"]
                and all(v["n_episodes"] == r["n_episodes"] for v in m.values()), f"R3/{group}: support")
        for a, gain in r["cltav_ur_gain_pct"].items():
            # Means and percentages are provided separately rounded.
            approx = 100*(1-m["CL-TAV-UR"]["mean_ms"]/m[a]["mean_ms"])
            require(abs(approx-gain) < .011, f"R3/{group}/{a}: mean gain")
    factor = ext["exp_r4_sensitivity"]["three_factor_attribution_jitter"]
    stages = [factor[k] for k in ("b_rig_nominal_ms","urig_frozen_ms","ur_frozen_ms","ur_u_matched_ms")]
    for i,k in enumerate(("resolved_cost_gain_pct","rollout_frozen_incremental_gain_pct","u_matched_calibration_incremental_gain_pct")):
        require(abs(100*(1-stages[i+1]/stages[i])-factor[k]) < .01, f"R4: {k}")
    r5 = ext["exp_r5_initial_state_divergence"]
    for name, group in r5["regimes"].items():
        m = group["CL-TAV-UR-SWITCH"]
        require(sum(m["switch_mode_transitions"].values()) == m["post_error_probe_switches"] ==
                m["switch_to_conservative_count"]+m["switch_to_tight_count"], f"R5/{name}: switch totals")
        for tag, a, b in (("big_minus_brig","B-IG","B-RIG"), ("ur_minus_switch","CL-TAV-UR","CL-TAV-UR-SWITCH")):
            diff = group["paired_comparisons"][tag]["mean_diff_ms"]
            require(abs(diff - (group[a]["mean_ms"]-group[b]["mean_ms"])) < .011, f"R5/{name}/{tag}: signed contrast")

    arms = ("CL-TAV-UR", "B-RIG", "B-FIXED-EARLY")
    t1 = ext["track1_full_denominator_audit"]
    r6 = ext["exp_r6_randomized_loopback"]
    for label, fn, hash_key in (("proxy_loopback", "track1_wallclock_results.json", "proxy_sha256_body"),
                                ("kernel_netem", "track1_netem_crosscheck.json", "netem_sha256_body"),
                                ("randomized", None, None)):
        if fn:
            require(t1[hash_key] == FROZEN[fn], f"{label}: track identity")
            data, summary = evidence[fn], t1[label]
            faults = data["representative_faults"]
        else:
            data, summary = r6, r6["summary"]
            faults = data["faults"]
        rows = data["episodes"]
        require(set(faults) == set(episode["fault_id"] for episode in rows) and
                set(arms) == set(episode["policy"] for episode in rows), f"{label}: unexpected arm/fault")
        if not fn:
            blocks = {(e["repeat_block"], e["fault_id"], e["policy"]) for e in rows}
            slots = {(e["repeat_block"], e["fault_id"], e["execution_slot"]) for e in rows}
            keys = [(i, f) for i in range(data["repeats"]) for f in faults]
            require(blocks == {(i,f,a) for i,f in keys for a in arms}
                    and slots == {(i,f,s) for i,f in keys for s in range(len(arms))}
                    and len(rows) == len(blocks) == len(slots), "R6 incomplete/duplicate block, arm or slot")
        runs = {}
        for a in arms:
            arm = [e for e in rows if e["policy"] == a]
            if not fn:
                arm.sort(key=lambda e:(e["repeat_block"], e["fault_id"]))
            runs[a] = arm
            m = summary[a]
            n = len(arm)
            require(n == m["n_episodes"] and Counter(e["fault_id"] for e in arm) ==
                    {f:data["repeats"] for f in faults}, f"{label}/{a}: planned population")
            wall = mean(e["wall_clock_ms"] for e in arm)
            ni, steps, rec = (sum(e[k] for e in arm) for k in ("inconclusive", "steps", "recovers"))
            iso, retained = (sum(e[k] for e in arm) for k in ("isolated", "retained"))
            expected = dict(total_inc=ni, total_steps=steps, total_recovers=rec, inc_step_pct=round(100*ni/steps,2),
                            mean_recovers=round(rec/n,2), mean_wall_clock_ms=round(wall,2), isolated_count=iso,
                            retained_count=retained, scaled_nominal_equiv_mean_ms=round(wall/data["time_scale"],2))
            if not fn:
                expected["execution_slot_counts"] = [sum(e["execution_slot"] == i for e in arm) for i in range(3)]
                cap = sum(not e["isolated"] and e["steps"] >= data["step_cap"] for e in arm)
                expected.update(cap_unresolved_count=cap, online_singleton_stop_count=n-cap,
                                misdiagnosis_count=sum(e["misdiagnosed"] for e in arm))
            for k, val in expected.items():
                require(val == m[k], f"{label}/{a}: {k}, rows {val} vs summary {m[k]}")
        for other in (("B-RIG",) if fn else arms[1:]):
            require([e["fault_id"] for e in runs[other]] == [e["fault_id"] for e in runs[arms[0]]],
                    f"{label}: unpaired fault order")
            diff = [x["wall_clock_ms"]-y["wall_clock_ms"] for x,y in zip(runs[other], runs[arms[0]])]
            wins, losses = sum(x > 0 for x in diff), sum(x < 0 for x in diff)
            n = wins+losses
            sign_p = min(1., 2*sum(comb(n,i) for i in range(min(wins,losses)+1)) / (2**n))
            p = summary if fn else r6["paired_inference"][other]
            fields = (("ur_faster_than_rig_count","ur_slower_than_rig_count","paired_sign_test_p") if fn else
                      ("episode_ur_faster","episode_ur_slower","episode_sign_test_p"))
            require([p[k] for k in fields] == [wins,losses, round(sign_p,6)], f"{label}/{other}: paired sign test")
            if not fn:
                # A1 stores the difference of two published 0.01-ms means (not round(mean(diff),2)).
                other_mean, ur_mean = (summary[a]["mean_wall_clock_ms"] for a in (other, arms[0]))
                require(round(other_mean-ur_mean, 2) == p["mean_saving_ms"]
                        and round(100*(other_mean-ur_mean)/other_mean, 2) == p["gain_pct"],
                        f"R6/{other}: saving on reported arm means")


def check(*, skip_manifest_digest=False) -> None:
    evidence = frozen_evidence()
    check_ledger_relations(evidence)
    check_fmeca()
    require((PAPER / "results_values.tex").read_text(encoding="utf-8") == values_from(evidence),
            "stale or malformed results_values.tex; use --write-values from the verified ledger")

    manifest_file = ROOT / "configs/research/quantitative_figure_manifest.json"
    manifest = json.loads(manifest_file.read_bytes(), object_pairs_hook=unique_keys)
    expected_ids = {name.partition("_")[0] for name in FIGURES}
    require(len(manifest["figures"]) == 7 and
            {f["figure_id"] for f in manifest["figures"]} == expected_ids, "manifest figure set")
    bindings = manifest["evidence_digests"]
    require(bindings.keys() == FROZEN.keys(), "manifest evidence binding: file set")
    for name, expected in FROZEN.items():
        if skip_manifest_digest and name == "ress_extension_results.json":
            require(bindings[name] in {expected, "e0ef2beabfbb6cd2cb088503b07af212179d6253fcf0c48a66bcf2c3714e6c27"},
                    "manifest extension digest is neither the previous nor the current freeze")
        else:
            require(bindings[name] == expected, f"manifest evidence binding: {name}")
    require("FIG-CL-TAV-03" not in manifest_file.read_text(encoding="utf-8"), "excluded diagram")
    for index, name in enumerate(FIGURES, 1):
        entry = manifest["figures"][index - 1]
        require(entry["manuscript_figure"] == index and entry["figure_id"] == name.partition("_")[0],
                f"manifest sequence: {name}")
        for extension in (("drawio", "pdf", "svg") if index <= 3 else ("pdf", "svg")):
            expected = ASSETS / (name + "." + extension)
            require(entry["paths"][extension] == expected.relative_to(ROOT).as_posix()
                    and hashlib.sha256(expected.read_bytes()).hexdigest() == entry["asset_sha256"][extension],
                    f"manifest asset binding: {expected.name}")
        data = (PAPER / "figures" / (name + ".pdf")).read_bytes()
        require(data.startswith(b"%PDF-") and data == (ASSETS / (name + ".pdf")).read_bytes(),
                f"invalid or stale publication PDF: {name}")
    require({p.stem for p in (PAPER / "figures").glob("*.pdf")} == set(FIGURES),
            "unexpected PDF in paper/ress/figures")

    tex = read_manuscript()
    require("FIG-CL-TAV-03" not in tex, "excluded diagram in manuscript")
    body = tex.split(r"\begin{document}", 1)[1]
    figures, figure_labels = [], []
    for call in re.finditer(r"\\figasset\b", body):
        name, pos = group_at(body, call.end())
        _, pos = group_at(body, pos)
        label, pos = group_at(body, pos)
        figures.append(name)
        figure_labels.append(label)
    if figures:
        require(r"\includegraphics[width=\linewidth,height=.73\textheight,keepaspectratio]{#1}" in tex
                and r"\label{#3}" in tex, "figure wrapper contract changed")
    embedded = [Path(x).stem for x in figures or
                re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}", body)]
    require(embedded == list(FIGURES), f"figure sequence: {embedded}")
    labels = re.findall(r"\\label\{([^}]+)\}", body) + figure_labels
    require(len(labels) == len(set(labels)), "duplicate labels")
    for label in re.findall(r"\\(?:eqref|ref|pageref)\{([^}]+)\}", tex):
        require(label in labels, f"missing label: {label}")
    bib = (PAPER / "references.bib").read_text(encoding="utf-8")
    keys = re.findall(r"@\w+\s*\{\s*([^,\s]+)\s*,", bib)
    require(len(keys) == len(set(keys)), "duplicate BibTeX keys")
    cited = set()
    for group in re.findall(r"\\cite\w*\*?(?:\[[^\]]*\])*\{([^}]+)\}", tex):
        for key in group.split(","):
            require(key.strip() in keys, f"unresolved citation: {key}")
            cited.add(key.strip())
    ress_keys = {"wang2022ress", "wang2025ress", "zhang2024ress", "wang2026ress",
                 "shan2026ress", "javid2025ress"}
    required_core = {
        "arinc615a", "rfc1350", "rfc2347", "pattipati1990", "raghavan1999",
        "raghavan1999unreliable", "tu2003", "ruan2004", "chanthery2019",
        "marques2021", "kohl2023", "miao2025", "franzle2026",
        "rockafellar2000", "arcuri2011",
    }
    require((ress_keys | required_core) <= cited, "a required work is not actually cited")
    table_rows = [row for row in (PAPER / "related_comparison.tex").read_text(
        encoding="utf-8").splitlines() if r"\cite{" in row and row.rstrip().endswith(r"\\")]
    works = [re.findall(r"\\cite\{([^},]+)\}", row) for row in table_rows]
    require(len(works) == 14 and all(len(row) == 1 for row in works)
            and len({row[0] for row in works}) == 14 and ress_keys <= {row[0] for row in works},
            "comparison table must contain fourteen distinct works including six RESS papers")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--skip-manifest-digest", action="store_true",
                      help="C2 interim check: allow only the previous extension digest in the figure manifest")
    mode.add_argument("--write-values", action="store_true",
                      help="regenerate results_values.tex only, from the verified frozen bodies and metric-map")
    mode.add_argument("--word-count", action="store_true", help="report numbered-body prose under RESS-prose-v1")
    args = parser.parse_args(argv)
    try:
        if args.word_count:
            print(f"RESS-prose-v1: {prose_word_count(read_manuscript())} words. Numbered sections only; "
                  "exclude headings, front/back matter, floats/captions, algorithms, math, citations, refs, "
                  "numeric macros and pure numbers; retain prose/formatting arguments and count hyphenated words once.")
        elif args.write_values:
            evidence = frozen_evidence()
            check_ledger_relations(evidence)
            rendered = values_from(evidence).encode("utf-8")
            path = PAPER / "results_values.tex"
            if not path.exists() or path.read_bytes() != rendered:
                path.write_bytes(rendered)
            print(f"Generated/verified {len(rendered.splitlines())-1} macros; package not checked.")
        else:
            check(skip_manifest_digest=args.skip_manifest_digest)
            mode_label = "INTERIM (extension manifest digest waiver)" if args.skip_manifest_digest else "STRICT"
            print(f"OK [{mode_label}]: {len(FROZEN)} frozen bodies; numerical macros; FMECA; manifest; 7 PDFs; labels/citations")
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        print(f"RESS package check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
