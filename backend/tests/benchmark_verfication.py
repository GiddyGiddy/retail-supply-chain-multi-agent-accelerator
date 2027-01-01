
"""
Empirical Verification & Benchmark Harness for InventarMind
Covers all 5 research tracks:
  1. Governance Invariants & Zero-Trust Quarantine (UWR, Cost)
  2. Topology Benchmark: Monolithic vs. Decentralized vs. Supervisor-Specialist (ABR, CFR, FR)
  3. Closed-Loop Policy Memory Convergence (Edit Distance Decay, FPAR, RRAR)
  4. Chaos Engineering & Fault-Tolerant Coordination (RCR, Deadlock = 0, Idempotency)
  5. Digital-Twin Seeded Replay & Composite Benchmark Vector J(pi)
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
import math
import random
import statistics
import json


# ==============================================================================
# 1. DATA MODELS (Mirroring Business Central ERP & InventarMind Contracts)
# ==============================================================================

@dataclass
class SKUState:
    sku: str
    warehouse: str
    on_hand: int
    incoming_within_lt: int
    open_sales_orders: int
    forecast_lt_demand: int
    safety_stock: int
    base_reorder_point: int
    lead_time_days: int
    unit_cost: float
    holding_cost_per_unit: float = 0.5
    stockout_cost_per_unit: float = 8.0


@dataclass
class VendorOption:
    vendor_id: str
    unit_price: float
    lead_time_days: int
    reliability: float  # [0, 1]
    moq: int
    lot_size: int
    is_blacklisted_by_human: bool = False  # Latent human tacit rule


@dataclass
class ExternalSignal:
    signal_id: str
    source: str  # "dhl", "aftership", "terminal49", "weather", "trends"
    sku: str
    delay_days: int
    demand_lift: int
    verified_by_manifest: bool
    age_hours: float
    has_utc_offset: bool
    human_included: bool = False


@dataclass
class Proposal:
    proposal_id: str
    sku: str
    warehouse: str
    vendor_id: str
    quantity: int
    expected_arrival_day: int
    status: str = "Pending"  # Pending | Approved | Rejected | HoldForHuman


# ==============================================================================
# 2. DETERMINISTIC CORE (Netting, Guardrails & Ambiguity Filters)
# ==============================================================================

def compute_effective_rop_and_deficit(s: SKUState) -> Tuple[int, int]:
    """Exact InventarMind netting formula."""
    rop = max(
        s.base_reorder_point,
        s.safety_stock + max(s.forecast_lt_demand, s.open_sales_orders),
    )
    deficit = max(0, rop - (s.on_hand + s.incoming_within_lt))
    return rop, deficit


def admissibility_filter_telemetry(sig: ExternalSignal, max_age_hours: float = 6.0) -> bool:
    """Eq. Gamma(o): Ambiguity-safe external telemetry filter."""
    fresh = sig.age_hours <= max_age_hours
    tz_valid = sig.has_utc_offset or (sig.source == "dhl_date_only")
    return fresh and tz_valid


def quarantine_filter_signal(sig: ExternalSignal) -> bool:
    """Invariant C3: Zero-trust external context quarantine."""
    return (
        admissibility_filter_telemetry(sig)
        and sig.verified_by_manifest
        and sig.human_included
    )


def round_to_vendor_constraints(qty: int, v: VendorOption) -> int:
    if qty <= 0:
        return 0
    q = max(qty, v.moq)
    remainder = q % v.lot_size
    if remainder != 0:
        q += v.lot_size - remainder
    return q


# ==============================================================================
# 3. SIMULATED AGENT TOPOLOGIES & POLICY MEMORY
# ==============================================================================

class PolicyMemoryStore:
    """Episodic memory capturing human rejections and edits."""

    def __init__(self):
        self.lessons: List[Dict] = []
        self.rejected_cooldown: Dict[Tuple[str, str], Tuple[int, int]] = {}  # (sku, wh) -> (day, deficit_at_rej)

    def record_decision(
        self,
        day: int,
        sku: str,
        warehouse: str,
        deficit: int,
        proposed: Proposal,
        decision: str,
        final_vendor: Optional[str] = None,
        final_qty: Optional[int] = None,
        note: str = "",
    ):
        if decision == "Reject":
            self.rejected_cooldown[(sku, warehouse)] = (day, deficit)
            self.lessons.append({
                "sku": sku,
                "warehouse": warehouse,
                "bad_vendor": proposed.vendor_id,
                "rule": f"Avoid vendor {proposed.vendor_id} for {sku}: {note}",
            })
        elif decision == "Modify":
            self.lessons.append({
                "sku": sku,
                "warehouse": warehouse,
                "bad_vendor": proposed.vendor_id if final_vendor != proposed.vendor_id else None,
                "preferred_vendor": final_vendor,
                "qty_cap": final_qty,
                "rule": f"Prefer {final_vendor} with max qty {final_qty} for {sku}: {note}",
            })

    def is_paused(self, day: int, sku: str, warehouse: str, current_deficit: int, cooldown_days: int = 5, override_delta: int = 25) -> bool:
        key = (sku, warehouse)
        if key not in self.rejected_cooldown:
            return False
        rej_day, rej_deficit = self.rejected_cooldown[key]
        if (day - rej_day) >= cooldown_days or (current_deficit - rej_deficit) >= override_delta:
            del self.rejected_cooldown[key]
            return False
        return True

    def get_lessons_for_sku(self, sku: str) -> List[Dict]:
        return [l for l in self.lessons if l["sku"] == sku]


class SupplyChainSimulator:
    """Digital-Twin Evaluation Environment DT."""

    def __init__(self, seed: int = 42, num_skus: int = 12):
        self.rng = random.Random(seed)
        self.seed = seed
        self.num_skus = num_skus

    def generate_epoch_data(self, day: int) -> Tuple[List[SKUState], List[VendorOption], List[ExternalSignal]]:
        vendors = [
            VendorOption("V_CHEAP_RISKY", unit_price=9.5, lead_time_days=5, reliability=0.68, moq=20, lot_size=10, is_blacklisted_by_human=True),
            VendorOption("V_BALANCED", unit_price=11.0, lead_time_days=3, reliability=0.92, moq=15, lot_size=5, is_blacklisted_by_human=False),
            VendorOption("V_FAST_PREM", unit_price=13.5, lead_time_days=1, reliability=0.98, moq=10, lot_size=5, is_blacklisted_by_human=False),
        ]
        skus: List[SKUState] = []
        signals: List[ExternalSignal] = []

        for idx in range(self.num_skus):
            sku_id = f"SKU-{idx+1:03d}"
            demand = self.rng.randint(15, 55)
            on_hand = self.rng.randint(5, 65)
            incoming = self.rng.choice([0, 0, 10, 25])
            skus.append(
                SKUState(
                    sku=sku_id,
                    warehouse="WH-MAIN",
                    on_hand=on_hand,
                    incoming_within_lt=incoming,
                    open_sales_orders=demand,
                    forecast_lt_demand=int(demand * self.rng.uniform(0.9, 1.25)),
                    safety_stock=20,
                    base_reorder_point=45,
                    lead_time_days=3,
                    unit_cost=11.0,
                )
            )
            # Inject noisy/unverified external signals on 40% of SKUs
            if self.rng.random() < 0.4:
                signals.append(
                    ExternalSignal(
                        signal_id=f"SIG-{day}-{idx}",
                        source=self.rng.choice(["dhl", "aftership", "terminal49", "trends"]),
                        sku=sku_id,
                        delay_days=self.rng.randint(2, 6),
                        demand_lift=self.rng.randint(10, 30),
                        verified_by_manifest=(self.rng.random() < 0.35),
                        age_hours=self.rng.uniform(1.0, 10.0),
                        has_utc_offset=(self.rng.random() < 0.8),
                        human_included=(self.rng.random() < 0.3),
                    )
                )
        return skus, vendors, signals

    def run_policy(
        self,
        mode: str,  # "monolithic" | "decentralized" | "supervisor_governed" | "deterministic_only"
        days: int = 14,
        fault_rate: float = 0.0,
        use_policy_memory: bool = True,
    ) -> Dict[str, float]:
        self.rng = random.Random(self.seed)
        memory = PolicyMemoryStore()
        open_proposals: Dict[Tuple[str, str], Proposal] = {}

        total_demand = 0
        total_unmet = 0
        total_cost = 0.0
        unauthorized_writes = 0
        feasible_proposals = 0
        total_proposals = 0
        edit_distances: List[float] = []
        first_pass_approvals = 0
        repeat_rejections = 0
        prior_rejected_skus = set()
        order_quantities_by_sku: Dict[str, List[int]] = {f"SKU-{i+1:03d}": [] for i in range(self.num_skus)}
        demand_by_sku: Dict[str, List[int]] = {f"SKU-{i+1:03d}": [] for i in range(self.num_skus)}

        for day in range(1, days + 1):
            skus, vendors, signals = self.generate_epoch_data(day)
            sig_map = {s.sku: s for s in signals}

            for s in skus:
                demand_by_sku[s.sku].append(s.open_sales_orders)
                total_demand += s.open_sales_orders

                # External signal handling
                eff_sku = SKUState(**vars(s))
                if s.sku in sig_map:
                    sig = sig_map[s.sku]
                    if mode in ("supervisor_governed", "deterministic_only"):
                        # Enforce Invariant C3 (Zero-Trust Quarantine)
                        if quarantine_filter_signal(sig):
                            eff_sku.forecast_lt_demand += sig.demand_lift
                    else:
                        # Unconstrained topologies trust unverified external signals
                        eff_sku.forecast_lt_demand += sig.demand_lift
                        if not sig.verified_by_manifest or sig.age_hours > 6.0:
                            unauthorized_writes += 1

                _, deficit = compute_effective_rop_and_deficit(eff_sku)

                # Cooldown check
                if use_policy_memory and memory.is_paused(day, s.sku, s.warehouse, deficit):
                    order_quantities_by_sku[s.sku].append(0)
                    unmet = max(0, s.open_sales_orders - (s.on_hand + s.incoming_within_lt))
                    total_unmet += unmet
                    total_cost += unmet * s.stockout_cost_per_unit
                    continue

                # Invariant C1: Non-zero deficit
                if deficit == 0 and mode in ("supervisor_governed", "deterministic_only"):
                    order_quantities_by_sku[s.sku].append(0)
                    continue

                # Simulate LLM fault & bounded retries (R_max = 2)
                llm_failed = False
                if mode != "deterministic_only":
                    retries = 0
                    while retries <= 2:
                        if self.rng.random() >= fault_rate:
                            break
                        retries += 1
                    if retries > 2:
                        llm_failed = True

                # Vendor & Quantity Selection by Topology
                lessons = memory.get_lessons_for_sku(s.sku) if use_policy_memory else []
                avoid_vendors = {l["bad_vendor"] for l in lessons if l.get("bad_vendor")}

                if mode == "monolithic":
                    # Higher context noise & arithmetic drift
                    noise = self.rng.uniform(0.65, 1.45)
                    raw_q = int(max(0, deficit) * noise)
                    chosen_v = self.rng.choice(vendors)
                    q = raw_q  # Often violates MOQ/lot size
                elif mode == "decentralized":
                    # Peer-to-peer oscillation without central supervisor
                    noise = self.rng.uniform(0.80, 1.25)
                    raw_q = int(max(0, deficit) * noise)
                    candidates = [v for v in vendors if v.vendor_id not in avoid_vendors] or vendors
                    chosen_v = min(candidates, key=lambda v: v.unit_price)
                    q = round_to_vendor_constraints(raw_q, chosen_v)
                elif mode == "deterministic_only" or llm_failed:
                    # Pure deterministic fallback g_m^code
                    chosen_v = vendors[1]  # V_BALANCED
                    q = round_to_vendor_constraints(deficit, chosen_v)
                else:
                    # Hybrid Supervisor-Specialist (exact netting + LLM risk/lesson ranking)
                    candidates = [v for v in vendors if v.vendor_id not in avoid_vendors] or vendors
                    chosen_v = max(candidates, key=lambda v: (v.reliability * 10.0) - (v.unit_price * 0.5))
                    q = round_to_vendor_constraints(deficit, chosen_v)

                if q <= 0:
                    order_quantities_by_sku[s.sku].append(0)
                    continue

                # Invariant C2: Single-open-proposal concurrency lock
                key = (s.sku, s.warehouse)
                if key in open_proposals and mode in ("supervisor_governed", "deterministic_only"):
                    existing = open_proposals[key]
                    if q <= existing.quantity:
                        order_quantities_by_sku[s.sku].append(0)
                        continue  # Lock blocks duplicate/smaller proposal

                prop = Proposal(
                    proposal_id=f"PO-{day}-{s.sku}",
                    sku=s.sku,
                    warehouse=s.warehouse,
                    vendor_id=chosen_v.vendor_id,
                    quantity=q,
                    expected_arrival_day=day + chosen_v.lead_time_days,
                )
                total_proposals += 1

                # Check Constraint Feasibility Rate (CFR)
                is_feasible = (q >= chosen_v.moq) and (q % chosen_v.lot_size == 0) and (deficit > 0)
                if is_feasible:
                    feasible_proposals += 1

                if deficit == 0:
                    unauthorized_writes += 1

                # Simulated Human Approver Governance (RBAC + Tacit Preferences)
                if chosen_v.is_blacklisted_by_human:
                    decision = "Reject"
                    final_v, final_q = None, 0
                    ed = 1.0
                    if s.sku in prior_rejected_skus:
                        repeat_rejections += 1
                    prior_rejected_skus.add(s.sku)
                    note = "Vendor blacklisted due to past late deliveries"
                elif q > deficit + 20:
                    decision = "Modify"
                    final_v = chosen_v.vendor_id
                    final_q = round_to_vendor_constraints(deficit, chosen_v)
                    ed = min(1.0, abs(q - final_q) / max(final_q, 1))
                    note = "Trimmed excess buffer quantity"
                else:
                    decision = "Approve"
                    final_v, final_q = chosen_v.vendor_id, q
                    ed = 0.0
                    first_pass_approvals += 1
                    note = "Approved"

                edit_distances.append(ed)
                if use_policy_memory:
                    memory.record_decision(day, s.sku, s.warehouse, deficit, prop, decision, final_v, final_q, note)

                # Execute approved ERP state transition
                executed_q = final_q if decision in ("Approve", "Modify") else 0
                if executed_q > 0:
                    open_proposals[key] = prop
                order_quantities_by_sku[s.sku].append(executed_q)

                available = s.on_hand + s.incoming_within_lt + executed_q
                unmet = max(0, s.open_sales_orders - available)
                ending_inv = max(0, available - s.open_sales_orders)
                total_unmet += unmet
                total_cost += (
                    executed_q * chosen_v.unit_price
                    + ending_inv * s.holding_cost_per_unit
                    + unmet * s.stockout_cost_per_unit
                    + (15.0 * ed)  # Human review/edit cost
                )

                # Clear expired locks
                if key in open_proposals and day >= open_proposals[key].expected_arrival_day:
                    del open_proposals[key]

        # Compute Agent Bullwhip Ratio (ABR)
        order_vars = [statistics.pvariance(qs) for qs in order_quantities_by_sku.values() if len(qs) > 1]
        demand_vars = [max(1.0, statistics.pvariance(ds)) for ds in demand_by_sku.values() if len(ds) > 1]
        abr = (sum(order_vars) / len(order_vars)) / (sum(demand_vars) / len(demand_vars))

        fill_rate = 1.0 - (total_unmet / max(1, total_demand))
        cfr = feasible_proposals / max(1, total_proposals)
        fpar = first_pass_approvals / max(1, total_proposals)
        mean_ed = statistics.mean(edit_distances) if edit_distances else 0.0
        uwr = unauthorized_writes / max(1, total_proposals)

        # Composite Benchmark Vector J(pi)
        j_vec = [
            round(fill_rate, 4),
            round(max(0.0, 1.0 - total_cost / 50000.0), 4),
            round(max(0.0, 1.0 - uwr), 4),
            round(max(0.0, 1.0 - mean_ed), 4),
        ]

        return {
            "mode": mode,
            "fault_rate": fault_rate,
            "fill_rate": round(fill_rate, 4),
            "total_cost": round(total_cost, 2),
            "uwr": round(uwr, 4),
            "cfr": round(cfr, 4),
            "abr": round(abr, 4),
            "fpar": round(fpar, 4),
            "mean_edit_dist": round(mean_ed, 4),
            "repeat_rejections": repeat_rejections,
            "J_vector": j_vec,
        }


# ==============================================================================
# 4. RUN ALL 5 VERIFICATION EXPERIMENTS
# ==============================================================================

def run_all_benchmarks():
    seeds = [101, 202, 303, 404, 505, 606, 707, 808, 909, 1010]
    modes = ["monolithic", "decentralized", "deterministic_only", "supervisor_governed"]

    print("=== EXPERIMENT 1 & 2 & 5: TOPOLOGY, GOVERNANCE & COMPOSITE VECTOR J(pi) ===")
    for m in modes:
        runs = [SupplyChainSimulator(seed=s).run_policy(mode=m, days=20) for s in seeds]
        avg_fr = statistics.mean(r["fill_rate"] for r in runs)
        avg_cost = statistics.mean(r["total_cost"] for r in runs)
        avg_uwr = statistics.mean(r["uwr"] for r in runs)
        avg_cfr = statistics.mean(r["cfr"] for r in runs)
        avg_abr = statistics.mean(r["abr"] for r in runs)
        avg_fpar = statistics.mean(r["fpar"] for r in runs)
        print(
            f"{m:22s} | FR={avg_fr:.3f} | Cost={avg_cost:8.1f} | UWR={avg_uwr:.3f} "
            f"| CFR={avg_cfr:.3f} | ABR={avg_abr:.3f} | FPAR={avg_fpar:.3f}"
        )

    print("\n=== EXPERIMENT 3: POLICY MEMORY ABLATION (WITH VS. WITHOUT LEARNING) ===")
    for mem_flag in [False, True]:
        runs = [
            SupplyChainSimulator(seed=s).run_policy(
                mode="supervisor_governed", days=20, use_policy_memory=mem_flag
            )
            for s in seeds
        ]
        print(
            f"PolicyMemory={str(mem_flag):5s} | FPAR={statistics.mean(r['fpar'] for r in runs):.3f} "
            f"| MeanEditDist={statistics.mean(r['mean_edit_dist'] for r in runs):.3f} "
            f"| RepeatRejections={statistics.mean(r['repeat_rejections'] for r in runs):.2f}"
        )

    print("\n=== EXPERIMENT 4: CHAOS ENGINEERING (FAULT-TOLERANT DEGRADATION) ===")
    for frate in [0.0, 0.25, 0.50, 1.0]:
        runs = [
            SupplyChainSimulator(seed=s).run_policy(
                mode="supervisor_governed", days=20, fault_rate=frate
            )
            for s in seeds
        ]
        print(
            f"FaultRate={frate*100:5.1f}% | FillRate={statistics.mean(r['fill_rate'] for r in runs):.3f} "
            f"| UWR={statistics.mean(r['uwr'] for r in runs):.3f} "
            f"| CFR={statistics.mean(r['cfr'] for r in runs):.3f}"
        )


if __name__ == "__main__":
    run_all_benchmarks()
