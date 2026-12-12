#!/usr/bin/env python3
"""v2.63.0 P2-3: 后端代码结构防膨胀棘轮门禁（Structure Ratchet Gate）。

3 条强制棘轮规则（以冻结基线 `scripts/structure_ratchet_baseline.json` 为上限，只许降不许增）：
1. NEW_OVERSIZED_FUNCTION: 严禁新增 `> 180` AST 行的同步/异步函数；
2. NEW_OVERSIZED_FILE: 严禁新增 `> 1,500` 行的 `.py` 文件；
3. NEW_FAT_ROUTE_DB_CALL: v3.2.0 终局清零门禁——严禁全仓 `api/routes/**/*.py` 任何路由文件
   出现直接 `db/session.{execute,query,scalar,scalars}(...)` 或 SQLAlchemy `select(...)`/`delete(...)`/`update(...)` 调用（全局硬上限 0）。

用法：
- python scripts/check_structure_ratchet.py --baseline
- python scripts/check_structure_ratchet.py --update-baseline
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import sys
from typing import Iterable


DEFAULT_APP_ROOT = pathlib.Path(__file__).resolve().parent.parent / "app"
DEFAULT_BASELINE_PATH = pathlib.Path(__file__).resolve().parent / "structure_ratchet_baseline.json"

MAX_FUNC_LINES = 180
MAX_FILE_LINES = 1500
FAT_ROUTE_FILES: tuple[str, ...] = (
    "api/routes/monitor_organize.py",
    "api/routes/drive_accounts.py",
    "api/routes/subscriptions.py",
    "api/routes/dl302_settings.py",
)
_DB_CALL_METHODS: frozenset[str] = frozenset({"execute", "query", "scalar", "scalars"})
_DB_SESSION_NAMES: frozenset[str] = frozenset({"db", "session"})
_SQL_STMT_CALLS: frozenset[str] = frozenset({"select", "delete", "update"})
_ROUTE_PREFIX = "api/routes/"


def _iter_functions(tree: ast.AST, prefix: str = "") -> Iterable[tuple[str, int]]:
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.ClassDef):
            yield from _iter_functions(node, f"{prefix}{node.name}.")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_ln = int(getattr(node, "end_lineno", None) or node.lineno)
            span = max(1, end_ln - int(node.lineno) + 1)
            qname = f"{prefix}{node.name}"
            yield qname, span
            yield from _iter_functions(node, f"{qname}.")
        else:
            yield from _iter_functions(node, prefix)


def _count_direct_db_calls(tree: ast.AST) -> int:
    count = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            if node.func.attr not in _DB_CALL_METHODS:
                continue
            target = node.func.value
            if isinstance(target, ast.Name) and target.id in _DB_SESSION_NAMES:
                count += 1
        elif isinstance(node.func, ast.Name) and node.func.id in _SQL_STMT_CALLS:
            count += 1
    return count


def scan_structure_metrics(root: pathlib.Path) -> dict[str, object]:
    root_resolved = root.resolve()
    files: Iterable[pathlib.Path] = (
        [root_resolved]
        if root_resolved.is_file()
        else sorted(p for p in root_resolved.rglob("*.py") if "__pycache__" not in p.parts)
    )

    oversized_functions: dict[str, int] = {}
    oversized_files: dict[str, int] = {}
    fat_route_db_calls: dict[str, int] = {}
    parse_errors: list[str] = []

    for path in files:
        rel = path.name if root_resolved.is_file() else path.relative_to(root_resolved).as_posix()
        try:
            source = path.read_text(encoding="utf-8-sig")
            tree = ast.parse(source, filename=str(path))
        except Exception as exc:
            parse_errors.append(f"[PARSE_ERROR] {rel}: {exc}")
            continue

        line_count = len(source.splitlines())
        if line_count > MAX_FILE_LINES:
            oversized_files[rel] = line_count

        for qname, span in _iter_functions(tree):
            if span > MAX_FUNC_LINES:
                key = f"{rel}::{qname}"
                oversized_functions[key] = max(oversized_functions.get(key, 0), span)

        if rel.startswith(_ROUTE_PREFIX):
            cnt = _count_direct_db_calls(tree)
            if cnt > 0:
                fat_route_db_calls[rel] = cnt

    return {
        "oversized_functions": {k: oversized_functions[k] for k in sorted(oversized_functions)},
        "oversized_files": {k: oversized_files[k] for k in sorted(oversized_files)},
        "fat_route_db_calls": {k: fat_route_db_calls[k] for k in sorted(fat_route_db_calls)},
        "parse_errors": parse_errors,
    }


def write_baseline(root: pathlib.Path, baseline_path: pathlib.Path) -> int:
    metrics = scan_structure_metrics(root)
    parse_errors = list(metrics["parse_errors"])  # type: ignore[arg-type]
    if parse_errors:
        for err in parse_errors:
            print(err, file=sys.stderr)
        return 1

    payload = {
        "schema": 1,
        "max_func_lines": MAX_FUNC_LINES,
        "max_file_lines": MAX_FILE_LINES,
        "oversized_functions": metrics["oversized_functions"],
        "oversized_files": metrics["oversized_files"],
        "fat_route_db_calls": metrics["fat_route_db_calls"],
    }
    with baseline_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    funcs_cnt = len(metrics["oversized_functions"])  # type: ignore[arg-type]
    files_cnt = len(metrics["oversized_files"])  # type: ignore[arg-type]
    db_total = sum(dict(metrics["fat_route_db_calls"]).values())  # type: ignore[arg-type]
    print(
        f"STRUCTURE_RATCHET_BASELINE_UPDATED path={baseline_path} "
        f"oversized_functions={funcs_cnt} oversized_files={files_cnt} fat_route_db_calls={db_total}"
    )
    return 0


def check_against_baseline(root: pathlib.Path, baseline_path: pathlib.Path) -> tuple[int, list[str]]:
    if not baseline_path.exists():
        msg = f"STRUCTURE_RATCHET_BASELINE_MISSING: {baseline_path}"
        print(msg, file=sys.stderr)
        return 1, [msg]

    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    base_funcs: dict[str, int] = {str(k): int(v) for k, v in (raw.get("oversized_functions") or {}).items()}
    base_files: dict[str, int] = {str(k): int(v) for k, v in (raw.get("oversized_files") or {}).items()}
    base_fat_db: dict[str, int] = {str(k): int(v) for k, v in (raw.get("fat_route_db_calls") or {}).items()}

    metrics = scan_structure_metrics(root)
    violations: list[str] = list(metrics["parse_errors"])  # type: ignore[arg-type]

    cur_funcs: dict[str, int] = metrics["oversized_functions"]  # type: ignore[assignment]
    for key, lines in sorted(cur_funcs.items()):
        if key not in base_funcs:
            violations.append(
                f"[NEW_OVERSIZED_FUNCTION] {key}: {lines} AST lines > {MAX_FUNC_LINES} (not in frozen baseline)"
            )
        elif lines > base_funcs[key]:
            violations.append(
                f"[GROWN_OVERSIZED_FUNCTION] {key}: {lines} AST lines > frozen baseline {base_funcs[key]}"
            )

    cur_files: dict[str, int] = metrics["oversized_files"]  # type: ignore[assignment]
    for rel, lines in sorted(cur_files.items()):
        if rel not in base_files:
            violations.append(
                f"[NEW_OVERSIZED_FILE] {rel}: {lines} lines > {MAX_FILE_LINES} (not in frozen baseline)"
            )
        elif lines > base_files[rel]:
            violations.append(
                f"[GROWN_OVERSIZED_FILE] {rel}: {lines} lines > frozen baseline {base_files[rel]}"
            )

    cur_fat_db: dict[str, int] = metrics["fat_route_db_calls"]  # type: ignore[assignment]
    for rel, cnt in sorted(cur_fat_db.items()):
        allowed = base_fat_db.get(rel, 0)
        if cnt > allowed:
            violations.append(
                f"[NEW_FAT_ROUTE_DB_CALL] {rel}: direct db calls {cnt} > baseline {allowed}"
            )

    if violations:
        for item in violations:
            print(item, file=sys.stderr)
        return 1, violations

    print(
        "STRUCTURE_RATCHET_OK "
        f"(oversized_functions={len(cur_funcs)}/{len(base_funcs)}, "
        f"oversized_files={len(cur_files)}/{len(base_files)}, "
        f"fat_route_db_calls={sum(cur_fat_db.values())}/{sum(base_fat_db.values())})"
    )
    return 0, []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="v2.63.0 P2-3 structure ratchet gate")
    parser.add_argument("root", nargs="?", default=str(DEFAULT_APP_ROOT), help="Directory or file to scan")
    parser.add_argument(
        "--baseline",
        nargs="?",
        const=str(DEFAULT_BASELINE_PATH),
        default=None,
        help="Check against frozen structure_ratchet_baseline.json",
    )
    parser.add_argument(
        "--update-baseline",
        nargs="?",
        const=str(DEFAULT_BASELINE_PATH),
        default=None,
        help="Regenerate structure_ratchet_baseline.json from current source",
    )
    args = parser.parse_args(argv)

    root = pathlib.Path(args.root).resolve()
    if args.update_baseline is not None:
        return write_baseline(root, pathlib.Path(args.update_baseline).resolve())

    baseline_path = pathlib.Path(args.baseline or str(DEFAULT_BASELINE_PATH)).resolve()
    code, _violations = check_against_baseline(root, baseline_path)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
