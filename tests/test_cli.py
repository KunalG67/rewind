import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

REWIND = Path(sys.executable).with_name("rewind.exe" if os.name == "nt" else "rewind")
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_run_sample_script() -> None:
    result = subprocess.run(
        [REWIND, "run", "examples/hello.py"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout == "Hello, world!\n"


def test_run_passes_script_arguments(tmp_path: Path) -> None:
    script = tmp_path / "show args.py"
    script.write_text(
        "import json\nimport sys\n\nprint(json.dumps(sys.argv))\n", encoding="utf-8"
    )
    script_args = ["--", "first value", "--version", "-3"]

    result = subprocess.run(
        [REWIND, "run", script.name, *script_args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )

    assert json.loads(result.stdout) == [script.name, *script_args]


def test_run_propagates_script_exit_code(tmp_path: Path) -> None:
    script = tmp_path / "exit.py"
    script.write_text("import sys\n\nsys.exit(7)\n", encoding="utf-8")

    result = subprocess.run([REWIND, "run", script], check=False)

    assert result.returncode == 7


def test_version() -> None:
    result = subprocess.run(
        [REWIND, "--version"], capture_output=True, text=True, check=True
    )

    assert result.stdout == f"rewind {version('rewind')}\n"
