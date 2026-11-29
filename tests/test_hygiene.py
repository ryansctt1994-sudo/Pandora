"""
Small regression checks for hygiene findings (PAN-034, PAN-035).
"""

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from pandora_aios.ai_engine import AIEngine  # noqa: E402


class TestImportsDoNotConfigureLogging(unittest.TestCase):
    """Importing a library module must not install root logging handlers
    (PAN-034: three modules called logging.basicConfig at import time)."""

    MODULES = [
        (ROOT, "internet_consciousness_stream"),
        (ROOT, "xai_api_integration"),
        (os.path.join(ROOT, "METACUBE_BLUEPRINT"), "panthetic_system"),
    ]

    def test_root_logger_untouched(self):
        for path, module in self.MODULES:
            with self.subTest(module=module):
                code = (f"import sys, logging; sys.path.insert(0, {path!r}); import {module}; "
                        "print(len(logging.getLogger().handlers))")
                result = subprocess.run([sys.executable, "-c", code], capture_output=True,
                                        text=True, timeout=60, cwd=path)
                self.assertEqual(result.returncode, 0, result.stderr[-500:])
                self.assertEqual(result.stdout.strip().splitlines()[-1], "0")


class TestHealthAnalysisGuards(unittest.TestCase):
    def test_zero_or_invalid_total_is_critical_not_a_crash(self):
        """PAN-035: analyze_system_health divided by memory_info['total']."""
        engine = AIEngine()
        for total in (0, -5, None, float("nan"), float("inf"), True, "1024"):
            with self.subTest(total=total):
                health = engine.analyze_system_health([], {"total": total, "used": 0})
                self.assertEqual(health["status"], "critical")

    def test_normal_total_still_scored(self):
        health = AIEngine().analyze_system_health([], {"total": 1024, "used": 100})
        self.assertEqual(health["status"], "healthy")


if __name__ == "__main__":
    unittest.main()
