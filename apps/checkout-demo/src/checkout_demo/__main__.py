"""Entry point: ``python -m checkout_demo`` serves the app on CHECKOUT_DEMO_PORT (default 8090).

Exit code: ``RESTART_EXIT_CODE`` (75) after an accepted POST /admin/restart, otherwise uvicorn's usual ones."""

import logging
import os
import sys

import uvicorn
from uvicorn.main import STARTUP_FAILURE

from checkout_demo.admin import RESTART_EXIT_CODE
from checkout_demo.app import create_app

GRACEFUL_SHUTDOWN_S = 5  # in-flight requests (chaos latency is at most 5 s) may finish, then they are cut


class RestartableServer(uvicorn.Server):
    """uvicorn's server plus "shut down gracefully, then exit with RESTART_EXIT_CODE"."""

    restart_requested = False

    def request_restart(self) -> None:
        self.restart_requested = True
        self.should_exit = True  # what uvicorn's own signal handler does: the normal graceful shutdown


def build_server(port: int) -> RestartableServer:
    server: RestartableServer

    app = create_app(request_exit=lambda: server.request_restart())
    # No access log: Prometheus scrapes every 5 s and the log would be only that. Chaos changes are logged.
    server = RestartableServer(uvicorn.Config(
        app, host="0.0.0.0", port=port, access_log=False, log_level="info",  # noqa: S104
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S))
    return server


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    server = build_server(int(os.environ.get("CHECKOUT_DEMO_PORT", "8090")))
    try:
        server.run()
    except KeyboardInterrupt:
        return 0
    if not server.started:
        return STARTUP_FAILURE
    return RESTART_EXIT_CODE if server.restart_requested else 0


if __name__ == "__main__":
    sys.exit(main())
