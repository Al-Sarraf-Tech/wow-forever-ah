# Packaging the Forever AH Companion

The companion uploader is pure Python 3.9+ standard library, so most users only need
Python installed and one of the launchers in this folder:

| Platform | Launcher | Notes |
|---|---|---|
| Windows | start-windows.bat | Double-click. Uses the py launcher or python from PATH. |
| Windows | start-windows.ps1 | powershell -ExecutionPolicy Bypass -File .\start-windows.ps1 |
| macOS / Linux | start-mac-linux.sh | chmod +x, then double-click or ./start-mac-linux.sh |

On first run, if there is no companion.json, the launcher runs the uploader with
the setup prompt, which asks once for the server URL and an optional API key and
saves them to companion.json in the package root. Later runs reuse that file.

## Standalone binary (optional)

For users without Python, build a single-file binary with PyInstaller on the
target operating system (PyInstaller does not cross-compile: build the Windows
.exe on Windows and the macOS binary on macOS).

    pip install pyinstaller
    pyinstaller companion/installers/build-exe.spec

The binary is written to dist/forever-ah-companion (forever-ah-companion.exe on
Windows). Put it in the installers folder; the launchers fall back to it when
Python is missing. You can also run it directly:

    forever-ah-companion --setup
    forever-ah-companion

It reads companion.json from the folder that contains the binary.

Equivalent one-liner without the spec file:

    pyinstaller --onefile --console --name forever-ah-companion --paths . companion/uploader.py

