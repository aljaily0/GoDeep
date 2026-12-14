"""Export JSON Schemas for the Agent Execution Contract.

Usage: python scripts/export_json_schemas.py [out_dir]   (run from aurora/)
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from aurora.agent_contract import CONTRACT_MODELS, CONTRACT_VERSION  # noqa: E402
from aurora.tool_gateway import TOOL_MODELS  # noqa: E402
from aurora.swe_contract import SWE_CONTRACT_VERSION, SWE_MODELS  # noqa: E402
from aurora.trust import TRUST_MODELS  # noqa: E402


def main(out: Path) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    written = []
    versioned = [(m, CONTRACT_VERSION) for m in (*CONTRACT_MODELS, *TOOL_MODELS, *TRUST_MODELS)]
    versioned += [(m, SWE_CONTRACT_VERSION) for m in SWE_MODELS]
    for model, version in versioned:
        schema = model.model_json_schema()
        schema["$id"] = f"{version}/{model.__name__}"
        p = out / f"{model.__name__}.schema.json"
        p.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        written.append(p)
    return written


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "contracts" / "json-schemas"
    for w in main(target):
        print(w)
