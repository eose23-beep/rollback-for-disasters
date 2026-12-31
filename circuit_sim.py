"""Clean-room MNA analog circuit simulator and physical invariant verifier."""
from __future__ import annotations

from dataclasses import dataclass
import sys
import numpy as np


@dataclass(frozen=True)
class Comp:
    kind: str  # 'R', 'C', 'L', 'V', 'OP'
    name: str
    n1: int
    n2: int
    val: float = 0.0
    n3: int = 0       # Op-amp output node
    ac: float = 0.0   # AC source amplitude (V)
    limit: float = 0.25  # Resistor max power (W) or Op-amp rail (V)


@dataclass(frozen=True)
class Spec:
    in_node: int
    out_node: int
    dc_gain: float | None = None
    ac_gain: float | None = None
    fc_hz: float | None = None
    f0_hz: float | None = None
    tol: float = 0.05
    p_margin: float = 0.80


class Circuit:
    def __init__(self, comps: list[Comp]) -> None:
        self.comps = comps
        self.n_nodes = max(max(c.n1, c.n2, c.n3) for c in comps)

    def solve(self, freq: float = 0.0) -> tuple[np.ndarray, float]:
        n = self.n_nodes
        branches = [c for c in self.comps if c.kind in ("V", "L", "OP")]
        dim = n + len(branches)
        a = np.zeros((dim, dim), dtype=np.complex128)
        z = np.zeros(dim, dtype=np.complex128)

        def stamp_g(n1: int, n2: int, y: complex) -> None:
            if n1 > 0:
                a[n1 - 1, n1 - 1] += y
            if n2 > 0:
                a[n2 - 1, n2 - 1] += y
            if n1 > 0 and n2 > 0:
                a[n1 - 1, n2 - 1] -= y
                a[n2 - 1, n1 - 1] -= y

        b_idx = n
        w = 2.0 * np.pi * freq
        for c in self.comps:
            if c.kind == "R":
                stamp_g(c.n1, c.n2, 1.0 / c.val)
            elif c.kind == "C" and freq > 0.0:
                stamp_g(c.n1, c.n2, 1j * w * c.val)
            elif c.kind == "L":
                if c.n1 > 0:
                    a[c.n1 - 1, b_idx] += 1.0
                    a[b_idx, c.n1 - 1] += 1.0
                if c.n2 > 0:
                    a[c.n2 - 1, b_idx] -= 1.0
                    a[b_idx, c.n2 - 1] -= 1.0
                a[b_idx, b_idx] -= 1j * w * c.val
                b_idx += 1
            elif c.kind == "V":
                if c.n1 > 0:
                    a[c.n1 - 1, b_idx] += 1.0
                    a[b_idx, c.n1 - 1] += 1.0
                if c.n2 > 0:
                    a[c.n2 - 1, b_idx] -= 1.0
                    a[b_idx, c.n2 - 1] -= 1.0
                z[b_idx] = c.ac if freq > 0.0 else c.val
                b_idx += 1
            elif c.kind == "OP":
                if c.n3 > 0:
                    a[c.n3 - 1, b_idx] += 1.0
                if c.n1 > 0:
                    a[b_idx, c.n1 - 1] += 1.0
                if c.n2 > 0:
                    a[b_idx, c.n2 - 1] -= 1.0
                b_idx += 1

        x = np.linalg.solve(a, z)
        res = float(np.max(np.abs((a @ x - z)[:n]))) if n > 0 else 0.0
        return np.concatenate(([0.0j], x[:n])), res


def verify(ckt: Circuit, spec: Spec) -> tuple[bool, dict[str, float], list[str]]:
    v_dc, res_dc = ckt.solve(0.0)
    ac_freq = spec.f0_hz or spec.fc_hz or 1000.0
    v_ac, res_ac = ckt.solve(ac_freq)
    kcl_res = max(res_dc, res_ac)
    fails: list[str] = []
    metrics: dict[str, float] = {"kcl_res": kcl_res}

    if kcl_res >= 1e-9:
        fails.append(f"kcl={kcl_res:.2e}")

    max_p_ratio = 0.0
    for c in ckt.comps:
        if c.kind == "R":
            p_dc = abs(v_dc[c.n1] - v_dc[c.n2]) ** 2 / c.val
            p_ac = 0.5 * abs(v_ac[c.n1] - v_ac[c.n2]) ** 2 / c.val
            ratio = (p_dc + p_ac) / c.limit
            max_p_ratio = max(max_p_ratio, ratio)
            if ratio > spec.p_margin:
                fails.append(f"{c.name}_pwr={ratio:.2f}")
        elif c.kind == "OP":
            v_peak = abs(v_dc[c.n3].real) + abs(v_ac[c.n3])
            if v_peak >= c.limit:
                fails.append(f"{c.name}_rail={v_peak:.2f}V")
    metrics["max_p_ratio"] = max_p_ratio

    err = 0.0
    if spec.dc_gain is not None:
        got = float((v_dc[spec.out_node] / v_dc[spec.in_node]).real)
        err = max(err, abs(got - spec.dc_gain) / abs(spec.dc_gain))
        if err > spec.tol:
            fails.append(f"dc_gain={got:.3f}")
    if spec.ac_gain is not None:
        got = float(abs(v_ac[spec.out_node] / v_ac[spec.in_node]))
        e = abs(got - spec.ac_gain) / abs(spec.ac_gain)
        err = max(err, e)
        if e > spec.tol:
            fails.append(f"ac_gain={got:.3f}")
    if spec.fc_hz is not None:
        freqs = np.geomspace(10.0, 1e5, 800)
        h = np.array([abs(ckt.solve(f)[0][spec.out_node] / ckt.solve(f)[0][spec.in_node]) for f in freqs])
        target_h = h[0] / np.sqrt(2.0)
        idx = int(np.argmin(np.abs(h - target_h)))
        got_fc = float(freqs[idx])
        e = abs(got_fc - spec.fc_hz) / spec.fc_hz
        err = max(err, e)
        if e > spec.tol:
            fails.append(f"fc={got_fc:.1f}Hz")
    if spec.f0_hz is not None:
        freqs = np.geomspace(100.0, 1e5, 800)
        h = np.array([abs(ckt.solve(f)[0][spec.out_node] / ckt.solve(f)[0][spec.in_node]) for f in freqs])
        got_f0 = float(freqs[int(np.argmax(h))])
        e = abs(got_f0 - spec.f0_hz) / spec.f0_hz
        err = max(err, e)
        if e > spec.tol:
            fails.append(f"f0={got_f0:.1f}Hz")

    metrics["rel_err"] = err
    return len(fails) == 0, metrics, fails


def build_benchmarks() -> list[tuple[str, Circuit, Circuit, Spec]]:
    return [
        (
            "1_VoltDivider_Pwr",
            Circuit([Comp("V", "V1", 1, 0, 12.0), Comp("R", "R1", 1, 2, 200.0), Comp("R", "R2", 2, 0, 100.0)]),
            Circuit([Comp("V", "V1", 1, 0, 12.0), Comp("R", "R1", 1, 2, 2000.0), Comp("R", "R2", 2, 0, 1000.0)]),
            Spec(in_node=1, out_node=2, dc_gain=1.0 / 3.0),
        ),
        (
            "2_RC_LowPass_Fc",
            Circuit([Comp("V", "V1", 1, 0, 0.0, ac=1.0), Comp("R", "R1", 1, 2, 1000.0), Comp("C", "C1", 2, 0, 1e-6)]),
            Circuit([Comp("V", "V1", 1, 0, 0.0, ac=1.0), Comp("R", "R1", 1, 2, 1000.0), Comp("C", "C1", 2, 0, 159.15e-9)]),
            Spec(in_node=1, out_node=2, fc_hz=1000.0),
        ),
        (
            "3_RLC_BandPass_F0",
            Circuit([Comp("V", "V1", 1, 0, 0.0, ac=1.0), Comp("L", "L1", 1, 2, 10e-3), Comp("C", "C1", 2, 3, 1e-6), Comp("R", "R1", 3, 0, 100.0)]),
            Circuit([Comp("V", "V1", 1, 0, 0.0, ac=1.0), Comp("L", "L1", 1, 2, 10e-3), Comp("C", "C1", 2, 3, 101.32e-9), Comp("R", "R1", 3, 0, 100.0)]),
            Spec(in_node=1, out_node=3, f0_hz=5000.0),
        ),
        (
            "4_InvOpAmp_Rail",
            Circuit([Comp("V", "V1", 1, 0, 2.0, ac=0.5), Comp("R", "Rin", 1, 2, 1000.0), Comp("R", "Rf", 2, 3, 10000.0), Comp("OP", "U1", 0, 2, n3=3, limit=12.0)]),
            Circuit([Comp("V", "V1", 1, 0, 2.0, ac=0.5), Comp("R", "Rin", 1, 2, 1000.0), Comp("R", "Rf", 2, 3, 4000.0), Comp("OP", "U1", 0, 2, n3=3, limit=12.0)]),
            Spec(in_node=1, out_node=3, dc_gain=-4.0, ac_gain=4.0),
        ),
        (
            "5_NonInvOpAmp_Gain",
            Circuit([Comp("V", "V1", 1, 0, 1.0, ac=1.0), Comp("OP", "U1", 1, 2, n3=3, limit=15.0), Comp("R", "Rf", 3, 2, 1000.0), Comp("R", "Rg", 2, 0, 1000.0)]),
            Circuit([Comp("V", "V1", 1, 0, 1.0, ac=1.0), Comp("OP", "U1", 1, 2, n3=3, limit=15.0), Comp("R", "Rf", 3, 2, 2000.0), Comp("R", "Rg", 2, 0, 1000.0)]),
            Spec(in_node=1, out_node=3, dc_gain=3.0, ac_gain=3.0),
        ),
    ]


def run_self_test() -> int:
    benches = build_benchmarks()
    base_pass, fix_pass = 0, 0
    base_errs, fix_errs = [], []
    print(f"{'Benchmark':<20} | {'Before':<6} | {'Err%':>6} | {'After':<6} | {'Err%':>6} | {'Baseline Violations'}")
    print("-" * 82)
    for name, flawed, fixed, spec in benches:
        ok0, m0, f0 = verify(flawed, spec)
        ok1, m1, f1 = verify(fixed, spec)
        base_pass += int(ok0)
        fix_pass += int(ok1)
        base_errs.append(m0["rel_err"] * 100.0)
        fix_errs.append(m1["rel_err"] * 100.0)
        assert not ok0, f"Expected baseline {name} to fail"
        assert ok1, f"Expected fixed {name} to pass, got {f1}"
        print(f"{name:<20} | {'PASS' if ok0 else 'FAIL':<6} | {m0['rel_err']*100:6.2f} | {'PASS' if ok1 else 'FAIL':<6} | {m1['rel_err']*100:6.2f} | {', '.join(f0)}")

    n = len(benches)
    print("-" * 82)
    print(f"Pass rate: {base_pass}/{n} ({100*base_pass/n:.0f}%) -> {fix_pass}/{n} ({100*fix_pass/n:.0f}%) | Mean target error: {np.mean(base_errs):.2f}% -> {np.mean(fix_errs):.2f}%")
    return 0


if __name__ == "__main__":
    sys.exit(run_self_test())
