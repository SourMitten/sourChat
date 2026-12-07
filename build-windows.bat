@echo off
REM Build sourChat.exe - run once on a Windows machine with Python installed.
REM The resulting exe needs no Python, no admin, and no pip installs to run.
python -m pip install --upgrade pyinstaller
python -m PyInstaller --onefile --windowed --name sourChat sourchat.py
echo.
echo Done: dist\sourChat.exe
pause
