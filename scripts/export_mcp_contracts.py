"""Emit the private MCP facade's portable contract snapshot to stdout."""
import json
from musicops.actions import build_registry, registry_digest
from musicops.topics import TOPICS


def main() -> None:
    registry = build_registry()
    print(json.dumps({"schema_digest": registry_digest(registry),
                      "topics": ["start", "execution", *TOPICS],
                      "actions": [action.contract_descriptor() for action in registry.values()]},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
