"""Current evidence views, never rewritten originals or whole-note replacement."""
import re
from decimal import Decimal
from .domain import available,eligibility,fact_value
from .lifecycle import present,current_fact,current_source


class SourceViews:
    def __init__(self,repo,tx,scope,sources):
        self.tx=tx;self.scope=scope;self.sources={s['id']:s for s in sources}
        self.objects,facts=repo.snapshot(tx,scope)
        self.facts={f['id']:f for f in facts};self.reasons=eligibility(self.objects,facts)
        self.children={};self.support={};self.by_source={}
        for fact in facts:
            for old in fact.get('supersedes',[]):self.children.setdefault(old,[]).append(fact['id'])
        for row in tx.run('MATCH (s:KDSource {dataset:$d})-[e:KD_SUPPORTS]->(f:KDFact {dataset:$d}) '
            'RETURN s.id AS sid,f.id AS fid,properties(e) AS e',d=scope.dataset):
            item=(row['sid'],dict(row['e']))
            self.support.setdefault(row['fid'],[]).append(item)
            self.by_source.setdefault(row['sid'],[]).append(row['fid'])

    def heads(self,fid):
        seen=set();pending=[fid];heads=[]
        while pending:
            current=pending.pop()
            if current in seen:continue
            seen.add(current);fact=self.facts.get(current)
            if not fact or not present(fact):continue
            if current_fact(fact,self.objects):heads.append(fact)
            else:pending.extend(self.children.get(current,[]))
        return heads

    def fragments(self,fact):
        """Only exact current literal tokens. Broad correction quotes may contain old values."""
        result=[];value=fact_value(fact)
        token=str(value.get('value','')).lower() if value.get('type')=='boolean' else str(value.get('value',''))
        if not token:return result
        for sid,edge in self.support.get(fact['id'],[]):
            source=self.sources.get(sid)
            if not source or not present(source) or not source.get('valid',True):continue
            text=source.get('message','')
            start,end=edge.get('value_start'),edge.get('value_end')
            positions=[]
            if start is not None and end is not None:positions=[(start,end)]
            else:
                for quote in edge.get('quotes',[edge['quote']] if 'quote' in edge else []):
                    # A repeated quote has no unique position; do not fabricate one.
                    if text.count(quote)!=1:continue
                    base=text.index(quote)
                    pattern=re.escape(token)
                    if value.get('type')=='number':pattern=r'(?<![\w.+-])-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?!\w|\.\d)'
                    if value.get('type')=='boolean':pattern=r'(?<!\w)'+pattern+r'(?!\w)'
                    for match in re.finditer(pattern,quote,re.IGNORECASE if value.get('type')=='boolean' else 0):
                        if value.get('type')!='number' or Decimal(match.group())==Decimal(token):
                            positions.append((base+match.start(),base+match.end()))
            for start,end in positions:
                quote=text[start:end]
                if value.get('type')=='number':
                    if not re.fullmatch(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?',quote) or Decimal(quote)!=Decimal(token):continue
                elif value.get('type')=='boolean':
                    if quote.casefold()!=token:continue
                elif quote!=token:continue
                fragment={'source_id':sid,'start':start,'end':end,'quote':quote}
                if fragment not in result:result.append(fragment)
        return result

    def view(self,source):
        if not present(source) or source.get('unresolved_correction'):return None
        if not source.get('field_bound') and current_source(self.tx,self.scope.dataset,source):
            return {'view':'original_unchanged','text':source.get('message','')}
        heads={f['id']:f for fid in self.by_source.get(source['id'],[]) for f in self.heads(fid)}
        if not heads:return None
        fields=[]
        for fid,fact in sorted(heads.items()):
            obj=self.objects.get(fact['subject_id'],{})
            if not available(obj) or obj.get('source_visibility_barrier'):continue
            fields.append({'entity_id':fact['subject_id'],'name':obj.get('name',''),
                'version':obj.get('version',1),'fact_id':fid,'predicate':fact['predicate'],
                'value':fact_value(fact),'eligible':not self.reasons[fid],
                'exclusion_reasons':self.reasons[fid],'evidence':self.fragments(fact)})
        return {'view':'current_fields','current_fields':fields,'text_is_projection':False} if fields else None
