#!/usr/bin/env python3
"""Boardfly 4×8×17: граф → anynet → BookSim.

17 групп × 32 чипа = 544. K17 даёт ровно 16 OCS/группу =
2 на плату при укладке по индексу пира (без «дырки» 31/32).
Порты платы (Google deep dive): 8 copper + ≤4 OCS.
K8 даёт 7 медных рёбер; восьмой copper — perfect matching.
"""

from __future__ import annotations

import re
import subprocess
from collections import Counter, deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOKSIM = ROOT / "booksim2" / "src" / "booksim"
OUT = ROOT / "experiments"

BB, GROUP_BBS, GROUPS = 4, 8, 17
N = BB * GROUP_BBS * GROUPS  # 544
INJECTION_RATE = 0.02

COPPER_PORTS_PER_BOARD = 8
OCS_PORTS_PER_BOARD = 4
# K17 → 16 линков/группу; round-robin по платам → ровно 2 OCS на плату.
OCS_PORTS_USED_PER_BOARD = (GROUPS - 1) // GROUP_BBS  # 2

CFG = """\
topology = anynet;
routing_function = min;
traffic = uniform;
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


def ocs_endpoint(local_group: int, remote_group: int) -> tuple[int, int]:
    """Индекс пира → (плата, чип): равномерно по всем |G|-1 связям."""
    idx = remote_group if remote_group < local_group else remote_group - 1
    return idx % GROUP_BBS, idx // GROUP_BBS


def boardfly_edges() -> set[tuple[int, int]]:
    edges: set[tuple[int, int]] = set()

    def link(a: int, b: int) -> None:
        if a == b:
            raise ValueError("self-loop")
        edges.add((a, b) if a < b else (b, a))

    for g in range(GROUPS):
        # BB: K4 на плате
        for bb in range(GROUP_BBS):
            for a in range(BB):
                for b in range(a + 1, BB):
                    link(chip(g, bb, a), chip(g, bb, b))

        # Group: K8 по меди — одно ребро на пару плат (7 портов/плату)
        for i in range(GROUP_BBS):
            for j in range(i + 1, GROUP_BBS):
                link(chip(g, i, j % BB), chip(g, j, i % BB))

        # 8-й copper-порт: perfect matching параллельных линков на других чипах
        for i in range(0, GROUP_BBS, 2):
            j = i + 1
            ci = (j % BB + 1) % BB
            cj = (i % BB + 1) % BB
            link(chip(g, i, ci), chip(g, j, cj))

    # Pod: K17 через OCS. Эндпоинт по индексу пира → ровно 2 OCS/плату, ≤1/чип.
    for p in range(GROUPS):
        for q in range(p + 1, GROUPS):
            bp, cp = ocs_endpoint(p, q)
            bq, cq = ocs_endpoint(q, p)
            link(chip(p, bp, cp), chip(q, bq, cq))

    return edges


def port_budget(edges: set[tuple[int, int]]) -> dict:
    copper = Counter()
    optical_board = Counter()
    optical_chip = Counter()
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
    marker = "====== Overall Traffic Statistics ======"
    text = output.split(marker, 1)[1] if marker in output else output

    def grab(label: str) -> float | None:
        match = re.search(rf"{re.escape(label)}\s*=\s*([0-9.eE+-]+)", text)
        return float(match.group(1)) if match else None

    return {
        "latency": grab("Packet latency average"),
        "hops": grab("Hops average"),
        "accepted": grab("Accepted flit rate average"),
        "completed": marker in output,
    }


def main() -> None:
    if not BOOKSIM.exists():
        raise SystemExit(f"Нет {BOOKSIM}. Соберите: make booksim")

    if (GROUPS - 1) % GROUP_BBS != 0:
        raise SystemExit("для равномерной оптики |G|-1 должно делиться на число плат")
    if OCS_PORTS_USED_PER_BOARD > OCS_PORTS_PER_BOARD:
        raise SystemExit("OCS на плату превышает бюджет 4")
    if OCS_PORTS_USED_PER_BOARD > BB:
        raise SystemExit("OCS на плату превышает число чипов (нужно >1 OCS/чип)")

    graph = boardfly_edges()
    m = metrics(N, graph)
    ports = port_budget(graph)
    print(
        f"n={m['n']} deg={m['min_degree']}-{m['max_degree']} "
        f"mean={m['mean_degree']:.3f} diam={m['diameter']} "
        f"asp={m['asp']:.3f} links={m['links']}",
        flush=True,
    )
    print(
        f"ports copper={ports['copper_min']}-{ports['copper_max']} "
        f"ocs={ports['optical_min']}-{ports['optical_max']} "
        f"(mean {ports['optical_mean']:.3f}) chip_ocs≤{ports['chip_optical_max']}",
        flush=True,
    )

    expected_links = (
        GROUPS * GROUP_BBS * 6  # K4 per board
        + GROUPS * (28 + 4)  # K8 + copper matching per group
        + GROUPS * (GROUPS - 1) // 2  # K_G optical
    )
    expected_mean = 2 * expected_links / N
    if (
        m["n"] != N
        or m["diameter"] != 7
        or m["links"] != expected_links
        or abs(m["mean_degree"] - expected_mean) > 0.02
    ):
        raise SystemExit(
            f"инварианты Boardfly не сошлись "
            f"(ожидались n={N}, diam=7, links={expected_links}, mean≈{expected_mean:.3f}; "
            f"получено n={m['n']}, diam={m['diameter']}, links={m['links']}, "
            f"mean={m['mean_degree']:.3f})"
        )
    if ports["copper_min"] != COPPER_PORTS_PER_BOARD or ports["copper_max"] != COPPER_PORTS_PER_BOARD:
        raise SystemExit(
            f"copper-бюджет платы: ожидалось {COPPER_PORTS_PER_BOARD}, "
            f"получено {ports['copper_min']}-{ports['copper_max']}"
        )
    if (
        ports["optical_min"] != OCS_PORTS_USED_PER_BOARD
        or ports["optical_max"] != OCS_PORTS_USED_PER_BOARD
    ):
        raise SystemExit(
            f"OCS должны быть равномерны: ожидали {OCS_PORTS_USED_PER_BOARD} на плату, "
            f"получено {ports['optical_min']}-{ports['optical_max']}"
        )
    if ports["chip_optical_max"] > 1:
        raise SystemExit("на чипе должен быть не больше одного оптического порта")
    if any(n != GROUPS - 1 for n in ports["group_optical"]):
        raise SystemExit(f"у группы должно быть ровно |G|-1 оптических линков (K{GROUPS})")

    OUT.mkdir(parents=True, exist_ok=True)
    anynet = OUT / "boardfly.anynet"
    write_anynet(anynet, N, graph)

    cfg = OUT / "booksim.cfg"
    cfg.write_text(
        CFG.format(network_file=anynet, injection_rate=INJECTION_RATE),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [str(BOOKSIM), str(cfg)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=420,
        check=False,
    )
    log = OUT / "booksim.log"
    output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    log.write_text(output, encoding="utf-8")
    stats = parse_stats(output)
    if not stats["completed"] or stats["latency"] is None:
        raise SystemExit(f"BookSim не завершился, см. {log}")
    print(
        f"inj={INJECTION_RATE:.2f} latency={stats['latency']:.3f} "
        f"hops={stats['hops']:.3f} accepted={stats['accepted']:.3f}",
        flush=True,
    )


if __name__ == "__main__":
    main()
