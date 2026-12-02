"""Agent-supplied source field bindings. No text interpretation or identity inference."""
from copy import deepcopy
from decimal import Decimal
import re
from uuid import uuid4
from .contracts import NumberValue, RecordInput, Quote
from .domain import digest, encoded, literal_fields, value_key, validate_record
from .errors import require
from .ingestion import Ingestion
from .lifecycle import present


def evidence_quotes(data):
    quotes=list(data.instruction_quotes)
    for action in getattr(data,'changes',[]):
        quotes.extend(action.quotes)
        quotes.extend(getattr(action,'duplicate_quotes',[]))
        replacements=list(getattr(action,'replacements',[]))
        for field in (action.fields if action.action=='resolve_source_fields' else []):
            if isinstance(field.baseline,NumberValue):quotes.extend(field.baseline.unit_quotes)
            if field.replacement:replacements.append(field.replacement)
        for replacement in replacements:
            quotes.extend(replacement.quotes)
            if isinstance(replacement.value,NumberValue):quotes.extend(replacement.value.unit_quotes)
    return quotes


def span_text(text,span):
    require(text[span.start:span.end]==span.quote,'INVALID_ARGUMENT',
        'A source span does not exactly match the original Unicode text.')


def validate_literal_span(value,text):
    """Validate the submitted literal, not a broad sentence containing several values."""
    if value.type=='number':
        require(bool(re.fullmatch(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?',text)),
            'INVALID_ARGUMENT','A numeric value_span must contain only the exact numeric token.')
        require(Decimal(value.decimal)==Decimal(text),'INVALID_ARGUMENT','The baseline does not match its value span.')
    elif value.type=='text':require(value.text==text,'INVALID_ARGUMENT','The baseline text does not match its value span.')
    else:
        require(text.casefold()==str(value.boolean).lower(),'INVALID_ARGUMENT','The boolean literal must be true or false.')


def resolve_fields(service,tx,ctx,change):
    """Materialize original slots once, then reuse the ordinary fact correction transaction."""
    scope=ctx['scope'];data=ctx['data']
    require(change.expected_revision==ctx['revision'],'STALE_SELECTION','Read the latest workspace revision before binding fields.',409)
    service.repo.authorize(tx,scope,'record')
    sources=[]
    for sid in sorted(change.source_ids):
        row=tx.run('MATCH (s:KDSource {dataset:$d,id:$id}) RETURN properties(s) AS s',d=scope.dataset,id=sid).single()
        require(row and present(row['s']) and row['s'].get('valid',True) and not row['s'].get('history_only')
            and not row['s'].get('unresolved_correction'),
            'INVALID_REFERENCE','The original source is unavailable for field binding.',409)
        source=dict(row['s'])
        # Already structured evidence must use its actual object/fact IDs. Never create parallel truth.
        bound=tx.run('MATCH (:KDSource {dataset:$d,id:$id})-[:KD_SUPPORTS]->(n) RETURN count(n) AS n',
            d=scope.dataset,id=sid).single()['n']
        group=digest(sorted(change.source_ids))
        require(not bound or source.get('field_group')==group,'ALREADY_STRUCTURED',
            'This source already has different bindings. Read its current object and fact IDs.',409)
        sources.append(source)
    text=sources[0].get('message','')
    require(all(s.get('message','')==text for s in sources),'AMBIGUOUS_TARGET',
        'Duplicate binding requires identical originals and explicit same-record evidence; do not merge similar notes.',409)
    # Duplicateness is caller-supplied user authority, never inferred from identical text.
    require(len(sources)==1 or any(q.source_ref==instruction.source_ref and q.quote in instruction.quote
        for q in change.duplicate_quotes for instruction in data.instruction_quotes),
        'INVALID_ARGUMENT','Duplicate identity must quote the current user instruction.')
    require(len({(f.subject.start,f.subject.end,f.predicate) for f in change.fields})==len(change.fields),
        'AMBIGUOUS_TARGET','The same original field is listed more than once.',409)
    source_map={'source'+str(i):s['id'] for i,s in enumerate(sources)}
    metadata={'dataset':scope.dataset,'created_at':ctx['now'],'recorded_at':ctx['now'],
        'recorded_by':scope.actor,'origin_channel':'mcp','record_state':'active',
        'recording_policy_version':2,'version':1}
    objects={};facts=[];created=set()
    for field in change.fields:
        field_key=digest([sorted(change.source_ids),field.subject.start,field.subject.end,field.predicate])
        require(not any(f.get('source_field_key')==field_key for f in ctx['facts'].values()),
            'ALREADY_STRUCTURED','This field is already bound. Use its current fact ID and entity version.',409)
        for span in (field.subject,field.evidence,field.value_span):span_text(text,span)
        require(field.evidence.start<=field.subject.start<field.subject.end<=field.evidence.end
            and field.evidence.start<=field.value_span.start<field.value_span.end<=field.evidence.end,
            'INVALID_ARGUMENT','Field evidence must contain the precise subject and value spans.')
        validate_literal_span(field.baseline,field.value_span.quote)
        # Old value evidence is original text; denomination may come from a new explicit declaration.
        quotes=[Quote(source_ref='original',quote=field.evidence.quote)]
        if isinstance(field.baseline,NumberValue):quotes+=field.baseline.unit_quotes
        evidence={q.source_ref:ctx['evidence'][q.source_ref] for q in quotes if q.source_ref!='original'}
        require('original' not in ctx['evidence'],'INVALID_ARGUMENT','The ref original is reserved for field binding.')
        validate_record(RecordInput(request_id=data.request_id,
            sources=[{'ref':'original','text':text}]+[{'ref':r,'text':t} for r,t in evidence.items()],
            entities=[{'ref':'target','action':'reference','entity_id':'binding'}],
            facts=[{'subject_ref':'target','predicate':field.predicate,'value':field.baseline.model_dump(),
                'quotes':[q.model_dump() for q in quotes]}]))
        anchor=(field.subject.start,field.subject.end)
        if anchor not in objects:
            oid=uuid4().hex
            obj={**metadata,'id':oid,'kind':field.kind,'name':field.name,'identifier':'','namespace':'',
                'identity_key':'source:'+digest([sorted(source_map.values()),anchor]),'aliases':[],'archived':False}
            existing=next((o for o in ctx['objects'].values() if o.get('identity_key')==obj['identity_key']),None)
            if existing:
                require(present(existing) and not existing.get('archived') and not existing.get('source_visibility_barrier'),
                    'INVALID_REFERENCE','The bound source object is no longer available.',409)
                obj=existing
            else:
                tx.run('CREATE (o:KDObject) SET o=$o',o=obj).consume()
                ctx['objects'][oid]=obj;ctx['versions'][oid]=1
                created.add(oid)
                ctx['changed']['entity'].add(oid)
                for source in sources:
                    ref=next(r for r,sid in source_map.items() if sid==source['id'])
                    Ingestion._support(tx,scope,'KDObject',oid,[Quote(source_ref=ref,quote=field.subject.quote)],source_map)
            objects[anchor]=obj
        obj=objects[anchor]
        require((obj['kind'],obj['name'])==(field.kind,field.name),'AMBIGUOUS_TARGET',
            'One subject span cannot identify different objects.',409)
        value,scaled=literal_fields(field.baseline)
        fact={**metadata,'id':uuid4().hex,'subject_id':obj['id'],'predicate':field.predicate,
            'object_id':'','value_json':encoded(value),'number_scaled':scaled,'value_type':value['type'],
            'unit':value.get('unit',''),'cardinality':'one','certainty':'asserted','active':True,
            'source_field_sources':sorted(source_map.values()),'source_field_key':field_key}
        Ingestion._compatible(ctx['objects'],list(ctx['facts'].values()),fact)
        fact['value_key']=value_key(fact)
        tx.run('CREATE (f:KDFact) SET f=$f WITH f MATCH (o:KDObject {dataset:$d,id:$id}) CREATE (o)-[:KD_HAS_FACT]->(f)',
            f=fact,d=scope.dataset,id=obj['id']).consume()
        ctx['facts'][fact['id']]=fact;ctx['changed']['fact'].add(fact['id'])
        for source in sources:
            ref=next(r for r,sid in source_map.items() if sid==source['id'])
            Ingestion._support(tx,scope,'KDFact',fact['id'],[Quote(source_ref=ref,quote=field.evidence.quote)],source_map)
            tx.run('MATCH (:KDSource {dataset:$d,id:$sid})-[e:KD_SUPPORTS]->(:KDFact {dataset:$d,id:$fid}) '
                'SET e.value_start=$start,e.value_end=$end',d=scope.dataset,sid=source['id'],fid=fact['id'],
                start=field.value_span.start,end=field.value_span.end).consume()
        service._ensure_sources(tx,ctx)
        if isinstance(field.baseline,NumberValue):
            Ingestion._support(tx,scope,'KDFact',fact['id'],field.baseline.unit_quotes,ctx['source_ids'])
        ctx['field_sources']=set(source_map.values())
        service._journal(tx,ctx,'entity',obj['id'],[],[deepcopy(fact)])
        ctx.pop('field_sources',None)
        facts.append((field,obj,fact))
    for source in sources:
        tx.run('MATCH (s:KDSource {dataset:$d,id:$id}) SET s.field_bound=true,s.field_group=$group,s.version=coalesce(s.version,1)+1',
            d=scope.dataset,id=source['id'],group=digest(sorted(change.source_ids))).consume()
        ctx['changed']['source'].add(source['id'])
    require(len(ctx['objects'])<=service.repo.settings.max_records and len(ctx['facts'])<=service.repo.settings.max_records,
        'LIMIT_EXCEEDED','Field binding exceeds the resource limit.',413)
    service._touch(tx,ctx,{obj['id'] for obj in objects.values()}-created)
    ctx['target_entities'].update(obj['id'] for obj in objects.values())
    # Delegate to the existing structured replacement path in this same transaction.
    from .mutation_contracts import FactChange
    changes=[FactChange(action='replace_fact',entity_id=obj['id'],expected_version=ctx['versions'][obj['id']],
        predicate=field.predicate,fact_ids=[fact['id']],replacements=[field.replacement],quotes=change.quotes)
        for field,obj,fact in facts if field.replacement]
    before=ctx['applied']
    if changes:service._apply_changes(tx,ctx,changes)
    ctx['applied']=before+len(facts)
