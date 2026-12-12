"""A private npm registry with no token leaves out the packages that need it; the rest still runs."""

import json

from factory import private_deps as PD


def make_repo(tmp_path, npmrc="@acme:registry=https://npm.example.test/\n"):
    (tmp_path / ".npmrc").write_text(npmrc)
    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - apps/*\nonlyBuiltDependencies:\n  - esbuild\n")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {
        "build": "pnpm -r build", "test": "pnpm -r test", "typecheck": "pnpm -r typecheck",
        "dev": "pnpm -r --parallel dev", "db:reset": "pnpm --filter @demo/api db:reset"}}))
    pkgs = {"api": {"name": "@demo/api", "dependencies": {"fastify": "^5"}},
            "web": {"name": "@demo/web", "dependencies": {"@acme/ui": "1.0.0", "react": "^19"},
                    "devDependencies": {"vite": "^7"}},
            "docs": {"name": "@demo/docs", "dependencies": {"@demo/web": "workspace:*"}}}
    for d, pkg in pkgs.items():
        (tmp_path / "apps" / d).mkdir(parents=True)
        (tmp_path / "apps" / d / "package.json").write_text(json.dumps(pkg))
    return tmp_path


def test_detects_missing_token_and_packages_that_need_it(tmp_path):
    repo = make_repo(tmp_path)
    user = tmp_path / "user.npmrc"
    user.write_text("registry=https://registry.npmjs.org/\n")
    pd = PD.detect(repo, [repo / ".npmrc", user])
    assert pd.scopes == {"@acme": "https://npm.example.test/"}
    assert pd.excluded == ["@demo/docs", "@demo/web"]  # docs depends on web, so it goes too
    assert pd.kept == ["@demo/api"]
    assert pd.excluded_web
    assert "do not stub" in pd.note().lower()


def test_token_present_means_nothing_is_left_out(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    user = tmp_path / "user.npmrc"
    user.write_text("//npm.example.test/:_authToken=abc123\n")
    assert not PD.detect(repo, [repo / ".npmrc", user]).active
    user.write_text("//npm.example.test/:_authToken=${ACME_TOKEN}\n")
    monkeypatch.delenv("ACME_TOKEN", raising=False)
    assert PD.detect(repo, [repo / ".npmrc", user]).active  # unresolved env var: no token
    monkeypatch.setenv("ACME_TOKEN", "abc123")
    assert not PD.detect(repo, [repo / ".npmrc", user]).active


def test_no_private_scope_means_nothing_to_do(tmp_path):
    repo = make_repo(tmp_path, npmrc="registry=https://registry.npmjs.org/\n")
    assert not PD.detect(repo, [repo / ".npmrc"]).active


def test_commands_are_rewritten_to_skip_the_packages(tmp_path):
    repo = make_repo(tmp_path)
    pd = PD.detect(repo, [repo / ".npmrc"])
    cmds = {"install": "pnpm install --frozen-lockfile", "db_setup": "pnpm db:up && pnpm db:reset",
            "build": "pnpm build", "typecheck": "pnpm run typecheck", "lint": "", "test_all": "pnpm test",
            "test_one": "pnpm --filter @demo/web exec vitest run {file}", "serve": "pnpm dev",
            "web_url": "http://localhost:5173"}
    changes = PD.apply(repo, cmds, pd)
    assert cmds["install"] == 'pnpm install --frozen-lockfile --filter "@demo/api..."'
    excl = '--filter "!@demo/docs" --filter "!@demo/web"'
    assert cmds["build"] == f"pnpm -r {excl} build"
    assert cmds["typecheck"] == f"pnpm -r {excl} typecheck"
    assert cmds["test_all"] == f"pnpm -r {excl} test"
    assert cmds["db_setup"] == "pnpm db:up && pnpm db:reset"  # aimed at the API only: unchanged
    assert cmds["test_one"].startswith("echo skipped")
    assert cmds["serve"] == "" and cmds["web_url"] == ""  # the web app can't be served without its library
    assert "db_setup" not in changes and "install" in changes


def test_nothing_changes_when_all_packages_install(tmp_path):
    repo = make_repo(tmp_path)
    cmds = {"install": "pnpm install", "test_all": "pnpm test"}
    assert PD.apply(repo, cmds, PD.PrivateDeps()) == {}
    assert cmds == {"install": "pnpm install", "test_all": "pnpm test"}
