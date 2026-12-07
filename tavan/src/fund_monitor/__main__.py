"""Allow ``python -m fund_monitor`` to run the CLI."""
from fund_monitor.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
