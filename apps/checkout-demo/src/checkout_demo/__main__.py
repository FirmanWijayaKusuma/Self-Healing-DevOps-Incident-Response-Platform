"""Entry point: ``python -m checkout_demo`` serves the app on CHECKOUT_DEMO_PORT (default 8090)."""

import logging
import os

import uvicorn

from checkout_demo.app import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    port = int(os.environ.get("CHECKOUT_DEMO_PORT", "8090"))
    # No access log: Prometheus scrapes every 5 s and the log would be only that. Chaos changes are logged.
    uvicorn.run(create_app(), host="0.0.0.0", port=port, access_log=False, log_level="info")  # noqa: S104


if __name__ == "__main__":
    main()
