"""Undeclared dependencies: packages that changed JS/TS files import but no package.json declares.

Models often import a package and forget to add it to package.json; the code then works only where the
package happens to be installed for another reason, and breaks in CI or in a fresh clone. This check
runs before the build and tests; its findings go to the fixer like any failing check.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import repo as R

JS_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"}

IMPORT_RX = re.compile(
    r"""(?:\bimport\s+(?:type\s+)?(?:[\w*{}\s,$]+?\s+from\s+)?|\bexport\s+(?:type\s+)?[\w*{}\s,$]+?\s+from\s+|"""
    r"""\brequire\s*\(\s*|\bimport\s*\(\s*|\bvi\.mock\s*\(\s*)['"]([^'"\n]+)['"]""")
COMMENT_RX = re.compile(r"/\*.*?\*/|(?<![:'\"\\])//[^\n]*", re.S)

NODE_BUILTINS = {
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto", "dgram",
    "diagnostics_channel", "dns", "domain", "events", "fs", "http", "http2", "https", "inspector", "module",
    "net", "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline", "repl", "stream",
    "string_decoder", "sys", "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm", "wasi",
    "worker_threads", "zlib", "test",
}


def package_name(spec: str) -> str | None:
    """The npm package an import specifier needs, or None for relative paths, built-ins, URLs and
    bundler-virtual modules."""
    if not spec or spec.startswith((".", "/", "node:", "bun:", "#", "~", "virtual:", "data:", "http:", "https:",
                                    "$")):
        return None
    if spec.startswith("@/") or spec.startswith("@@/"):
        return None
    parts = spec.split("/")
    if spec.startswith("@"):
        return "/".join(parts[:2]) if len(parts) >= 2 and parts[1] else None
    name = parts[0]
    if name in NODE_BUILTINS:
        return None
    if "?" in name or "!" in name:  # loader syntax (raw-loader!x, x?raw)
        name = name.split("?")[0].split("!")[-1]
    return name or None


def _read_json(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    for attempt in (text, COMMENT_RX.sub("", text)):  # tsconfig allows comments and trailing commas
        try:
            data = json.loads(re.sub(r",(\s*[}\]])", r"\1", attempt))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            continue
    return {}


def _declared(pkg: dict) -> set[str]:
    out = {pkg.get("name", "")} if pkg.get("name") else set()
    for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        out |= set((pkg.get(key) or {}).keys())
    return out


def _aliases(*dirs: Path) -> list[str]:
    """Path-alias prefixes from tsconfig/jsconfig `paths` (e.g. "@/", "~/", "@app/")."""
    out = []
    for d in dirs:
        for name in ("tsconfig.json", "tsconfig.app.json", "jsconfig.json"):
            paths = (_read_json(d / name).get("compilerOptions") or {}).get("paths") or {}
            out += [k.rstrip("*") for k in paths if isinstance(k, str)]
    return [a for a in out if a]


def undeclared_imports(repo: Path, files: list[str]) -> dict[str, list[str]]:
    """{package.json path: [packages imported by these files but not declared]}."""
    root_pkg = _read_json(repo / "package.json")
    workspace = {(_read_json(repo / d / "package.json").get("name") or "") for d in R.workspace_packages(repo)}
    result: dict[str, set[str]] = {}
    for rel in files:
        p = repo / rel
        if p.suffix not in JS_SUFFIXES or not p.is_file() or "node_modules" in p.parts:
            continue
        pkg_dir, _ = R.package_of(repo, rel)
        pkg_path = repo / pkg_dir / "package.json"
        if not pkg_path.is_file():
            continue
        declared = _declared(_read_json(pkg_path)) | _declared(root_pkg) | workspace
        aliases = _aliases(repo / pkg_dir, repo)
        try:
            source = COMMENT_RX.sub("", p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        for spec in IMPORT_RX.findall(source):
            if any(spec.startswith(a) for a in aliases):
                continue
            name = package_name(spec)
            if not name or name in declared or name.removeprefix("@types/") in declared:
                continue
            result.setdefault(pkg_path.relative_to(repo).as_posix(), set()).add(name)
    return {k: sorted(v) for k, v in sorted(result.items())}


def describe(missing: dict[str, list[str]]) -> str:
    lines = ["Undeclared packages: these files import packages that their package.json does not declare."]
    for pkg_json, names in missing.items():
        lines.append(f"- {pkg_json}: {', '.join(names)}")
    lines.append("Add each one to that package.json (then run the install command), or import something "
                 "that is already declared.")
    return "\n".join(lines)
