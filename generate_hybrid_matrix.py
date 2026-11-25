#!/usr/bin/env python3
"""Generate a controlled componentized exact-cover matrix for Hybrid tuning."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
from pathlib import Path


def partition_solution(
    columns: list[int], max_row_width: int, rng: random.Random
) -> list[tuple[int, ...]]:
    shuffled = columns[:]
    rng.shuffle(shuffled)
    rows: list[tuple[int, ...]] = []
    cursor = 0
    while cursor < len(shuffled):
        width = rng.randint(1, max_row_width)
        rows.append(tuple(sorted(shuffled[cursor : cursor + width])))
        cursor += width
    return rows


def generate_block(
    block_index: int,
    block_kind: str,
    rows_per_block: int,
    cols_per_block: int,
    max_row_width: int,
    add_pivot: bool,
    column_offset: int,
    rng: random.Random,
) -> tuple[list[list[int]], dict[str, object]]:
    columns = list(range(1, cols_per_block + 1))
    rows: set[tuple[int, ...]]
    noise_columns = columns
    solution_columns = columns
    if add_pivot:
        if cols_per_block < 6:
            raise ValueError(
                f"block {block_index}: pivot mode requires at least 6 columns"
            )
        pivot = cols_per_block
        connector = cols_per_block - 1
        rows = {(pivot,), (connector, pivot)}
        solution_columns = columns[:-1]
        noise_columns = columns[:-1]
    else:
        rows = set()
    rows.update(
        partition_solution(solution_columns, max_row_width, rng)
    )
    attempts = 0
    attempt_limit = max(10_000, rows_per_block * 200)
    while len(rows) < rows_per_block and attempts < attempt_limit:
        attempts += 1
        width = rng.randint(2, max_row_width)
        row = tuple(sorted(rng.sample(noise_columns, width)))
        rows.add(row)
    if len(rows) < rows_per_block:
        raise RuntimeError(
            f"block {block_index}: only {len(rows)} unique rows for "
            f"{rows_per_block} requested with {cols_per_block} columns"
        )

    global_rows = [
        [column + column_offset for column in row]
        for row in sorted(rows)
    ]
    return global_rows, {
        "index": block_index,
        "kind": block_kind,
        "rows": len(global_rows),
        "cols": cols_per_block,
        "max_row_width": max(len(row) for row in rows),
        "pivot": int(add_pivot),
        "column_offset": column_offset,
    }


def write_matrix(output: Path, rows: list[list[int]], columns: int) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8") as stream:
        stream.write(f"{columns} {len(rows)}\n")
        for row in rows:
            stream.write(f"{len(row)} {' '.join(map(str, row))}\n")


def unique_row_capacity(
    columns: int, max_row_width: int, pivot: bool
) -> int:
    noise_columns = columns - 1 if pivot else columns
    width_limit = min(max_row_width, noise_columns)
    capacity = sum(
        math.comb(noise_columns, width)
        for width in range(1, width_limit + 1)
    )
    if pivot:
        capacity += 2
    return capacity


def generate_case(
    args: argparse.Namespace,
    source_graph: Path | None,
    output: Path,
    write_sidecars: bool = True,
) -> dict[str, object]:
    effective_seed = args.seed
    if source_graph is not None:
        digest = hashlib.sha256(source_graph.read_bytes()).hexdigest()
        effective_seed ^= int(digest[:8], 16)
    rng = random.Random(effective_seed)
    block_count = rng.randint(args.block_min, args.block_max)
    all_rows: list[list[int]] = []
    block_reports: list[dict[str, object]] = []
    column_offset = 0
    for block_index in range(block_count):
        is_hard = block_index < args.hard_blocks
        rows_per_block = rng.randint(
            args.hard_rows_min if is_hard else args.filler_rows_min,
            args.hard_rows_max if is_hard else args.filler_rows_max,
        )
        col_min = (
            args.hard_cols_min if is_hard else args.filler_cols_min
        )
        col_max = (
            args.hard_cols_max if is_hard else args.filler_cols_max
        )
        width_limit = (
            args.max_row_width
            if is_hard
            else args.filler_max_row_width
            if args.hard_blocks
            else args.max_row_width
        )
        pivot = args.pivot if is_hard else False
        feasible_columns = [
            columns
            for columns in range(col_min, col_max + 1)
            if unique_row_capacity(columns, width_limit, pivot)
            >= rows_per_block
        ]
        if not feasible_columns:
            raise RuntimeError(
                f"block {block_index}: ranges cannot produce "
                f"{rows_per_block} unique rows with "
                f"{col_min}-{col_max} columns and "
                f"max row width {width_limit}"
            )
        cols_per_block = rng.choice(feasible_columns)
        block_rows, report = generate_block(
            block_index,
            "hard" if is_hard else "filler",
            rows_per_block if args.hard_blocks else args.rows_per_block,
            cols_per_block if args.hard_blocks else args.cols_per_block,
            (
                args.max_row_width
                if is_hard
                else args.filler_max_row_width
                if args.hard_blocks
                else args.max_row_width
            ),
            args.pivot if is_hard else False,
            column_offset,
            rng,
        )
        all_rows.extend(block_rows)
        block_reports.append(report)
        column_offset += int(report["cols"])
    rng.shuffle(all_rows)
    write_matrix(output, all_rows, column_offset)

    report_path = output.with_suffix(".report.csv")
    if write_sidecars:
        with report_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(
                stream, fieldnames=list(block_reports[0])
            )
            writer.writeheader()
            writer.writerows(block_reports)

    manifest = {
        "output": str(output.resolve()),
        "seed": effective_seed,
        "base_seed": args.seed,
        "source_graph": (
            str(source_graph) if source_graph is not None else None
        ),
        "blocks": block_count,
        "blocks_range": [args.block_min, args.block_max],
        "rows_per_block": args.rows_per_block,
        "cols_per_block": args.cols_per_block,
        "max_row_width": args.max_row_width,
        "pivot": args.pivot,
        "hard_blocks": args.hard_blocks,
        "hard_rows_per_block": args.hard_rows_per_block,
        "hard_cols_per_block": args.hard_cols_per_block,
        "hard_rows_range": [args.hard_rows_min, args.hard_rows_max],
        "hard_cols_range": [args.hard_cols_min, args.hard_cols_max],
        "filler_rows_per_block": args.filler_rows_per_block,
        "filler_cols_per_block": args.filler_cols_per_block,
        "filler_rows_range": [args.filler_rows_min, args.filler_rows_max],
        "filler_cols_range": [args.filler_cols_min, args.filler_cols_max],
        "filler_max_row_width": args.filler_max_row_width,
        "rows": len(all_rows),
        "cols": column_offset,
        "known_solution_count_lower_bound": 1,
        "block_reports": block_reports,
    }
    if write_sidecars:
        manifest["report"] = str(report_path.resolve())
        output.with_suffix(".manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    print(
        f"generated rows={len(all_rows)} cols={column_offset} "
        f"blocks={block_count} output={output}"
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Single matrix: --output FILE. Batch conversion: "
            "--graph-dir DIR --output-dir DIR. Add --count N to sample "
            "N graphs randomly; omit --count or use 0 for all graphs."
        ),
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--graph-dir", type=Path)
    parser.add_argument("--pattern", default="*.graphml")
    parser.add_argument(
        "--count",
        "--random-count",
        dest="count",
        type=int,
        default=0,
        help="randomly select N graphs in batch mode; 0 means all",
    )
    parser.add_argument("--seed", type=int, default=20261120)
    parser.add_argument(
        "--source-graph",
        type=Path,
        help="optional GraphML file whose content perturbs the matrix seed",
    )
    parser.add_argument("--blocks", type=int)
    parser.add_argument("--min-blocks", type=int)
    parser.add_argument("--max-blocks", type=int)
    parser.add_argument("--rows-per-block", type=int, default=100)
    parser.add_argument("--cols-per-block", type=int, default=16)
    parser.add_argument("--max-row-width", type=int, default=3)
    parser.add_argument(
        "--hard-blocks",
        type=int,
        default=0,
        help="leading blocks that use the hard-block settings",
    )
    parser.add_argument("--hard-rows-per-block", type=int, default=500)
    parser.add_argument("--hard-cols-per-block", type=int, default=20)
    parser.add_argument("--hard-min-rows-per-block", type=int)
    parser.add_argument("--hard-max-rows-per-block", type=int)
    parser.add_argument("--hard-min-cols-per-block", type=int)
    parser.add_argument("--hard-max-cols-per-block", type=int)
    parser.add_argument("--filler-rows-per-block", type=int, default=3000)
    parser.add_argument("--filler-cols-per-block", type=int, default=12)
    parser.add_argument("--filler-min-rows-per-block", type=int)
    parser.add_argument("--filler-max-rows-per-block", type=int)
    parser.add_argument("--filler-min-cols-per-block", type=int)
    parser.add_argument("--filler-max-cols-per-block", type=int)
    parser.add_argument("--filler-max-row-width", type=int, default=8)
    parser.add_argument(
        "--pivot",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="add a low-degree pivot row while keeping the component connected",
    )
    args = parser.parse_args()

    batch_mode = args.graph_dir is not None
    if batch_mode and args.output is not None:
        parser.error("--graph-dir cannot be combined with --output")
    if not batch_mode and args.output is None:
        parser.error("single mode requires --output")
    if batch_mode and args.output_dir is None:
        parser.error("--graph-dir requires --output-dir")
    if not batch_mode and args.output_dir is not None:
        parser.error("--output-dir requires --graph-dir")
    if batch_mode and args.source_graph is not None:
        parser.error("--source-graph is only valid with --output")

    def resolve_range(
        exact: int,
        minimum: int | None,
        maximum: int | None,
        name: str,
    ) -> tuple[int, int]:
        if minimum is None and maximum is None:
            if exact < 1:
                parser.error(f"{name} must be positive")
            return exact, exact
        if minimum is None or maximum is None:
            parser.error(
                f"{name} minimum and maximum must be specified together"
            )
        if minimum < 1 or maximum < minimum:
            parser.error(
                f"require 1 <= {name} minimum <= {name} maximum"
            )
        return minimum, maximum

    if args.blocks is None and (
        args.min_blocks is None and args.max_blocks is None
    ):
        args.min_blocks = 8
        args.max_blocks = 8
    if args.blocks is not None and (
        args.min_blocks is not None or args.max_blocks is not None
    ):
        parser.error("--blocks cannot be combined with --min/max-blocks")
    if args.blocks is not None:
        args.block_min, args.block_max = resolve_range(
            args.blocks, None, None, "blocks"
        )
    else:
        args.block_min, args.block_max = resolve_range(
            8, args.min_blocks, args.max_blocks, "blocks"
        )

    (
        args.hard_rows_min,
        args.hard_rows_max,
    ) = resolve_range(
        args.hard_rows_per_block,
        args.hard_min_rows_per_block,
        args.hard_max_rows_per_block,
        "hard rows per block",
    )
    (
        args.hard_cols_min,
        args.hard_cols_max,
    ) = resolve_range(
        args.hard_cols_per_block,
        args.hard_min_cols_per_block,
        args.hard_max_cols_per_block,
        "hard columns per block",
    )
    (
        args.filler_rows_min,
        args.filler_rows_max,
    ) = resolve_range(
        args.filler_rows_per_block,
        args.filler_min_rows_per_block,
        args.filler_max_rows_per_block,
        "filler rows per block",
    )
    (
        args.filler_cols_min,
        args.filler_cols_max,
    ) = resolve_range(
        args.filler_cols_per_block,
        args.filler_min_cols_per_block,
        args.filler_max_cols_per_block,
        "filler columns per block",
    )

    if args.rows_per_block < 1:
        parser.error("--rows-per-block must be positive")
    if args.cols_per_block < args.max_row_width:
        parser.error("--cols-per-block must be >= --max-row-width")
    if args.max_row_width < 1:
        parser.error("--max-row-width must be positive")
    if args.count < 0:
        parser.error("--count must be >= 0")
    if args.hard_blocks < 0 or args.hard_blocks > args.block_min:
        parser.error(
            "--hard-blocks must be in [0, minimum block count]"
        )
    if args.hard_blocks:
        if args.hard_cols_min < args.max_row_width:
            parser.error(
                "hard minimum columns per block must be "
                ">= --max-row-width"
            )
        if args.filler_cols_min < args.filler_max_row_width:
            parser.error(
                "filler minimum columns per block must be "
                ">= --filler-max-row-width"
            )
        if (
            unique_row_capacity(
                args.hard_cols_max,
                args.max_row_width,
                args.pivot,
            )
            < args.hard_rows_max
        ):
            parser.error(
                "hard row/column ranges cannot generate the requested "
                "unique rows; increase --hard-max-cols-per-block or "
                "reduce --hard-max-rows-per-block"
            )
        if (
            unique_row_capacity(
                args.filler_cols_max,
                args.filler_max_row_width,
                False,
            )
            < args.filler_rows_max
        ):
            parser.error(
                "filler row/column ranges cannot generate the requested "
                "unique rows; increase --filler-max-cols-per-block or "
                "reduce --filler-max-rows-per-block"
            )
        maximum_hard_area = (
            args.hard_rows_max * args.hard_cols_max
        )
        minimum_filler_area = (
            args.filler_rows_min * args.filler_cols_min
        )
        if minimum_filler_area <= maximum_hard_area:
            parser.error(
                "minimum filler area must exceed maximum hard area so "
                "the hard block remains the minimum-area Dyn candidate"
            )

    if not batch_mode:
        source_graph = None
        if args.source_graph is not None:
            source_graph = args.source_graph.resolve()
            if not source_graph.is_file():
                parser.error(f"source graph not found: {source_graph}")
        generate_case(args, source_graph, args.output)
        return 0

    graph_dir = args.graph_dir.resolve()
    if not graph_dir.is_dir():
        parser.error(f"graph directory not found: {graph_dir}")
    graphs = sorted(graph_dir.glob(args.pattern))
    if not graphs:
        parser.error(
            f"no graphs matching {args.pattern!r} in {graph_dir}"
        )
    selection_rng = random.Random(args.seed)
    if args.count > 0:
        if args.count > len(graphs):
            parser.error(
                f"--count {args.count} exceeds available graphs "
                f"({len(graphs)})"
            )
        graphs = selection_rng.sample(graphs, args.count)
        graphs.sort()

    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_rows = []
    seen_stems: set[str] = set()
    for graph_path in graphs:
        if graph_path.stem in seen_stems:
            parser.error(f"duplicate graph stem: {graph_path.stem}")
        seen_stems.add(graph_path.stem)
        manifest_rows.append(
            generate_case(
                args,
                graph_path.resolve(),
                output_dir / f"{graph_path.stem}.txt",
                write_sidecars=False,
            )
        )
    batch_manifest = {
        "mode": "batch",
        "graph_dir": str(graph_dir),
        "pattern": args.pattern,
        "available_graphs": len(
            list(graph_dir.glob(args.pattern))
        ),
        "generated_graphs": len(manifest_rows),
        "count": args.count,
        "base_seed": args.seed,
        "cases": manifest_rows,
    }
    (output_dir / "batch_manifest.json").write_text(
        json.dumps(batch_manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        f"generated {len(manifest_rows)} matrices in {output_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
