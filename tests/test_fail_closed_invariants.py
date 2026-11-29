"""
Fail-closed regression tests for the core OS accounting and the ethics gate.

Each defect fixed here was first reproduced by hand; the tests pin the
invariant rather than the reproduction:

  * Kernel memory accounting must stay within [0, memory_total]. Previously a
    negative allocation drove memory_used negative and let later oversized
    allocations succeed.
  * Non-finite ethical scores or outcomes must route to human review, never to
    automatic approval or an inconsistent REJECTED-without-review state.
  * A human review is reported as requested only when a reviewer was actually
    notified.

Every invariant has a positive control (valid input succeeds) alongside the
negative cases (invalid input is rejected).
"""

import io
import math
import os
import random
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pandora_aios.kernel import Kernel  # noqa: E402
from pandora_aios.filesystem import FileSystem  # noqa: E402
from pandora_aios.ai_engine import AIEngine  # noqa: E402
from pandora_aios.shell import Shell  # noqa: E402
from ethics.formal_constraints import (  # noqa: E402
    EthicalConstraintEnforcer,
    EthicalContext,
    EthicalStatus,
    HumanOversightHook,
)


def _quiet_kernel():
    kernel = Kernel()
    with redirect_stdout(io.StringIO()):
        kernel.boot()
    return kernel


class TestKernelMemoryAccounting(unittest.TestCase):
    """Memory accounting invariant: 0 <= memory_used <= memory_total."""

    def setUp(self):
        self.kernel = _quiet_kernel()

    def tearDown(self):
        with redirect_stdout(io.StringIO()):
            self.kernel.shutdown()

    def assertAccountingConsistent(self):
        used = self.kernel.memory_used
        self.assertGreaterEqual(used, 0)
        self.assertLessEqual(used, self.kernel.memory_total)
        self.assertEqual(
            used, sum(p.memory for p in self.kernel.list_processes()),
            "memory_used must equal the sum of live process allocations",
        )

    def test_valid_allocation_succeeds(self):
        """Positive control: a legitimate allocation is accounted for."""
        process = self.kernel.create_process("ok", memory=64)
        self.assertEqual(self.kernel.memory_used, 64)
        self.assertIsNotNone(self.kernel.get_process(process.pid))

    def test_negative_allocation_rejected(self):
        with self.assertRaises(ValueError):
            self.kernel.create_process("neg", memory=-1000)
        self.assertEqual(self.kernel.memory_used, 0)
        self.assertEqual(self.kernel.get_memory_info()["free"], self.kernel.memory_total)

    def test_zero_allocation_rejected(self):
        with self.assertRaises(ValueError):
            self.kernel.create_process("zero", memory=0)
        self.assertEqual(self.kernel.memory_used, 0)

    def test_float_allocation_rejected(self):
        with self.assertRaises(TypeError):
            self.kernel.create_process("float", memory=1.5)
        self.assertEqual(self.kernel.memory_used, 0)

    def test_bool_and_string_allocation_rejected(self):
        for bad in (True, False, "10", None):
            with self.subTest(memory=bad), self.assertRaises(TypeError):
                self.kernel.create_process("bad", memory=bad)
        self.assertEqual(self.kernel.memory_used, 0)

    def test_negative_allocation_cannot_bypass_capacity(self):
        """Regression: after a rejected negative request, capacity is still enforced."""
        with self.assertRaises(ValueError):
            self.kernel.create_process("neg", memory=-1000)
        with self.assertRaises(MemoryError):
            self.kernel.create_process("too_big", memory=2000)
        self.assertAccountingConsistent()

    def test_oversize_still_rejected(self):
        """Negative control: the capacity ceiling is unchanged."""
        with self.assertRaises(MemoryError):
            self.kernel.create_process("huge", memory=self.kernel.memory_total + 1)
        self.assertEqual(self.kernel.memory_used, 0)

    def test_exact_fit_succeeds(self):
        """Boundary: an allocation equal to the free memory is allowed."""
        self.kernel.create_process("fill", memory=self.kernel.memory_total)
        self.assertEqual(self.kernel.get_memory_info()["free"], 0)
        with self.assertRaises(MemoryError):
            self.kernel.create_process("one_more", memory=1)

    def test_random_operation_sequences_preserve_invariant(self):
        """State-machine check over seeded random create/kill sequences."""
        rng = random.Random(20251118)  # fixed seed: the run is reproducible
        candidates = [-5, 0, 1, 7, 64, 500, 1024, 2048, 1.0, True, "8", None]
        for _ in range(2000):
            if self.kernel.processes and rng.random() < 0.4:
                pid = rng.choice(list(self.kernel.processes))
                self.assertTrue(self.kernel.kill_process(pid))
            else:
                memory = rng.choice(candidates) if rng.random() < 0.3 else rng.randint(1, 300)
                try:
                    self.kernel.create_process("p", memory=memory)
                except (TypeError, ValueError, MemoryError):
                    pass
            self.assertAccountingConsistent()


class TestKernelConcurrencyAndIdentity(unittest.TestCase):
    """Accounting must hold under PID collisions and concurrent callers."""

    def setUp(self):
        self.kernel = _quiet_kernel()

    def test_pid_collision_does_not_overwrite_live_process(self):
        """Regression: a repeated PID overwrote a process and leaked its memory."""
        import uuid
        from unittest import mock
        import pandora_aios.kernel as kernel_module

        repeated = uuid.UUID(int=0x1234)
        fresh = uuid.UUID(int=0x5678 << 96)
        sequence = iter([repeated, repeated, fresh])
        with mock.patch.object(kernel_module.uuid, "uuid4", side_effect=lambda: next(sequence)):
            first = self.kernel.create_process("a", memory=100)
            second = self.kernel.create_process("b", memory=100)
        self.assertNotEqual(first.pid, second.pid)
        self.assertEqual(len(self.kernel.processes), 2)
        self.assertTrue(self.kernel.kill_process(first.pid))
        self.assertTrue(self.kernel.kill_process(second.pid))
        self.assertEqual(self.kernel.memory_used, 0, "all memory must be reclaimable")

    def test_capacity_check_and_allocation_are_atomic(self):
        """Regression: with the check-then-act window widened, 8 x 200MB
        allocations all succeeded on a 1024MB kernel (memory_used=1600)."""
        import threading
        from unittest import mock
        import pandora_aios.kernel as kernel_module

        original = kernel_module.Process
        barrier = threading.Barrier(8)

        class SlowProcess(original):
            def __post_init__(self):
                # Hold the window open so other threads can try to interleave.
                try:
                    barrier.wait(timeout=0.05)
                except threading.BrokenBarrierError:
                    pass
                super().__post_init__()

        results = []

        def allocate():
            try:
                self.kernel.create_process("p", memory=200)
                results.append(True)
            except MemoryError:
                results.append(False)

        with mock.patch.object(kernel_module, "Process", SlowProcess):
            threads = [threading.Thread(target=allocate) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(results.count(True), 5)  # floor(1024 / 200)
        self.assertEqual(self.kernel.memory_used, 1000)

    def test_concurrent_create_kill_stress_preserves_invariant(self):
        """Uninstrumented stress: 16 threads, seeded, 400 ops each."""
        import threading

        errors = []

        def worker(seed):
            rng = random.Random(seed)
            mine = []
            for _ in range(400):
                if mine and rng.random() < 0.5:
                    if not self.kernel.kill_process(mine.pop(rng.randrange(len(mine)))):
                        errors.append("kill of own live process failed")
                else:
                    try:
                        mine.append(self.kernel.create_process("s", memory=rng.randint(1, 120)).pid)
                    except MemoryError:
                        pass
                used = self.kernel.get_memory_info()["used"]
                if not 0 <= used <= self.kernel.memory_total:
                    errors.append(f"memory_used out of range: {used}")

        threads = [threading.Thread(target=worker, args=(seed,)) for seed in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        live = self.kernel.list_processes()
        self.assertEqual(self.kernel.memory_used, sum(p.memory for p in live))
        self.assertEqual(len({p.pid for p in live}), len(live))


class TestShellAllocationInput(unittest.TestCase):
    """The shell must report rejected allocations instead of corrupting state."""

    def test_negative_memory_is_reported_and_not_allocated(self):
        kernel = _quiet_kernel()
        shell = Shell(kernel, AIEngine(), FileSystem())
        out = io.StringIO()
        with redirect_stdout(out):
            shell.execute("create neg -1000")
        self.assertIn("Failed to create process", out.getvalue())
        self.assertEqual(kernel.memory_used, 0)

    def test_non_integer_memory_is_reported(self):
        kernel = _quiet_kernel()
        shell = Shell(kernel, AIEngine(), FileSystem())
        out = io.StringIO()
        with redirect_stdout(out):
            shell.execute("create x lots")
        self.assertIn("must be an integer", out.getvalue())
        self.assertEqual(kernel.memory_used, 0)

    def test_valid_create_still_works(self):
        kernel = _quiet_kernel()
        shell = Shell(kernel, AIEngine(), FileSystem())
        out = io.StringIO()
        with redirect_stdout(out):
            shell.execute("create web 32")
        self.assertIn("Process created", out.getvalue())
        self.assertEqual(kernel.memory_used, 32)


class TestOversightFailsClosed(unittest.TestCase):
    """Non-finite scores must require review, never auto-approve."""

    def test_nan_score_requires_review(self):
        hook = HumanOversightHook()
        needs, reason = hook.check_requires_oversight(float("nan"), [])
        self.assertTrue(needs)
        self.assertIn("failing closed", reason)

    def test_infinite_score_requires_review(self):
        hook = HumanOversightHook()
        for score in (float("inf"), float("-inf")):
            with self.subTest(score=score):
                needs, _ = hook.check_requires_oversight(score, [])
                self.assertTrue(needs)

    def test_non_numeric_score_requires_review(self):
        hook = HumanOversightHook()
        for score in (None, "0.99", True):
            with self.subTest(score=score):
                needs, _ = hook.check_requires_oversight(score, [])
                self.assertTrue(needs)

    def test_finite_scores_keep_original_behavior(self):
        """Positive/negative controls for the unchanged threshold logic."""
        hook = HumanOversightHook(oversight_threshold=0.7, auto_approve_threshold=0.9)
        self.assertEqual(hook.check_requires_oversight(0.95, [])[0], False)
        self.assertEqual(hook.check_requires_oversight(0.5, [])[0], True)
        self.assertEqual(hook.check_requires_oversight(0.95, ["irreversible"])[0], True)

    def test_nan_outcome_is_rejected_with_review(self):
        """Regression: previously REJECTED with requires_human_review=False."""
        enforcer = EthicalConstraintEnforcer()
        ctx = EthicalContext(actor="a", affected_parties=["b"], action_type="allocate")
        result = enforcer.assess_action("allocate compute", ctx,
                                        expected_outcomes={"b": float("nan")})
        self.assertEqual(result.status, EthicalStatus.REJECTED)
        self.assertTrue(result.requires_human_review)

    def test_infinite_outcome_is_not_auto_approved(self):
        """Regression: previously APPROVED with no review."""
        enforcer = EthicalConstraintEnforcer()
        ctx = EthicalContext(actor="a", affected_parties=["b"], action_type="allocate")
        for value in (float("inf"), float("-inf")):
            with self.subTest(value=value):
                result = enforcer.assess_action("allocate compute", ctx,
                                                expected_outcomes={"b": value})
                self.assertNotEqual(result.status, EthicalStatus.APPROVED)
                self.assertTrue(result.requires_human_review)

    def test_well_formed_outcome_is_still_assessed(self):
        """Positive control: finite input still goes through full scoring."""
        enforcer = EthicalConstraintEnforcer()
        ctx = EthicalContext(actor="a", affected_parties=["b"], action_type="allocate")
        result = enforcer.assess_action("backup user data with transparent reporting",
                                        ctx, expected_outcomes={"b": 0.8})
        self.assertTrue(math.isfinite(result.score))
        self.assertIn(result.status, [EthicalStatus.APPROVED, EthicalStatus.WARNING])


class TestReviewDeliveryIsHonest(unittest.TestCase):
    """request_review must not report a notification that never reached a reviewer."""

    def _request(self, hook):
        return hook.request_review("act", None, None)

    def test_no_reviewer_registered_is_not_success(self):
        hook = HumanOversightHook()
        self.assertFalse(self._request(hook))
        self.assertEqual(hook._review_history[-1]["status"], "undelivered")

    def test_working_reviewer_is_success(self):
        hook = HumanOversightHook()
        received = []
        hook.register_callback(received.append)
        self.assertTrue(self._request(hook))
        self.assertEqual(len(received), 1)
        self.assertEqual(hook._review_history[-1]["status"], "pending")

    def test_failing_reviewer_is_not_success(self):
        """Regression: previously returned True although the callback raised."""
        hook = HumanOversightHook()

        def broken(_request):
            raise RuntimeError("notifier down")

        hook.register_callback(broken)
        self.assertFalse(self._request(hook))
        self.assertEqual(hook._review_history[-1]["status"], "delivery_failed")

    def test_one_failing_reviewer_among_working_is_not_success(self):
        hook = HumanOversightHook()
        received = []

        def broken(_request):
            raise RuntimeError("notifier down")

        hook.register_callback(broken)
        hook.register_callback(received.append)
        self.assertFalse(self._request(hook))
        self.assertEqual(len(received), 1, "healthy reviewers must still be notified")


if __name__ == "__main__":
    unittest.main()
