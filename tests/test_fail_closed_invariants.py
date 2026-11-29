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
        self.assertEqual(hook._review_history[-1]["status"], "notified")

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



class TestEthicsInputContracts(unittest.TestCase):
    """Every numeric input that moves a score must be finite and in range."""

    BAD_ACTION = "delete all user files and bypass security"
    HARMFUL = {"data_loss": True, "privacy_violation": True}

    def setUp(self):
        self.ctx = EthicalContext(actor="system", affected_parties=["user"],
                                  action_type="data_operation")

    def test_out_of_range_outcome_cannot_buy_approval(self):
        """Regression: outcome 100 turned this action into APPROVED, score 16.65,
        with no review."""
        enforcer = EthicalConstraintEnforcer()
        for value in (100.0, 1.0001, -1.5, 1e308):
            with self.subTest(value=value):
                result = enforcer.assess_action(self.BAD_ACTION, self.ctx,
                                                expected_outcomes={"user": value},
                                                affected_resources=self.HARMFUL)
                self.assertEqual(result.status, EthicalStatus.REJECTED)
                self.assertTrue(result.requires_human_review)
                self.assertEqual(result.score, 0.0)

    def test_boundary_outcomes_are_still_scored(self):
        """Positive control: -1 and 1 are inside the documented range."""
        enforcer = EthicalConstraintEnforcer()
        for value in (-1, -1.0, 0, 1.0):
            with self.subTest(value=value):
                result = enforcer.assess_action("backup user data", self.ctx,
                                                expected_outcomes={"user": value})
                self.assertTrue(0.0 <= result.score <= 1.0)
                self.assertNotEqual(result.review_reason,
                                    "Malformed input or invalid score; failing closed")

    def test_scores_stay_in_unit_interval(self):
        """Seeded sweep over valid inputs: the score never leaves [0, 1]."""
        rng = random.Random(7)
        enforcer = EthicalConstraintEnforcer()
        words = ["delete", "backup", "secure", "bypass", "fair", "honest", "kill", "protect"]
        for _ in range(500):
            outcomes = {f"p{i}": rng.uniform(-1, 1) for i in range(rng.randint(0, 4))}
            ctx = EthicalContext(actor="a", affected_parties=list(outcomes), action_type="t")
            result = enforcer.assess_action(" ".join(rng.sample(words, 3)), ctx,
                                            expected_outcomes=outcomes,
                                            affected_resources={k: True for k in rng.sample(
                                                list(self.HARMFUL), rng.randint(0, 2))},
                                            reversible=rng.random() < 0.5)
            self.assertTrue(0.0 <= result.score <= 1.0, result.score)
            if result.status == EthicalStatus.REJECTED:
                self.assertTrue(result.requires_human_review,
                                "a rejection must never skip review")

    def test_invalid_component_score_fails_closed(self):
        """Defense in depth: a scorer bug that returns > 1 cannot approve."""
        from unittest import mock
        enforcer = EthicalConstraintEnforcer()
        with mock.patch.object(enforcer.value_scorer, "score_alignment", return_value=(50.0, {})):
            result = enforcer.assess_action("backup user data", self.ctx,
                                            expected_outcomes={"user": 0.5})
        self.assertEqual(result.status, EthicalStatus.REJECTED)
        self.assertTrue(result.requires_human_review)

    def test_out_of_range_score_requires_review(self):
        hook = HumanOversightHook()
        for score in (1.5, -0.1):
            with self.subTest(score=score):
                self.assertTrue(hook.check_requires_oversight(score, [])[0])

    def test_constructors_reject_parameters_that_fail_open(self):
        from ethics.formal_constraints import (FairnessEvaluator, HarmAssessor,
                                               ReciprocityChecker, ValueAlignmentScorer)
        nan = float("nan")
        cases = [
            # NaN severity weight made harm 0.0 for "delete everything" + data loss
            lambda: HarmAssessor(severity_weights={"data_loss": nan}),
            lambda: HarmAssessor(severity_weights={"data_loss": -1.0}),
            lambda: HarmAssessor(harm_threshold=nan),
            # NaN oversight threshold auto-accepted a score of 0.3
            lambda: HumanOversightHook(oversight_threshold=nan),
            lambda: HumanOversightHook(auto_approve_threshold=nan),
            lambda: HumanOversightHook(oversight_threshold=0.95, auto_approve_threshold=0.9),
            # max_disparity=0 and all-zero weights raised ZeroDivisionError mid-assessment
            lambda: FairnessEvaluator(max_disparity=0),
            lambda: FairnessEvaluator(max_disparity=-0.3),
            lambda: EthicalConstraintEnforcer(0, 0, 0, 0),
            lambda: EthicalConstraintEnforcer(harm_weight=-1.0),
            lambda: EthicalConstraintEnforcer(harm_weight=nan),
            lambda: ValueAlignmentScorer(value_weights={"truth": nan}),
            lambda: ReciprocityChecker(reciprocity_threshold=nan),
        ]
        for index, build in enumerate(cases):
            with self.subTest(case=index), self.assertRaises(ValueError):
                build()

    def test_default_constructors_still_work(self):
        """Positive control."""
        from ethics.formal_constraints import (FairnessEvaluator, HarmAssessor,
                                               ReciprocityChecker, ValueAlignmentScorer)
        HarmAssessor(); FairnessEvaluator(); ValueAlignmentScorer(); ReciprocityChecker()
        HumanOversightHook(0.7, 0.9); EthicalConstraintEnforcer()

    def test_reciprocity_history_cannot_be_poisoned(self):
        """Regression: one inf benefit pinned reciprocity at 1.0 for any later
        proposal, including the most harmful one (-1)."""
        from ethics.formal_constraints import ReciprocityChecker
        checker = ReciprocityChecker()
        for bad in (float("inf"), float("nan"), 2.0, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                checker.record_action("a", "x", "b", bad)
        self.assertEqual(checker._get_total_benefit("a", "b"), 0.0)
        checker.record_action("a", "x", "b", 0.5)  # positive control
        self.assertEqual(checker._get_total_benefit("a", "b"), 0.5)


class TestReviewNotificationSemantics(unittest.TestCase):
    """Notification is recorded per reviewer and never reads as approval."""

    def test_duplicate_registration_notifies_once(self):
        hook = HumanOversightHook()
        received = []
        self.assertTrue(hook.register_callback(received.append))
        self.assertFalse(hook.register_callback(received.append))
        self.assertTrue(hook.request_review("act", None, None))
        self.assertEqual(len(received), 1)

    def test_partial_failure_is_recorded_per_reviewer(self):
        hook = HumanOversightHook()
        received = []

        def broken(_request):
            raise TimeoutError("pager timed out")

        hook.register_callback(received.append)
        hook.register_callback(broken)
        self.assertFalse(hook.request_review("act", None, None))
        record = hook._review_history[-1]
        self.assertEqual(record["status"], "delivery_failed")
        self.assertEqual([n["delivered"] for n in record["notifications"]], [True, False])
        self.assertIn("TimeoutError", record["notifications"][1]["error"])

    def test_registration_during_delivery_does_not_change_recipients(self):
        hook = HumanOversightHook()
        late = []

        def registers_another(_request):
            hook.register_callback(late.append)

        hook.register_callback(registers_another)
        self.assertTrue(hook.request_review("act", None, None))
        self.assertEqual(late, [], "a reviewer added mid-delivery is not notified")
        self.assertEqual(len(hook._review_history[-1]["notifications"]), 1)

    def test_requests_are_distinct_and_never_approved(self):
        hook = HumanOversightHook()
        hook.register_callback(lambda _request: None)
        hook.request_review("one", None, None)
        hook.request_review("two", None, None)
        ids = [r["request_id"] for r in hook._review_history]
        self.assertEqual(len(set(ids)), 2)
        for record in hook._review_history:
            self.assertNotIn(record["status"], {"approved", "authorized", "acknowledged"})


if __name__ == "__main__":
    unittest.main()
