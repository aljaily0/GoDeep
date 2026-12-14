import importlib
import sys
REQUIRED=("pydantic","fastapi","pytest")
def main() -> int:
    missing=[]
    for module in REQUIRED:
        try: importlib.import_module(module)
        except ImportError: missing.append(module)
    if missing:
        print("Missing Python packages:",", ".join(missing))
        print('Install with: pip install -e ".[dev]"')
        return 1
    print("AURORA preflight: required Python modules are available.")
    return 0
if __name__=="__main__":
    raise SystemExit(main())
