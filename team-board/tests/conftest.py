"""Import the plugin the way Hermes does: as a package of its own, never as loose top-level modules."""

import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

sys.path.insert(0, str(ROOT / "tests"))  # linear_stand_in

if "team_board" not in sys.modules:
    spec = importlib.util.spec_from_file_location("team_board", ROOT / "__init__.py",
                                                  submodule_search_locations=[str(ROOT)])
    package = importlib.util.module_from_spec(spec)
    sys.modules["team_board"] = package
    spec.loader.exec_module(package)
