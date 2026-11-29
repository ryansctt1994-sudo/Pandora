"""
Run every check and write assurance/evidence_manifest.json.

Each step records the exact command, working directory, exit code, the
expected exit code, duration, and the SHA-256 of its captured output
(saved under assurance/evidence/). The manifest also records tool
versions and SHA-256 hashes of the source files the results are about.

A hash identifies an artifact; it does not make the artifact's claims
true. Every result here was produced by the same author as the code it
checks: this is self-generated evidence, not independent validation.

The tracked ouroboros_sync.so is backed up before the native build
overwrites it and restored byte-for-byte afterwards.

Usage:  python assurance/collect_evidence.py [--skip-baseline] [--quick]
"""

import datetime
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVIDENCE = os.path.join(ROOT, "assurance", "evidence")
BASELINE_SHA = "55a4c61fd268cc5ca33b0365683414a6f8efa2da"
RUST = os.path.join(ROOT, "rust_modules", "ouroboros_sync")
NATIVE = os.path.join(ROOT, "ouroboros_sync.so")

HASHED_SOURCES = [
    "pandora_aios/kernel.py", "pandora_aios/shell.py", "ethics/formal_constraints.py",
    "ethics/authorization.py", "ethics/core_principles.py", "formal/authorization_bmc.py",
    "rust_modules/ouroboros_sync/src/lib.rs", "rust_modules/ouroboros_sync/Cargo.toml",
    "rust_modules/ouroboros_sync/Cargo.lock", "assurance/native_binary_provenance.json",
    "startup/safe_mode.py", "startup/pandora_launcher.py", "wsl_access_terminal.py",
    "automerge_script.py", "universal_compatibility.py", "ouroboros_sync.so",
    "assurance/invariants.json", "assurance/findings.json",
]


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def output_of(cmd, cwd=ROOT):
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=120).stdout.strip()
    except Exception as error:  # a missing tool is recorded, not fatal
        return f"unavailable: {error}"


def step(name, cmd, expected=0, cwd=ROOT, env=None, shell=False, timeout=3600):
    print(f"--> {name}", flush=True)
    started = time.perf_counter()
    try:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                                env={**os.environ, **(env or {})}, shell=shell)
        code, out = result.returncode, result.stdout + result.stderr
    except subprocess.TimeoutExpired as error:
        code, out = "timeout", f"timed out after {timeout}s\n{error.stdout or ''}"
    seconds = round(time.perf_counter() - started, 2)
    log = os.path.join(EVIDENCE, f"{name}.log")
    with open(log, "w", encoding="utf-8") as handle:
        handle.write(out)
    record = {
        "name": name,
        "command": cmd if isinstance(cmd, str) else " ".join(cmd),
        "cwd": os.path.relpath(cwd, ROOT) if cwd.startswith(ROOT) else "<temporary worktree>",
        "env": env or {},
        "exit_code": code,
        "expected_exit_code": expected,
        "as_expected": code == expected,
        "seconds": seconds,
        "log": os.path.relpath(log, ROOT),
        "log_sha256": sha256_file(log),
        "last_line": out.strip().splitlines()[-1] if out.strip() else "",
    }
    print(f"    exit={code} expected={expected} ({seconds}s) {record['last_line'][:100]}", flush=True)
    return record


def main(argv):
    quick = "--quick" in argv
    os.makedirs(EVIDENCE, exist_ok=True)
    head = output_of(["git", "rev-parse", "HEAD"])
    clean_at_start = output_of(["git", "status", "--porcelain"]) == ""
    steps = []
    py = sys.executable
    backup = tempfile.NamedTemporaryFile(delete=False)
    backup.close()
    shutil.copyfile(NATIVE, backup.name)
    committed_native_sha = sha256_file(NATIVE)
    try:
        steps.append(step("static_portable_paths",
                          "git ls-files -z | python3 .github/scripts/check_portable_paths.py", shell=True))
        steps.append(step("static_compile",
                          "git ls-files -z '*.py' | xargs -0 python3 -m py_compile", shell=True))
        steps.append(step("static_duplicate_definitions",
                          "git ls-files -z '*.py' | xargs -0 python3 .github/scripts/check_duplicate_definitions.py",
                          shell=True))
        # Against the committed binary, before the native build replaces it.
        steps.append(step("pytest_committed_native_binary", [py, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider"],
                          env={"PANDORA_REQUIRE_NATIVE": "1"}))
        steps.append(step("cargo_fmt_check", ["cargo", "fmt", "--check"], cwd=RUST))
        steps.append(step("cargo_check", ["cargo", "check"], cwd=RUST))
        steps.append(step("cargo_clippy", ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"], cwd=RUST))
        steps.append(step("cargo_test", ["cargo", "test", "--release"], cwd=RUST))
        steps.append(step("cargo_audit", ["cargo", "audit"], cwd=RUST))
        steps.append(step("native_build", ["bash", "build_ouroboros_sync.sh"]))
        steps.append(step("pytest_fresh_native_build", [py, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider"],
                          env={"PANDORA_REQUIRE_NATIVE": "1"}))
        built_native_sha = sha256_file(NATIVE)
        steps.append(step("bmc_depth_8", [py, "formal/authorization_bmc.py", "8"]))
        if not quick:
            steps.append(step("bmc_depth_10", [py, "formal/authorization_bmc.py", "10"]))
        steps.append(step("mutation_campaign", [py, "assurance/mutation_campaign.py", "--json",
                                                "assurance/evidence/mutation_campaign.json"]))
        steps.append(step("inventory",
                          "git ls-files -z '*.py' | python3 assurance/inventory.py > assurance/component_inventory.json",
                          shell=True))
    finally:
        shutil.copyfile(backup.name, NATIVE)
        os.unlink(backup.name)
    assert sha256_file(NATIVE) == committed_native_sha, "tracked ouroboros_sync.so was not restored"

    if "--skip-baseline" not in argv:
        worktree = tempfile.mkdtemp(prefix="pandora-baseline-")
        os.rmdir(worktree)
        steps.append(step("baseline_worktree_add", ["git", "worktree", "add", "--detach", worktree, BASELINE_SHA]))
        try:
            steps.append(step("baseline_native_build", ["bash", "build_ouroboros_sync.sh"], cwd=worktree,
                              env={"PYO3_USE_ABI3_FORWARD_COMPATIBILITY": "1"}))
            steps.append(step("baseline_pytest", [py, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider"],
                              cwd=worktree))
        finally:
            steps.append(step("baseline_worktree_remove", ["git", "worktree", "remove", "--force", worktree]))

    manifest = {
        "generated_by": "assurance/collect_evidence.py",
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "repository": "ryansctt1994-sudo/Pandora",
        "baseline_commit": BASELINE_SHA,
        "evidence_commit": head,
        "working_tree_clean_at_start": clean_at_start,
        "nature_of_evidence": (
            "Self-generated: produced by the same author as the changes it checks, in one "
            "environment. Not independently reproduced. A SHA-256 identifies an artifact; it "
            "does not establish that the artifact's claims are true."),
        "environment": {
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "numpy": output_of([py, "-c", "import numpy; print(numpy.__version__)"]),
            "scikit_learn": output_of([py, "-c", "import sklearn; print(sklearn.__version__)"]),
            "pytest": output_of([py, "-m", "pytest", "--version"]),
            "rustc": output_of(["rustc", "--version"]),
            "cargo": output_of(["cargo", "--version"]),
            "clippy": output_of(["cargo", "clippy", "--version"], cwd=RUST),
            "cargo_audit": output_of(["cargo", "audit", "--version"], cwd=RUST),
            "network": "egress via an agent proxy; cargo-audit fetched the RustSec database at run time",
        },
        "seeds": {
            "tests/test_fail_closed_invariants.py": "random.Random(20251118) state machine; "
                                                    "random.Random(seed) for seeds 0..15 in the thread stress test; "
                                                    "random.Random(7) score sweep",
            "formal/authorization_bmc.py": "deterministic; no randomness",
        },
        "native_binary": {
            "committed_sha256": committed_native_sha,
            "fresh_build_sha256": built_native_sha,
            "bit_identical": committed_native_sha == built_native_sha,
            "note": "Provenance and recipe: assurance/native_binary_provenance.json. bit_identical is "
                    "expected only with the same toolchain and CARGO_HOME.",
        },
        "steps": steps,
        "all_steps_as_expected": all(s["as_expected"] for s in steps),
        "source_sha256": {path: sha256_file(os.path.join(ROOT, path))
                          for path in HASHED_SOURCES if os.path.exists(os.path.join(ROOT, path))},
    }
    with open(os.path.join(ROOT, "assurance", "evidence_manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=1)
        handle.write("\n")
    print(f"\nall steps as expected: {manifest['all_steps_as_expected']}")
    return 0 if manifest["all_steps_as_expected"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
