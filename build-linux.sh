#!/usr/bin/env bash
# Build the Linux sourChat binary - run once on a Linux machine with Python.
# The resulting binary needs no Python and no pip installs to run.
# Note: tkinter must be present at build time (e.g. sudo apt install python3-tk).
set -e
python3 -m pip install --upgrade pyinstaller
python3 -m PyInstaller --onefile --windowed --name sourChat sourchat.py
echo "Done: dist/sourChat"
