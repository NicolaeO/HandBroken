# PyInstaller spec — builds a single-file portable executable.
#   pip install pyinstaller
#   pyinstaller handbroken.spec          (or: python build.py)
# Output: dist/handbroken(.exe). Must be built on each target OS.

a = Analysis(
    ["app.py"],
    pathex=[],
    datas=[("web", "web")],
    hiddenimports=[],
    excludes=["tkinter", "unittest", "pydoc", "test"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="handbroken",
    debug=False,
    strip=False,
    upx=False,
    console=True,        # shows the URL / lets Ctrl+C quit; also needed for the CLI commands
    icon=None,
)
