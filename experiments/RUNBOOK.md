# Topology-Aware Experiment Runbook

All commands run from `GMLToMat`.

## Generated Inputs

- Selected matrices: `matrices/`
- Normalized `.in` graphs: `inputs/`
- Three seed candidates per graph: `candidates/`
- Selection metrics: `selection_report.csv`
- Frozen generator criteria: `selection_manifest.json`

### 1.1 Full Rome-3 Conversion

```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 generate_exact_cover.py \
  --all graphs_graphml/rome_3 \
  --output ../Algorithm_DXD/data/benchmarks/rome3_matrices \
  --seed 20261113 \
  --min-blocks 10 --max-blocks 10 \
  --min-extra-solutions 4500 --max-extra-solutions 5000 \
  --zdd-safety-limit 150000 \
  --max-rows 250000 \
  --matrix-rows-min 160000 --matrix-rows-max 250000 \
  --matrix-cols-min 750 --matrix-cols-max 2000 \
  --min-replications 5 --max-replications 8
```


### Topology-Filtered Selection

如果确实需要节点数、边数、拓扑分数或排除目录筛选，应使用
`--select-rome-dir`，不能使用 `--all`。例如：

```bash
python3 generate_exact_cover.py \
  --select-rome-dir graphs_graphml/rome_3 \
  --output experiments/test \
  --seed 20261116 \
  --select-count 20 \
  --search-seeds 3 \
  --min-blocks 8 --max-blocks 16 \
  --randomize-candidates \
  --matrix-rows-min 150000 --matrix-rows-max 160000 \
  --matrix-cols-min 750 --matrix-cols-max 1000 \

  --exclude-matrix-dir experiments/rome_graphs_to_matrices/matrices \
  --min-edges 120 --max-edges 160 \
  --min-nodes 90 --max-nodes 100 \
  --min-components 50 --max-components 80 \
  --min-replications 5 --max-replications 8
  --min-extra-solutions 4500 --max-extra-solutions 5000 \
```

分量内部扩展方式：
1. 从 GraphML 目录随机选图。
2. 按 Min-fill 顺序切分，生成 8–16 个初始 ZDD 分量。
3. 某个分量生成失败时，尝试新的节点子集补足分量数。
4. 将目标行数、列数分配到各个分量。
5. 在每个分量独立的列空间内构造稀疏分成行，控制 max_row_width。
6. 检查唯一行、唯一分量，以及最大列覆盖率，防止单列覆盖过多导致矩阵坍塌。
7. 最终硬检查行数、列数和连通分量数。

```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 generate_exact_cover.py \
  --expand-rome-dir graphs_graphml/rome_3 \
  --output output/test \
  --seed 20261116 \
  --random-count 1 \
  --expand-min-components 8 \
  --expand-max-components 12 \
  --target-rows 20000 \
  --target-cols 400 \
  --max-row-width 8 \
  --max-column-ratio 0.15
```

```bash
python3 generate_hybrid_matrix.py \
  --output experiments/test/hybrid/case01.txt \
  --seed 20261120 \
  --blocks 54 \
  --hard-blocks 1 \
  --pivot \
  --max-row-width 3 \
  --hard-rows-per-block 400 \
  --hard-cols-per-block 40 \
  --filler-rows-per-block 1500 \
  --filler-cols-per-block 40 \
  --filler-max-row-width 8
```

## Hybrid Controlled-Matrix Tuning Workflow

### 1. Recommended Seed Range

The following range put legacy Hybrid close to its 120-second boundary:

```text
blocks:                   9
hard blocks:              1
hard rows:                1150-1200
hard columns:             23
hard max row width:       3
filler rows per block:    3500
filler columns per block: 12
filler max row width:     8
```

Observed legacy Hybrid runtimes:

| H rows | H columns | Typical runtime |
| ---: | ---: | ---: |
| 1000 | 20 | 13 s |
| 1500 | 22 | 86 s |
| 1150 | 23 | 109 s |
| 1200 | 23 | 114 s |
| 1300 | 23 | 127 s, already over 120 s |
| 1400 | 23 | 132 s, already over 120 s |
| >=1500 | 23 | frequently exceeds 135 s |

The transition from 22 to 23 hard-component columns is strongly nonlinear.
When tuning runtime, change H rows/columns first. Do not increase filler count expecting a large runtime increase.

### 2. Randomly Select `count` Graphs

The selection is deterministic for a fixed `--seed`.

```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 generate_hybrid_matrix.py \
  --graph-dir graphs_graphml/rome_3 \
  --output-dir experiments/hybrid_tune_count20 \
  --count 20 \
  --seed 20261120 \
  --blocks 16 \
  --hard-blocks 1 \
  --pivot \
  --max-row-width 3 \
  --hard-min-rows-per-block 1200 \
  --hard-max-rows-per-block 1400 \
  --hard-min-cols-per-block 30 \
  --hard-max-cols-per-block 35 \
  --filler-min-rows-per-block 4000 \
  --filler-max-rows-per-block 4500 \ 
  --filler-min-cols-per-block 24 \
  --filler-max-cols-per-block 40 \
  --filler-max-row-width 8
```

Output:

```text
experiments/test/hybrid_tune_count20_h1200_c23/<graph-stem>.txt
experiments/test/hybrid_tune_count20_h1200_c23/batch_manifest.json
```

Batch mode writes only the matrices and the aggregate manifest. Per-case
metadata and each block's actual row/column dimensions are embedded under the
`cases` entry in `batch_manifest.json`; no per-case manifest or report files are
created. Single-file mode (`--output FILE`) still writes the sidecar report and
manifest for that one matrix.

Omit `--count`, or set `--count 0`, to convert every matching GraphML:

```bash
python3 generate_hybrid_matrix.py \
  --graph-dir graphs_graphml/rome_3 \
  --output-dir experiments/test/hybrid_tune_all_h1200_c23 \
  --count 0 \
  --seed 20261120 \
  --blocks 9 \
  --hard-blocks 1 \
  --pivot \
  --max-row-width 3 \
  --hard-rows-per-block 1200 \
  --hard-cols-per-block 23 \
  --filler-rows-per-block 3500 \
  --filler-cols-per-block 12 \
  --filler-max-row-width 8
```

Use another extension/pattern when the source directory is not GraphML:

```text
--pattern '*.in'
```

### 2.1 Randomize Block and Block-Size Ranges

Fixed parameters are still supported:

```text
--blocks 16
--hard-rows-per-block 1200
--hard-cols-per-block 23
--filler-rows-per-block 3500
--filler-cols-per-block 12
```

To give every generated case a different block count and block dimensions, use
inclusive min/max ranges instead:

```text
--min-blocks / --max-blocks
--hard-min-rows-per-block / --hard-max-rows-per-block
--hard-min-cols-per-block / --hard-max-cols-per-block
--filler-min-rows-per-block / --filler-max-rows-per-block
--filler-min-cols-per-block / --filler-max-cols-per-block
```

测例生成命令:

```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 generate_hybrid_matrix.py \
  --graph-dir graphs_graphml/rome_3 \
  --output-dir ../Algorithm_DXD/data/benchmarks/rome3_350 \
  --count 0 \
  --seed 20261127 \
  --min-blocks 20 --max-blocks 25 \
  --hard-blocks 1 \
  --pivot \
  --max-row-width 3 \
  --hard-min-rows-per-block 1350 --hard-max-rows-per-block 1400 \
  --hard-min-cols-per-block 23 --hard-max-cols-per-block 24 \
  --filler-min-rows-per-block 3600 --filler-max-rows-per-block 3700 \
  --filler-min-cols-per-block 13 --filler-max-cols-per-block 14 \
  --filler-max-row-width 8
```

记录一下DXZ接近超时的指令：
```bash
 python3 generate_hybrid_matrix.py   
 --graph-dir graphs_graphml/rome_3   
 --output-dir experiments/hybrid_tune_count20   
 --count 20   --seed 20261120   
 --min-blocks 16   --max-blocks 20   
 --hard-blocks 1   --pivot   
 --max-row-width 3   
 --hard-min-rows-per-block 1350   --hard-max-rows-per-block 1400   --hard-min-cols-per-block 23   --hard-max-cols-per-block 24   --filler-min-rows-per-block 3600  --filler-max-rows-per-block 3650   
 --filler-min-cols-per-block 12   --filler-max-cols-per-block 13   --filler-max-row-width 8
```

The generator validates the worst case for Dyn seed selection:

```text
minimum possible F area = min_filler_rows * min_filler_cols
maximum possible H area = max_hard_rows * max_hard_cols
```

### 4. Stage A: Find a Non-Timeout Hybrid Range

Run legacy Hybrid (DXD, DXD-thredhold) without statistics first:

```bash
python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --pattern 'grafo*.txt' \
  --result-dir results/hybrid_tune_count20_F_legacy \
  --algorithms hybrid \
  --hybrid-engine legacy \
  --hybrid-threads 8 \
  --hybrid-ett-area-divisor 10 \
  --solver-time-limit 1500 \
  --hybrid-process-timeout 1530 \
  --skip-model-size

  dxd dxd_threshold
  --dxd-threads 8 \
  --dxd-threshold-threads 8 \
  --threshold-ratio 0.75 \
  --dxd-process-timeout 1500 \
```

run DXZ:
```bash

python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --pattern 'grafo*.txt' \
  --result-dir results/dxz_tune_count20_F \
  --algorithms dxz \
  --solver-time-limit 1500 \
  --dxz-process-timeout 1530 \
  --skip-model-size
```

Runtime Hybrid

```bash
python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/hybrid_tune_count20_F_runtime \
  --algorithms hybrid \
  --hybrid-engine runtime \
  --hybrid-threads 8 \
  --threshold-ratio 0.50 \
  --solver-time-limit 1500 \
  --hybrid-process-timeout 1530 \
  --skip-model-size
```

### 5. Stage B: Require DXZ Timeout

Run DXZ only on the survivor directory:

```bash
python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/test/hybrid_survivors \
  --result-dir results/hybrid_survivors_dxz \
  --algorithms dxz \
  --dxz-threads 1 \
  --solver-time-limit 120 \
  --dxz-process-timeout 120 \
  --skip-model-size
```

### 6. Stage C: Verify Dyn/BFS Metrics

Statistics collection is enabled only by `--stats-mode`,
`--enable-cc-stats`, `--debug`, or an explicit decision log. Run normal
performance comparisons without those options.

Only after both Hybrid success and DXZ timeout are established, run legacy Hybrid statistics:

```bash
python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/hybrid_legacy_stats \
  --algorithms hybrid \
  --hybrid-engine legacy \
  --hybrid-threads 8 \
  --hybrid-ett-area-divisor 10 \
  --solver-time-limit 1500 \
  --hybrid-process-timeout 1560 \
  --stats-mode
```

Important fields:

```text
hybrid_decrement_calls_N   # DecUpdate calls
hybrid_bfs_queries         # BFS calls
hybrid_ett_builds          # must normally be 1
```

For runtime Hybrid, use 

```bash
python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/hybrid_runtime_stats_r0.5 \
  --algorithms hybrid \
  --hybrid-engine runtime \
  --hybrid-threads 8 \
  --threshold-ratio 0.50 \
  --solver-time-limit 1500 \
  --hybrid-process-timeout 1560 \
  --stats-mode
```

DXD-theshold:
```bash
python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/dxd-threshold \
  --algorithms dxd_threshold \
  --solver-time-limit 1500 \
  --dxd-threshold-threads 8 \
  --threshold-ratio 0.50 \
  --dxd-process-timeout 1530
  --skip-model-size

python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/dxd-threshold_stats_r0.5 \
  --algorithms dxd_threshold \
  --solver-time-limit 1500 \
  --dxd-threshold-threads 8 \
  --threshold-ratio 0.50 \
  --dxd-process-timeout 1560 \
  --enable-cc-stats
```


统计模式并发实验：
```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/ec_solver_experiments \
  --algorithms dxz dxd dxd_threshold hybrid \
  --dxz-threads 1 \
  --dxd-threads 1 \
  --dxd-threshold-threads 1 \
  --hybrid-threads 1 \
  --stats-mode \
  --workers 4 \
  --threshold-ratio 0.5 \
  --dxz-process-timeout 1530 \
  --dxd-process-timeout 1560 \
  --hybrid-process-timeout 1560
```

8 线程正常模式 DXD:
```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/ec_solver_experiments/dxd_t8 \
  --algorithms dxd \
  --dxd-threads 8 \
  --workers 1 \
  --skip-model-size
```

8 线程正常模式 DXD-threshold:
```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/ec_solver_experiments/dxd_threshold_t8 \
  --algorithms dxd_threshold \
  --dxd-threshold-threads 8 \
  --threshold-ratio 0.5 \
  --workers 1 \
  --skip-model-size
```

8 线程正常模式 Hybrid:
```bash
cd /home/lyh/projects/lyh/Alg_DXD/GMLToMat

python3 run_ec_solver_experiment.py \
  --solver ../Algorithm_DXD/bin/main \
  --input-dir experiments/hybrid_tune_count20_F \
  --result-dir results/ec_solver_experiments/hybrid_t8 \
  --algorithms hybrid \
  --hybrid-threads 8 \
  --threshold-ratio 0.5 \
  --workers 1 \
  --skip-model-size
```

and inspect:

```bash
N = dyn_decrement_calls

Dyn_scan_approx =
    ETd_sum
    × (log2((V_before_sum - Vd_sum) / N) + Er_sum / N)
    + ENd_sum
    + Vd_sum

BFS_scan_total =
    V_before_sum + E_before_sum - Vd_sum - Ed_sum
```

The component-query identity must hold:
```bash
component_query_calls = bfs_calls + dyn_query_calls
```

### 7. Final Full Rome-3 Generation

After a parameter profile has been chosen on the pilot batches:

```bash
python3 generate_hybrid_matrix.py \
  --graph-dir graphs_graphml/rome_3 \
  --output-dir experiments/test/hybrid_final_rome3 \
  --count 0 \
  --seed 20261120 \
  --blocks 9 \
  --hard-blocks 1 \
  --pivot \
  --max-row-width 3 \
  --hard-rows-per-block 1200 \
  --hard-cols-per-block 23 \
  --filler-rows-per-block 3500 \
  --filler-cols-per-block 12 \
  --filler-max-row-width 8
```

Before launching the full formal suite:

1. Regenerate a 20-case sample from the final profile.
2. Confirm Hybrid succeeds within the required limit.
3. Confirm DXZ times out on the intended subset.
4. Run statistics and verify positive DecUpdate count, BFS count, and ETT build
   count.
5. Confirm Hybrid and DXD return the same solution count on medium cases.
6. Repeat once to check timing variance.

The full 350-case run should be started only after these checks pass.
