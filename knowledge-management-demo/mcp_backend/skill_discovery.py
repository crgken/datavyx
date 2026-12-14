"""Task discovery uses compact catalog fields. The client interprets the user's intent."""
import re
from .domain import encoded, key


LATEST = ('MATCH (p:KDSkillVersion) WITH p.skill_id AS id,max(p.version) AS version '
          'MATCH (s:KDSkillVersion {skill_id:id,version:version}) '
          'WHERE s.state="published" AND coalesce(s.listed,true) ')

# Do not send instructions, sample text or rule sources through the discovery path.
PROJECTION = ('{.skill_id,.version,.title,.summary,.category,.title_key,.category_key,'
              '.needs,.outcome,.task_key,.search_terms,.avoid_terms,.priority,.area_keys,.path_keys,.trial_question}')
IGNORE = set('a an and are as at by can do for from help i in into is it me my of on or our please '
             'some after before we their that the these this to turn us want what with work would you your'.split())


# Low-information terms on legacy requests warrant clarification, not a catalog dump.
GENERAL = set('could should would more how where some time save saving productivity productive '
              'tools skills tasks at job day everyday get start started routine repetitive '
              'faster suggest suggestions useful make easier doing too much improve efficient efficiency'.split())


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


def _unavailable(page):
    return dict(page, guidance='no_match', stage='unavailable',
                next_step='No suitable format was found. Do not fetch the catalog or invent an option. '
                          'Explain the limit and help directly where possible.')


def _navigate(tx, page, data, excluded, category):
    # Aggregate visible paths only. Never copy the catalog into the conversation.
    selected = data.area
    if not selected and data.text:
        # Compare only words in actual area labels. An ambiguous or weak match
        # keeps the top-level choices. No job classification or stored profile.
        labels = tx.run(LATEST + 'AND NOT (id IN $exclude) AND ($category IS NULL OR s.category_key=$category) '
                        'UNWIND s.areas AS label RETURN DISTINCT label', exclude=sorted(excluded), category=category)
        def significant(phrase):
            return {v.removesuffix('s') for v in words(phrase).split() if len(v) > 3 and v not in IGNORE}
        signals = significant(data.text)
        matches = [r['label'] for r in labels if significant(r['label']) & signals]
        if len(matches) == 1:
            selected = matches[0]
    area = key(selected) if selected else None
    query = (LATEST + 'AND NOT (id IN $exclude) AND ($category IS NULL OR s.category_key=$category) '
             'UNWIND range(0,size(coalesce(s.areas,[]))-1) AS i '
             'WITH s,i WHERE $area IS NULL OR s.area_keys[i]=$area '
             'WITH CASE WHEN $area IS NULL THEN s.areas[i] ELSE s.outcomes[i] END AS choice, '
             'max(s.priority) AS priority '
             'RETURN choice ORDER BY priority DESC, choice LIMIT 4')
    choices = [r['choice'] for r in tx.run(query, exclude=sorted(excluded), category=category, area=area)]
    if not choices:
        return _unavailable(page)
    return dict(page, guidance='ask', area=selected, stage='scenario' if area else 'area', choices=choices,
                question='What would you like to get done?' if area else 'What takes up most of your time at work?',
                next_step='Ask the question and offer only these choices or a free-form reply. '
                          'Wait for the answer. Do not browse the library, search records or save anything.')


def suggest(tx, scope, data, assistant, enabled):
    page = dict(workspace_id=scope.workspace_id, rows=[], next_offset=None)
    if not enabled or not assistant.get('suggestions_enabled', True):
        return dict(page, guidance='off', stage='off', next_step='Do not offer suggestions.')
    exclude = set(assistant.get('dismissed', [])) | set(data.exclude)
    related = None
    if data.related_to:
        source = tx.run(LATEST + 'AND id=$source RETURN s.related AS related',
                        source=data.related_to).single()
        related = (source['related'] if source else None) or []
        exclude.add(data.related_to)
        if not related:
            return _unavailable(page)

    category = key(data.category) if data.category else None
    area = key(data.area) if data.area else None
    path = encoded([area, key(data.scenario)]) if data.scenario else None
    # The caller supplies the intent and the number of previous questions.
    # An outcome selected from the menu is sufficient even without a search phrase.
    text = None if path or (data.intent == 'explore' and not related) else data.text
    terms = sorted(set(words(text).split()) - IGNORE) if text else None
    exploring = not related and not path and (data.intent == 'explore' or
                (not data.intent and (not terms or not set(terms) - GENERAL)))
    examples = exploring and data.clarifications >= 2
    if exploring:
        unavailable = tx.run(
            'MATCH (s:KDPersonalSkill {dataset:$dataset,actor:$actor}) WHERE s.public_skill_id IS NOT NULL '
            'OPTIONAL MATCH (p:KDSkillVersion {skill_id:s.public_skill_id,version:s.public_version}) '
            'WITH s,p WHERE NOT s.enabled OR p IS NULL OR p.state<>"published" OR NOT coalesce(p.listed,true) '
            'RETURN s.public_skill_id AS id', dataset=scope.dataset, actor=scope.actor)
        exclude.update(r['id'] for r in unavailable)
        if not examples:
            return _navigate(tx, page, data, exclude, category)
        text = terms = None

    # Use the current routing metadata to discover older pins. Execution always
    # loads the pinned edition and the owner's personal rules.
    private = tx.run('MATCH (s:KDPersonalSkill {dataset:$dataset,actor:$actor}) '
                     'OPTIONAL MATCH (p:KDSkillVersion {skill_id:s.public_skill_id,version:s.public_version}) '
                     'OPTIONAL MATCH (h:KDSkillVersion {skill_id:s.public_skill_id}) '
                     'WITH s,p,h ORDER BY h.version DESC WITH s,p,head(collect(h)) AS current '
                     'RETURN s ' + PROJECTION + ' AS row, s.enabled AS active, s.public_skill_id AS public_id, '
                     's.public_version AS pin, p.state AS state, '
                     'coalesce(p.listed,true) AND current.state="published" AND coalesce(current.listed,true) AS listed, '
                     'current ' + PROJECTION + ' AS route, p.needs AS needs, p.outcome AS outcome, '
                     'p.trial_question AS trial_question, p.discovery_json IS NOT NULL AS has_example',
                     dataset=scope.dataset, actor=scope.actor)
    pool, owned = [], set()
    for item in private:
        pid = item['public_id']
        if pid:
            owned.add(pid)
        row = item['row']
        if not item['active'] or pid in exclude or row['skill_id'] in exclude:
            continue
        if pid and (item['state'] != 'published' or not item['listed']):
            continue
        if related is not None and pid not in related:
            continue
        if examples and not item['has_example']:
            continue
        route = item['route'] or {}
        for field in ('search_terms', 'task_key', 'avoid_terms', 'priority', 'area_keys', 'path_keys'):
            row[field] = route.get(field)
        row.update(public_skill_id=pid, public_version=item['pin'], needs=item['needs'],
                   outcome=item['outcome'], trial_question=item['trial_question'])
        pool.append((row, True))

    query = (LATEST + 'AND NOT (id IN $exclude) AND ($related IS NULL OR id IN $related) '
             'AND ($category IS NULL OR s.category_key=$category) '
             'AND ($area IS NULL OR $area IN s.area_keys) AND ($path IS NULL OR $path IN s.path_keys) '
             'AND (NOT $examples OR s.discovery_json IS NOT NULL) '
             'AND ($terms IS NULL OR s.discovery_tokens IS NULL OR any(t IN $terms WHERE t IN s.discovery_tokens)) '
             'RETURN s ' + PROJECTION + ' AS row')
    pool.extend((r['row'], False) for r in tx.run(query, exclude=sorted(owned | exclude),
                related=related, category=category, terms=terms, area=area, path=path, examples=examples))
    ranked = []
    for row, personal in pool:
        if category and row['category_key'] != category:
            continue
        if area and area not in (row.get('area_keys') or []):
            continue
        if path and path not in (row.get('path_keys') or []):
            continue
        weight = score(text, row) if text else 1
        if not weight:
            continue
        shortcut = personal and row['skill_id'] in assistant['skill_ids']
        # Keep an exact name or strong phrase ahead of weak incidental overlap.
        confidence = 3 if weight == 100 else 2 if weight >= 45 else 1
        rank = (-confidence, not shortcut, not personal, -weight, -(row.get('priority') or 0),
                row['title_key'], row['skill_id'])
        result = {k: row.get(k) for k in ('skill_id', 'title', 'category', 'summary', 'version', 'needs',
                                          'outcome', 'public_skill_id', 'public_version', 'trial_question')}
        result.update(library='personal' if personal else 'public', in_assistant=shortcut)
        ranked.append((rank, result))
    ranked.sort(key=lambda pair: pair[0])
    limit = min(data.limit, 2 if examples else 3 if data.multiple else 1)
    end = data.offset + limit
    page['rows'] = [row for _, row in ranked[data.offset:end]]
    if end < len(ranked) and data.multiple and not examples:
        page['next_offset'] = end
    if not page['rows']:
        if not data.intent and not related and not path and data.text and not data.offset:
            # Older clients may supply just an area phrase without an intent.
            # Resolve it against visible labels and avoid guesses on unsupported tasks.
            fallback = _navigate(tx, page, data, exclude | (owned - {
                r['public_skill_id'] for r, personal in pool if personal and r.get('public_skill_id')
            }), category)
            if fallback['stage'] == 'scenario' and not data.clarifications:
                return fallback
        return _unavailable(page)
    if examples:
        return dict(page, guidance='examples', stage='examples',
                    next_step='Offer these examples or let the person skip. No more discovery questions.')
    return dict(page, guidance='choose', stage='trial',
                next_step='Use get_skill for the chosen format. If material is present, do the task now. '
                          'Otherwise offer a sample or their own material. Do not save a trial.')
