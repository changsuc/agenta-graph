"""Include the original offline CLI suite in unittest discovery."""

import importlib.util
from pathlib import Path


path = Path(__file__).resolve().parents[1] / "scripts" / "test_skills.py"
spec = importlib.util.spec_from_file_location("offline_skill_tests", path)
legacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(legacy)


def load_tests(loader, tests, pattern):
    return loader.loadTestsFromModule(legacy)
