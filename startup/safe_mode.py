import sys

# Consecutive unexpected errors tolerated before giving up. Without a limit,
# a persistent error turns the prompt loop into a busy loop.
MAX_CONSECUTIVE_ERRORS = 5


def main():
    print("""
    ==========================
    AIOS Pandora SAFE MODE BIOS
    ==========================
    (Minimal AI Chat Interface)
    
    System is in SAFE MODE.

    - Only basic conversation and commands allowed.
    - To attempt advanced features, type "pandora"
    - Type "reboot" or "exit" to quit.
    """)
    errors = 0
    while True:
        try:
            prompt = input("safe-mode> ").strip().lower()
            errors = 0
            if prompt == "pandora":
                import pandora_launcher
                pandora_launcher.main(safe_handoff=True)
            elif prompt in ("exit", "quit"):
                print("Exiting SAFE MODE.")
                sys.exit(0)
            elif prompt == "reboot":
                print("Rebooting system.")
                sys.exit(100)
            else:
                print("[AI SAFE MODE]:", chatgpt_response(prompt))  # Dummy stub
        except EOFError:
            # No terminal (e.g. started by systemd with stdin=/dev/null).
            # input() would raise EOFError forever; previously this was caught
            # by the handler below and printed ~370,000 lines per second.
            # Exit 0 so Restart=on-failure does not restart into the same loop.
            print("\nSAFE MODE: no interactive input available; exiting.")
            sys.exit(0)
        except KeyboardInterrupt:
            print("\nExiting SAFE MODE.")
            sys.exit(130)
        except Exception as error:
            errors += 1
            print(f"Error in safe mode loop ({type(error).__name__}: {error}). Staying safe.")
            if errors >= MAX_CONSECUTIVE_ERRORS:
                print("SAFE MODE: repeated errors; exiting.")
                sys.exit(1)

def chatgpt_response(prompt):
    # Add your minimal AI/ChatGPT logic here, or stub output:
    return "AIOS (Safe Mode) heard: " + prompt

if __name__ == "__main__":
    main()