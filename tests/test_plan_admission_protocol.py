"""Independent host packages implement the public receipt, without central imports."""
import importlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOSTS = (
    ("nanobot-agentbridge", "nanobot_agentbridge", "plan_submission"),
    ("pi-agentbridge", "pi_agentbridge", "coordinator"),
    ("reference-host", "reference_host", "bound_plans"),
)
for directory, _package, _consumer in HOSTS:
    sys.path.insert(0, str(ROOT / "integrations" / directory))

VECTORS = json.loads((ROOT / "tests/fixtures/plan_admission_receipts.json").read_text())["cases"]


@pytest.mark.parametrize("vector", VECTORS, ids=lambda vector: vector["name"])
@pytest.mark.parametrize("package", ["agentbridge.core", *(item[1] for item in HOSTS)])
def test_public_plan_admission_vectors(package, vector):
    receiver = importlib.import_module(package + ".plan_admission").admission_rejection
    result = receiver(vector["payload"], task_id=vector["task_id"], idempotency_key=vector["idempotency_key"])
    if vector["expected"]:
        assert result == {"status": "rejected", "planAccepted": False, "retryAllowed": True,
                          "error": vector["payload"]["error"]}
        # The central issuer must produce the same public wire object.
        from agentbridge.core.plan_admission import rejected_admission
        assert rejected_admission(vector["task_id"], vector["idempotency_key"], vector["payload"]["error"]) == vector["payload"]
    else:
        assert result is None


@pytest.mark.parametrize("directory,package,consumer", HOSTS)
def test_receipt_consumers_import_with_only_their_own_host_package(directory, package, consumer):
    program = r'''
import importlib.abc
import importlib
import sys
class NoSiblingImplementation(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        root = fullname.partition(".")[0]
        if root in {"agentbridge", "bscli", "nanobot_agentbridge", "pi_agentbridge", "reference_host"} and root != sys.argv[2]:
            raise ModuleNotFoundError("Independent host cannot import " + fullname)
sys.meta_path.insert(0, NoSiblingImplementation())
sys.path.insert(0, sys.argv[1])
importlib.import_module(sys.argv[2] + "." + sys.argv[3])
'''
    completed = subprocess.run([sys.executable, "-I", "-c", program,
        str(ROOT / "integrations" / directory), package, consumer],
        capture_output=True, text=True, check=False, timeout=30)
    assert completed.returncode == 0, completed.stderr
