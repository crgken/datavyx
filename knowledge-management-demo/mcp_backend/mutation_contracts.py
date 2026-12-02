"""Explicit v2 mutations; no approval or generic execution fields."""
from typing import Annotated, Literal
from pydantic import Field, model_validator
from .contracts import (StrictModel, Identifier, RequestId, Source, Quote, Value,
                        NumberValue, Cursor, TargetSelection, OperationReceipt, PageResult)


class V2(StrictModel):
    schema_version: Literal['2.0'] = '2.0'
    workspace_id: Identifier | None = None


class ExistingEvidence(StrictModel):
    ref: str = Field(pattern=r'^[A-Za-z][A-Za-z0-9_-]{0,63}$')
    source_id: Identifier


class Mutation(V2):
    request_id: RequestId
    sources: list[Source] = Field(min_length=1, max_length=8)
    instruction_quotes: list[Quote] = Field(min_length=1, max_length=8)
    evidence_sources: list[ExistingEvidence] = Field(default_factory=list,max_length=8,
        description='Existing received evidence, resolved and validated in this workspace. Combined new/referenced evidence: at most 8 refs and 16000 characters. Instructions must quote new sources; ref original is reserved for source field binding.')

    @model_validator(mode='after')
    def received_evidence(self):
        sources={s.ref:s.text for s in self.sources}
        refs=[s.ref for s in self.evidence_sources]
        if len(set(refs))!=len(refs) or set(refs)&sources.keys():
            raise ValueError('Evidence refs must be unique.')
        if len(sources)!=len(self.sources) or sum(len(t) for t in sources.values())>16000:
            raise ValueError('Source refs must be unique and total text at most 16000 characters.')
        quotes=list(self.instruction_quotes)
        for action in getattr(self,'changes',[]):
            quotes.extend(action.quotes)
            quotes.extend(getattr(action,'duplicate_quotes',[]))
            for field in (action.fields if action.action=='resolve_source_fields' else []):
                if isinstance(field.baseline,NumberValue):quotes.extend(field.baseline.unit_quotes)
                if field.replacement:
                    quotes.extend(field.replacement.quotes)
                    if isinstance(field.replacement.value,NumberValue):quotes.extend(field.replacement.value.unit_quotes)
            for replacement in getattr(action,'replacements',[]):
                quotes.extend(replacement.quotes)
                if isinstance(replacement.value,NumberValue):quotes.extend(replacement.value.unit_quotes)
        if any(q.source_ref not in sources or q.quote not in sources[q.source_ref] for q in self.instruction_quotes):
            raise ValueError('Instruction evidence must quote new received text.')
        if any((q.source_ref not in sources and q.source_ref not in refs) or
               (q.source_ref in sources and q.quote not in sources[q.source_ref]) for q in quotes):
            raise ValueError('All evidence must be verbatim received source text.')
        return self


class Replacement(StrictModel):
    value: Value | None = None
    object_id: Identifier | None = None
    inherit_unit: bool = Field(default=False,description='For number corrections, inherit the actual current unit without conversion. value.unit may be empty or exactly the stored label; no new unit_quotes. A different nonempty label is rejected in the transaction.')
    certainty: Literal['asserted','estimated','uncertain'] = 'asserted'
    quotes: list[Quote] = Field(min_length=1,max_length=8)

    @model_validator(mode='after')
    def exactly_one(self):
        if (self.value is None)==(self.object_id is None):raise ValueError('Exactly one value or object_id is required.')
        if self.inherit_unit and not (isinstance(self.value,NumberValue) and not self.value.unit_quotes):
            raise ValueError('Inherited units require a number and no new unit quotes; the unit must be empty or match the current stored label.')
        return self


class FactChange(StrictModel):
    action: Literal['replace_fact','replace_slot','replace_relation']
    entity_id: Identifier
    expected_version: int = Field(ge=1)
    predicate: str = Field(min_length=1,max_length=100)
    fact_ids: list[Identifier] = Field(min_length=1,max_length=100)
    replacements: list[Replacement] = Field(min_length=1,max_length=20)
    quotes: list[Quote] = Field(min_length=1,max_length=8)

    @model_validator(mode='after')
    def targets(self):
        if len(set(self.fact_ids))!=len(self.fact_ids):raise ValueError('Fact IDs must be unique.')
        if self.action!='replace_slot' and (len(self.fact_ids)!=1 or len(self.replacements)!=1):
            raise ValueError('Single fact/relation replacement needs one target and one replacement.')
        if self.action=='replace_relation' and self.replacements[0].object_id is None:
            raise ValueError('Relation replacement requires an existing object ID.')
        return self


class EntityFields(StrictModel):
    name: str | None = Field(default=None,max_length=200)
    identifier: str | None = Field(default=None,max_length=200)
    namespace: str | None = Field(default=None,max_length=200)
    aliases: list[Annotated[str,Field(min_length=1,max_length=200)]] | None = Field(default=None,max_length=20)

    @model_validator(mode='after')
    def nonempty(self):
        if not self.model_fields_set or any(getattr(self,k) is None for k in self.model_fields_set):
            raise ValueError('At least one non-null explicit field is required.')
        return self


class EntityChange(StrictModel):
    action: Literal['set_entity_fields']
    entity_id: Identifier
    expected_version: int = Field(ge=1)
    fields: EntityFields
    quotes: list[Quote] = Field(min_length=1,max_length=8)


class TextSpan(StrictModel):
    start: int = Field(ge=0,le=16000,description='Zero-based Unicode code point offset, not UTF-16 units.')
    end: int = Field(ge=1,le=16000)
    quote: str = Field(min_length=1,max_length=16000)

    @model_validator(mode='after')
    def length(self):
        if self.end-self.start!=len(self.quote):raise ValueError('Span length must match its exact quote.')
        return self


class SourceField(StrictModel):
    subject: TextSpan
    kind: str = Field(min_length=1,max_length=100)
    name: str = Field(min_length=1,max_length=200)
    predicate: str = Field(min_length=1,max_length=100)
    evidence: TextSpan
    value_span: TextSpan
    baseline: Value
    replacement: Replacement | None = None


class SourceFieldsChange(StrictModel):
    action: Literal['resolve_source_fields']
    source_ids: list[Identifier] = Field(min_length=1,max_length=8,
        description='Complete explicitly confirmed duplicate copies of one note. Identical text alone is not identity evidence.')
    expected_revision: int = Field(ge=0)
    fields: list[SourceField] = Field(min_length=1,max_length=20,
        description='Bind original fields once; optionally replace them atomically. Include unaffected fields needed for current evidence. Later corrections use returned entity/fact IDs and versions.')
    duplicate_quotes: list[Quote] = Field(default_factory=list,max_length=8)
    quotes: list[Quote] = Field(min_length=1,max_length=8)

    @model_validator(mode='after')
    def distinct(self):
        if len(set(self.source_ids))!=len(self.source_ids):raise ValueError('Source IDs must be unique.')
        if len(self.source_ids)>1 and not self.duplicate_quotes:raise ValueError('Duplicate identity requires explicit user evidence.')
        return self


Change=Annotated[FactChange | EntityChange | SourceFieldsChange,Field(discriminator='action')]


class UpdateInput(Mutation):
    changes: list[Change] = Field(min_length=1,max_length=50)


class SelectionMutation(Mutation):
    selection: TargetSelection
    expected_revision: int = Field(ge=0)
    expected_count: int = Field(ge=0,le=1000)
    selection_digest: str = Field(pattern='^[0-9a-f]{64}$')


class RestoreInput(Mutation):
    delete_receipt_id: Identifier
    expected_revision: int = Field(ge=0)


class PurgeInput(SelectionMutation):
    request_id: str = Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
        description='Use a random UUID, never a name or content-bearing request ID. Purge audit retains only opaque identifiers.')


class HistoryInput(V2):
    entity_id: Identifier | None = None
    source_id: Identifier | None = None
    operation_id: Identifier | None = None
    predicate: str = Field(default='',max_length=100)
    limit: int = Field(default=25,ge=1,le=100)
    cursor: Cursor | None = None

    @model_validator(mode='after')
    def one_target(self):
        if sum(x is not None for x in (self.entity_id,self.source_id,self.operation_id))!=1:
            raise ValueError('Exactly one history target is required.')
        return self


class HistoryResult(PageResult):
    schema_version: Literal['2.0'] = '2.0'


MUTATION_INPUTS={'update_information':UpdateInput,'delete_information':SelectionMutation,
                 'restore_information':RestoreInput,'purge_information':PurgeInput,
                 'get_history':HistoryInput}
MUTATION_OUTPUTS={name:HistoryResult if name=='get_history' else OperationReceipt for name in MUTATION_INPUTS}
