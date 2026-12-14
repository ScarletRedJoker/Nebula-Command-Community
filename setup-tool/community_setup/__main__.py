import sys

from community_setup.cli import main

if __name__ == "__main__":
    code = main()
    if getattr(sys, "frozen", False) and len(sys.argv) == 1:
        try:  # keep the window open when the exe was double-clicked
            input("\nPress Enter to close.")
        except EOFError:
            pass
    sys.exit(code)
