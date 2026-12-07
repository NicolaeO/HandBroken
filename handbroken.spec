# PyInstaller spec — builds single-file portable executables.
#   pip install pyinstaller pywebview
#   pyinstaller handbroken.spec          (or: python build.py)
# Must be built on each target OS. Output:
#   Windows: dist/handbroken.exe      app window, no console
#            dist/handbroken-cli.exe  console build for the CLI commands / --browser
#   Linux:   dist/handbroken          both (a terminal is only shown if you start it from one)
import sys

a = Analysis(
    ["app.py"],
    pathex=[],
    datas=[("web", "web")],
    hiddenimports=["desktop"],
    excludes=["tkinter", "unittest", "pydoc", "test"],
    noarchive=False,
)
pyz = PYZ(a.pure)


def _exe(name, console):
    return EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name=name,
        debug=False,
        strip=False,
        upx=False,
        console=console,
        icon=None,
    )


if sys.platform == "win32":
    app_exe = _exe("handbroken", console=False)
    cli_exe = _exe("handbroken-cli", console=True)
else:
    app_exe = _exe("handbroken", console=True)
