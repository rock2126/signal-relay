#!/usr/bin/env python3
"""Find MT5 Wine bridge directory for EA Bridge (shared-file protocol).

Scans common macOS paths for the MetaQuotes Wine MetaTrader 5 installation
and prints the MQL5/Files directory to use as ea_bridge_dir.

Usage:
    python scripts/find_mt5_bridge_dir.py
"""

from pathlib import Path

_PATTERNS = [
    # Official MetaQuotes Wine MT5
    Path.home() / "Library/Application Support/net.metaquotes.wine.metatrader5/"
    "drive_c/Program Files/MetaTrader 5/MQL5/Files",
    # Future: custom Wine bottles
    Path.home() / ".wine/drive_c/Program Files/MetaTrader 5/MQL5/Files",
]


def main() -> None:
    found = []
    for p in _PATTERNS:
        if p.exists():
            found.append(p)
            print(str(p))

    if not found:
        print("No MT5 Wine bridge directory found.")
        print("Please install MetaTrader 5 for macOS and try again.")
    else:
        print(f"\nAdd this to configs/config.yaml:\n  mt5:\n    ea_bridge_dir: \"{found[0]}\"")


if __name__ == "__main__":
    main()
