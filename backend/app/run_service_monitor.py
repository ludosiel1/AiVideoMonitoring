from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from service_monitor import build_monitor_summary, load_monitor_config, run_monitoring_checks, save_check_results_with_transitions
from main import db_connection, send_service_monitor_notification


async def main() -> int:
    config_path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    config = load_monitor_config(config_path) if config_path else load_monitor_config()
    results = await run_monitoring_checks(config)
    with db_connection() as connection:
        transitions = save_check_results_with_transitions(connection, results)
    for result, transition in transitions:
        if result.status == "failed" or (transition.previous in {"failed", "warning"} and result.status == "ok"):
            send_service_monitor_notification(result)
    summary = build_monitor_summary(results)
    print(summary.model_dump_json(indent=2))
    return 1 if summary.failed > 0 else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
