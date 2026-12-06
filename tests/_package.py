from importlib.machinery import ModuleSpec
from importlib.util import module_from_spec
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "youabode_astrbot"


def load_test_package() -> None:
    if PACKAGE not in sys.modules:
        spec = ModuleSpec(PACKAGE, loader=None, is_package=True)
        spec.submodule_search_locations = [str(ROOT)]
        sys.modules[PACKAGE] = module_from_spec(spec)
