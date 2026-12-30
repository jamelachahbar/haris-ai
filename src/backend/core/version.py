from pathlib import Path
import tomllib

_PROJECT_FILE = Path(__file__).resolve().parents[1] / "pyproject.toml"

with _PROJECT_FILE.open("rb") as project_file:
    VERSION = tomllib.load(project_file)["project"]["version"]
