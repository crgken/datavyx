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
PublicId = Annotated[str, StringConstraints(pattern=r'^[a-z][a-z0-9-]{2,79}$')]


class WorkPath(StrictModel):
    area: Name
    scenario: Name


class Navigation(StrictModel):
    paths: list[WorkPath] = Field(min_length=1, max_length=4)
    question: Summary
    priority: int = Field(ge=0, le=100)

    @model_validator(mode='after')
    def distinct_areas(self):
        if len({p.area.casefold() for p in self.paths}) != len(self.paths):
            raise ValueError('Use one outcome per area for this format.')
        return self


class Discovery(StrictModel):
    navigation: Navigation | None = None
    language: Literal['en'] = 'en'
    task: Name
    scenarios: list[Name] = Field(min_length=1, max_length=12)
    aliases: list[Name] = Field(min_length=1, max_length=24)
    roles: list[Name] = Field(default_factory=list, max_length=8)
    avoid: list[Name] = Field(default_factory=list, max_length=8)
    needs: Summary
    outcome: Summary
    example_input: RuleText
    example_output: RuleText
    options: list[Name] = Field(min_length=1, max_length=8)
    invitation: Summary
    related: list[PublicId] = Field(default_factory=list, max_length=8)
    owner: Name
    change_note: Summary
    review: Summary
    missing_input: Summary
    out_of_scope: Summary


class CatalogSkill(StrictModel):
    skill_id: PublicId
    version: Version
    title: Name
    summary: Summary
    category: Name
    instructions: Instruction
    origin: Summary
    license: Name
    attribution: Summary
    state: Literal['published', 'withdrawn'] = 'published'
    discovery: Discovery | None = None
    listed: bool = True
    reason: Summary | None = None
    replacement: PublicId | None = None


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
    recommend: bool = Field(default=False, description='Match a short task description across personal and public formats. Do not send raw notes.')
    intent: Literal['explore', 'task'] | None = Field(default=None, description=(
        'Use explore for general productivity help, even with a broad text phrase. '
        'Use task for a concrete request. Never search personal records to infer a task.'))
    area: Name | None = Field(default=None, description='Work area selected from the returned choices.')
    scenario: Name | None = Field(default=None, description='Outcome selected within that work area.')
    clarifications: int = Field(default=0, ge=0, le=2, description='Discovery questions already asked in this chat, capped at two.')
    multiple: bool = Field(default=False, description='Only for several distinct outcomes. Defaults to one suggestion.')
    related_to: PublicId | None = Field(default=None, description='Optional public ID for a single follow-up suggestion.')
    exclude: list[PublicId] = Field(default_factory=list, max_length=30, description='Skip these public IDs for this request only.')

    @model_validator(mode='after')
    def recommendation_scope(self):
        if self.recommend and self.library != 'public':
            raise ValueError('Use the public library to request recommendations.')
        navigating = self.intent or self.area or self.scenario or self.clarifications or self.multiple
        if self.scenario and not self.area:
            raise ValueError('Select an area before an outcome.')
        if self.related_to and navigating:
            raise ValueError('Request related formats separately from guided discovery.')
        if self.intent == 'task' and not (self.text or self.scenario):
            raise ValueError('Supply a task phrase or a selected outcome.')
        if not self.recommend and (self.related_to or self.exclude or navigating):
            raise ValueError('Suggestion filters require recommend=true.')
        return self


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
    reset_rules: bool = False

    @model_validator(mode='after')
    def require_change(self):
        if self.reset_rules and (self.add_rule or self.remove_rule):
            raise ValueError('Reset or edit individual rules separately.')
        if not self.reset_rules and all(value is None for value in (self.enabled, self.public_version, self.add_rule, self.remove_rule, self.instructions)):
            raise ValueError('Provide a skill change.')
        return self


class ConfigureAssistant(Versioned):
    request_id: RequestId
    expected_version: int = Field(ge=0)
    name: Name | None = None
    skill_ids: list[Identifier] | None = Field(default=None, max_length=30)
    add_rule: PersonalRule | None = None
    remove_rule: RuleText | None = None
    suggestions_enabled: bool | None = None
    dismiss: PublicId | None = None
    reconsider: PublicId | None = None

    @model_validator(mode='after')
    def require_change(self):
        if self.dismiss and self.reconsider:
            raise ValueError('Change one recommendation preference at a time.')
        if all(value is None for value in (self.name, self.skill_ids, self.add_rule, self.remove_rule,
                                           self.suggestions_enabled, self.dismiss, self.reconsider)):
            raise ValueError('Provide an assistant change.')
        if self.skill_ids is not None and len(set(self.skill_ids)) != len(self.skill_ids):
            raise ValueError('Assistant skills must be unique.')
        return self


class SkillSummary(StrictModel):
    library: Library = 'public'
    skill_id: Identifier
    title: Name
    summary: Summary
    category: Name
    version: Version
    public_skill_id: Identifier | None = None
    public_version: Version | None = None
    available: bool = True
    needs: Summary | None = None
    outcome: Summary | None = None
    rule_count: int = 0
    in_assistant: bool = False
    trial_question: Summary | None = None
    reason: Summary | None = None
    replacement: PublicId | None = None


class SkillPage(StrictModel):
    workspace_id: Identifier
    rows: list[SkillSummary]
    next_offset: int | None
    guidance: Literal['ask', 'choose', 'examples', 'no_match', 'off'] | None = None
    question: Summary | None = None
    stage: Literal['area', 'scenario', 'trial', 'examples', 'unavailable', 'off'] | None = None
    choices: list[Name] = Field(default_factory=list, max_length=4)
    area: Name | None = None
    next_step: Summary | None = None


class SkillResult(StrictModel):
    workspace_id: Identifier
    skill: SkillSummary
    instructions: Instruction
    personal_rules: list[RuleText]
    trial_choices: list[Name] = Field(default_factory=list)
    after_trial: list[Name] = Field(default_factory=list)
    rule_sources: list[PersonalRule] | None = None
    origin: Summary | None = None
    license: Name | None = None
    attribution: Summary | None = None
    example_input: RuleText | None = None
    example_output: RuleText | None = None
    invitation: Summary | None = None
    options: list[Name] = Field(default_factory=list)
    change_note: Summary | None = None


class GetAssistant(Versioned):
    include_rule_sources: bool = False


class AssistantResult(StrictModel):
    workspace_id: Identifier
    name: Name
    version: int = Field(ge=0)
    skills: list[SkillSummary]
    rules: list[RuleText]
    suggestions_enabled: bool = True
    dismissed: list[PublicId] = Field(default_factory=list)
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
