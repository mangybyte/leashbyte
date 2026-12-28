"""Container entry point for the single agent worker process."""

import asyncio
import logging

from .agent_worker import AgentWorker
from .config import Settings
from .run_store import ArtifactStore, RunStore


def main() -> None:
    # Nothing else configures logging in this process, so every logger.info of
    # the worker was dropped, and only WARNING and above reached stderr.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()
    store = RunStore(
        settings.database_dsn.get_secret_value(), ArtifactStore(settings.run_artifact_root)
    )
    asyncio.run(AgentWorker(settings, store).run())


if __name__ == "__main__":
    main()
