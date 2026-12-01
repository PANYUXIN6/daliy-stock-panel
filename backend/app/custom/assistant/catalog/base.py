from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal


@dataclass(frozen=True)
class ToolContext:
    repo: Any = None
    quote_service: Any = None
    depth_service: Any = None
    engine: Any = None
    data_dir: Path | None = None
    capabilities: Any = None
    financial_scheduler: Any = None
    report_date: str | None = None

    @classmethod
    def build(
        cls,
        *,
        report_date: str | None = None,
        repo: Any = None,
        quote_service: Any = None,
        depth_service: Any = None,
        engine: Any = None,
        data_dir: str | Path | None = None,
        capabilities: Any = None,
        financial_scheduler: Any = None,
    ) -> ToolContext:
        return cls(
            report_date=report_date,
            repo=repo,
            quote_service=quote_service,
            depth_service=depth_service,
            engine=engine,
            data_dir=Path(data_dir) if data_dir else None,
            capabilities=capabilities,
            financial_scheduler=financial_scheduler,
        )


@dataclass(frozen=True)
class SkillSpec:
    id: str
    title: str
    summary: str
    content: str

    def payload(self):
        return {"id": self.id, "title": self.title, "rules": self.content}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    label: str
    description: str
    group: str
    default_min_role: Literal["guest", "pro", "admin"]
    handler: Callable[[dict, ToolContext], dict]
    parameters: dict
    prompt_guidance: str
    summarizer: Callable[[dict], str]
    locked: bool = False
    requires_confirmation: bool = False
    confirm_risk: str = ""
    skill_id: str | None = None
    model_description: str = ""

    def schema(self):
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.model_description or self.description,
                "parameters": self.parameters,
            },
        }


def parameters(properties=None, required=()):
    return {"type": "object", "properties": properties or {}, "required": list(required)}


def count_rows(result, key="rows"):
    rows = result.get(key)
    return len(rows) if isinstance(rows, list) else int(result.get("count") or 0)


def build_registry(domains):
    tools, skills = {}, {}
    for domain in domains:
        for tool in domain.TOOLS:
            if tool.name in tools:
                raise ValueError(f"重复助手工具 {tool.name}")
            tools[tool.name] = tool
        for skill in getattr(domain, "SKILLS", ()):
            if skill.id in skills:
                raise ValueError(f"重复助手规则 {skill.id}")
            skills[skill.id] = skill
    for tool in tools.values():
        if tool.skill_id and tool.skill_id not in skills:
            raise ValueError(f"{tool.name} 引用了未注册规则 {tool.skill_id}")
    return tools, skills
