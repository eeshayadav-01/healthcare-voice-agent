"""The guided calls shown on the demo page, from data/scenarios.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")

    say: str | None = Field(default=None, min_length=1)
    do: str | None = Field(default=None, min_length=1)
    action: Literal["end_outage"] | None = None  # what the page's button for a `do` step does

    @model_validator(mode="after")
    def _one_kind(self) -> Step:
        if (self.say is None) == (self.do is None) or (self.action and not self.do):
            raise ValueError("a step is either something to say or something to do")
        return self


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z_]+$")
    group: str
    name: str
    who: str
    steps: list[Step] = Field(min_length=1)
    expect: str
    shows: str
    watch: str
    needs_voice: bool = False
    outage: bool = False


def load_scenarios(path: Path) -> list[Scenario]:
    scenarios = TypeAdapter(list[Scenario]).validate_python(yaml.safe_load(path.read_text(encoding="utf-8")))
    if len({s.id for s in scenarios}) != len(scenarios):
        raise ValueError("scenario ids must be unique")
    return scenarios
