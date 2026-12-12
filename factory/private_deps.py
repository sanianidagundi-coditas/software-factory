"""Private npm registries are optional.

A JS monorepo can pull one of its packages from a private registry (a scoped `@scope:registry=...` line in
the repo's `.npmrc`). Without a token for it, `pnpm install` fails for the whole workspace and nothing
can be built or tested. This module finds that case up front, without a network call: a scoped registry
with no auth line for its host. It then lists the workspace packages that depend on that scope and
rewrites the Scout's commands to leave those packages out. The rest of the workspace still installs,
builds and tests, and the run goes on. The token is only looked for, never read into logs.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

_SCOPE_LINE = re.compile(r"^\s*(@[\w.-]+):registry\s*=\s*(\S+)\s*$")
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_WEB_DEPS = ("vite", "next", "react-scripts", "@angular/core", "nuxt", "astro", "@sveltejs/kit")


@dataclass
class PrivateDeps:
    scopes: dict[str, str] = field(default_factory=dict)       # scope -> registry URL, with no auth found
    excluded: list[str] = field(default_factory=list)          # workspace package names left out
    kept: list[str] = field(default_factory=list)              # workspace package names still installed
    excluded_web: bool = False                                 # an excluded package is the served web app

    @property
    def active(self) -> bool:
        return bool(self.excluded)

    def note(self) -> str:
        """What agents are told: build/test only the kept packages, keep writing real code for the rest."""
        if not self.active:
            return ""
        scopes = ", ".join(sorted(self.scopes))
        return (f"Packages from the private registry for {scopes} cannot be installed on this machine (no "
                f"registry token), so these workspace packages are not installed and their build, typecheck and "
                f"tests are not run here: {', '.join(self.excluded)}. Still write code in them as usual, using the "
                f"library exactly as the existing code does (same imports, components and props). Do not stub, "
                f"replace or remove the private library, and do not edit .npmrc or the lockfile.")


def _npmrc_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _user_npmrc() -> Path:
    return Path(os.environ.get("NPM_CONFIG_USERCONFIG") or os.environ.get("npm_config_userconfig")
                or Path.home() / ".npmrc")


def private_scopes(repo: Path) -> dict[str, str]:
    """Scopes that the repo's .npmrc sends to a registry other than the public npm one."""
    scopes = {}
    for line in _npmrc_lines(repo / ".npmrc"):
        m = _SCOPE_LINE.match(line)
        if m and "registry.npmjs.org" not in m.group(2):
            scopes[m.group(1)] = m.group(2)
    return scopes


def has_auth(registry: str, npmrc_files: list[Path]) -> bool:
    """True when some .npmrc has a non-empty `//host/...:_authToken` (or `_auth`) line for the registry.
    A `${VAR}` value counts only when that environment variable is set."""
    u = urlparse(registry)
    host_path = f"//{u.netloc}{u.path or '/'}"
    for f in npmrc_files:
        for line in _npmrc_lines(f):
            line = line.strip()
            if not line.startswith("//") or "=" not in line:
                continue
            key, value = (s.strip() for s in line.split("=", 1))
            if not re.search(r":_(authToken|auth|password)$", key):
                continue
            prefix = key.rsplit(":", 1)[0]
            if not (host_path.startswith(prefix.rstrip("/") + "/") or prefix.rstrip("/") == host_path.rstrip("/")):
                continue
            value = _ENV_REF.sub(lambda m: os.environ.get(m.group(1), ""), value).strip().strip('"')
            if value:
                return True
    return False


def workspace_packages(repo: Path) -> dict[str, Path]:
    """name -> dir of each pnpm workspace package (simple `packages:` globs)."""
    ws = repo / "pnpm-workspace.yaml"
    globs, inside = [], False
    for line in _npmrc_lines(ws):
        if re.match(r"^packages\s*:", line):
            inside = True
            continue
        if inside:
            m = re.match(r"^\s+-\s*['\"]?([^'\"#]+?)['\"]?\s*(#.*)?$", line)
            if m:
                globs.append(m.group(1).strip())
            elif line.strip() and not line.startswith((" ", "\t")):
                inside = False
    out = {}
    for g in globs:
        if g.startswith("!"):
            continue
        for d in sorted(repo.glob(g)):
            pj = d / "package.json"
            if pj.is_file():
                try:
                    name = json.loads(pj.read_text(encoding="utf-8")).get("name")
                except (OSError, ValueError):
                    continue
                if name:
                    out[name] = d
    return out


def _deps(pkg_dir: Path) -> set[str]:
    try:
        pkg = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    names = set()
    for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        names |= set((pkg.get(key) or {}).keys())
    return names


def detect(repo: Path, npmrc_files: list[Path] | None = None) -> PrivateDeps:
    """Which workspace packages cannot be installed because a private registry has no token here."""
    files = npmrc_files if npmrc_files is not None else [repo / ".npmrc", _user_npmrc()]
    missing = {s: url for s, url in private_scopes(repo).items() if not has_auth(url, files)}
    if not missing:
        return PrivateDeps()
    pkgs = workspace_packages(repo)
    deps = {name: _deps(d) for name, d in pkgs.items()}
    bad = {n for n, ds in deps.items() if any(d.startswith(s + "/") for d in ds for s in missing)}
    # A package that depends on an excluded workspace package can't install either.
    changed = True
    while changed:
        changed = False
        for n, ds in deps.items():
            if n not in bad and ds & bad:
                bad.add(n)
                changed = True
    web = any(ds & set(_WEB_DEPS) for n, ds in deps.items() if n in bad)
    return PrivateDeps(scopes=missing, excluded=sorted(bad), kept=sorted(set(pkgs) - bad), excluded_web=web)


# ------------------------------------------------------------------ command rewriting
_SPLIT = re.compile(r"(\s*(?:&&|\|\||;)\s*)")


def _root_scripts(repo: Path) -> dict[str, str]:
    try:
        return json.loads((repo / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
    except (OSError, ValueError):
        return {}


def _rewrite_segment(seg: str, pd: PrivateDeps, scripts: dict[str, str], depth: int = 0) -> str:
    try:
        argv = shlex.split(seg, posix=True)
    except ValueError:
        return seg
    if not argv or argv[0] != "pnpm":
        return seg
    args = argv[1:]
    excl = " ".join(f'--filter "!{p}"' for p in pd.excluded)
    keep = " ".join(f'--filter "{p}..."' for p in pd.kept)

    # pnpm install / pnpm i: install only the packages that can be installed.
    if args and args[0] in ("install", "i") and not any(a.startswith(("--filter", "-F")) for a in args):
        return f"{seg.strip()} {keep}" if keep else seg

    # pnpm --filter X ...: a command aimed at an excluded package is skipped.
    targets = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("--filter", "-F")]
    targets += [a.split("=", 1)[1] for a in args if a.startswith("--filter=")]
    if targets:
        if all(t.strip("'\"").rstrip(".").lstrip("!") in pd.excluded and not t.startswith("!") for t in targets):
            return f"echo skipped: {' '.join(targets)} needs the private registry"
        return seg

    # pnpm -r ... / pnpm --recursive ...: leave the excluded packages out.
    if args and args[0] in ("-r", "--recursive"):
        return f"pnpm {args[0]} {excl} " + " ".join(shlex.quote(a) for a in args[1:])

    # pnpm [run] script: follow a root script that is itself a pnpm command.
    name_i = 1 if args and args[0] == "run" else 0
    if depth < 2 and len(args) > name_i and args[name_i] in scripts:
        body = scripts[args[name_i]]
        if body.strip().startswith("pnpm "):
            rewritten = rewrite_command(body, pd, scripts, depth + 1)
            if rewritten != body:
                extra = " ".join(shlex.quote(a) for a in args[name_i + 1:] if a != "--")
                return rewritten + (f" {extra}" if extra else "")
    return seg


def rewrite_command(cmd: str, pd: PrivateDeps, scripts: dict[str, str], depth: int = 0) -> str:
    if not cmd or not pd.active:
        return cmd
    parts = _SPLIT.split(cmd)
    return "".join(p if _SPLIT.fullmatch(p) else _rewrite_segment(p, pd, scripts, depth) for p in parts)


def apply(repo: Path, commands: dict, pd: PrivateDeps) -> dict[str, tuple[str, str]]:
    """Rewrite the Scout's commands in place; returns {name: (before, after)} for what changed.
    When the served web app is one of the excluded packages, `serve`/`web_url` are cleared."""
    if not pd.active:
        return {}
    scripts = _root_scripts(repo)
    changes = {}
    for name in ("install", "db_setup", "build", "typecheck", "lint", "test_all", "test_one", "serve"):
        before = commands.get(name) or ""
        if name == "serve" and pd.excluded_web:
            after = ""
        else:
            after = rewrite_command(before, pd, scripts)
        if after != before:
            commands[name] = after
            changes[name] = (before, after)
    if pd.excluded_web and commands.get("web_url"):
        changes["web_url"] = (commands["web_url"], "")
        commands["web_url"] = ""
    return changes
