import sys


def report_run_failure(reason: str | None) -> None:
    if reason == "missing_api_key":
        print("error: set ANTHROPIC_API_KEY and restart Core", file=sys.stderr)
    else:
        print(f"error: run failed ({reason or 'unknown'})", file=sys.stderr)
