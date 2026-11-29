"""
STATUS: DISABLED. Automatic merge-and-push to main is refused.

This script checked out main, merged feature/autoboost into it and ran
`git push` whenever three log files existed and contained none of the
words "critical", "fail", "panic" or "error". That lets a running system
promote code to its own production branch with no human review: absence
of four words in a log is not evidence a change is safe, and passing a
health check is not authorization to merge. Merging to main belongs to a
person reviewing a pull request.

merge_to_production_branch() now refuses without running any git command.
The health check is unchanged. Re-enabling an automatic merge path is a
decision for a human, not something to restore by editing this file.
"""

import subprocess
import time
import os
import sys

STATUS = "DISABLED_REQUIRES_HUMAN_REVIEW"

# Core: Only merge code/branches if all key Pandora systems are up and healthy after install/boot

def all_systems_healthy():
    # Core logs to check. Adjust paths/names as your stack needs.
    logs = [
        '/var/log/pandora_supervisor.log',
        '/var/log/pandora_quantum_firewall.log',
        '/var/log/pandora_avfirewall.log'
    ]
    for log in logs:
        if not os.path.exists(log):
            print(f"Missing health log: {log}")
            return False
        with open(log, "r") as f:
            content = f.read()
            if any(err in content.lower() for err in ("critical", "fail", "panic", "error")):
                print(f"{log} reports error keyword, merge will not run.")
                return False
    return True

def merge_to_production_branch(repo_path, merge_from='feature/autoboost', target='main'):
    """Refuse. See the module docstring; no git command runs."""
    print(f"[Pandora Merge] Refused: automatic merge of {merge_from!r} into {target!r} is disabled. "
          "Open a pull request for human review instead.")
    return False


def _disabled_merge_to_production_branch(repo_path, merge_from='feature/autoboost', target='main'):
    """The previous implementation, kept for reference. Not called."""
    repo_path = os.path.expanduser(repo_path)
    cmds = [
        f"cd {repo_path}",
        "git fetch",
        f"git checkout {target}",
        "git pull",
        f"git merge {merge_from} -m 'Pandora: automatic security/quantum merge after verified boot.'",
        "git push"
    ]
    result = subprocess.run(" && ".join(cmds), shell=True)
    return result.returncode == 0

def run_boot_merge():
    pandora_path = "~/Pandora"  # Adjust if needed
    delay = 15  # Let logs be written and services start
    print("[Pandora Merge] Waiting for core system boot logs...")
    time.sleep(delay)
    if all_systems_healthy():
        print("[Pandora Merge] All health checks passed. Merging upgrades to main branch.")
        if merge_to_production_branch(pandora_path):
            print("[Pandora Merge] Merge and push to production complete.")
            sys.exit(0)
        else:
            print("[Pandora Merge] No merge performed (manual review required).")
            sys.exit(2)
    else:
        print("[Pandora Merge] Health verification failed. Skipping upgrade merge for safety.")
        sys.exit(1)

if __name__ == "__main__":
    run_boot_merge()