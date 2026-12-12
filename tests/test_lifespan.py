from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from backend import main


class LifespanTest(unittest.TestCase):
    """Le demarrage (init de la base, workers) doit s'executer via le lifespan FastAPI."""

    def test_startup_runs_once_when_app_starts(self):
        with patch.object(main, "startup") as startup:
            with TestClient(main.app):
                startup.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
