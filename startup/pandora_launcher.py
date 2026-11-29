import os
import sys

# core_principles lives in ethics/. launch.sh runs this file from startup/,
# where a bare "import core_principles" failed with ModuleNotFoundError, so
# every boot fell through to safe mode.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ethics"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # for "import safe_mode"

import core_principles  # noqa: E402

def main(safe_handoff=False):
    print(core_principles.CorePrinciples.exemplify())
    if safe_handoff:
        print("[Advanced Pandora interface launching from Safe Mode!]")
    try:
        print("=== Pandora Orchestrator Starting ===")
        # Start main AI, quantum, cache, fabric, UI, etc.
        # from subroutines.fabric_orchestrator import PandoraFabricOrchestrator
        # PandoraFabricOrchestrator().start()
        print("Pandora subsystem running...(stub)")
    except Exception as e:
        print("Pandora error:", e)
        print("Falling back to SAFE MODE.")
        import safe_mode
        safe_mode.main()

if __name__ == "__main__":
    main()