import networkx as nx
import argparse
import csv
import glob
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from GMLParser import parse_graphml_to_in

# ============================================================
# 步骤 1: 读取图数据
# ============================================================
def read_graph(file_path):
    G = nx.Graph()
    total_v = 0
    with open(file_path, 'r') as f:
        first_line = f.readline().strip().split()
        if len(first_line) >= 2:
            total_v = int(first_line[0])
        for line in f:
            if line.strip():
                u, v = map(int, line.strip().split())
                G.add_edge(u, v)
    for i in range(total_v):
        if i not in G.nodes:
            G.add_node(i)
    return G, total_v


# ============================================================
# 步骤 2: Min-fill 树分解与深度优先遍历排序
# ============================================================
def min_fill_tree_decomposition_order(graph):
    print("[1] 计算 Min-fill 树分解排序...")
    G = graph.copy()
    G.remove_edges_from(nx.selfloop_edges(G))
    clean_graph = G.copy()
    fill_in_edges = []

    while len(G.nodes) > 0:
        min_fill = float('inf')
        best_node = None
        for node in sorted(G.nodes):
            neighbors = list(G.neighbors(node))
            fill_count = 0
            for i in range(len(neighbors)):
                for j in range(i + 1, len(neighbors)):
                    if not G.has_edge(neighbors[i], neighbors[j]):
                        fill_count += 1
            if fill_count < min_fill:
                min_fill = fill_count
                best_node = node
            elif fill_count == min_fill:
                if best_node is None or G.degree(node) < G.degree(best_node):
                    best_node = node

        neighbors = list(G.neighbors(best_node))
        for i in range(len(neighbors)):
            for j in range(i + 1, len(neighbors)):
                if not graph.has_edge(neighbors[i], neighbors[j]):
                    fill_in_edges.append((neighbors[i], neighbors[j]))
                G.add_edge(neighbors[i], neighbors[j])
        G.remove_node(best_node)

    chordal_G = clean_graph.copy()
    chordal_G.add_edges_from(fill_in_edges)
    cliques = sorted(
        (frozenset(clique) for clique in nx.chordal_graph_cliques(chordal_G)),
        key=lambda clique: (min(clique), len(clique)),
    )

    clique_graph = nx.Graph()
    for i, c1 in enumerate(cliques):
        clique_graph.add_node(i, bag=c1)
        for j, c2 in enumerate(cliques):
            if i < j:
                intersection = set(c1).intersection(set(c2))
                if len(intersection) > 0:
                    clique_graph.add_edge(i, j, weight=len(intersection))

    if clique_graph.number_of_nodes() == 0:
        return list(graph.nodes())

    tree_decomp = nx.maximum_spanning_tree(clique_graph)
    final_order = []
    visited = set()
    for tree_node in nx.dfs_preorder_nodes(tree_decomp):
        bag = tree_decomp.nodes[tree_node]['bag']
        for v in sorted(bag):
            if v not in visited:
                final_order.append(v)
                visited.add(v)

    # 注: 孤立点不在任何 clique bag 中, 自然不会进入 order, 也不需要进入。
    return final_order


def graph_topology_metrics(graph):
    """Return graph-level topology metrics used by the calibrated selector."""
    G = nx.Graph(graph)
    G.remove_edges_from(nx.selfloop_edges(G))
    nodes = G.number_of_nodes()
    edges = G.number_of_edges()
    degrees = [degree for _, degree in G.degree()]
    mean_degree = sum(degrees) / len(degrees) if degrees else 0.0
    degree_std = (
        math.sqrt(sum((degree - mean_degree) ** 2 for degree in degrees) / len(degrees))
        if degrees
        else 0.0
    )

    # Compute the same greedy elimination pressure used by the decomposition
    # order. The total fill and maximum eliminated degree describe how much
    # chordal structure the graph creates.
    H = G.copy()
    fill_edges = 0
    elimination_width = 0
    while H:
        best_node = None
        best_key = None
        for node in H:
            neighbors = list(H[node])
            fill_count = sum(
                not H.has_edge(left, right)
                for index, left in enumerate(neighbors)
                for right in neighbors[index + 1 :]
            )
            key = (fill_count, H.degree(node), str(node))
            if best_key is None or key < best_key:
                best_key = key
                best_node = node

        neighbors = list(H[best_node])
        fill_edges += sum(
            not H.has_edge(left, right)
            for index, left in enumerate(neighbors)
            for right in neighbors[index + 1 :]
        )
        elimination_width = max(elimination_width, len(neighbors))
        for index, left in enumerate(neighbors):
            for right in neighbors[index + 1 :]:
                H.add_edge(left, right)
        H.remove_node(best_node)

    articulation_count = len(list(nx.articulation_points(G))) if nodes else 0
    bridge_count = len(list(nx.bridges(G))) if edges else 0
    core_number = max(nx.core_number(G).values(), default=0)
    metrics = {
        "nodes": nodes,
        "edges": edges,
        "density": nx.density(G) if nodes > 1 else 0.0,
        "degree_std": degree_std,
        "max_degree": max(degrees, default=0),
        "clustering": nx.average_clustering(G) if nodes else 0.0,
        "core_number": core_number,
        "articulation_ratio": articulation_count / nodes if nodes else 0.0,
        "bridge_ratio": bridge_count / edges if edges else 0.0,
        "min_fill_edges": fill_edges,
        "elimination_width": elimination_width,
    }
    metrics["topology_score"] = (
        0.45 * fill_edges
        + 3.0 * elimination_width
        + 15.0 * degree_std
        + 20.0 * metrics["articulation_ratio"]
    )
    return metrics


# ============================================================
# 步骤 3: 解析 ZDD 文件 → 行 (完整枚举, 不截断)
# ============================================================
ZDD_SAFETY_LIMIT = 150_000  # 单块路径数硬上限 (仅作 OOM 兜底)


def parse_zdd_to_rows(zdd_file_path):
    """
    完整枚举 ZDD 中所有根→T 的路径作为稀疏矩阵的行。
    ZDD 的语义保证不同路径对应不同的变量子集 → 行天然不重复。
    """
    nodes = {}
    referenced = set()

    with open(zdd_file_path, "r") as f:
        for line in f:
            if not line.strip() or line.startswith('_'):
                continue
            parts = line.strip().split()
            if len(parts) == 4:
                nid, level, lo, hi = parts
                nodes[nid] = {"level": int(level), "lo": lo, "hi": hi}
                if lo not in ("T", "F"):
                    referenced.add(lo)
                if hi not in ("T", "F"):
                    referenced.add(hi)

    if not nodes:
        return [], False

    all_ids = set(nodes.keys())
    root_candidates = all_ids - referenced
    if not root_candidates:
        root = list(nodes.keys())[-1]
    else:
        root = sorted(root_candidates, key=lambda nid: -int(nid))[0]

    rows = []
    overflowed = [False]
    sys.setrecursionlimit(max(sys.getrecursionlimit(), len(nodes) + 1000))

    def dfs(nid, ones):
        if overflowed[0]:
            return
        if len(rows) >= ZDD_SAFETY_LIMIT:
            overflowed[0] = True
            return
        if nid == "T":
            rows.append(sorted(ones))
            return
        if nid == "F" or nid not in nodes:
            return
        node = nodes[nid]
        # 完整枚举: lo-first 固定顺序
        dfs(node["lo"], ones)
        dfs(node["hi"], ones + [node["level"]])

    dfs(root, [])
    return rows, overflowed[0]


# ============================================================
# 步骤 3.5: 分块内精确覆盖解构造 (增强行多样性)
# ============================================================
# 目标: 每个分块除了 ZDD 自身枚举出的路径行之外, 主动构造 51~100 组
# "精确覆盖解"(每组的若干行在该分块的列集合 U_b 上形成一个划分,
# 即每列恰好覆盖一次, 行之间列不相交)。把每组解中的每一行作为
# 独立矩阵行注入, 并做全局 frozenset 去重, 从而提升下游 DLX
# 求解器的搜索空间。
#
# 注意:
# 1) 新增行的局部列索引只来自 U_b (即本块 ZDD 行里出现过的列),
#    所以不会扩展 block_max_local_col, 分块列空间独立性保持不变。
# 2) 去重在全局 seen_frozensets 上做, 保证最终矩阵无重复行。

MIN_EXTRA_SOLUTIONS_PER_BLOCK = 51   # 每块最少目标构造组数 (>50)
MAX_EXTRA_SOLUTIONS_PER_BLOCK = 100  # 每块最多目标构造组数
SOLUTION_BUILD_MAX_TRIES = 5000      # 单块构造尝试次数上限, 避免死循环

# 初始分块数范围
MIN_BLOCKS = 8
MAX_BLOCKS = 20
MAX_MATRIX_ROWS = 220_000
TARGET_BLOCK_NODES = 0
MAX_GENERATED_ROW_WIDTH = 8
MAX_COLUMN_OCCUPANCY_RATIO = 0.05
MIN_GENERATED_ROWS = 1_000
MIN_GENERATED_COLS = 400
MIN_GENERATED_COMPONENTS = 8
MAX_GENERATED_COMPONENTS = 20

# CLI defaults. The block and extra-solution ranges have a separate,
# larger default in --select-rome-dir mode; those values are resolved in
# main() after parsing the selected input mode.
DEFAULT_SEED = 20261114
DEFAULT_MIN_BLOCKS = MIN_BLOCKS
DEFAULT_MAX_BLOCKS = MAX_BLOCKS
DEFAULT_MIN_EXTRA_SOLUTIONS = MIN_EXTRA_SOLUTIONS_PER_BLOCK
DEFAULT_MAX_EXTRA_SOLUTIONS = MAX_EXTRA_SOLUTIONS_PER_BLOCK
DEFAULT_AUTO_MIN_BLOCKS = 10
DEFAULT_AUTO_MAX_BLOCKS = 10
DEFAULT_AUTO_MIN_EXTRA_SOLUTIONS = 3600
DEFAULT_AUTO_MAX_EXTRA_SOLUTIONS = 4000


def _solution_from_zdd_rows(universe, zdd_rows_local, rng):
    """
    贪心地从 ZDD 行中挑出一组列不相交的行, 直到列用完; 剩余列用
    singleton 行(单列一行)补齐。返回一个 list[list[int]], 每个
    子 list 是该解的一行 (局部列索引, 排序)。
    """
    remaining = set(universe)
    pool = [r for r in zdd_rows_local if r]  # 非空行
    rng.shuffle(pool)

    chosen = []
    for row in pool:
        s = frozenset(row)
        if not s:
            continue
        # 整行必须落在 remaining 内, 才能保持"每列恰好一次"
        if s.issubset(remaining):
            chosen.append(sorted(s))
            remaining -= s
            if not remaining:
                break

    # 剩余列用 singleton 补齐, 保证列恰好被覆盖一次
    for c in sorted(remaining):
        chosen.append([c])

    return chosen


def _solution_from_partition(universe, rng, max_row_width=None):
    """
    把 universe 随机打散后切成若干段, 每段作为解的一行。
    天然满足"每列恰好覆盖一次"。返回 list[list[int]]。
    """
    cols = list(universe)
    if not cols:
        return []
    rng.shuffle(cols)
    n = len(cols)

    if max_row_width is not None:
        if max_row_width < 1:
            raise ValueError("max_row_width must be positive")
        lower = max(1, math.ceil(n / max_row_width))
        upper = max(lower, min(n, max(lower, int(n ** 0.5) * 2 + 1)))
    else:
        lower = 1
        upper = max(2, min(n, int(n ** 0.5) * 2 + 1))
    k = rng.randint(lower, upper) if n > 1 else 1

    # 随机生成 k-1 个切点, 得到 k 段
    if max_row_width is not None:
        # Balanced chunks enforce a hard upper bound on row width, preventing
        # individual columns from becoming high-frequency after expansion.
        base_size, remainder = divmod(n, k)
        parts_idx = []
        cursor = 0
        for index in range(k):
            size = base_size + (1 if index < remainder else 0)
            parts_idx.append((cursor, cursor + size))
            cursor += size
    elif k == 1:
        parts_idx = [(0, n)]
    else:
        cuts = sorted(rng.sample(range(1, n), k - 1))
        parts_idx = []
        prev = 0
        for c in cuts:
            parts_idx.append((prev, c))
            prev = c
        parts_idx.append((prev, n))

    return [sorted(cols[a:b]) for (a, b) in parts_idx]


def _iter_set_partitions(universe):
    """
    枚举 universe 的全部集合划分。每个划分是一组列不相交、并集为
    universe 的行，因此对应一个 exact cover 解。
    """
    columns = sorted(universe)
    if not columns:
        return

    def visit(remaining, groups):
        if not remaining:
            yield [sorted(group) for group in groups]
            return

        first = min(remaining)
        rest = remaining - {first}

        # first 单独成组
        yield from visit(rest, groups + [{first}])

        # first 加入当前已有的某个组
        for group in groups:
            group.add(first)
            yield from visit(rest, groups)
            group.remove(first)

    yield from visit(set(columns), [])


def _solution_key(solution):
    """把一组解规范化为可哈希、与行顺序无关的 key。"""
    return tuple(sorted(tuple(sorted(row)) for row in solution if row))


def build_extra_exact_cover_rows(
    zdd_rows_local,
    seen_frozensets,
    rng,
    target_solutions=None,
    max_row_width=None,
    use_zdd_rows=True,
    enumerate_fallback=True,
):
    """
    为一个分块构造额外的精确覆盖解, 把每组解的每一行作为独立行返回。

    参数:
        zdd_rows_local: 该分块 ZDD 解析出的行 (局部列索引, list[list[int]])
        seen_frozensets: 全局已出现的行集合 (用 frozenset 去重, 会被原地更新)
        rng: random.Random 实例, 便于复现
    返回:
        extra_local_rows: list[list[int]], 需要注入的新行 (局部列索引)
        stats: dict, 包含构造统计信息
    """
    stats = {
        "target_solutions": 0,
        "built_solutions": 0,
        "injected_rows": 0,
        "skipped_duplicate_rows": 0,
        "universe_size": 0,
    }

    if not zdd_rows_local:
        return [], stats

    # 本块的列全集 = ZDD 行里出现过的所有局部列
    universe = set()
    for r in zdd_rows_local:
        universe.update(r)
    if not universe:
        return [], stats
    stats["universe_size"] = len(universe)

    target = (
        target_solutions
        if target_solutions is not None
        else rng.randint(
            MIN_EXTRA_SOLUTIONS_PER_BLOCK,
            MAX_EXTRA_SOLUTIONS_PER_BLOCK,
        )
    )
    if target < 1:
        raise ValueError("target_solutions must be positive")
    stats["target_solutions"] = target

    extra_local_rows = []
    seen_solutions = set()
    tries = 0

    def add_solution(solution):
        """校验并记录一个与之前不同的 exact cover 解。"""
        if not solution:
            return False
        # 正确性校验: 每列恰好覆盖一次 (行之间列不相交, 且并集 == universe)
        covered = []
        for row in solution:
            covered.extend(row)
        if len(covered) != len(universe) or set(covered) != universe:
            return False

        solution_key = _solution_key(solution)
        if solution_key in seen_solutions:
            return False
        seen_solutions.add(solution_key)

        # 把本组解的每一行作为独立行加入, 全局 frozenset 去重
        for row in solution:
            key = frozenset(row)
            if not key:
                continue
            if key in seen_frozensets:
                stats["skipped_duplicate_rows"] += 1
                continue
            seen_frozensets.add(key)
            extra_local_rows.append(sorted(row))
            stats["injected_rows"] += 1
        return True

    # 两种随机构造方法交替使用, 提高行列分布多样性
    while len(seen_solutions) < target and tries < SOLUTION_BUILD_MAX_TRIES:
        tries += 1
        use_zdd_based = (
            use_zdd_rows
            and (tries % 2 == 0)
            and len(zdd_rows_local) > 0
        )
        if use_zdd_based:
            solution = _solution_from_zdd_rows(universe, zdd_rows_local, rng)
        else:
            solution = _solution_from_partition(
                universe, rng, max_row_width=max_row_width
            )
        add_solution(solution)

    # 随机构造对小 universe 可能长期重复。枚举集合划分作为确定性兜底,
    # 从而在可行范围内稳定达到每块至少 51 个不同解。
    if enumerate_fallback and len(seen_solutions) < target:
        for solution in _iter_set_partitions(universe):
            add_solution(solution)
            if len(seen_solutions) >= target:
                break

    stats["built_solutions"] = len(seen_solutions)

    return extra_local_rows, stats


# ============================================================
# 步骤 4: 导出导出子图给 ZDD 引擎
# ============================================================
def export_subgraph_for_zdd(sub_graph, sub_order, prefix, temp_dir):
    """
    导出 induced subgraph: 节点按 sub_order 重编号 0..k-1。
    只写两端都在 sub_order 中的边。
    """
    node_mapping = {n: i for i, n in enumerate(sub_order)}
    edges_file = os.path.abspath(os.path.join(temp_dir, f"{prefix}.edges"))
    sub_edges = list(sub_graph.edges())
    with open(edges_file, 'w') as f:
        f.write(f"{len(sub_order)} {len(sub_edges)}\n")
        for u, v in sub_edges:
            f.write(f"{node_mapping[u]} {node_mapping[v]}\n")
    return edges_file


# ============================================================
# 步骤 5: 分块 ZDD 处理 (C++ 引擎已自带多方法 fallback 链)
# ============================================================
def block_zdd_strategy(
    G,
    order,
    zdd_engine_bin,
    temp_dir,
    base_name,
    zdd_seed=None,
):
    """
    把 min-fill 排序切成 K 段, 对每段对应的导出子图独立调用 C++ ZDD 引擎。
    每个块的列空间互不重叠, 拼接后的全局矩阵天然不重复。

    C++ 引擎自带 fallback 链 (InducedGraphsConnected -> Cycle -> S_T_Path),
    所以单个块失败的可能性已经很低; 仍然失败的块直接跳过, 不再做 Python 兜底。
    """
    print("[ZDD] 分块处理...")

    n = len(order)
    if n < 4:
        print("  图过小, 跳过")
        return None, None

    if TARGET_BLOCK_NODES:
        num_blocks = round(n / TARGET_BLOCK_NODES)
    else:
        num_blocks = random.randint(MIN_BLOCKS, MAX_BLOCKS)
    num_blocks = min(max(2, num_blocks), max(2, n // 2))

    # 顺序切分 min-fill 排序，同时让块大小最多相差 1。
    base_size, remainder = divmod(n, num_blocks)
    block_nodes_list = []
    cursor = 0
    for b in range(num_blocks):
        block_size = base_size + (1 if b < remainder else 0)
        end = cursor + block_size
        block_nodes_list.append(order[cursor:end])
        cursor = end

    print(f"  共划分 {len(block_nodes_list)} 个块, 各块大小: {[len(b) for b in block_nodes_list]}")

    all_rows = []
    col_offset = 0
    success_count = 0
    failed_blocks = []

    # 全局行去重集合: key = frozenset(全局列索引), 保证最终矩阵无重复行
    seen_frozensets = set()
    # 复用一个 rng 便于复现 (保持和上层 random 状态一致即可, 这里直接用 module 级)
    rng = random.Random(random.randint(0, 2**31 - 1))
    zdd_environment = os.environ.copy()
    if zdd_seed is not None:
        zdd_environment["ZDD_SEED"] = str(zdd_seed)

    for block_idx, block_nodes in enumerate(block_nodes_list):
        sub_G = G.subgraph(block_nodes).copy()

        if sub_G.number_of_edges() == 0:
            print(f"  [Block {block_idx + 1}] 内部无边, 跳过")
            failed_blocks.append(block_idx)
            continue

        prefix = f"block_{base_name}_{block_idx}"
        edges_file = export_subgraph_for_zdd(sub_G, block_nodes, prefix, temp_dir)

        zdd_dump = os.path.join(temp_dir, "sample.zdd")
        if os.path.exists(zdd_dump):
            os.remove(zdd_dump)

        # 调 C++ 引擎; 它内部有完整的 fallback 链:
        #   InducedGraphsConnected -> Cycle(true) -> S_T_Path × N对
        #   -> Cycle(false) -> InducedGraphsConnected on random spanning forest
        try:
            subprocess.run(
                [zdd_engine_bin, edges_file],
                cwd=temp_dir,
                check=True,
                capture_output=True,
                text=True,
                timeout=300,    # C++ 端软预算 150s, 这里多留 150s 给 sparsify fallback 和 I/O
                env=zdd_environment,
            )
        except subprocess.TimeoutExpired:
            print(f"  [Block {block_idx + 1}] C++ 引擎整体超时 (300s), 跳过")
            failed_blocks.append(block_idx)
            continue
        except subprocess.CalledProcessError as e:
            # C++ 返回非零: 所有 fallback 方法都失败时引擎会返回 2
            print(f"  [Block {block_idx + 1}] C++ 引擎返回 {e.returncode}, 所有方法失败, 跳过")
            failed_blocks.append(block_idx)
            continue
        except Exception as e:
            print(f"  [Block {block_idx + 1}] 未知错误: {e}, 跳过")
            failed_blocks.append(block_idx)
            continue

        if not os.path.exists(zdd_dump):
            print(f"  [Block {block_idx + 1}] 未生成 ZDD 输出文件, 跳过")
            failed_blocks.append(block_idx)
            continue

        rows, overflowed = parse_zdd_to_rows(zdd_dump)
        if overflowed:
            print(f"  [Block {block_idx + 1}] 警告: 路径数达到安全上限 {ZDD_SAFETY_LIMIT}, 提前停止")

        if not rows:
            print(f"  [Block {block_idx + 1}] ZDD 解析后无有效行, 跳过")
            failed_blocks.append(block_idx)
            continue

        block_max_local_col = max((c for row in rows for c in row), default=0)
        if block_max_local_col == 0:
            failed_blocks.append(block_idx)
            continue

        # ---- 1) 先把 ZDD 原始行做全局去重后映射进 all_rows ----
        zdd_rows_injected = 0
        zdd_rows_dup = 0
        for row in rows:
            key = frozenset(c + col_offset for c in row)
            if not key:
                continue
            if key in seen_frozensets:
                zdd_rows_dup += 1
                continue
            seen_frozensets.add(key)
            all_rows.append(sorted(key))
            zdd_rows_injected += 1

        # ---- 2) 构造额外的精确覆盖解以扩充行数 ----
        extra_injected = 0
        extra_dup = 0
        extra_stats = {"target_solutions": 0, "built_solutions": 0}

        # 使用"全局 frozenset 视角"的去重集合
        local_seen = {frozenset(r) for r in rows if r}
        extra_local_rows, extra_stats = build_extra_exact_cover_rows(
            rows,
            local_seen,
            rng,
        )
        if extra_stats["built_solutions"] <= MIN_EXTRA_SOLUTIONS_PER_BLOCK - 1:
            print(
                f"  [Block {block_idx + 1}] 警告: 仅构造出 "
                f"{extra_stats['built_solutions']} 个不同的 exact cover 解 "
                f"(局部列数={extra_stats['universe_size']})，未达到 >50；"
                "请增大图规模或减少分块数"
            )

        # 再用全局去重集合过滤一次 (映射到 global 列)
        for lrow in extra_local_rows:
            key = frozenset(c + col_offset for c in lrow)
            if not key:
                continue
            if key in seen_frozensets:
                extra_dup += 1
                continue
            seen_frozensets.add(key)
            all_rows.append(sorted(key))
            extra_injected += 1

        # ---- 3) 永远执行：更新当前块的状态和列偏移量 ----
        col_lo = col_offset + 1
        col_hi = col_offset + block_max_local_col
        col_offset += block_max_local_col
        success_count += 1

        print(f"  [Block {block_idx + 1}] ZDD 行={len(rows)} "
              f"(注入 {zdd_rows_injected}, 去重 {zdd_rows_dup}), "
              f"构造解目标={extra_stats['target_solutions']} "
              f"完成={extra_stats['built_solutions']}, "
              f"额外行注入 {extra_injected} (去重 {extra_dup}), "
              f"全局列 {col_lo}~{col_hi}")

        # ---- 4) 提前跳出机制 ----
        if len(all_rows) > MAX_MATRIX_ROWS:
            print(
                f"  [提前跳出] 当前总行数 {len(all_rows)} 已超过上限 "
                f"{MAX_MATRIX_ROWS}，停止处理后续分块。"
            )
            break  # 跳出 for 循环，直接执行后面的 return all_rows, col_offset

    if success_count == 0 or not all_rows:
        return None, None

    if failed_blocks:
        print(f"  注意: {len(failed_blocks)} 个块失败 (索引 {failed_blocks}), "
              f"{success_count} 个块成功")
    print(f"  汇总: {len(all_rows)} 行 x {col_offset} 列 (来自 {success_count} 个分块)")
    return all_rows, col_offset


# ============================================================
# 步骤 6: 写入与清理
# ============================================================
def write_matrix(rows, num_cols, output_path):
    with open(output_path, "w") as f:
        f.write(f"{num_cols} {len(rows)}\n")
        for row in rows:
            f.write(f"{len(row)} " + " ".join(map(str, row)) + "\n")


class _DisjointSet:
    def __init__(self, size):
        self.parent = list(range(size))
        self.rank = [0] * size

    def find(self, value):
        while self.parent[value] != value:
            self.parent[value] = self.parent[self.parent[value]]
            value = self.parent[value]
        return value

    def union(self, left, right):
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left == root_right:
            return
        if self.rank[root_left] < self.rank[root_right]:
            root_left, root_right = root_right, root_left
        self.parent[root_right] = root_left
        if self.rank[root_left] == self.rank[root_right]:
            self.rank[root_left] += 1


def analyze_matrix_structure(matrix_path):
    """Measure the connected components relevant to DXZ/DynDXD."""
    with open(matrix_path, "r", encoding="utf-8") as stream:
        header = stream.readline().split()
        if len(header) < 2:
            raise ValueError(f"{matrix_path}: invalid matrix header")
        num_cols, num_rows = int(header[0]), int(header[1])
        row_cols = []
        column_rows = {}
        for row_id, line in enumerate(stream):
            values = [int(value) for value in line.split()]
            if not values:
                row_cols.append([])
                continue
            count = values[0]
            columns = values[1:]
            if len(columns) != count:
                raise ValueError(
                    f"{matrix_path}:{row_id + 2}: expected {count} columns"
                )
            row_cols.append(columns)
            for column in columns:
                column_rows.setdefault(column, []).append(row_id)

    if len(row_cols) < num_rows:
        row_cols.extend([] for _ in range(num_rows - len(row_cols)))
    row_cols = row_cols[:num_rows]

    dsu = _DisjointSet(num_rows)
    for row_ids in column_rows.values():
        if not row_ids:
            continue
        first = row_ids[0]
        for row_id in row_ids[1:]:
            dsu.union(first, row_id)

    component_rows = {}
    component_cols = {}
    component_row_ids = {}
    for row_id, columns in enumerate(row_cols):
        if not columns:
            continue
        root = dsu.find(row_id)
        component_rows[root] = component_rows.get(root, 0) + 1
        component_cols.setdefault(root, set()).update(columns)
        component_row_ids.setdefault(root, []).append(row_id)

    areas = sorted(
        (
            component_rows[root] * len(columns)
            for root, columns in component_cols.items()
        ),
        reverse=True,
    )
    total_area = sum(areas)
    return {
        "matrix_rows": num_rows,
        "matrix_cols": num_cols,
        "valid_components": len(areas),
        "largest_component_area": areas[0] if areas else 0,
        "largest_component_area_share": areas[0] / total_area if total_area else 0.0,
        "component_areas": areas,
        "unique_rows": num_rows == len({tuple(row) for row in row_cols}),
        "_row_cols": row_cols,
        "_component_row_ids": component_row_ids,
        "_component_cols": component_cols,
    }


def count_exact_cover_solutions(
    row_cols,
    component_row_ids,
    component_cols,
):
    """
    按独立分量精确计数精确覆盖解。

    单个分量的列数通常只有 13~22。把列编码成位掩码后，对剩余列状态
    做记忆化递归即可精确得到解数，再对各分量的解数求积。
    """
    component_counts = []
    total = 1

    for root in sorted(
        component_row_ids,
        key=lambda key: (
            len(component_cols[key]) * len(component_row_ids[key]),
            key,
        ),
        reverse=True,
    ):
        columns = sorted(component_cols[root])
        if not columns:
            component_counts.append(0)
            total = 0
            continue

        # 把较少出现的列放在低位，优先围绕低分支列做状态转移。
        frequencies = {
            column: sum(column in row_cols[row_id]
                        for row_id in component_row_ids[root])
            for column in columns
        }
        columns.sort(key=lambda column: (frequencies[column], column))
        column_bit = {column: index for index, column in enumerate(columns)}

        row_masks = {
            sum(1 << column_bit[column] for column in row_cols[row_id])
            for row_id in component_row_ids[root]
        }

        rows_by_column = [[] for _ in columns]
        for mask in row_masks:
            bits = mask
            while bits:
                bit = bits & -bits
                rows_by_column[bit.bit_length() - 1].append(mask)
                bits -= bit

        @lru_cache(maxsize=None)
        def count(mask):
            if mask == 0:
                return 1
            first_bit = mask & -mask
            first_column = first_bit.bit_length() - 1
            return sum(
                count(mask ^ row_mask)
                for row_mask in rows_by_column[first_column]
                if row_mask & mask == row_mask
            )

        component_count = count((1 << len(columns)) - 1)
        component_counts.append(component_count)
        total *= component_count

    return total, component_counts


def add_exact_solution_count(stats, min_solution_count):
    """Add exact solution statistics used as a hard matrix-profile gate."""
    solution_count, component_counts = count_exact_cover_solutions(
        stats["_row_cols"],
        stats["_component_row_ids"],
        stats["_component_cols"],
    )
    stats["solution_count"] = solution_count
    stats["solution_log10"] = (
        math.log10(solution_count) if solution_count else float("-inf")
    )
    stats["component_solution_counts"] = component_counts
    stats["meets_solution_target"] = solution_count >= min_solution_count
    return stats


def matrix_replication_count(args, stats):
    """
    返回达到目标规模所需的矩阵复制次数。

    复制矩阵等价于加入若干个互不共享列的分量：行数和列数按 k 倍增长，
    精确覆盖解数按 base_solution_count ** k 增长。矩阵内部的行结构、
    每个分量的规模和列模式保持不变。
    """
    if stats["solution_count"] <= 0:
        return None

    for copies in range(args.min_replications, args.max_replications + 1):
        matrix_rows = stats["matrix_rows"] * copies
        matrix_cols = stats["matrix_cols"] * copies
        valid_components = stats["valid_components"] * copies
        if matrix_rows > args.matrix_rows_max:
            break
        if matrix_cols > args.matrix_cols_max:
            break
        if valid_components > args.max_components:
            break
        if (
            matrix_rows >= args.matrix_rows_min
            and matrix_cols >= args.matrix_cols_min
            and valid_components >= args.min_components
            and stats["solution_count"] ** copies >= args.min_solution_count
        ):
            return copies

    return None


def replicate_matrix_file(matrix_path, copies, seed=None):
    """
    把稀疏矩阵复制 copies 次，并为每个副本独立打乱行顺序。

    副本内部的行集合和列结构保持不变，但副本之间使用不同的列偏移。
    同一随机种子和同一基础矩阵会产生相同的行排列。
    """
    if copies <= 0:
        raise ValueError("matrix replication count must be positive")
    if copies == 1:
        return

    with open(matrix_path, "r", encoding="utf-8") as stream:
        header = stream.readline().split()
        num_cols, num_rows = int(header[0]), int(header[1])
        rows = []
        for line in stream:
            values = [int(value) for value in line.split()]
            if values:
                rows.append(values[1:])

    if len(rows) != num_rows:
        raise ValueError(
            f"{matrix_path}: header declares {num_rows} rows, read {len(rows)}"
        )

    rng = random.Random(seed)
    replicated_rows = []
    for copy_index in range(copies):
        column_offset = copy_index * num_cols
        copy_rows = [
            [column + column_offset for column in row]
            for row in rows
        ]
        rng.shuffle(copy_rows)
        replicated_rows.extend(copy_rows)

    write_matrix(replicated_rows, num_cols * copies, matrix_path)


def _matrix_profile_score(
    stats,
    target_rows,
    target_cols,
    target_area_share,
    target_solution_log10,
    copies=1,
):
    row_distance = abs(
        math.log(max(stats["matrix_rows"], 1) / max(target_rows, 1))
    )
    col_distance = abs(
        math.log(max(stats["matrix_cols"], 1) / max(target_cols, 1))
    )
    base_area_share = (
        stats["largest_component_area_share"] * copies
    )
    area_distance = abs(base_area_share - target_area_share)
    component_distance = abs(stats["valid_components"] - 9) / 9.0
    solution_distance = abs(
        stats["solution_log10"] - target_solution_log10
    )
    return (
        row_distance
        + col_distance
        + 4.0 * area_distance
        + 0.05 * component_distance
        + 0.1 * solution_distance
    )


def _matrix_meets_shape_profile(args, stats, copies=1):
    # Replication adds identical copies in disjoint column spaces.  Component
    # counts scale by ``copies``; the largest component's share returns to its
    # base-matrix value after multiplying the final share by ``copies``.
    base_area_share = (
        stats["largest_component_area_share"] * copies
    )
    return (
        args.matrix_rows_min <= stats["matrix_rows"] <= args.matrix_rows_max
        and args.matrix_cols_min <= stats["matrix_cols"] <= args.matrix_cols_max
        and args.min_components <= stats["valid_components"] <= args.max_components
        and args.min_largest_area_share
        <= base_area_share
        <= args.max_largest_area_share
        and stats["unique_rows"]
    )


def _matrix_meets_profile(args, stats, copies=1):
    return (
        _matrix_meets_shape_profile(args, stats, copies)
        and stats["meets_solution_target"]
    )


def _matrix_profile_rejection_reasons(args, stats, copies=1):
    """Return human-readable reasons for a failed matrix profile."""
    reasons = []
    if not (
        args.matrix_rows_min
        <= stats["matrix_rows"]
        <= args.matrix_rows_max
    ):
        reasons.append(
            f"rows={stats['matrix_rows']} outside "
            f"[{args.matrix_rows_min}, {args.matrix_rows_max}]"
        )
    if not (
        args.matrix_cols_min
        <= stats["matrix_cols"]
        <= args.matrix_cols_max
    ):
        reasons.append(
            f"cols={stats['matrix_cols']} outside "
            f"[{args.matrix_cols_min}, {args.matrix_cols_max}]"
        )
    if not (
        args.min_components
        <= stats["valid_components"]
        <= args.max_components
    ):
        reasons.append(
            f"components={stats['valid_components']} outside "
            f"[{args.min_components}, {args.max_components}]"
        )
    base_area_share = (
        stats["largest_component_area_share"] * copies
    )
    if not (
        args.min_largest_area_share
        <= base_area_share
        <= args.max_largest_area_share
    ):
        reasons.append(
            f"base_largest_share={base_area_share:.6f} outside "
            f"[{args.min_largest_area_share}, "
            f"{args.max_largest_area_share}]"
        )
    if not stats["unique_rows"]:
        reasons.append("duplicate rows")
    if not stats["meets_solution_target"]:
        reasons.append(
            f"log10_solutions={stats['solution_log10']:.3f} below "
            f"{args.min_solution_log10}"
        )
    return reasons


def _public_matrix_stats(stats):
    return {
        key: value
        for key, value in stats.items()
        if not key.startswith("_")
    }


def _graphml_candidates(args):
    source = Path(args.select_rome_dir).resolve()
    if not source.is_dir():
        raise ValueError(f"GraphML directory not found: {source}")

    excluded_names = set(args.exclude_name)
    for excluded_dir in args.exclude_matrix_dir:
        excluded_path = Path(excluded_dir).resolve()
        if excluded_path.is_dir():
            excluded_names.update(
                path.stem for path in excluded_path.glob("*.txt")
            )

    candidates = []
    for graphml_path in sorted(source.glob("*.graphml")):
        if graphml_path.stem in excluded_names:
            continue
        graph = nx.Graph(nx.read_graphml(graphml_path))
        graph.remove_edges_from(nx.selfloop_edges(graph))
        metrics = graph_topology_metrics(graph)
        if not (
            args.min_edges <= metrics["edges"] <= args.max_edges
            and args.min_nodes <= metrics["nodes"] <= args.max_nodes
            and metrics["min_fill_edges"] >= args.min_fill_edges
            and metrics["elimination_width"] >= args.min_elimination_width
            and metrics["degree_std"] >= args.min_degree_std
            and metrics["articulation_ratio"] <= args.max_articulation_ratio
        ):
            continue
        candidates.append(
            {
                "graphml": str(graphml_path),
                "name": graphml_path.stem,
                **metrics,
            }
        )

    candidates.sort(
        key=lambda item: (
            item["topology_score"],
            item["min_fill_edges"],
            item["elimination_width"],
            item["name"],
        ),
        reverse=True,
    )
    if args.randomize_candidates:
        random.Random(args.seed).shuffle(candidates)
    return candidates


def select_and_generate_topology_cases(args, zdd_engine_bin):
    """Select topology-qualified Rome graphs and retain one profile-matched seed."""
    output_dir = Path(args.output).resolve()
    input_dir = output_dir / "inputs"
    selected_dir = output_dir / "matrices"
    candidate_dir = output_dir / "candidates"
    temp_root = output_dir / "temp"
    for directory in (input_dir, selected_dir, candidate_dir, temp_root):
        directory.mkdir(parents=True, exist_ok=True)

    candidates = _graphml_candidates(args)
    print(
        f"[auto-select] topology filter matched {len(candidates)} graphs "
        f"from {Path(args.select_rome_dir).resolve()}"
    )
    if not candidates:
        print("[auto-select] no graph matched the topology standard", file=sys.stderr)
        return 2

    seeds = [args.seed + offset for offset in range(args.search_seeds)]
    selected = []
    for graph_index, candidate in enumerate(candidates, start=1):
        if len(selected) >= args.select_count:
            break

        graphml_path = Path(candidate["graphml"])
        graph_candidate_dir = candidate_dir / candidate["name"]
        graph_candidate_dir.mkdir(parents=True, exist_ok=True)
        working_input_path = graph_candidate_dir / f"{candidate['name']}.in"
        parse_graphml_to_in(str(graphml_path), str(working_input_path))

        seed_results = []
        for seed in seeds:
            seed_output = graph_candidate_dir / f"seed_{seed}"
            seed_output.mkdir(parents=True, exist_ok=True)
            seed_temp = temp_root / f"{candidate['name']}_seed_{seed}"
            seed_temp.mkdir(parents=True, exist_ok=True)
            random.seed(seed)
            matrix_path = process_single_task(
                str(working_input_path),
                zdd_engine_bin,
                str(seed_temp),
                str(seed_output),
                zdd_seed=seed,
            )
            if not matrix_path:
                continue
            stats = analyze_matrix_structure(matrix_path)
            if stats["matrix_cols"] < args.base_matrix_cols_min:
                print(
                    f"[auto-select] {candidate['name']} seed={seed} "
                    f"base cols={stats['matrix_cols']} < "
                    f"{args.base_matrix_cols_min}; skip",
                    file=sys.stderr,
                )
                stats.update(
                    {
                        "solution_count": 0,
                        "solution_log10": float("-inf"),
                        "component_solution_counts": [],
                        "meets_solution_target": False,
                        "replications": 0,
                    }
                )
                seed_results.append(
                    {
                        "seed": seed,
                        "matrix_path": matrix_path,
                        "profile_score": float("inf"),
                        "meets_profile": False,
                        **stats,
                    }
                )
                continue
            print(
                f"[auto-select] {candidate['name']} seed={seed} "
                "counting exact covers in the base matrix..."
            )
            add_exact_solution_count(stats, args.min_solution_count)
            base_stats = _public_matrix_stats(stats)
            copies = matrix_replication_count(args, stats)
            if copies is None:
                print(
                    f"[auto-select] {candidate['name']} seed={seed}: "
                    "no replication count satisfies row/column/component/"
                    "solution bounds; candidate retained but not selected",
                    file=sys.stderr,
                )
                stats.update(
                    {
                        "meets_solution_target": False,
                        "replications": 0,
                    }
                )
                meets_profile = False
                profile_score = float("inf")
            else:
                replicate_matrix_file(matrix_path, copies, seed=seed)
                final_stats = analyze_matrix_structure(matrix_path)
                final_stats.update(
                    {
                        "solution_count": stats["solution_count"] ** copies,
                        "component_solution_counts": [
                            count
                            for _ in range(copies)
                            for count in stats["component_solution_counts"]
                        ],
                        "meets_solution_target": True,
                        "replications": copies,
                        "base_matrix_rows": base_stats["matrix_rows"],
                        "base_matrix_cols": base_stats["matrix_cols"],
                        "base_solution_count": base_stats["solution_count"],
                        "base_solution_log10": base_stats["solution_log10"],
                    }
                )
                final_stats["solution_log10"] = math.log10(
                    final_stats["solution_count"]
                )
                meets_profile = _matrix_meets_profile(
                    args, final_stats, copies
                )
                profile_score = _matrix_profile_score(
                    final_stats,
                    args.target_matrix_rows,
                    args.target_matrix_cols,
                    args.target_area_share,
                    args.min_solution_log10,
                    copies,
                )
                stats = final_stats
            seed_results.append(
                {
                    "seed": seed,
                    "matrix_path": matrix_path,
                    "profile_score": profile_score,
                    "meets_profile": meets_profile,
                    **stats,
                }
            )

        if not seed_results:
            print(
                f"[auto-select] {candidate['name']} produced no valid matrix; skip",
                file=sys.stderr,
            )
            continue

        eligible = [result for result in seed_results if result["meets_profile"]]
        if not eligible:
            print(
                f"[auto-select] {candidate['name']} produced no seed satisfying "
                "the hard matrix profile; skip",
                file=sys.stderr,
            )
            for result in seed_results:
                copies = int(result.get("replications", 0) or 0)
                if copies <= 0:
                    reasons = ["no feasible replication count"]
                else:
                    reasons = _matrix_profile_rejection_reasons(
                        args, result, copies
                    )
                print(
                    f"[auto-select]   seed={result['seed']} "
                    f"copies={copies}: "
                    + ("; ".join(reasons) if reasons else "profile failed"),
                    file=sys.stderr,
                )
            continue
        best = min(
            eligible,
            key=lambda result: result["profile_score"],
        )
        public_best = _public_matrix_stats(best)
        selected_path = selected_dir / f"{candidate['name']}.txt"
        selected_input = input_dir / f"{candidate['name']}.in"
        shutil.copy2(best["matrix_path"], selected_path)
        shutil.copy2(working_input_path, selected_input)
        selected.append(
            {
                **candidate,
                **public_best,
                "topology_rank": graph_index,
                "selected_seed": best["seed"],
                "selected_matrix": str(selected_path),
                "selected_input": str(selected_input),
                "seed_candidates": len(seed_results),
            }
        )
        print(
            f"[auto-select] {graph_index}/{len(candidates)} {candidate['name']}: "
            f"seed={best['seed']} rows={best['matrix_rows']} "
            f"cols={best['matrix_cols']} components={best['valid_components']} "
            f"max_share={best['largest_component_area_share']:.4f} "
            f"log10_solutions={best['solution_log10']:.3f} "
            f"replications={best['replications']} "
            "profile=pass"
        )

    if len(selected) < args.select_count:
        print(
            f"[auto-select] warning: selected {len(selected)} of "
            f"{args.select_count} requested matrices",
            file=sys.stderr,
        )

    report_path = output_dir / "selection_report.csv"
    report_fields = [
        "topology_rank",
        "name",
        "graphml",
        "selected_input",
        "selected_matrix",
        "nodes",
        "edges",
        "density",
        "degree_std",
        "max_degree",
        "clustering",
        "core_number",
        "articulation_ratio",
        "bridge_ratio",
        "min_fill_edges",
        "elimination_width",
        "topology_score",
        "selected_seed",
        "seed_candidates",
        "matrix_rows",
        "matrix_cols",
        "valid_components",
        "largest_component_area_share",
        "component_areas",
        "solution_count",
        "solution_log10",
        "component_solution_counts",
        "base_matrix_rows",
        "base_matrix_cols",
        "base_solution_count",
        "base_solution_log10",
        "replications",
        "meets_solution_target",
        "profile_score",
        "within_profile",
    ]
    with report_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=report_fields)
        writer.writeheader()
        for item in selected:
            writer.writerow(
                {
                    "topology_rank": item["topology_rank"],
                    "name": item["name"],
                    "graphml": item["graphml"],
                    "selected_input": item["selected_input"],
                    "selected_matrix": item["selected_matrix"],
                    "nodes": item["nodes"],
                    "edges": item["edges"],
                    "density": item["density"],
                    "degree_std": item["degree_std"],
                    "max_degree": item["max_degree"],
                    "clustering": item["clustering"],
                    "core_number": item["core_number"],
                    "articulation_ratio": item["articulation_ratio"],
                    "bridge_ratio": item["bridge_ratio"],
                    "min_fill_edges": item["min_fill_edges"],
                    "elimination_width": item["elimination_width"],
                    "topology_score": item["topology_score"],
                    "selected_seed": item["selected_seed"],
                    "seed_candidates": item["seed_candidates"],
                    "matrix_rows": item["matrix_rows"],
                    "matrix_cols": item["matrix_cols"],
                    "valid_components": item["valid_components"],
                    "largest_component_area_share": item[
                        "largest_component_area_share"
                    ],
                    "component_areas": "|".join(
                        str(value) for value in item["component_areas"]
                    ),
                    "solution_count": item["solution_count"],
                    "solution_log10": item["solution_log10"],
                    "component_solution_counts": "|".join(
                        str(value) for value in item["component_solution_counts"]
                    ),
                    "base_matrix_rows": item["base_matrix_rows"],
                    "base_matrix_cols": item["base_matrix_cols"],
                    "base_solution_count": item["base_solution_count"],
                    "base_solution_log10": item["base_solution_log10"],
                    "replications": item["replications"],
                    "meets_solution_target": item["meets_solution_target"],
                    "profile_score": item["profile_score"],
                    "within_profile": item["meets_profile"],
                }
            )

    manifest = {
        "source_graphml_dir": str(Path(args.select_rome_dir).resolve()),
        "output_dir": str(output_dir),
        "zdd_engine": str(Path(zdd_engine_bin).resolve()),
        "zdd_engine_sha256": hashlib.sha256(
            Path(zdd_engine_bin).read_bytes()
        ).hexdigest(),
        "topology_candidates": len(candidates),
        "selected_count": len(selected),
        "selection_report": str(report_path),
        "criteria": {
            "edges": [args.min_edges, args.max_edges],
            "nodes": [args.min_nodes, args.max_nodes],
            "min_fill_edges": args.min_fill_edges,
            "elimination_width": args.min_elimination_width,
            "degree_std": args.min_degree_std,
            "max_articulation_ratio": args.max_articulation_ratio,
            "blocks": [args.min_blocks, args.max_blocks],
            "extra_solutions": [
                args.min_extra_solutions,
                args.max_extra_solutions,
            ],
            "matrix_rows": [args.matrix_rows_min, args.matrix_rows_max],
            "matrix_cols": [args.matrix_cols_min, args.matrix_cols_max],
            "components": [args.min_components, args.max_components],
            "largest_area_share": [
                args.min_largest_area_share,
                args.max_largest_area_share,
            ],
            "target_matrix_rows": args.target_matrix_rows,
            "target_matrix_cols": args.target_matrix_cols,
            "target_area_share": args.target_area_share,
            "randomize_candidates": args.randomize_candidates,
            "min_replications": args.min_replications,
            "max_replications": args.max_replications,
            "base_matrix_cols_min": args.base_matrix_cols_min,
            "min_solution_count": str(args.min_solution_count),
            "min_solution_log10": args.min_solution_log10,
            "base_seed": args.seed,
            "search_seeds": args.search_seeds,
        },
        "selected": selected,
    }
    with (output_dir / "selection_manifest.json").open(
        "w", encoding="utf-8"
    ) as stream:
        json.dump(manifest, stream, indent=2, ensure_ascii=False)

    print(f"[auto-select] selection report: {report_path}")
    print(f"[auto-select] selected matrices: {selected_dir}")
    return 0 if len(selected) == args.select_count else 2


def _all_input_paths(source_dir):
    """Return all directly contained .graphml/.in files with unique stems."""
    supported_suffixes = {".graphml", ".in"}
    paths = sorted(
        path
        for path in source_dir.iterdir()
        if path.is_file() and path.suffix.lower() in supported_suffixes
    )
    by_stem = {}
    for path in paths:
        previous = by_stem.get(path.stem)
        if previous is not None:
            raise ValueError(
                f"duplicate graph name {path.stem!r}: "
                f"{previous.name} and {path.name}"
            )
        by_stem[path.stem] = path
    return paths


def _read_matrix_dimensions(matrix_path):
    with open(matrix_path, "r", encoding="utf-8") as stream:
        header = stream.readline().split()
    if len(header) < 2:
        raise ValueError(f"{matrix_path}: invalid matrix header")
    return int(header[1]), int(header[0])


def _all_mode_replication_count(args, matrix_rows, matrix_cols):
    """Choose a best-effort shape replication without rejecting the matrix."""
    first_fitting = None
    minimum_copies = None
    for copies in range(args.min_replications, args.max_replications + 1):
        replicated_rows = matrix_rows * copies
        replicated_cols = matrix_cols * copies
        if (
            replicated_rows > args.matrix_rows_max
            or replicated_cols > args.matrix_cols_max
        ):
            break
        if minimum_copies is None:
            minimum_copies = copies
        if (
            replicated_rows >= args.matrix_rows_min
            and replicated_cols >= args.matrix_cols_min
        ):
            first_fitting = copies
            break
    if first_fitting is not None:
        return first_fitting
    if minimum_copies is not None:
        return minimum_copies
    return 1


def convert_all_graphml_cases(args, zdd_engine_bin):
    """Convert every supported graph in a directory without profile filtering."""
    source_dir = Path(args.all).resolve()
    if not source_dir.is_dir():
        raise ValueError(f"GraphML directory not found: {source_dir}")

    source_paths = _all_input_paths(source_dir)
    if not source_paths:
        print(
            f"[all] no .graphml or .in files found in {source_dir}",
            file=sys.stderr,
        )
        return 2

    output_dir = Path(args.output).resolve()
    input_dir = output_dir / "inputs"
    matrix_dir = output_dir / "matrices"
    temp_root = output_dir / "temp"
    for directory in (input_dir, matrix_dir, temp_root):
        directory.mkdir(parents=True, exist_ok=True)

    print(
        f"[all] converting {len(source_paths)} graphs from {source_dir} "
        f"without topology/profile filtering"
    )
    results = []
    for index, source_path in enumerate(source_paths, start=1):
        name = source_path.stem
        input_path = input_dir / f"{name}.in"
        matrix_path = matrix_dir / f"{name}.txt"
        temp_dir = temp_root / name
        temp_dir.mkdir(parents=True, exist_ok=True)

        result = {
            "index": index,
            "name": name,
            "source": str(source_path),
            "input": str(input_path),
            "matrix": str(matrix_path),
            "nodes": "",
            "edges": "",
            "base_matrix_rows": "",
            "base_matrix_cols": "",
            "replications": "",
            "matrix_rows": "",
            "matrix_cols": "",
            "size_profile_met": "",
            "status": "failed",
            "error": "",
        }
        print(f"\n[all] {index}/{len(source_paths)} {name}")
        try:
            if source_path.suffix.lower() == ".graphml":
                parse_graphml_to_in(str(source_path), str(input_path))
            else:
                shutil.copy2(source_path, input_path)

            graph, total_nodes = read_graph(input_path)
            result["nodes"] = total_nodes
            result["edges"] = graph.number_of_edges()

            # Reset for every graph so --seed alone determines all random choices.
            random.seed(args.seed)
            generated_path = process_single_task(
                str(input_path),
                zdd_engine_bin,
                str(temp_dir),
                str(matrix_dir),
                zdd_seed=args.seed,
            )
            if not generated_path:
                result["error"] = "generator produced no matrix"
            else:
                base_rows, base_cols = _read_matrix_dimensions(generated_path)
                copies = _all_mode_replication_count(args, base_rows, base_cols)
                replicate_matrix_file(
                    generated_path, copies, seed=args.seed
                )
                matrix_rows, matrix_cols = _read_matrix_dimensions(generated_path)
                size_profile_met = (
                    args.matrix_rows_min <= matrix_rows <= args.matrix_rows_max
                    and args.matrix_cols_min
                    <= matrix_cols
                    <= args.matrix_cols_max
                )
                result.update(
                    {
                        "matrix": str(Path(generated_path).resolve()),
                        "base_matrix_rows": base_rows,
                        "base_matrix_cols": base_cols,
                        "replications": copies,
                        "matrix_rows": matrix_rows,
                        "matrix_cols": matrix_cols,
                        "size_profile_met": size_profile_met,
                        "status": "generated",
                    }
                )
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
            print(f"[all] {name} failed: {result['error']}", file=sys.stderr)
        results.append(result)

    generated_count = sum(item["status"] == "generated" for item in results)
    report_path = output_dir / "all_report.csv"
    report_fields = [
        "index",
        "name",
        "source",
        "input",
        "matrix",
        "nodes",
        "edges",
        "base_matrix_rows",
        "base_matrix_cols",
        "replications",
        "matrix_rows",
        "matrix_cols",
        "size_profile_met",
        "status",
        "error",
    ]
    with report_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=report_fields)
        writer.writeheader()
        writer.writerows(results)

    manifest = {
        "mode": "all",
        "source_dir": str(source_dir),
        "output_dir": str(output_dir),
        "zdd_engine": str(Path(zdd_engine_bin).resolve()),
        "zdd_engine_sha256": hashlib.sha256(
            Path(zdd_engine_bin).read_bytes()
        ).hexdigest(),
        "input_count": len(source_paths),
        "generated_count": generated_count,
        "failed_count": len(source_paths) - generated_count,
        "report": str(report_path),
        "criteria": {
            "seed": args.seed,
            "min_blocks": args.min_blocks,
            "max_blocks": args.max_blocks,
            "target_block_size": args.target_block_size,
            "min_extra_solutions": args.min_extra_solutions,
            "max_extra_solutions": args.max_extra_solutions,
            "zdd_safety_limit": args.zdd_safety_limit,
            "max_rows": args.max_rows,
            "matrix_rows": [
                args.matrix_rows_min,
                args.matrix_rows_max,
            ],
            "matrix_cols": [
                args.matrix_cols_min,
                args.matrix_cols_max,
            ],
            "replications": [
                args.min_replications,
                args.max_replications,
            ],
            "matrix_profile_is_advisory": True,
        },
    }
    with (output_dir / "all_manifest.json").open(
        "w", encoding="utf-8"
    ) as stream:
        json.dump(manifest, stream, indent=2, ensure_ascii=False)

    print(
        f"\n[all] generated {generated_count}/{len(source_paths)} matrices; "
        f"report: {report_path}"
    )
    return 0 if generated_count == len(source_paths) else 2


def _run_zdd_component(
    graph,
    nodes,
    zdd_engine_bin,
    temp_dir,
    prefix,
    zdd_seed,
):
    """Call the ZDD engine for one disjoint graph segment."""
    if len(nodes) < 3:
        return None
    subgraph = graph.subgraph(nodes).copy()
    if subgraph.number_of_edges() == 0:
        return None

    os.makedirs(temp_dir, exist_ok=True)
    edges_file = export_subgraph_for_zdd(
        subgraph, nodes, prefix, temp_dir
    )
    dump_path = os.path.join(temp_dir, "sample.zdd")
    if os.path.exists(dump_path):
        os.remove(dump_path)
    environment = os.environ.copy()
    environment["ZDD_SEED"] = str(zdd_seed)
    try:
        subprocess.run(
            [zdd_engine_bin, edges_file],
            cwd=temp_dir,
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
            env=environment,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if not os.path.exists(dump_path):
        return None
    rows, overflowed = parse_zdd_to_rows(dump_path)
    if overflowed or not rows:
        return None
    local_cols = max(
        (column for row in rows for column in row),
        default=0,
    )
    if local_cols == 0:
        return None
    return {
        "nodes": sorted(nodes),
        "base_rows": rows,
        "base_cols": local_cols,
    }


def _allocate_balanced_targets(total, count, rng, spread=0):
    """Allocate an integer total across components with optional jitter."""
    base, remainder = divmod(total, count)
    values = [
        base + (1 if index < remainder else 0)
        for index in range(count)
    ]
    if spread > 0:
        for index in range(count):
            values[index] = max(
                1, values[index] + rng.randint(-spread, spread)
            )
    deficit = total - sum(values)
    if deficit > 0:
        for index in range(deficit):
            values[index % count] += 1
    return values


def _normalized_component_fingerprint(rows):
    columns = sorted({column for row in rows for column in row})
    remap = {
        column: index for index, column in enumerate(columns)
    }
    normalized = sorted(
        tuple(sorted(remap[column] for column in row))
        for row in rows
    )
    return hashlib.sha256(
        json.dumps(normalized, separators=(",", ":")).encode("ascii")
    ).hexdigest()


def _expand_sparse_component(
    component_index,
    base_rows,
    base_cols,
    target_rows,
    target_cols,
    column_offset,
    rng,
    max_row_width,
    max_column_ratio,
):
    """
    Expand one ZDD-derived component without connecting it to other components.

    New columns are introduced only in this component's disjoint global column
    interval. Rows are balanced exact-cover partitions, so no row becomes wide
    and every generated partition remains a valid exact cover solution.
    """
    width_limit = max(
        2,
        min(
            max_row_width,
            int(target_cols * max_column_ratio),
        ),
    )
    if target_cols < base_cols + 3:
        raise ValueError("expanded component needs three synthetic columns")
    universe = set(range(1, target_cols + 1))
    rows = set()

    # Keep sparse ZDD paths as structural seed rows. Wide paths are rejected so
    # one column cannot dominate after the synthetic expansion.
    for row in base_rows:
        sparse_row = tuple(
            sorted(set(row))
        )
        if sparse_row and len(sparse_row) <= width_limit:
            rows.add(sparse_row)

    # A low-frequency pivot keeps at least one branch Dyn-friendly: covering it
    # removes one pivot row and very few tree edges, while the remaining active
    # graph is still large enough to be expensive for BFS.
    pivot_column = target_cols
    bridge_column = target_cols - 1
    connector_column = target_cols - 2
    pivot_row = tuple(sorted((bridge_column, pivot_column)))
    connector_row = tuple(sorted((connector_column, bridge_column)))
    rows.add(pivot_row)
    rows.add(connector_row)
    partition_universe = universe - {pivot_column, bridge_column}

    solution_rounds = 0
    seen_solutions = set()
    attempts = 0
    stale_attempts = 0
    stale_limit = max(2_000, target_rows // 2)
    attempt_limit = max(10_000, target_rows * 4)
    while (
        len(rows) < target_rows
        and attempts < attempt_limit
        and stale_attempts < stale_limit
    ):
        attempts += 1
        partition = _solution_from_partition(
            partition_universe, rng, max_row_width=width_limit
        )
        key = tuple(
            sorted(tuple(sorted(part)) for part in partition if part)
        )
        if not key or key in seen_solutions:
            stale_attempts += 1
            continue
        seen_solutions.add(key)
        solution_rounds += 1
        before = len(rows)
        for part in partition:
            if part:
                rows.add(tuple(sorted(part)))
        stale_attempts = 0 if len(rows) > before else stale_attempts + 1

    if len(rows) < target_rows:
        raise RuntimeError(
            f"component {component_index}: generated only {len(rows)} "
            f"rows, target {target_rows}"
        )

    global_rows = [
        [column + column_offset for column in row]
        for row in sorted(rows)
    ]
    return {
        "rows": global_rows,
        "target_cols": target_cols,
        "width_limit": width_limit,
        "solution_rounds": solution_rounds,
        "fingerprint": _normalized_component_fingerprint(global_rows),
    }


def _matrix_density_stats(rows, num_cols):
    column_frequency = [0] * (num_cols + 1)
    maximum_row_width = 0
    for row in rows:
        maximum_row_width = max(maximum_row_width, len(row))
        for column in row:
            column_frequency[column] += 1
    maximum_column_frequency = max(column_frequency, default=0)
    return {
        "rows": len(rows),
        "cols": num_cols,
        "max_row_width": maximum_row_width,
        "max_column_frequency": maximum_column_frequency,
        "max_column_occupancy_ratio": (
            maximum_column_frequency / len(rows) if rows else 1.0
        ),
        "unique_rows": len(rows) == len(
            {tuple(sorted(row)) for row in rows}
        ),
    }


def generate_component_preserving_matrix(
    graphml_path,
    output_path,
    zdd_engine_bin,
    temp_root,
    seed,
    target_rows,
    target_cols,
    min_components,
    max_components,
    max_row_width,
    max_column_ratio,
):
    """Generate one sparse matrix from ZDD components plus internal expansion."""
    rng = random.Random(seed)
    input_path = Path(temp_root) / f"{Path(graphml_path).stem}.in"
    parse_graphml_to_in(str(graphml_path), str(input_path))
    graph, total_nodes = read_graph(input_path)
    clean_graph = nx.Graph(graph)
    clean_graph.remove_edges_from(nx.selfloop_edges(clean_graph))
    if total_nodes < min_components * 3:
        raise ValueError(
            f"{Path(graphml_path).name}: too few nodes for "
            f"{min_components} components"
        )

    order = min_fill_tree_decomposition_order(clean_graph)
    if len(order) < total_nodes:
        order.extend(sorted(set(clean_graph.nodes) - set(order)))
    desired_components = rng.randint(min_components, max_components)

    base_size, remainder = divmod(len(order), desired_components)
    segments = []
    cursor = 0
    for index in range(desired_components):
        size = base_size + (1 if index < remainder else 0)
        segments.append(order[cursor:cursor + size])
        cursor += size

    bases = []
    components_dir = Path(temp_root) / Path(graphml_path).stem
    for index, nodes in enumerate(segments):
        print(
            f"  [ZDD component {len(bases) + 1}/{desired_components}] "
            f"nodes={len(nodes)}"
        )
        component = _run_zdd_component(
            clean_graph,
            nodes,
            zdd_engine_bin,
            components_dir / f"base_{index}",
            f"{Path(graphml_path).stem}_base_{index}",
            seed + index,
        )
        if component is not None:
            bases.append(component)

    # If failed segments leave fewer than the required component count, call
    # the ZDD engine again on new connected candidate subsets.
    rescue_attempt = 0
    rescue_limit = max(32, desired_components * 4)
    while len(bases) < min_components and rescue_attempt < rescue_limit:
        rescue_attempt += 1
        minimum_size = max(6, len(order) // (desired_components * 3))
        maximum_size = max(
            minimum_size + 1,
            len(order) // max(2, desired_components),
        )
        size = rng.randint(
            minimum_size,
            min(len(order), maximum_size),
        )
        start = rng.randrange(len(order))
        nodes = order[start:start + size]
        if len(nodes) < minimum_size:
            nodes = order[-minimum_size:]
        component = _run_zdd_component(
            clean_graph,
            nodes,
            zdd_engine_bin,
            components_dir / f"rescue_{rescue_attempt}",
            f"{Path(graphml_path).stem}_rescue_{rescue_attempt}",
            seed + desired_components + rescue_attempt,
        )
        if component is not None:
            bases.append(component)

    if not (min_components <= len(bases) <= max_components):
        raise RuntimeError(
            f"{Path(graphml_path).name}: ZDD produced {len(bases)} "
            f"components, expected [{min_components}, {max_components}]"
        )

    component_count = len(bases)
    minimum_total_cols = max(target_cols, MIN_GENERATED_COLS)
    component_col_targets = _allocate_balanced_targets(
        minimum_total_cols,
        component_count,
        rng,
        spread=4,
    )
    for index, component in enumerate(bases):
        component_col_targets[index] = max(
            component_col_targets[index],
            component["base_cols"],
        )
    while sum(component_col_targets) < minimum_total_cols:
        component_col_targets[rng.randrange(component_count)] += 1

    minimum_total_rows = max(target_rows, MIN_GENERATED_ROWS)
    component_row_targets = _allocate_balanced_targets(
        minimum_total_rows,
        component_count,
        rng,
        spread=max(32, minimum_total_rows // (component_count * 20)),
    )
    while sum(component_row_targets) < minimum_total_rows:
        component_row_targets[rng.randrange(component_count)] += 1

    global_rows = []
    column_offset = 0
    fingerprints = set()
    component_reports = []
    for index, component in enumerate(bases):
        target_component_cols = component_col_targets[index]
        expanded = None
        candidate_cols = target_component_cols
        for retry in range(8):
            try:
                candidate = _expand_sparse_component(
                    index,
                    component["base_rows"],
                    component["base_cols"],
                    component_row_targets[index],
                    candidate_cols,
                    column_offset,
                    rng,
                    max_row_width,
                    max_column_ratio,
                )
            except RuntimeError:
                candidate_cols = max(
                    candidate_cols + 1,
                    math.ceil(candidate_cols * 1.5),
                )
                continue
            if candidate["fingerprint"] not in fingerprints:
                expanded = candidate
                break
            candidate_cols = max(
                candidate_cols + 1,
                math.ceil(candidate_cols * 1.25),
            )
        if expanded is None:
            raise RuntimeError(
                f"component {index}: could not avoid duplicate component"
            )
        fingerprints.add(expanded["fingerprint"])
        global_rows.extend(expanded["rows"])
        component_reports.append(
            {
                "index": index,
                "base_nodes": len(component["nodes"]),
                "base_rows": len(component["base_rows"]),
                "base_cols": component["base_cols"],
                "expanded_rows": len(expanded["rows"]),
                "expanded_cols": expanded["target_cols"],
                "max_row_width": expanded["width_limit"],
                "cover_solution_rounds": expanded["solution_rounds"],
                "fingerprint": expanded["fingerprint"],
            }
        )
        column_offset += expanded["target_cols"]

    rng.shuffle(global_rows)
    stats = _matrix_density_stats(global_rows, column_offset)
    if stats["rows"] < MIN_GENERATED_ROWS:
        raise RuntimeError(
            f"only {stats['rows']} rows, minimum {MIN_GENERATED_ROWS}"
        )
    if stats["cols"] < MIN_GENERATED_COLS:
        raise RuntimeError(
            f"only {stats['cols']} columns, minimum {MIN_GENERATED_COLS}"
        )
    if not stats["unique_rows"]:
        raise RuntimeError("generated duplicate rows")
    if stats["max_column_occupancy_ratio"] > max_column_ratio:
        raise RuntimeError(
            "column density exceeded: "
            f"{stats['max_column_occupancy_ratio']:.4f} > "
            f"{max_column_ratio:.4f}"
        )

    write_matrix(global_rows, column_offset, str(output_path))
    structure = analyze_matrix_structure(output_path)
    if not (
        min_components
        <= structure["valid_components"]
        <= max_components
    ):
        raise RuntimeError(
            f"final matrix has {structure['valid_components']} components, "
            f"expected [{min_components}, {max_components}]"
        )
    component_digests = set()
    for row_ids in structure["_component_row_ids"].values():
        rows = [structure["_row_cols"][row_id] for row_id in row_ids]
        component_digests.add(_normalized_component_fingerprint(rows))
    if len(component_digests) != structure["valid_components"]:
        raise RuntimeError("two final components are structurally identical")

    return {
        "graphml": str(Path(graphml_path).resolve()),
        "matrix": str(Path(output_path).resolve()),
        "components": structure["valid_components"],
        "rows": stats["rows"],
        "cols": stats["cols"],
        "max_row_width": stats["max_row_width"],
        "max_column_frequency": stats["max_column_frequency"],
        "max_column_occupancy_ratio": stats[
            "max_column_occupancy_ratio"
        ],
        "unique_rows": stats["unique_rows"],
        "unique_components": len(component_digests),
        "component_reports": component_reports,
    }


def generate_random_expanded_rome_cases(args, zdd_engine_bin):
    """Sample Rome GraphML files and generate sparse expanded matrices."""
    source_dir = Path(args.expand_rome_dir).resolve()
    if not source_dir.is_dir():
        raise ValueError(f"GraphML directory not found: {source_dir}")
    graphs = sorted(source_dir.glob("*.graphml"))
    if len(graphs) < args.random_count:
        raise ValueError(
            f"requested {args.random_count} graphs, found {len(graphs)}"
        )
    rng = random.Random(args.seed)
    rng.shuffle(graphs)

    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_root = Path(args.temp_dir).resolve() / (
        f"random_expand_{args.random_count}"
    )
    temp_root.mkdir(parents=True, exist_ok=True)

    results = []
    failures = []
    for graph_path in graphs:
        if len(results) >= args.random_count:
            break
        output_path = output_dir / f"{graph_path.stem}.txt"
        print(
            f"\n[random-expand] {len(results) + 1}/{args.random_count} "
            f"{graph_path.name}"
        )
        try:
            result = generate_component_preserving_matrix(
                graph_path,
                output_path,
                zdd_engine_bin,
                temp_root,
                args.seed + len(results),
                args.sparse_target_rows,
                args.sparse_target_cols,
                args.expand_min_components,
                args.expand_max_components,
                args.max_row_width,
                args.max_column_ratio,
            )
            results.append(result)
            print(
                f"[random-expand] OK rows={result['rows']} "
                f"cols={result['cols']} components={result['components']} "
                f"max_col_ratio="
                f"{result['max_column_occupancy_ratio']:.5f}"
            )
        except Exception as error:
            failures.append(
                {
                    "graphml": str(graph_path),
                    "error": f"{type(error).__name__}: {error}",
                }
            )
            print(
                f"[random-expand] FAILED {graph_path.name}: {error}",
                file=sys.stderr,
            )

    report_path = output_dir / "random_expand_report.csv"
    fieldnames = [
        "graphml",
        "matrix",
        "components",
        "rows",
        "cols",
        "max_row_width",
        "max_column_frequency",
        "max_column_occupancy_ratio",
        "unique_rows",
        "unique_components",
    ]
    with report_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=fieldnames,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(results)
    case_list_path = output_dir / "random_expand_cases.txt"
    case_list_path.write_text(
        "\n".join(Path(item["matrix"]).stem for item in results) + "\n",
        encoding="utf-8",
    )

    manifest = {
        "mode": "random-expand",
        "source_dir": str(source_dir),
        "output_dir": str(output_dir),
        "requested_count": args.random_count,
        "generated_count": len(results),
        "failed_count": len(failures),
        "target_rows": args.sparse_target_rows,
        "target_cols": args.sparse_target_cols,
        "component_range": [
            args.expand_min_components,
            args.expand_max_components,
        ],
        "max_row_width": args.max_row_width,
        "max_column_occupancy_ratio": args.max_column_ratio,
        "case_list": str(case_list_path),
        "results": results,
        "failures": failures,
    }
    with (output_dir / "random_expand_manifest.json").open(
        "w", encoding="utf-8"
    ) as stream:
        json.dump(manifest, stream, indent=2, ensure_ascii=False)

    print(
        f"[random-expand] generated {len(results)}/{args.random_count}; "
        f"report={report_path}"
    )
    return 0 if len(results) == args.random_count else 2


def clean_temp_dir(temp_dir):
    if not os.path.isdir(temp_dir):
        return
    for f in os.listdir(temp_dir):
        path = os.path.join(temp_dir, f)
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass


# ============================================================
# 步骤 7: 单文件处理
# ============================================================
def process_single_task(
    graph_file,
    zdd_engine_bin,
    temp_dir,
    output_dir=".",
    zdd_seed=None,
):
    base_name = os.path.splitext(os.path.basename(graph_file))[0]
    print(f"\n========== 开始处理: {base_name} ==========")

    G, total_nodes = read_graph(graph_file)
    print(f"  图大小 |V|={total_nodes}, |E|={G.number_of_edges()}")

    if total_nodes < 4 or G.number_of_edges() == 0:
        print("  图过小, 放弃")
        clean_temp_dir(temp_dir)
        return None

    order = min_fill_tree_decomposition_order(G)

    output_matrix = os.path.abspath(os.path.join(output_dir, f"{base_name}.txt"))

    rows, num_cols = block_zdd_strategy(
        G,
        order,
        zdd_engine_bin,
        temp_dir,
        base_name,
        zdd_seed=zdd_seed,
    )

    if not rows:
        print("[错误] 所有分块均失败 (C++ 引擎的 fallback 链已用尽), 放弃当前测例")
        clean_temp_dir(temp_dir)
        return None

    write_matrix(rows, num_cols, output_matrix)
    print(f"[完成] {len(rows)} 行 x {num_cols} 列 -> {output_matrix}")

    clean_temp_dir(temp_dir)
    return output_matrix


# ============================================================
# 步骤 8: 入口
# ============================================================
def main():
    global MIN_BLOCKS, MAX_BLOCKS
    global MIN_EXTRA_SOLUTIONS_PER_BLOCK, MAX_EXTRA_SOLUTIONS_PER_BLOCK
    global ZDD_SAFETY_LIMIT, MAX_MATRIX_ROWS
    global TARGET_BLOCK_NODES

    class DefaultsRawHelpFormatter(
        argparse.ArgumentDefaultsHelpFormatter,
        argparse.RawDescriptionHelpFormatter,
    ):
        pass

    parser = argparse.ArgumentParser(
        description='将图结构 (.in) 转换为精确覆盖矩阵实例 (基于ZDD枚举)',
        formatter_class=DefaultsRawHelpFormatter,
        epilog="""
模式说明:
  --all             转换目录内全部图；拓扑范围、排除目录和候选随机化不生效。
                    矩阵尺寸上下限只用于尽力复制，不做硬性淘汰。
  --select-rome-dir 先按拓扑范围和矩阵 profile 筛选，再保留指定数量的矩阵。
  --expand-rome-dir 随机抽取 GraphML，由 ZDD 生成 8-20 个初始分量，再在每个
                    分量内部构造稀疏 exact-cover 扩充行，直到达到行列规模。

使用示例:
  python3 generate_exact_cover.py -i graph.in
  python3 generate_exact_cover.py -d ./graphs
  python3 generate_exact_cover.py --all ./graphs_graphml/rome_3
  python3 generate_exact_cover.py --select-rome-dir ./graphs_graphml/rome_3
  python3 generate_exact_cover.py --expand-rome-dir ./graphs_graphml/rome_3 \
      --random-count 20 --output ./experiments/test/matrices
        """
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('-i', '--input', help='输入文件路径 (单文件)')
    group.add_argument('-d', '--directory', help='输入文件夹 (批量)')
    group.add_argument(
        '--select-rome-dir',
        metavar='DIR',
        help=(
            '从包含 GraphML 的 Rome 目录中按拓扑标准选图，并为每张图搜索多个种子'
        ),
    )
    group.add_argument(
        '--all',
        metavar='DIR',
        help=(
            '遍历目录中的所有 .graphml/.in 文件并全部转换，'
            '不执行拓扑筛选或矩阵 profile 过滤'
        ),
    )
    group.add_argument(
        '--expand-rome-dir',
        metavar='DIR',
        help=(
            '随机选择 GraphML，按 8-20 个 ZDD 初始分量生成稀疏矩阵，'
            '并在每个分量内部扩展到目标行列规模'
        ),
    )
    parser.add_argument('-o', '--output', default="./output", help='输出目录')
    parser.add_argument(
        '--seed',
        type=int,
        default=None,
        help=f'随机种子；未指定时使用 {DEFAULT_SEED}',
    )
    parser.add_argument(
        '--min-blocks',
        type=int,
        default=None,
        help=(
            f'最少分块数；普通模式默认 {DEFAULT_MIN_BLOCKS}，'
            f'自动选图模式默认 {DEFAULT_AUTO_MIN_BLOCKS}'
        ),
    )
    parser.add_argument(
        '--max-blocks',
        type=int,
        default=None,
        help=(
            f'最多分块数；普通模式默认 {DEFAULT_MAX_BLOCKS}，'
            f'自动选图模式默认 {DEFAULT_AUTO_MAX_BLOCKS}'
        ),
    )
    parser.add_argument(
        '--target-block-size',
        type=int,
        default=None,
        help='按每个分块的目标节点数自动决定分块数',
    )
    parser.add_argument(
        '--min-extra-solutions',
        type=int,
        default=None,
        help=(
            '每块构造的不同精确覆盖解数下限；'
            f'普通模式默认 {DEFAULT_MIN_EXTRA_SOLUTIONS}，'
            f'自动选图模式默认 {DEFAULT_AUTO_MIN_EXTRA_SOLUTIONS}'
        ),
    )
    parser.add_argument(
        '--max-extra-solutions',
        type=int,
        default=None,
        help=(
            '每块构造的不同精确覆盖解数上限；'
            f'普通模式默认 {DEFAULT_MAX_EXTRA_SOLUTIONS}，'
            f'自动选图模式默认 {DEFAULT_AUTO_MAX_EXTRA_SOLUTIONS}'
        ),
    )
    parser.add_argument(
        '--zdd-safety-limit',
        type=int,
        default=ZDD_SAFETY_LIMIT,
        help='单块 ZDD 路径枚举上限',
    )
    parser.add_argument(
        '--max-rows',
        type=int,
        default=MAX_MATRIX_ROWS,
        help='基础矩阵生成过程的行数提前停止上限',
    )
    parser.add_argument(
        '--zdd-engine',
        default=os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            'build_zdd_bin',
            'main',
        ),
        help='ZDD 分块引擎路径',
    )
    parser.add_argument(
        '--temp-dir',
        default=os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            'temp',
        ),
        help='ZDD 中间文件目录',
    )
    parser.add_argument(
        '--select-count',
        type=int,
        default=10,
        help='自动模式最终保留的矩阵数',
    )
    parser.add_argument(
        '--random-count',
        type=int,
        default=20,
        help='--expand-rome-dir 模式生成并保留的测例数',
    )
    parser.add_argument(
        '--target-rows',
        dest='sparse_target_rows',
        type=int,
        default=MIN_GENERATED_ROWS,
        help='分量保持扩充模式的目标最少行数',
    )
    parser.add_argument(
        '--target-cols',
        dest='sparse_target_cols',
        type=int,
        default=MIN_GENERATED_COLS,
        help='分量保持扩充模式的目标最少列数',
    )
    parser.add_argument(
        '--expand-min-components',
        type=int,
        default=MIN_GENERATED_COMPONENTS,
        help='分量保持扩充模式的初始分量数下限',
    )
    parser.add_argument(
        '--expand-max-components',
        type=int,
        default=MAX_GENERATED_COMPONENTS,
        help='分量保持扩充模式的初始分量数上限',
    )
    parser.add_argument(
        '--max-row-width',
        type=int,
        default=MAX_GENERATED_ROW_WIDTH,
        help='扩充行允许的最大列数，用于限制列覆盖频率',
    )
    parser.add_argument(
        '--max-column-ratio',
        type=float,
        default=MAX_COLUMN_OCCUPANCY_RATIO,
        help='单列最多可覆盖的总行数比例',
    )
    parser.add_argument(
        '--search-seeds',
        type=int,
        default=3,
        help='自动模式每张图尝试的连续种子数',
    )
    parser.add_argument(
        '--randomize-candidates',
        action='store_true',
        help='随机打乱通过图级筛选的候选，而不是按拓扑分数排序',
    )
    parser.add_argument(
        '--max-replications',
        type=int,
        default=16,
        help=(
            '复制次数搜索上限；选图模式用于硬门槛，--all 模式用于尽力缩放'
        ),
    )
    parser.add_argument(
        '--min-replications',
        type=int,
        default=1,
        help='复制次数搜索下限；显式设置后从该副本数开始尝试',
    )
    parser.add_argument(
        '--base-matrix-cols-min',
        type=int,
        default=0,
        help='复制前基础矩阵允许进入计数的列数下限',
    )
    parser.add_argument(
        '--exclude-name',
        action='append',
        default=[],
        help='自动选图时排除的图名，可重复指定',
    )
    parser.add_argument(
        '--exclude-matrix-dir',
        action='append',
        default=[],
        help='排除该目录中同名矩阵对应的图，可重复指定',
    )
    parser.add_argument(
        '--min-edges',
        type=int,
        default=135,
        help='自动选图时允许的最少边数；--all 模式忽略',
    )
    parser.add_argument(
        '--max-edges',
        type=int,
        default=140,
        help='自动选图时允许的最多边数；--all 模式忽略',
    )
    parser.add_argument(
        '--min-nodes',
        type=int,
        default=95,
        help='自动选图时允许的最少节点数；--all 模式忽略',
    )
    parser.add_argument(
        '--max-nodes',
        type=int,
        default=100,
        help='自动选图时允许的最多节点数；--all 模式忽略',
    )
    parser.add_argument(
        '--min-fill-edges',
        type=int,
        default=140,
        help='自动选图的 Min-fill 增边数下限；--all 模式忽略',
    )
    parser.add_argument(
        '--min-elimination-width',
        type=int,
        default=9,
        help='自动选图的最小消元宽度；--all 模式忽略',
    )
    parser.add_argument(
        '--min-degree-std',
        type=float,
        default=1.30,
        help='自动选图的最小度标准差；--all 模式忽略',
    )
    parser.add_argument(
        '--max-articulation-ratio',
        type=float,
        default=0.25,
        help='自动选图允许的最大割点比例；--all 模式忽略',
    )
    parser.add_argument(
        '--matrix-rows-min',
        type=int,
        default=37001,
        help='目标矩阵最少行数；--all 模式仅用于尽力复制',
    )
    parser.add_argument(
        '--matrix-rows-max',
        type=int,
        default=60000,
        help='目标矩阵最多行数；--all 模式仅用于尽力复制',
    )
    parser.add_argument(
        '--matrix-cols-min',
        type=int,
        default=161,
        help='目标矩阵最少列数；--all 模式仅用于尽力复制',
    )
    parser.add_argument(
        '--matrix-cols-max',
        type=int,
        default=240,
        help='目标矩阵最多列数；--all 模式仅用于尽力复制',
    )
    parser.add_argument(
        '--min-components',
        type=int,
        default=10,
        help='自动选图要求的复制后最终矩阵最少连通分量数；--all 模式忽略',
    )
    parser.add_argument(
        '--max-components',
        type=int,
        default=10,
        help='自动选图要求的复制后最终矩阵最多连通分量数；--all 模式忽略',
    )
    parser.add_argument(
        '--min-largest-area-share',
        type=float,
        default=0.14,
        help='最大连通分量面积占比下限；--all 模式忽略',
    )
    parser.add_argument(
        '--max-largest-area-share',
        type=float,
        default=0.24,
        help='最大连通分量面积占比上限；--all 模式忽略',
    )
    parser.add_argument(
        '--min-solution-log10',
        type=int,
        default=95,
        help='自动选图要求的最小解数 log10；--all 模式忽略',
    )
    parser.add_argument(
        '--target-matrix-rows',
        type=int,
        default=40000,
        help='自动选图评分的目标行数；--all 模式忽略',
    )
    parser.add_argument(
        '--target-matrix-cols',
        type=int,
        default=175,
        help='自动选图评分的目标列数；--all 模式忽略',
    )
    parser.add_argument(
        '--target-area-share',
        type=float,
        default=0.18,
        help='自动选图评分的目标最大分量面积占比；--all 模式忽略',
    )
    args = parser.parse_args()

    auto_select = args.select_rome_dir is not None
    if args.seed is None:
        args.seed = DEFAULT_SEED
    if args.min_blocks is None:
        args.min_blocks = (
            DEFAULT_AUTO_MIN_BLOCKS if auto_select else DEFAULT_MIN_BLOCKS
        )
    if args.max_blocks is None:
        args.max_blocks = (
            DEFAULT_AUTO_MAX_BLOCKS if auto_select else DEFAULT_MAX_BLOCKS
        )
    if args.min_extra_solutions is None:
        args.min_extra_solutions = (
            DEFAULT_AUTO_MIN_EXTRA_SOLUTIONS
            if auto_select
            else DEFAULT_MIN_EXTRA_SOLUTIONS
        )
    if args.max_extra_solutions is None:
        args.max_extra_solutions = (
            DEFAULT_AUTO_MAX_EXTRA_SOLUTIONS
            if auto_select
            else DEFAULT_MAX_EXTRA_SOLUTIONS
        )

    if args.min_blocks < 2 or args.max_blocks < args.min_blocks:
        parser.error('require 2 <= --min-blocks <= --max-blocks')
    if args.target_block_size is not None and args.target_block_size < 3:
        parser.error('--target-block-size must be at least 3')
    if (
        args.min_extra_solutions < 1
        or args.max_extra_solutions < args.min_extra_solutions
    ):
        parser.error(
            'require 1 <= --min-extra-solutions <= --max-extra-solutions'
        )
    if args.zdd_safety_limit < 1 or args.max_rows < 1:
        parser.error('--zdd-safety-limit and --max-rows must be positive')
    if args.select_count < 1 or args.search_seeds < 1:
        parser.error('--select-count and --search-seeds must be positive')
    if args.random_count < 1:
        parser.error('--random-count must be positive')
    if (
        args.expand_min_components < MIN_GENERATED_COMPONENTS
        or args.expand_max_components > MAX_GENERATED_COMPONENTS
        or args.expand_max_components < args.expand_min_components
    ):
        parser.error(
            'require 8 <= --expand-min-components <= '
            '--expand-max-components <= 20'
        )
    if (
        args.sparse_target_rows < MIN_GENERATED_ROWS
        or args.sparse_target_cols < MIN_GENERATED_COLS
    ):
        parser.error(
            f'expand mode requires at least {MIN_GENERATED_ROWS} target rows '
            f'and {MIN_GENERATED_COLS} target columns'
        )
    if args.max_row_width < 2:
        parser.error('--max-row-width must be at least 2')
    if not 0.0 < args.max_column_ratio <= 0.2:
        parser.error('--max-column-ratio must be in (0, 0.2]')
    if args.max_replications < 1:
        parser.error('--max-replications must be positive')
    if args.min_replications < 1 or args.min_replications > args.max_replications:
        parser.error('require 1 <= --min-replications <= --max-replications')
    if args.base_matrix_cols_min < 0:
        parser.error('--base-matrix-cols-min must be non-negative')
    if (
        args.matrix_rows_min < 1
        or args.matrix_rows_max < args.matrix_rows_min
        or args.matrix_cols_min < 1
        or args.matrix_cols_max < args.matrix_cols_min
        or args.min_components < 1
        or args.max_components < args.min_components
        or args.min_largest_area_share < 0
        or args.max_largest_area_share < args.min_largest_area_share
        or args.min_solution_log10 < 0
    ):
        parser.error('invalid matrix profile bounds')
    args.min_solution_count = 10 ** args.min_solution_log10
    random.seed(args.seed)

    MIN_BLOCKS = args.min_blocks
    MAX_BLOCKS = args.max_blocks
    MIN_EXTRA_SOLUTIONS_PER_BLOCK = args.min_extra_solutions
    MAX_EXTRA_SOLUTIONS_PER_BLOCK = args.max_extra_solutions
    ZDD_SAFETY_LIMIT = args.zdd_safety_limit
    MAX_MATRIX_ROWS = args.max_rows
    TARGET_BLOCK_NODES = args.target_block_size

    zdd_engine_bin = os.path.abspath(args.zdd_engine)
    if not os.path.isfile(zdd_engine_bin):
        print(f"错误: 找不到 ZDD 引擎 {zdd_engine_bin}", file=sys.stderr)
        sys.exit(1)
    temp_dir = os.path.abspath(args.temp_dir)
    os.makedirs(temp_dir, exist_ok=True)
    output_dir = os.path.abspath(args.output)
    os.makedirs(output_dir, exist_ok=True)

    if args.expand_rome_dir:
        try:
            return generate_random_expanded_rome_cases(
                args, zdd_engine_bin
            )
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2
    if args.select_rome_dir:
        try:
            return select_and_generate_topology_cases(args, zdd_engine_bin)
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2
    if args.all:
        try:
            return convert_all_graphml_cases(args, zdd_engine_bin)
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2
    if args.input:
        graph_file = os.path.abspath(args.input)
        if not os.path.isfile(graph_file):
            print(f"错误: 找不到输入文件 {graph_file}")
            sys.exit(1)
        process_single_task(
            graph_file,
            zdd_engine_bin,
            temp_dir,
            output_dir,
            zdd_seed=args.seed,
        )
    else:
        folder = os.path.abspath(args.directory)
        if not os.path.isdir(folder):
            print(f"错误: 找不到文件夹 {folder}")
            sys.exit(1)
        targets = sorted(glob.glob(os.path.join(folder, "*.in")))
        if not targets:
            print(f"警告: {folder} 下未找到任何 .in 文件")
            sys.exit(0)
        print(f"找到 {len(targets)} 个 .in 文件, 开始批量处理...")
        for fp in targets:
            base_name = os.path.splitext(os.path.basename(fp))[0]
            expected = os.path.join(output_dir, f"{base_name}.txt")
            # if os.path.exists(expected):
            #     print(f"[跳过] 输出 {expected} 已存在")
            #     continue
            process_single_task(
                fp,
                zdd_engine_bin,
                temp_dir,
                output_dir,
                zdd_seed=args.seed,
            )

    print(f"\n--- 全部任务结束 ---")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
