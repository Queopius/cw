from __future__ import annotations

import signal
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(sys.platform.startswith("linux"), "measurement watchdog is Linux-specific")
class ContentInventoryMeasurementTests(unittest.TestCase):
    def test_timeout_terminates_only_the_owned_worker_group_and_records_failure(self) -> None:
        from scripts import measure_content_inventory

        class HungWorker:
            pid = 45678
            returncode = -signal.SIGKILL

            def poll(self) -> None:
                return None

            def communicate(self) -> tuple[str, str]:
                return "", ""

        worker = HungWorker()
        with (
            patch.object(measure_content_inventory.subprocess, "Popen", return_value=worker) as popen,
            patch.object(measure_content_inventory.time, "monotonic", side_effect=(10.0, 310.0, 311.0)),
            patch.object(measure_content_inventory.os, "killpg") as killpg,
        ):
            result = measure_content_inventory._monitor_worker(Path("/tmp/disposable-inventory-fixture"))

        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        killpg.assert_called_once_with(worker.pid, signal.SIGKILL)
        self.assertTrue(result["timed_out"])
        self.assertIn("owned process group", result["failure"])
        self.assertIsNone(result["evidence"])
        self.assertEqual(-signal.SIGKILL, result["return_code"])


if __name__ == "__main__":
    unittest.main()
