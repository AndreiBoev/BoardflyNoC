#!/usr/bin/env python3
"""Boardfly 4×8×32 → anynet → BookSim.

Иерархия: K4 на плате, K8+matching по меди в группе, K32+matching по OCS.
Бюджет платы: 8 copper + 4 OCS. K32 даёт 31 оптический линк/группу;
16-й matching параллельных OCS заполняет 32-й порт → ровно 4 OCS/плату, 1/чип.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOKSIM = ROOT / "booksim2" / "src" / "booksim"
OUT = ROOT / "experiments"

BB, GROUP_BBS, GROUPS = 4, 8, 32
N = BB * GROUP_BBS * GROUPS  # 1024
CHIPS_PER_GROUP = BB * GROUP_BBS  # 32
INJECTION_RATE = 0.02

# Свип не меняет граф: те же четыре профиля и тот же конфиг, другой injection_rate.
# accepted ещё равен injection, пока прогон сошёлся и accepted >= (1 - TOL) * inj.
SATURATION_TOL = 0.01
SWEEP_RATES: dict[str, tuple[float, ...]] = {
    "random": (0.01, 0.02, 0.05, 0.10, 0.20, 0.30, 0.35, 0.39, 0.40),
    "bitreverse": (0.01, 0.02, 0.05, 0.07, 0.08, 0.10),
    "tornado": (0.01, 0.02, 0.03, 0.04, 0.05),
    "hotspot": (0.01, 0.02, 0.03, 0.04),
}

# Профили — штатные паттерны BookSim (src/traffic.cpp), inj общий.
# random:     uniform, dest = RandomInt(N-1) (включая себя).
# bitreverse: bitrev, разворот 10 бит id (N=1024=2^10).
# tornado:    две base-32 цифры id (чип в группе, группа), сдвиг каждой на 15.
#             BookSim: (digit + (k+1)/2 - 1) mod k, k=32, n=2, xr=1.
# hotspot:    весь трафик равномерно на чип 0 платы 0 каждой группы
#             (узлы 0,32,…,992) — 32 приёмника, равные веса.
TORNADO_K, TORNADO_DIMS = 32, 2
HOTSPOT_NODES = tuple(g * CHIPS_PER_GROUP for g in range(GROUPS))

COPPER_PORTS_PER_BOARD = 8
OCS_PORTS_PER_BOARD = 4
# Слот параллельного OCS (после 31 пира K32): board 7, chip 3.
PARALLEL_OCS_SLOT = CHIPS_PER_GROUP - 1

# K4·boards + (K8+cu-match)·groups + (K32 + OCS-match)
EXPECTED_LINKS = (
    GROUPS * GROUP_BBS * 6
    + GROUPS * (28 + 4)
    + GROUPS * (GROUPS - 1) // 2
    + GROUPS // 2
)
EXPECTED_DIAMETER = 7
EXPECTED_MEAN_DEGREE = 2 * EXPECTED_LINKS / N  # 6.0

CFG = """\
topology = anynet;
routing_function = min;
traffic = {traffic};
use_read_write = 0;
sim_type = latency;
warmup_periods = 1;
sample_period = 400;
max_samples = 3;
sim_count = 1;
seed = 1;
num_vcs = 16;
vc_buf_size = 8;
wait_for_tail_credit = 0;
vc_allocator = islip;
sw_allocator = islip;
alloc_iters = 2;
credit_delay = 1;
routing_delay = 0;
vc_alloc_delay = 1;
sw_alloc_delay = 1;
st_final_delay = 1;
input_speedup = 1;
output_speedup = 1;
internal_speedup = 1.0;
packet_size = 1;
priority = none;
print_csv_results = 1;
deadlock_warn_timeout = 4096;
latency_thres = 2000.0;
include_queuing = 1;
pair_stats = 0;
network_file = {network_file};
injection_rate = {injection_rate};
"""


def chip(group: int, bb: int, c: int) -> int:
    return (group * GROUP_BBS + bb) * BB + c


def decode(node: int) -> tuple[int, int, int]:
    c = node % BB
    t = node // BB
    return t // GROUP_BBS, t % GROUP_BBS, c


def ocs_slot(idx: int) -> tuple[int, int]:
    """Слот 0..31 → (плата, чип)."""
    return idx % GROUP_BBS, idx // GROUP_BBS


def ocs_endpoint(local: int, remote: int) -> tuple[int, int]:
    """Эндпоинт K32: индекс пира среди |G|-1 соседей."""
    idx = remote if remote < local else remote - 1
    return ocs_slot(idx)


def boardfly_edges() -> set[tuple[int, int]]:
    edges: set[tuple[int, int]] = set()

    def link(a: int, b: int) -> None:
        if a == b:
            raise ValueError("self-loop")
        edges.add((a, b) if a < b else (b, a))

    for g in range(GROUPS):
        # K4 на плате
        for bb in range(GROUP_BBS):
            for a in range(BB):
                for b in range(a + 1, BB):
                    link(chip(g, bb, a), chip(g, bb, b))

        # K8 по меди (7 портов/плату)
        for i in range(GROUP_BBS):
            for j in range(i + 1, GROUP_BBS):
                link(chip(g, i, j % BB), chip(g, j, i % BB))

        # 8-й copper: diametric matching через центр — (0,4)(1,5)(2,6)(3,7).
        # K8 уже даёт i↔i+4 на чипах i%4; параллель — на (i%4+1)%4.
        for i in range(GROUP_BBS // 2):
            j = i + GROUP_BBS // 2
            c = (i % BB + 1) % BB
            link(chip(g, i, c), chip(g, j, c))

    # K32 по OCS
    for p in range(GROUPS):
        for q in range(p + 1, GROUPS):
            bp, cp = ocs_endpoint(p, q)
            bq, cq = ocs_endpoint(q, p)
            link(chip(p, bp, cp), chip(q, bq, cq))

    # Параллельный OCS: pairs (0,1)…(30,31) на свободном слоте
    bp, cp = ocs_slot(PARALLEL_OCS_SLOT)
    for p in range(0, GROUPS, 2):
        link(chip(p, bp, cp), chip(p + 1, bp, cp))

    return edges


def port_budget(edges: set[tuple[int, int]]) -> dict:
    copper: Counter[tuple[int, int]] = Counter()
    optical_board: Counter[tuple[int, int]] = Counter()
    optical_chip: Counter[int] = Counter()
    for u, v in edges:
        gu, bu, _ = decode(u)
        gv, bv, _ = decode(v)
        if gu == gv and bu == bv:
            continue
        if gu == gv:
            copper[(gu, bu)] += 1
            copper[(gv, bv)] += 1
        else:
            optical_board[(gu, bu)] += 1
            optical_board[(gv, bv)] += 1
            optical_chip[u] += 1
            optical_chip[v] += 1

    boards = [(g, b) for g in range(GROUPS) for b in range(GROUP_BBS)]
    cu = [copper[b] for b in boards]
    opt = [optical_board[b] for b in boards]
    return {
        "copper_min": min(cu),
        "copper_max": max(cu),
        "optical_min": min(opt),
        "optical_max": max(opt),
        "optical_mean": sum(opt) / len(opt),
        "chip_optical_max": max(optical_chip[i] for i in range(N)),
        "group_optical": [
            sum(optical_board[(g, b)] for b in range(GROUP_BBS)) for g in range(GROUPS)
        ],
    }


def metrics(n: int, edges: set[tuple[int, int]]) -> dict:
    adj: list[list[int]] = [[] for _ in range(n)]
    for u, v in edges:
        adj[u].append(v)
        adj[v].append(u)
    degrees = [len(row) for row in adj]
    hop_sum = hop_pairs = diameter = 0
    for src in range(n):
        dist = [-1] * n
        dist[src] = 0
        q: deque[int] = deque([src])
        while q:
            u = q.popleft()
            for v in adj[u]:
                if dist[v] < 0:
                    dist[v] = dist[u] + 1
                    q.append(v)
        if min(dist) < 0:
            raise SystemExit(f"граф несвязный от {src}")
        diameter = max(diameter, max(dist))
        for d in dist:
            if d > 0:
                hop_sum += d
                hop_pairs += 1
    return {
        "n": n,
        "links": len(edges),
        "min_degree": min(degrees),
        "max_degree": max(degrees),
        "mean_degree": sum(degrees) / n,
        "diameter": diameter,
        "asp": hop_sum / hop_pairs,
    }


def write_anynet(path: Path, n: int, edges: set[tuple[int, int]]) -> None:
    neigh: list[list[int]] = [[] for _ in range(n)]
    for u, v in edges:
        neigh[u].append(v)
        neigh[v].append(u)
    lines = []
    for router in range(n):
        parts = [f"router {router}", f"node {router}"]
        for other in sorted(neigh[router]):
            parts.append(f"router {other} 1")
        lines.append(" ".join(parts))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def parse_stats(output: str) -> dict:
    """Последнее значение каждой метрики.

    У сошедшегося прогона это сводка Overall. Если BookSim оборвал симуляцию
    по latency_thres, сводки нет — остаётся последний напечатанный сэмпл.
    """
    marker = "====== Overall Traffic Statistics ======"

    def last(label: str) -> float | None:
        found = re.findall(rf"{re.escape(label)}\s*=\s*([0-9.eE+-]+)", output)
        return float(found[-1]) if found else None

    unstable = "Aborting simulation" in output or "Simulation unstable" in output
    return {
        "latency": last("Packet latency average"),
        "hops": last("Hops average"),
        "accepted": last("Accepted flit rate average"),
        "completed": marker in output and not unstable,
        "unstable": unstable or marker not in output,
    }


def keeps_up(accepted: float | None, rate: float, completed: bool) -> bool:
    return bool(
        completed
        and accepted is not None
        and accepted >= (1.0 - SATURATION_TOL) * rate
    )


def run_booksim(cfg: Path, log: Path) -> str:
    try:
        proc = subprocess.run(
            [str(BOOKSIM), str(cfg)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        output = stdout + (("\n" + stderr) if stderr else "") + "\nTIMEOUT\n"
    log.write_text(output, encoding="utf-8")
    return output


def format_row(name: str, rate: float, stats: dict) -> str:
    latency = f"{stats['latency']:.3f}" if stats["latency"] is not None else "—"
    hops = f"{stats['hops']:.3f}" if stats["hops"] is not None else "—"
    accepted = f"{stats['accepted']:.4f}" if stats["accepted"] is not None else "—"
    if stats["latency"] is None or stats["accepted"] is None:
        state = "failed"
    elif not stats["completed"]:
        state = "unstable"
    elif keeps_up(stats["accepted"], rate, True):
        state = "ok"
    else:
        state = "behind"
    return (
        f"{name:<10} inj={rate:.2f} latency={latency} "
        f"hops={hops} accepted={accepted} {state}"
    )


def bitrev_dest(source: int, nodes: int = N) -> int:
    """BookSim BitRevTrafficPattern: разворот бит id."""
    result = 0
    width = nodes
    while width > 1:
        result = (result << 1) | (source & 1)
        source >>= 1
        width >>= 1
    return result


def tornado_dest(source: int, k: int = TORNADO_K, dims: int = TORNADO_DIMS) -> int:
    """BookSim TornadoTrafficPattern при xr=1."""
    shift = (k + 1) // 2 - 1
    offset = 1
    result = 0
    for _ in range(dims):
        result += offset * (((source // offset) % k + shift) % k)
        offset *= k
    return result


def traffic_patterns() -> list[tuple[str, str]]:
    """Имя профиля → строка traffic= BookSim.

    tokenize_str режет список только по запятым внутри одной пары скобок,
    поэтому k,n,xr — один список, а узлы hotspot — вложенный.
    """
    nodes = ",".join(str(node) for node in HOTSPOT_NODES)
    tornado = f"tornado({{{TORNADO_K},{TORNADO_DIMS},1}})"
    hotspot = f"hotspot({{{{{nodes}}}}})"
    return [
        ("random", "uniform"),
        ("bitreverse", "bitrev"),
        ("tornado", tornado),
        ("hotspot", hotspot),
    ]


def check_patterns() -> None:
    if N & (N - 1):
        raise SystemExit(f"bitrev требует степень двойки, N={N}")
    if TORNADO_K**TORNADO_DIMS != N:
        raise SystemExit(f"tornado: {TORNADO_K}^{TORNADO_DIMS} != {N}")
    for name, dest_of in (
        ("bitreverse", bitrev_dest),
        ("tornado", tornado_dest),
    ):
        seen = {dest_of(src) for src in range(N)}
        if seen != set(range(N)):
            raise SystemExit(f"{name}: не биекция на 0..{N - 1}")
    if len(set(HOTSPOT_NODES)) != len(HOTSPOT_NODES) or any(
        node < 0 or node >= N for node in HOTSPOT_NODES
    ):
        raise SystemExit("hotspot: узлы вне 0..N-1 или с повторами")


def check_invariants(m: dict, ports: dict) -> None:
    if (
        m["n"] != N
        or m["diameter"] != EXPECTED_DIAMETER
        or m["links"] != EXPECTED_LINKS
        or abs(m["mean_degree"] - EXPECTED_MEAN_DEGREE) > 0.02
    ):
        raise SystemExit(
            f"инварианты: ожидали n={N}, diam={EXPECTED_DIAMETER}, "
            f"links={EXPECTED_LINKS}, mean≈{EXPECTED_MEAN_DEGREE:.3f}; "
            f"получено n={m['n']}, diam={m['diameter']}, links={m['links']}, "
            f"mean={m['mean_degree']:.3f}"
        )
    if ports["copper_min"] != COPPER_PORTS_PER_BOARD or ports["copper_max"] != COPPER_PORTS_PER_BOARD:
        raise SystemExit(
            f"copper: ожидали {COPPER_PORTS_PER_BOARD}, "
            f"получено {ports['copper_min']}-{ports['copper_max']}"
        )
    if ports["optical_min"] != OCS_PORTS_PER_BOARD or ports["optical_max"] != OCS_PORTS_PER_BOARD:
        raise SystemExit(
            f"OCS: ожидали {OCS_PORTS_PER_BOARD} на плату, "
            f"получено {ports['optical_min']}-{ports['optical_max']}"
        )
    if ports["chip_optical_max"] > 1:
        raise SystemExit("на чипе должен быть ≤1 оптический порт")
    if any(n != CHIPS_PER_GROUP for n in ports["group_optical"]):
        raise SystemExit(f"у группы должно быть ровно {CHIPS_PER_GROUP} OCS-портов")


def prepare() -> Path:
    if not BOOKSIM.exists():
        raise SystemExit(f"Нет {BOOKSIM}. Соберите: make booksim")

    graph = boardfly_edges()
    m = metrics(N, graph)
    ports = port_budget(graph)
    print(
        f"n={m['n']} deg={m['min_degree']}-{m['max_degree']} "
        f"mean={m['mean_degree']:.3f} diam={m['diameter']} "
        f"asp={m['asp']:.3f} links={m['links']}",
        flush=True,
    )
    check_invariants(m, ports)
    check_patterns()

    OUT.mkdir(parents=True, exist_ok=True)
    anynet = OUT / "boardfly.anynet"
    write_anynet(anynet, N, graph)
    return anynet


def baseline(anynet: Path) -> None:
    for name, traffic in traffic_patterns():
        cfg = OUT / f"booksim-{name}.cfg"
        cfg.write_text(
            CFG.format(
                network_file=anynet,
                injection_rate=INJECTION_RATE,
                traffic=traffic,
            ),
            encoding="utf-8",
        )
        output = run_booksim(cfg, OUT / f"booksim-{name}.log")
        stats = parse_stats(output)
        if not stats["completed"] or stats["latency"] is None or stats["hops"] is None:
            raise SystemExit(f"BookSim ({name}) не завершился, см. {OUT / f'booksim-{name}.log'}")
        print(
            f"{name:<10} inj={INJECTION_RATE:.2f} "
            f"latency={stats['latency']:.3f} hops={stats['hops']:.3f} "
            f"accepted={stats['accepted']:.3f}",
            flush=True,
        )


def sweep_one(anynet: Path, name: str, traffic: str, rate: float) -> tuple[str, float, dict]:
    sweep_dir = OUT / "sweep"
    sweep_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{name}-{rate:.4f}"
    cfg = sweep_dir / f"{tag}.cfg"
    cfg.write_text(
        CFG.format(
            network_file=anynet,
            injection_rate=f"{rate:.4f}",
            traffic=traffic,
        ),
        encoding="utf-8",
    )
    output = run_booksim(cfg, sweep_dir / f"{tag}.log")
    return name, rate, parse_stats(output)


def sweep(anynet: Path) -> None:
    patterns = dict(traffic_patterns())
    jobs = [
        (name, patterns[name], rate)
        for name, _ in traffic_patterns()
        for rate in SWEEP_RATES[name]
    ]
    workers = min(4, os.cpu_count() or 1)
    rows: list[tuple[str, float, dict]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(sweep_one, anynet, name, traffic, rate) for name, traffic, rate in jobs]
        for fut in as_completed(futures):
            row = fut.result()
            rows.append(row)
            print(format_row(*row), flush=True)

    order = {name: i for i, (name, _) in enumerate(traffic_patterns())}
    rows.sort(key=lambda row: (order[row[0]], row[1]))
    print(flush=True)
    for row in rows:
        print(format_row(*row), flush=True)
    print(flush=True)
    missing = False
    for name, _ in traffic_patterns():
        last_equal: float | None = None
        first_behind: float | None = None
        for name_, rate, stats in rows:
            if name_ != name:
                continue
            if stats["accepted"] is None or stats["latency"] is None:
                missing = True
                if first_behind is None:
                    first_behind = rate
                continue
            if keeps_up(stats["accepted"], rate, stats["completed"]):
                if first_behind is None:
                    last_equal = rate
            elif first_behind is None:
                first_behind = rate
        last = f"{last_equal:.2f}" if last_equal is not None else "—"
        first = f"{first_behind:.2f}" if first_behind is not None else "выше сетки"
        print(f"{name:<10} last_equal={last} first_behind={first}", flush=True)
    if missing:
        raise SystemExit("свип: нет статистики, см. experiments/sweep/")


def main() -> None:
    if len(sys.argv) > 1 and (len(sys.argv) != 2 or sys.argv[1] != "sweep"):
        raise SystemExit("использование: boardfly.py [sweep]")
    anynet = prepare()
    if len(sys.argv) > 1:
        sweep(anynet)
    else:
        baseline(anynet)


if __name__ == "__main__":
    main()
