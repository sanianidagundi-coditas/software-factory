"""python -m factory.models — list free OpenRouter models that support tool calling.

Only useful when [llm] points at OpenRouter; the default endpoint serves qwen3-coder-next only."""

import json
import sys
import urllib.request


def main() -> int:
    with urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=30) as r:
        data = json.load(r)["data"]
    free = [m for m in data if m["id"].endswith(":free") and "tools" in (m.get("supported_parameters") or [])]
    free.sort(key=lambda m: -(m.get("context_length") or 0))
    for m in free:
        print(f"{m['id']:<55} context {m.get('context_length')}")
    print(f"\n{len(free)} free models with tool calling. Put your choice in factory.toml under [llm] models.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
