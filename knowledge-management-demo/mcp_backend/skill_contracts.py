"""Contracts for reusable text skills and a private assistant configuration."""
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from .contracts import Identifier, RequestId, SkillReceipt, StrictModel, Versioned


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Summary = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Instruction = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]
RuleText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Version = Annotated[int, Field(ge=1)]
Library = Literal['public', 'personal', 'assistant']


class CatalogSkill(StrictModel):
    skill_id: Annotated[str, StringConstraints(pattern=r'^[a-z][a-z0-9-]{2,79}$')]
    version: Version
    title: Name
    summary: Summary
    category: Name
    instructions: Instruction
    origin: Summary
    license: Name
    attribution: Summary
    state: Literal['published', 'withdrawn'] = 'published'


class PersonalRule(StrictModel):
    text: RuleText
    source_text: Annotated[str, Field(min_length=1, max_length=4000)]

    @model_validator(mode='after')
    def require_source(self):
        if not self.source_text.strip():
            raise ValueError('Include the received user instruction or quoted excerpt.')
        return self


class ListSkills(Versioned):
    library: Library = 'personal'
    text: Name | None = None
    category: Name | None = None
    offset: int = Field(default=0, ge=0, le=100000)
    limit: int = Field(default=15, ge=1, le=50)


class GetSkill(Versioned):
    library: Library = 'personal'
    skill_id: Identifier | None = None
    title: Name | None = None
    version: Version | None = None
    include_rule_sources: bool = False

    @model_validator(mode='after')
    def select_one(self):
        if bool(self.skill_id) == bool(self.title):
            raise ValueError('Select exactly one skill ID or title.')
        if self.version is not None and self.library != 'public':
            raise ValueError('Version selection is available for the public library.')
        return self


class AddSkill(Versioned):
    request_id: RequestId
    public_skill_id: Identifier | None = None
    public_version: Version | None = None
    title: Name | None = None
    summary: Summary | None = None
    instructions: Instruction | None = None
    add_to_assistant: bool = False

    @model_validator(mode='after')
    def select_definition(self):
        if self.public_skill_id:
            if any((self.title, self.summary, self.instructions)):
                raise ValueError('A public selection uses the published definition.')
        elif self.public_version or not all((self.title, self.summary, self.instructions)):
            raise ValueError('Provide a public skill ID or a private title, summary and instructions.')
        return self


class UpdateSkill(Versioned):
    request_id: RequestId
    skill_id: Identifier
    expected_version: Version
    enabled: bool | None = None
    public_version: Version | None = None
    add_rule: PersonalRule | None = None
    remove_rule: RuleText | None = None
    instructions: Instruction | None = None

    @model_validator(mode='after')
    def require_change(self):
        if all(value is None for value in (self.enabled, self.public_version, self.add_rule, self.remove_rule, self.instructions)):
            raise ValueError('Provide a skill change.')
        return self


class ConfigureAssistant(Versioned):
    request_id: RequestId
    expected_version: int = Field(ge=0)
    name: Name | None = None
    skill_ids: list[Identifier] | None = Field(default=None, max_length=30)
    add_rule: PersonalRule | None = None
    remove_rule: RuleText | None = None

    @model_validator(mode='after')
    def require_change(self):
        if all(value is None for value in (self.name, self.skill_ids, self.add_rule, self.remove_rule)):
            raise ValueError('Provide an assistant change.')
        if self.skill_ids is not None and len(set(self.skill_ids)) != len(self.skill_ids):
            raise ValueError('Assistant skills must be unique.')
        return self


class SkillSummary(StrictModel):
    skill_id: Identifier
    title: Name
    summary: Summary
    category: Name
    version: Version
    public_skill_id: Identifier | None = None
    public_version: Version | None = None
    available: bool = True


class SkillPage(StrictModel):
    workspace_id: Identifier
    rows: list[SkillSummary]
    next_offset: int | None


class SkillResult(StrictModel):
    workspace_id: Identifier
    skill: SkillSummary
    instructions: Instruction
    personal_rules: list[RuleText]
    rule_sources: list[PersonalRule] | None = None
    origin: Summary | None = None
    license: Name | None = None
    attribution: Summary | None = None


class GetAssistant(Versioned):
    include_rule_sources: bool = False


class AssistantResult(StrictModel):
    workspace_id: Identifier
    name: Name
    version: int = Field(ge=0)
    skills: list[SkillSummary]
    rules: list[RuleText]
    rule_sources: list[PersonalRule] | None = None


SKILL_INPUTS = {
    'list_skills': ListSkills,
    'get_skill': GetSkill,
    'get_assistant': GetAssistant,
    'add_skill': AddSkill,
    'update_skill': UpdateSkill,
    'configure_assistant': ConfigureAssistant,
}

SKILL_OUTPUTS = {
    'list_skills': SkillPage,
    'get_skill': SkillResult,
    'get_assistant': AssistantResult,
    'add_skill': SkillReceipt,
    'update_skill': SkillReceipt,
    'configure_assistant': SkillReceipt,
}
