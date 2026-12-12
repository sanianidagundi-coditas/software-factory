"""Run one agent call through the Claude Agent SDK (or canned responses in fake mode)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from . import prompts, schemas
from .config import DENIED_COMMANDS, ROLE_TOOLS, Config
from .open_agent import AgentFailed, OpenAgent, make_client
from .state import State
from .tools import Toolbox


class AgentError(RuntimeError):
    pass


class OpenAgents:
    """Open models behind an OpenAI-compatible endpoint (default: OpenRouter free models)."""

    def __init__(self, repo: Path, config: Config, state: State, client=None):
        self.config = config
        self.state = state
        toolbox = Toolbox(repo, command_timeout_s=min(config.command_timeout_s, 600))
        self.agent = OpenAgent(client or make_client(config.llm), config.llm, toolbox, log=state.log,
                               on_usage=self._record_usage)

    def _save(self, role: str, prompt: str, result, error: str = "") -> None:
        try:
            self.state.save_transcript(role, prompt, list(self.agent.last_messages), result, error)
        except Exception as e:  # a log must never stop the run
            self.state.log(f"could not save the {role} transcript: {e}")

    def _record_usage(self, model: str, prompt_tokens: int, completion_tokens: int) -> None:
        base = self.config.llm.base_url
        local = "localhost" in base or "127.0.0.1" in base
        # A free endpoint (llm.free_endpoint / LLM_FREE_ENDPOINT=1) and OpenRouter ':free' models cost
        # nothing; for local models the guide says leave cost out; otherwise let the floor price it.
        free = self.config.llm.free_endpoint or model.endswith(":free")
        cost = 0.0 if free and not local else None
        self.state.add_usage(model, prompt_tokens, completion_tokens, cost_usd=cost)

    def run(self, role: str, values: dict[str, object]) -> Any:
        prompt = prompts.render(role, values)
        schema = schemas.BY_ROLE[role]
        models = self.config.models_for(role)
        last_error = ""
        for attempt in range(1, self.config.agent_retries + 2):
            started = time.monotonic()
            self.state.log(f"agent {role} start (attempt {attempt}, models {models[0]} +{len(models) - 1} fallbacks)")
            try:
                out = self.agent.run(role, prompts.shared_rules(), prompt, schema, models,
                                     self.config.role(role).max_turns)
            except AgentFailed as e:
                last_error = str(e)
                self.state.log(f"agent {role} failed: {last_error}")
                self._save(role, prompt, None, last_error)
                continue
            self._save(role, prompt, out.result)
            self.state.log(
                f"agent {role} end model={out.model} turns={out.turns} secs={time.monotonic() - started:.0f} "
                f"tokens_in={out.prompt_tokens} tokens_out={out.completion_tokens}"
            )
            return out.result
        raise AgentError(f"{role} failed: {last_error}")


class Agents:
    """Claude backend: one Agent SDK `query()` session per call."""

    def __init__(self, repo: Path, config: Config, state: State):
        self.repo = repo
        self.config = config
        self.state = state

    def run(self, role: str, values: dict[str, object]) -> Any:
        prompt = prompts.render(role, values)
        schema = schemas.BY_ROLE[role]
        last_error = ""
        for attempt in range(1, self.config.agent_retries + 2):
            started = time.monotonic()
            self.state.log(f"agent {role} start (attempt {attempt})")
            try:
                result = asyncio.run(self._query(role, prompt, schema))
            except Exception as e:  # SDK/CLI process errors
                last_error = f"{type(e).__name__}: {e}"
                self.state.log(f"agent {role} crashed: {last_error}")
                continue
            secs = time.monotonic() - started
            cost = result.total_cost_usd or 0.0
            self.state.total_cost_usd += cost
            u = result.usage or {}
            self.state.add_usage(
                self.config.claude_model_for(role),
                int(u.get("input_tokens", 0) or 0) + int(u.get("cache_creation_input_tokens", 0) or 0),
                int(u.get("output_tokens", 0) or 0), calls=max(1, result.num_turns or 1),
                cost_usd=cost, cache_read_tokens=int(u.get("cache_read_input_tokens", 0) or 0))
            self.state.log(
                f"agent {role} end subtype={result.subtype} error={result.is_error} "
                f"turns={result.num_turns} secs={secs:.0f} cost_usd={cost:.3f} "
                f"denied_tools={len(result.permission_denials or [])}"
            )
            if result.is_error:
                last_error = f"{result.subtype}: {result.errors or result.result}"
                if result.subtype == "error_max_budget_usd":
                    break  # retrying would spend the cap again
                continue
            if schema is None:
                if result.result and result.result.strip():
                    return result.result.strip()
                last_error = "empty text result"
                continue
            if isinstance(result.structured_output, dict):
                return result.structured_output
            last_error = "no structured output"
        raise AgentError(f"{role} failed: {last_error}")

    async def _query(self, role: str, prompt: str, schema: dict | None):
        # Imported here so unit tests and fake mode don't need the SDK's CLI.
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

        rc = self.config.role(role)
        tools = ROLE_TOOLS[role]
        options = ClaudeAgentOptions(
            cwd=str(self.repo),
            model=self.config.claude_model_for(role),
            effort=rc.effort,
            system_prompt={"type": "preset", "preset": "claude_code", "append": prompts.shared_rules()},
            tools=tools,  # only these tools exist for this agent
            allowed_tools=tools,  # ...and they run without asking
            disallowed_tools=DENIED_COMMANDS if "Bash" in tools else [],
            permission_mode="dontAsk",  # anything not allowed is denied, never asked
            setting_sources=[],  # ignore the target repo's and user's Claude settings
            max_turns=rc.max_turns,
            max_budget_usd=rc.max_budget_usd,
            output_format={"type": "json_schema", "schema": schema} if schema else None,
            env={"CI": "true"},
        )
        final = None
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, ResultMessage):
                final = message  # keep iterating; no break (SDK cleanup)
        if final is None:
            raise AgentError(f"{role}: session ended without a result")
        return final


class FakeAgents:
    """Canned responses for dry runs and tests.

    Directory layout: <role>.json, or <role>.1.json, <role>.2.json, ... used in order
    (the last one repeats). A JSON response may hold "_write": {path: content} — those
    files are written into the repo before returning, so a fake Builder can change code.
    """

    def __init__(self, repo: Path, responses: Path, state: State):
        self.repo = repo
        self.responses = responses
        self.state = state
        self.calls: dict[str, int] = {}
        self.prompts: list[tuple[str, str]] = []

    def run(self, role: str, values: dict[str, object]) -> Any:
        prompt = prompts.render(role, values)  # still checks every placeholder is filled
        self.prompts.append((role, prompt))
        n = self.calls[role] = self.calls.get(role, 0) + 1
        path = self._pick(role, n)
        self.state.log(f"agent {role} (fake #{n}) -> {path.name}")
        if path.suffix == ".md":
            text = path.read_text(encoding="utf-8")
            self.state.save_transcript(role, prompt, None, text)
            return text
        data = json.loads(path.read_text(encoding="utf-8"))
        self.state.save_transcript(role, prompt, None, {k: v for k, v in data.items() if k != "_write"})
        for rel, content in data.pop("_write", {}).items():
            target = self.repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return data

    def _pick(self, role: str, n: int) -> Path:
        numbered = sorted(
            self.responses.glob(f"{role}.*.*"),
            key=lambda p: int(p.name.split(".")[1]) if p.name.split(".")[1].isdigit() else 0,
        )
        numbered = [p for p in numbered if p.name.split(".")[1].isdigit()]
        if numbered:
            return numbered[min(n, len(numbered)) - 1]
        for ext in (".json", ".md"):
            p = self.responses / f"{role}{ext}"
            if p.exists():
                return p
        raise AgentError(f"fake: no response file for {role}")
