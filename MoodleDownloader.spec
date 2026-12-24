# How the Windows app is packaged. Built and published by
# .github/workflows/release.yml; `pyinstaller MoodleDownloader.spec --noconfirm`
# does the same on a Windows machine.
#
# One file, no console window. The hooks that come with PyInstaller collect
# Playwright's driver and CustomTkinter's theme files. No browser is bundled:
# the app borrows Edge or Chrome.

a = Analysis(["run.py"])
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="MoodleDownloader",
    version="version_info.txt",
    console=False,
    upx=False,
)
