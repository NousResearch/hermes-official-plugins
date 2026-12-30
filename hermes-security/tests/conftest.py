"""Shared, local-only test fixtures."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# The plugin root must come first: Hermes core on PYTHONPATH (as in the official-plugins CI)
# also ships top-level `evals` and `tests` packages.
while str(ROOT) in sys.path:
    sys.path.remove(str(ROOT))
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _no_network_dependency_check(monkeypatch):
    """Scans in tests never download osv-scanner or query OSV; dependency tests opt back in."""
    monkeypatch.setenv("HERMES_SECURITY_DEPENDENCY_CHECK", "off")


@pytest.fixture
def tmp_data_dir(tmp_path):
    data_dir = tmp_path / "plugin-data" / "hermes-security"
    data_dir.mkdir(parents=True, mode=0o700)
    return data_dir


class _RepoRootIsNotATestPackage:
    """The plugin root has an ``__init__.py`` with a relative import, so pytest would collect it as a
    test ``Package`` and import it standalone during setup. Collect the root as a plain directory.

    Registered as a global plugin (not a conftest hook) because the root directory's collector is
    created through its parent's hook proxy, which never sees a conftest inside it.
    """

    @pytest.hookimpl(tryfirst=True)
    def pytest_collect_directory(self, path, parent):
        return pytest.Dir.from_parent(parent, path=path) if path == ROOT else None


def pytest_configure(config):
    if not config.pluginmanager.hasplugin("hermes-security-repo-root"):
        config.pluginmanager.register(_RepoRootIsNotATestPackage(), "hermes-security-repo-root")
