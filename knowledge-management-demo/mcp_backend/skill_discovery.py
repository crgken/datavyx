"""Task discovery uses compact catalog fields. The client interprets the user's intent."""
import re
from .domain import key


LATEST = ('MATCH (p:KDSkillVersion) WITH p.skill_id AS id,max(p.version) AS version '
          'MATCH (s:KDSkillVersion {skill_id:id,version:version}) '
          'WHERE s.state="published" AND coalesce(s.listed,true) ')

# Do not send instructions, sample text or rule sources through the discovery path.
PROJECTION = ('{.skill_id,.version,.title,.summary,.category,.title_key,.category_key,'
              '.needs,.outcome,.task_key,.search_terms,.avoid_terms,.related}')
IGNORE = set('a an and are as at by can do for from help i in into is it me my of on or our please '
             'some that the these this to turn us want what with work would you your'.split())


def words(text):
    return ' '.join(re.findall(r'[^\W_]+', key(text)))


def score(text, row):
    """Prefer strong phrases over incidental word overlap. Never interpret free-form instructions."""
    query = words(text)
    terms = set(query.split()) - IGNORE
    if not terms:
        return 0
    title = words(row['title'])
    if query == title:
        return 100
    if any(' ' + words(v) + ' ' in ' ' + query + ' ' for v in row.get('avoid_terms') or []):
        return 0
    fields = [title, row.get('task_key') or '', *(row.get('search_terms') or [])]
    best = 0
    for field in fields:
        normalized = words(field)
        if not normalized:
            continue
        tokens = set(normalized.split()) - IGNORE
        common = len(tokens & terms)
        if not common:
            continue
        if normalized == query:
            return 90
        if ' ' + normalized + ' ' in ' ' + query + ' ':
            best = max(best, 45 + 5 * common)
        elif common >= 2:
            best = max(best, 12 * common)
    if len(terms) >= 2 and terms <= set(words(row['summary']).split()):
        best = max(best, 10)
    return best


def suggest(tx, scope, data, assistant, enabled):
    page = dict(workspace_id=scope.workspace_id, rows=[], next_offset=None)
    if not enabled or not assistant.get('suggestions_enabled', True):
        return dict(page, guidance='off')
    if not data.text and not data.related_to and not data.category:
        return dict(page, guidance='ask', question='What’s one task you keep repeating at work?')

    exclude = set(assistant.get('dismissed', [])) | set(data.exclude)
    related = None
    if data.related_to:
        source = tx.run(LATEST + 'AND id=$source RETURN s.related AS related',
                        source=data.related_to).single()
        related = (source['related'] if source else None) or []
        exclude.add(data.related_to)
        if not related:
            return dict(page, guidance='no_match')

    # A pin keeps its instructions and rules. Use newer aliases only to discover
    # pre-guidance pins, and never suggest a format whose latest edition is hidden.
    private = tx.run('MATCH (s:KDPersonalSkill {dataset:$dataset,actor:$actor}) '
                     'OPTIONAL MATCH (p:KDSkillVersion {skill_id:s.public_skill_id,version:s.public_version}) '
                     'OPTIONAL MATCH (h:KDSkillVersion {skill_id:s.public_skill_id}) '
                     'WITH s,p,h ORDER BY h.version DESC WITH s,p,head(collect(h)) AS current '
                     'RETURN s ' + PROJECTION + ' AS row, s.enabled AS active, s.public_skill_id AS public_id, '
                     's.public_version AS pin, p.state AS state, '
                     'coalesce(p.listed,true) AND current.state="published" AND coalesce(current.listed,true) AS listed, '
                     'coalesce(p.search_terms,current.search_terms) AS terms, coalesce(p.task_key,current.task_key) AS task, '
                     'coalesce(p.avoid_terms,current.avoid_terms) AS avoid, p.needs AS needs, p.outcome AS outcome',
                     dataset=scope.dataset, actor=scope.actor)
    pool, owned = [], set()
    for item in private:
        pid = item['public_id']
        if pid:
            owned.add(pid)
        if related is not None or not item['active'] or pid in exclude:
            continue
        if pid and (item['state'] != 'published' or not item['listed']):
            continue
        row = item['row']
        row.update(public_skill_id=pid, public_version=item['pin'], search_terms=item['terms'],
                   task_key=item['task'], avoid_terms=item['avoid'], needs=item['needs'], outcome=item['outcome'])
        pool.append((row, True))

    terms = sorted(set(words(data.text).split()) - IGNORE) if data.text else None
    query = (LATEST + 'AND NOT (id IN $exclude) AND ($related IS NULL OR id IN $related) '
             'AND ($category IS NULL OR s.category_key=$category) '
             'AND ($terms IS NULL OR s.discovery_tokens IS NULL OR any(t IN $terms WHERE t IN s.discovery_tokens)) '
             'RETURN s ' + PROJECTION + ' AS row')
    category = key(data.category) if data.category else None
    pool.extend((r['row'], False) for r in tx.run(query, exclude=sorted(owned | exclude),
                                               related=related, category=category, terms=terms))
    ranked = []
    for row, personal in pool:
        if category and row['category_key'] != category:
            continue
        weight = score(data.text, row) if data.text else 1
        if weight:
            # Stable IDs keep pagination deterministic across equivalent searches.
            rank = (-weight, not personal, row['title_key'], row['skill_id'])
            result = {k: row.get(k) for k in ('skill_id', 'title', 'category', 'summary', 'version',
                                              'needs', 'outcome', 'public_skill_id', 'public_version')}
            result['library'] = 'personal' if personal else 'public'
            ranked.append((rank, result))
    ranked.sort(key=lambda pair: pair[0])
    limit = 1 if related is not None else min(data.limit, 10)
    end = data.offset + limit
    page['rows'] = [row for _, row in ranked[data.offset:end]]
    if end < len(ranked) and related is None:
        page['next_offset'] = end
    if not page['rows']:
        return dict(page, guidance='no_match')
    return dict(page, guidance='choose')
