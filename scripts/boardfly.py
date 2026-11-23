#!/usr/bin/env python3
"""Boardfly 4×8×36: граф → anynet → BookSim.

Физический pod: 36 групп × 32 чипа = 1152 чипа в одном ICI domain.
Поддерживаемый slice — до 1024; остальные 128 — hold-backs для авторемонта
при сбоях чипа/хоста (тот же ICI domain, reroute на здоровый hold-back).

Размещение hold-backs публично не раскрыто. Здесь принята явная модель:
  последние HOLD_BACK_GROUPS групп (по умолчанию 32..35) целиком в резерве —
  4 × 32 = 128. В anynet у hold-back роутеров нет compute-node: они остаются
  в fabric как транзит, а uniform-трафик идёт только по 1024 active.

Портовый бюджет платы (Google deep dive): 12 внешних = 8 copper + 4 OCS.
K8 даёт 7 медных рёбер; восьмой copper — perfect matching.
K36 даёт 35 оптических линков на группу при 8×4=32 номинальных портах —
балансировка кладёт 4 или 5 OCS на плату.
"""

from __future__ import annotations

import re
import subprocess
from collections import Counter, deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOKSIM = ROOT / "booksim2" / "src" / "booksim"
OUT = ROOT / "experiments"

BB, GROUP_BBS, GROUPS = 4, 8, 36
N = BB * GROUP_BBS * GROUPS  # 1152 physical
ACTIVE_SLICE = 1024
HOLD_BACKS = N - ACTIVE_SLICE  # 128
HOLD_BACK_GROUPS = 4  # целые группы в резерве; 4 × 32 = 128
INJECTION_RATE = 0.02

COPPER_PORTS_PER_BOARD = 8
OCS_PORTS_PER_BOARD_NOMINAL = 4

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


def hold_back_groups() -> frozenset[int]:
    """Последние HOLD_BACK_GROUPS групп — резерв (не опубликовано Google)."""
    if HOLD_BACK_GROUPS * GROUP_BBS * BB != HOLD_BACKS:
        raise ValueError("HOLD_BACK_GROUPS не даёт ровно 128 чипов")
    return frozenset(range(GROUPS - HOLD_BACK_GROUPS, GROUPS))


def hold_back_chips() -> frozenset[int]:
    reserved = hold_back_groups()
    return frozenset(
        chip(g, bb, c)
        for g in reserved
        for bb in range(GROUP_BBS)
        for c in range(BB)
    )


def active_chips() -> list[int]:
    reserved = hold_back_chips()
    return [i for i in range(N) if i not in reserved]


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

    # Pod: K36 через OCS. 35 линков/группу > 8×4 номинала → 4 или 5 на плату.
    board_load = [[0] * GROUP_BBS for _ in range(GROUPS)]
    chip_load = [[[0] * BB for _ in range(GROUP_BBS)] for _ in range(GROUPS)]

    def pick_endpoint(group: int) -> tuple[int, int]:
        best: tuple[tuple[int, int, int, int], int, int] | None = None
        for bb in range(GROUP_BBS):
            for c in range(BB):
                key = (board_load[group][bb], chip_load[group][bb][c], bb, c)
                if best is None or key < best[0]:
                    best = (key, bb, c)
        assert best is not None
        _, bb, c = best
        board_load[group][bb] += 1
        chip_load[group][bb][c] += 1
        return bb, c

    for p in range(GROUPS):
        for q in range(p + 1, GROUPS):
            bp, cp = pick_endpoint(p)
            bq, cq = pick_endpoint(q)
            link(chip(p, bp, cp), chip(q, bq, cq))

    return edges


def port_budget(edges: set[tuple[int, int]]) -> dict:
    """Проверка: 8 copper/плату; OCS 4–5/плату (номинал 4 при K36)."""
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


def _adjacency(n: int, edges: set[tuple[int, int]]) -> list[list[int]]:
    adj: list[list[int]] = [[] for _ in range(n)]
    for u, v in edges:
        adj[u].append(v)
        adj[v].append(u)
    return adj


def metrics(n: int, edges: set[tuple[int, int]], sources: list[int] | None = None) -> dict:
    """Метрики по полному графу; diameter/ASP считаются от sources (default: все)."""
    adj = _adjacency(n, edges)
    degrees = [len(row) for row in adj]
    srcs = sources if sources is not None else list(range(n))
    dests = set(srcs)
    hop_sum = hop_pairs = diameter = 0
    for src in srcs:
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
        for dst in dests:
            d = dist[dst]
            if d > 0:
                diameter = max(diameter, d)
                hop_sum += d
                hop_pairs += 1
    return {
        "n": n,
        "sources": len(srcs),
        "links": len(edges),
        "min_degree": min(degrees),
        "max_degree": max(degrees),
        "mean_degree": sum(degrees) / n,
        "diameter": diameter,
        "asp": hop_sum / hop_pairs,
    }


def write_anynet(
    path: Path,
    n: int,
    edges: set[tuple[int, int]],
    compute_chips: list[int],
) -> None:
    """Все 1152 роутера в fabric; compute-node только у active (0..1023 подряд)."""
    neigh: list[list[int]] = [[] for _ in range(n)]
    for u, v in edges:
        neigh[u].append(v)
        neigh[v].append(u)
    node_of = {chip_id: i for i, chip_id in enumerate(compute_chips)}
    lines = []
    for router in range(n):
        parts = [f"router {router}"]
        if router in node_of:
            parts.append(f"node {node_of[router]}")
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

    reserved_groups = hold_back_groups()
    reserved = hold_back_chips()
    compute = active_chips()
    if len(reserved) != HOLD_BACKS or len(compute) != ACTIVE_SLICE:
        raise SystemExit(
            f"hold-backs: ожидалось {HOLD_BACKS} reserved / {ACTIVE_SLICE} active, "
            f"получено {len(reserved)} / {len(compute)}"
        )

    graph = boardfly_edges()
    m_all = metrics(N, graph)
    m_slice = metrics(N, graph, sources=compute)
    ports = port_budget(graph)
    print(
        f"n={m_all['n']} active={len(compute)} hold-backs={len(reserved)} "
        f"(groups {min(reserved_groups)}..{max(reserved_groups)}) "
        f"deg={m_all['min_degree']}-{m_all['max_degree']} "
        f"mean={m_all['mean_degree']:.3f} links={m_all['links']}",
        flush=True,
    )
    print(
        f"diam_all={m_all['diameter']} asp_all={m_all['asp']:.3f} "
        f"diam_slice={m_slice['diameter']} asp_slice={m_slice['asp']:.3f}",
        flush=True,
    )
    print(
        f"ports copper={ports['copper_min']}-{ports['copper_max']} "
        f"ocs={ports['optical_min']}-{ports['optical_max']} "
        f"(mean {ports['optical_mean']:.3f}) "
        f"chip_ocs≤{ports['chip_optical_max']}",
        flush=True,
    )

    if (
        m_all["n"] != 1152
        or m_all["diameter"] != 7
        or m_all["links"] != 3510
        or abs(m_all["mean_degree"] - 6.094) > 0.02
    ):
        raise SystemExit(
            "инварианты Boardfly не сошлись "
            "(ожидались n=1152, diam=7, links=3510, mean≈6.094)"
        )
    if m_slice["diameter"] > 7:
        raise SystemExit(f"диаметр active-slice > 7: {m_slice['diameter']}")
    if ports["copper_min"] != COPPER_PORTS_PER_BOARD or ports["copper_max"] != COPPER_PORTS_PER_BOARD:
        raise SystemExit(
            f"copper-бюджет платы: ожидалось {COPPER_PORTS_PER_BOARD}, "
            f"получено {ports['copper_min']}-{ports['copper_max']}"
        )
    if (
        ports["optical_min"] < OCS_PORTS_PER_BOARD_NOMINAL
        or ports["optical_max"] > OCS_PORTS_PER_BOARD_NOMINAL + 1
    ):
        raise SystemExit(
            f"OCS-бюджет платы: ожидалось {OCS_PORTS_PER_BOARD_NOMINAL}.."
            f"{OCS_PORTS_PER_BOARD_NOMINAL + 1}, "
            f"получено {ports['optical_min']}-{ports['optical_max']}"
        )
    if any(n != GROUPS - 1 for n in ports["group_optical"]):
        raise SystemExit("у группы должно быть ровно |G|-1 оптических линков (K36)")

    OUT.mkdir(parents=True, exist_ok=True)
    anynet = OUT / "boardfly.anynet"
    write_anynet(anynet, N, graph, compute)
    (OUT / "hold_backs.txt").write_text(
        "\n".join(
            f"{i} group={decode(i)[0]} bb={decode(i)[1]} chip={decode(i)[2]}"
            for i in sorted(reserved)
        )
        + "\n",
        encoding="utf-8",
    )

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
