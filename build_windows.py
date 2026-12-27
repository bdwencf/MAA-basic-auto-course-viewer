from pathlib import Path
import shutil
import subprocess
import sys
from importlib.metadata import distribution

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT
OUTPUT = ROOT / "dist" / "MAA-custom"
EXE_NAME = "maa牛逼"


def main():
    agents = distribution("MaaAgentBinary").locate_file("MaaAgentBinary")
    if not (agents/"maatouch/universal/maatouch").is_file():
        raise RuntimeError(f"Missing MaaTouch in {agents}")
    subprocess.run([
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", EXE_NAME,
        "--icon", str(ROOT / "assets" / "app.ico"),
        "--add-data", str(ROOT / "assets") + ";assets",
        "--collect-all", "maa",
        "--add-data", str(agents) + ";MaaAgentBinary",
        "--paths", str(ROOT),
        "--distpath", str(OUTPUT),
        "--workpath", str(WORKSPACE / "_build" / "windows"),
        "--specpath", str(ROOT / "_build" / "spec"),
        str(ROOT / "app" / "main.py"),
    ], cwd=ROOT, check=True)
    # Preserve installed task settings on subsequent builds.
    for folder in ("config", "resource"):
        if not (OUTPUT / folder).exists():
            shutil.copytree(ROOT / folder, OUTPUT / folder)
    shutil.copyfile(ROOT / "使用说明.txt", OUTPUT / "使用说明.txt")
    print("Built:", OUTPUT / (EXE_NAME + ".exe"))


if __name__ == "__main__":
    main()
