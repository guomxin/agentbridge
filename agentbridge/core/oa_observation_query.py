"""Public projection shared by the authenticated CLI and MCP read boundaries."""
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Item(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    capability: str
    label: str
    state: Literal["waiting", "collecting", "sufficient"]
    samples: int
    target: int
    missing: list[str]
    observing: bool


class _Progress(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    schema_version: Literal["agentbridge.oa_observation_progress.v1"] = Field(alias="schema")
    total: int
    ready: int
    items: list[_Item]


def read_progress(db_path: Path, *, user_subject: str) -> dict:
    from agentbridge.core.oa_observation_progress import progress

    try:
        result = progress(db_path, user_subject=user_subject)
        return _Progress.model_validate(result).model_dump(by_alias=True)
    except Exception:
        # Neither storage errors nor validation diagnostics may include raw evidence.
        raise RuntimeError("暂时无法读取 OA 观察进度。") from None
