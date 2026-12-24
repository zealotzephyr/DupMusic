@echo off
python -c "import numpy, tkinter; numpy.bitwise_count" 2>nul
if errorlevel 1 (
  echo DupMusic needs Python 3.11+ and numpy 2+.
  echo Install numpy with:  python -m pip install -U numpy
  pause
  exit /b 1
)
start "" pythonw "%~dp0app.py"
