"""Inventory candidate modules without executing repository code or installing packages."""
from __future__ import annotations
import argparse
import ast
import json
import os
from pathlib import Path
import re
import shutil
from code_repair.resilience import digest
from code_repair.verification import Target

MANIFESTS = {"pyproject.toml", "requirements.txt", "package.json", "package-lock.json", "tsconfig.json",
             "pnpm-lock.yaml", "yarn.lock", "uv.lock", "Dockerfile"}
SKIP = {"node_modules", "venv", "dist", "build", "coverage", "__pycache__", "vendor", "work"}


def discover(root: Path, limit=1500):
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("需要仓库目录")
    modules, configs, tests, skipped = [], [], [], []
    tools = set()
    from code_repair.repository_graph import rank, suggest
    files = {}
    scanned = 0
    for current, dirs, filenames in os.walk(root):
        def safe(name):
            path = Path(current) / name
            if name.startswith(".") or path.is_symlink():
                return False
            try:
                return not getattr(path.lstat(), "st_file_attributes", 0) & 1024 and path.resolve().is_relative_to(root)
            except OSError:
                return False
        dirs[:] = sorted(name for name in dirs if name not in SKIP and safe(name))
        for name in sorted(filenames):
            if scanned >= limit:
                break
            scanned += 1
            path = Path(current) / name
            if not safe(name) or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if (name.lower() == "readme.md" or path.suffix in (".py", ".js", ".ts", ".mjs", ".mts")
                    or name.lower() in ("openapi.json", "openapi.yaml")) and len(files) < 100:
                try:
                    with path.open("rb") as stream:
                        files[rel] = stream.read(32000).decode("utf-8-sig", errors="ignore")
                except OSError:
                    pass
            if name in MANIFESTS:
                configs.append(rel)
                if name == "tsconfig.json":
                    tools.add("tsc")
                continue
            if path.suffix not in (".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"):
                continue
            lang = "python" if name.endswith(".py") else "typescript" if name.endswith("ts") else "javascript"
            tools.add("python" if lang == "python" else "node")
            if name.startswith("test_") or ".test." in name or name.endswith("_test.py"):
                tests.append(rel)
                continue
            if path.stat().st_size > 200000:
                skipped.append(rel)
                continue
            try:
                text = path.read_text(encoding="utf-8-sig")
                if lang == "python":
                    body = ast.parse(text).body
                    names = [n.name for n in body if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")]
                    imports = [n.module for n in body if isinstance(n, ast.ImportFrom) and n.module]
                    imports.extend(a.name for n in body if isinstance(n, ast.Import) for a in n.names)
                else:
                    names = re.findall(r"\bexport\s+(?:async\s+)?(?:function|const)\s+(\w+)", text)
                    imports = re.findall(r"""(?:from\s+|require\(\s*)["']([^"']+)""", text)
                for fn in names[:32]:
                    target = Target(language=lang, path=rel, function=fn)
                    modules.append({"target": target.model_dump(), "imports": imports[:24],
                                    "uses_http": "fetch(" in text or "HTTPServer" in text,
                                    "source_digest": digest(text)})
            except (OSError, SyntaxError, ValueError):
                skipped.append(rel)
        if scanned >= limit:
            break
    return {"graph": rank(files, ""), "contracts": suggest(files),
            "candidates": modules, "manifests": configs, "tests": tests, "skipped": skipped,
            "truncated": scanned >= limit, "host_missing": sorted(t for t in tools if not shutil.which(t)),
            "note": "仅为静态候选。请确认入口、修改范围、规则及测试后提交。宿主机检查不能证明容器环境可用。"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    print(json.dumps(discover(parser.parse_args().root), ensure_ascii=False, indent=2))
