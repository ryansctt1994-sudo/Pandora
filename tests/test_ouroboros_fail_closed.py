"""
Fail-closed regression tests for the ouroboros_sync native consensus module.

Reproduced against a build of the previous source before the fix:

  * stability_window=0 and max_recursion_depth=0 were accepted and disabled
    the stability check (a 1 -> 50 swing passed);
  * a block with infinite ergotropy was accepted, after which every later
    block passed the stability check (inf <= inf);
  * a config could be changed through its Python setters after construction.

Set PANDORA_REQUIRE_NATIVE=1 (CI does) to turn a missing native module into
a failure instead of a skip, so these checks cannot pass by not running.
PANDORA_NATIVE_PATH, if set, is searched first for the module; it exists so
the same tests can be pointed at an older build for red/green comparison.
"""

import math
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.environ.get("PANDORA_NATIVE_PATH"):
    sys.path.insert(0, os.environ["PANDORA_NATIVE_PATH"])
sys.path.insert(1 if os.environ.get("PANDORA_NATIVE_PATH") else 0, ROOT)

try:
    import ouroboros_sync
    NATIVE = True
except ImportError as error:  # pragma: no cover - depends on the build
    NATIVE = False
    IMPORT_ERROR = error

REQUIRE_NATIVE = os.environ.get("PANDORA_REQUIRE_NATIVE") == "1"


def _require_native(test_case):
    if NATIVE:
        return
    if REQUIRE_NATIVE:
        test_case.fail(f"ouroboros_sync is required but did not import: {IMPORT_ERROR}")
    test_case.skipTest("ouroboros_sync native module not built")


def _extend(sync, ergotropies):
    """Append blocks with the given ergotropies; return each add_block result."""
    results = []
    for value in ergotropies:
        last = sync.get_last_block()
        index, previous = (0, "0") if last is None else (last.index + 1, last.hash)
        block = ouroboros_sync.AethelBlock(index, 1000.0 + index, f"d{index}", previous, value)
        results.append(sync.add_block(block))
    return results


class TestConfigFailsClosed(unittest.TestCase):
    def setUp(self):
        _require_native(self)

    def test_valid_config_accepted(self):
        """Positive control: the values every caller in the repo uses."""
        config = ouroboros_sync.OuroborosSyncConfig(0.5, 10, 5)
        self.assertEqual(config.stability_window, 10)
        ouroboros_sync.OuroborosSync(config)
        ouroboros_sync.OuroborosSync(None)  # default config

    def test_settings_that_disable_checks_are_rejected(self):
        for threshold, window, depth in [
            (0.5, 0, 5),
            (0.5, 10, 0),
            (float("nan"), 10, 5),
            (float("inf"), 10, 5),
            (float("-inf"), 10, 5),
        ]:
            with self.subTest(threshold=threshold, window=window, depth=depth):
                with self.assertRaises(ValueError):
                    ouroboros_sync.OuroborosSyncConfig(threshold, window, depth)

    def test_setter_mutation_is_rejected_at_sync_construction(self):
        config = ouroboros_sync.OuroborosSyncConfig(0.5, 10, 5)
        config.stability_window = 0
        with self.assertRaises(ValueError):
            ouroboros_sync.OuroborosSync(config)


class TestBlocksFailClosed(unittest.TestCase):
    def setUp(self):
        _require_native(self)
        self.sync = ouroboros_sync.OuroborosSync(ouroboros_sync.OuroborosSyncConfig(0.5, 10, 5))

    def test_stable_chain_accepted_swing_rejected(self):
        """Positive and negative control for the stability check."""
        self.assertEqual(_extend(self.sync, [1.0, 1.0, 1.0, 50.0]), [True, True, True, False])
        self.assertEqual(self.sync.get_chain_length(), 3)

    def test_non_finite_ergotropy_rejected(self):
        for value in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(value=value):
                sync = ouroboros_sync.OuroborosSync(None)
                self.assertEqual(_extend(sync, [value]), [False])
                self.assertEqual(sync.get_chain_length(), 0)

    def test_infinite_block_cannot_disable_stability(self):
        """Regression: [inf, 1, 50, 1e9] was accepted in full."""
        self.assertEqual(_extend(self.sync, [float("inf")]), [False])
        self.assertEqual(_extend(self.sync, [1.0, 1.0, 50.0]), [True, True, False])

    def test_stats_stay_finite(self):
        _extend(self.sync, [1.0, 1.2, float("inf"), 0.9])
        stats = self.sync.get_stability_stats()
        for key in ("mean", "variance", "min", "max"):
            self.assertTrue(math.isfinite(stats[key]), f"{key}={stats[key]}")



def reference_hash_v2(index, timestamp, data, previous_hash, ergotropy):
    """Independent implementation of the version 2 block hash, written from
    the specification in rust_modules/ouroboros_sync/src/lib.rs."""
    import hashlib
    import struct
    digest = hashlib.sha256(b"pandora/aethel-block\x00\x02")
    digest.update(struct.pack(">Q", index))
    digest.update(struct.pack(">d", timestamp))
    digest.update(struct.pack(">d", ergotropy))
    for field in (data, previous_hash):
        encoded = field.encode("utf-8")
        digest.update(struct.pack(">Q", len(encoded)))
        digest.update(encoded)
    return digest.hexdigest()


class TestHashEncodingV2(unittest.TestCase):
    def setUp(self):
        _require_native(self)

    def test_boundary_shift_no_longer_collides(self):
        """Regression (PAN-017): version 1 hashed these identically, so an
        altered block still verified."""
        a = ouroboros_sync.AethelBlock(0, 1.5, "5x", "0", 1.0)
        b = ouroboros_sync.AethelBlock(0, 1.55, "x", "0", 1.0)
        self.assertNotEqual(a.hash, b.hash)
        a.timestamp, a.data = 1.55, "x"
        self.assertFalse(a.verify_hash())

    def test_matches_independent_reference(self):
        import random
        rng = random.Random(17)
        alphabet = "ab5x.0Æ✓ \n"
        for _ in range(200):
            fields = (rng.randrange(2 ** 64), rng.uniform(-1e12, 1e12),
                      "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12))),
                      "".join(rng.choice("0123456789abcdef") for _ in range(rng.choice([0, 1, 64]))),
                      rng.uniform(-10, 10))
            with self.subTest(fields=fields):
                self.assertEqual(ouroboros_sync.AethelBlock(*fields).hash, reference_hash_v2(*fields))

    def test_known_vector(self):
        block = ouroboros_sync.AethelBlock(0, 1000.0, "genesis", "0", 0.8)
        self.assertEqual(block.hash, "cf11034fd59c2f4275100eed3816002c58fc527fda0e52f14962b128aabd8f65")

if __name__ == "__main__":
    unittest.main()
