import json

from factory import hosted_db


def test_no_database_url_keeps_docker(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    cmds = {"db_setup": "docker compose up -d --wait && pnpm db:reset"}
    assert hosted_db.apply(tmp_path, cmds) is None
    assert cmds["db_setup"] == "docker compose up -d --wait && pnpm db:reset"


def test_database_url_drops_docker_steps(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@host/app?sslmode=require")
    cmds = {"db_setup": "docker compose up -d --wait && pnpm db:reset"}
    assert hosted_db.apply(tmp_path, cmds) == ("docker compose up -d --wait && pnpm db:reset", "pnpm db:reset")
    assert cmds["db_setup"] == "pnpm db:reset"


def test_script_that_runs_docker_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@host/app")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {
        "db:up": "docker compose up -d db", "db:reset": "tsx reset.ts"}}), encoding="utf-8")
    cmds = {"db_setup": "pnpm db:up && pnpm db:reset"}
    hosted_db.apply(tmp_path, cmds)
    assert cmds["db_setup"] == "pnpm db:reset"


def test_only_docker_turns_db_setup_off(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@host/app")
    cmds = {"db_setup": "docker-compose up -d"}
    hosted_db.apply(tmp_path, cmds)
    assert cmds["db_setup"] == ""
