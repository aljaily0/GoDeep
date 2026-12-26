import importlib.util
REQUIRED=("pydantic","fastapi","pytest")
def main() -> int:
    missing=[module for module in REQUIRED if importlib.util.find_spec(module) is None]
    if missing:
        print("Missing Python packages:",", ".join(missing))
        print('Install with: pip install -e ".[dev]"')
        return 1
    print("AURORA preflight: required Python modules are available.")
    return 0
if __name__=="__main__":
    raise SystemExit(main())
