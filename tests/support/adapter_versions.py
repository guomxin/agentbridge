"""Single-source host adapter versions read from package manifests."""
from pathlib import Path
import tomllib

ROOT = Path(__file__).resolve().parents[2]


def adapter_version(host: str) -> str:
    manifest = ROOT / "integrations" / f"{host}-agentbridge" / "pyproject.toml"
    return tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["version"]


NANOBOT_ADAPTER_VERSION = adapter_version("nanobot")
PI_ADAPTER_VERSION = adapter_version("pi")
