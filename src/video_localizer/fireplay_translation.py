"""Validation helpers for Fireplay translation-version lookup and binding."""
from .common import WorkflowError, object_hash, require
from . import fireplay, languages


LOOKUP_TOOL = 'material_translation_lookup'
BIND_TOOL = 'material_translation_bind'


def lookup_request(video):
    """Build the exact lookup requested by the platform contract."""
    material_id = (video.get('resolved') or {}).get('material_id')
    if fireplay._uuid(material_id):
        return {'tool': LOOKUP_TOOL, 'arguments': {'material_id': material_id}}
    video_id = video.get('youtube_video_id')
    require(video_id, 'Translation lookup needs a source material ID or full YouTube URL')
    return {'tool': LOOKUP_TOOL, 'arguments': {'youtube_url': f'https://youtu.be/{video_id}'}}


def _locale(value, root=None):
    try:
        return languages.resolve(value, root)['target_language']
    except WorkflowError:
        return value.strip() if isinstance(value, str) else ''


def _groups(response):
    response = fireplay.payload(response)
    if 'result' in response:
        result = response.get('result')
        if result is None:
            return []
        if isinstance(result, list):
            response = {'groups': result}
        elif isinstance(result, dict):
            response = result
    groups = response.get('groups')
    if groups is None:
        groups = [response]
    require(isinstance(groups, list), 'Translation lookup groups must be a list')
    return groups


def lookup_receipt(response, targets, root=None):
    """Validate all returned groups and expose target-language candidates."""
    groups = _groups(response)
    result = []
    seen_groups = set()
    seen_materials = set()
    for group in groups:
        group_id = group.get('translation_group_id')
        by_language = group.get('by_language')
        require(fireplay._uuid(group_id) and isinstance(by_language, dict),
                'Translation lookup returned an invalid group')
        require(group_id not in seen_groups, 'Translation lookup repeated a group')
        seen_groups.add(group_id)
        for language, materials in by_language.items():
            locale = _locale(language, root)
            require(locale, 'Translation lookup returned an empty language key')
            require(isinstance(materials, list), 'Translation lookup language entries must be lists')
            for material in materials:
                require(isinstance(material, dict) and fireplay._uuid(material.get('material_id')),
                        'Translation lookup returned an invalid material')
                material_id = material['material_id']
                require(material_id not in seen_materials, 'Translation lookup repeated a material')
                seen_materials.add(material_id)
                if locale in targets:
                    result.append({
                        'translation_group_id': group_id,
                        'locale': locale,
                        'material_id': material_id,
                        'name': material.get('name'),
                        'tags': list(material.get('tags') or []),
                        'needs_material_detail_review': True,
                    })
    return {
        'state': 'no_visible_translation_group' if not groups else 'lookup_verified',
        'groups_checked': len(groups),
        'groups': groups,
        'target_candidates': result,
        'lookup_sha256': object_hash(fireplay.payload(response)),
    }


def material_list_request(video, locale, keyword):
    require(isinstance(keyword, str) and keyword.strip(), 'Unassociated translation search needs a material keyword')
    return {
        'tool': 'material_list',
        'arguments': {
            'type': ['video'],
            'languages': [locale],
            'keyword': keyword.strip(),
            'response_detail': 'summary',
            'scope': 'all',
        },
    }


def bind_request(existing_material_id, translated_material_ids):
    ids = [existing_material_id, *(translated_material_ids or [])]
    require(all(fireplay._uuid(value) for value in ids), 'Translation binding needs real material IDs')
    unique = list(dict.fromkeys(ids))
    require(len(unique) >= 2, 'Translation binding needs at least two different material IDs')
    return {'tool': BIND_TOOL, 'arguments': {'material_ids': unique}}


def bind_receipt(response, requested_material_ids):
    """Accept successful idempotent binding and stop on a platform conflict."""
    response = fireplay.payload(response)
    if isinstance(response.get('result'), dict) and 'status' in response['result']:
        response = response['result']
    requested = list(dict.fromkeys(requested_material_ids))
    require(len(requested) >= 2 and all(fireplay._uuid(value) for value in requested),
            'Translation binding receipt needs the submitted material IDs')
    status = response.get('status')
    if status == 'conflict':
        groups = response.get('groups')
        require(isinstance(groups, list) and len(groups) >= 2,
                'Translation binding conflict must preserve all conflicting groups')
        return {
            'state': 'manual_review',
            'success': False,
            'status': 'conflict',
            'requested_material_ids': requested,
            'conflicting_groups': groups,
            'receipt_sha256': object_hash(response),
        }
    require(status in {'created', 'extended', 'unchanged'},
            'Translation binding did not return a successful status')
    group_id = response.get('translation_group_id')
    material_ids = response.get('material_ids')
    added_ids = response.get('added_material_ids')
    require(fireplay._uuid(group_id) and isinstance(material_ids, list)
            and isinstance(added_ids, list), 'Translation binding success is incomplete')
    require(set(requested).issubset(material_ids),
            'Translation binding success omitted a submitted material')
    require(set(added_ids) <= set(requested),
            'Translation binding returned an unrelated added material')
    return {
        'state': 'verified',
        'success': True,
        'status': status,
        'translation_group_id': group_id,
        'material_ids': material_ids,
        'added_material_ids': added_ids,
        'requested_material_ids': requested,
        'receipt_sha256': object_hash(response),
    }


def _material_ids(group):
    by_language = group.get('by_language') or {}
    return [
        material['material_id']
        for materials in by_language.values()
        for material in materials
        if isinstance(material, dict) and fireplay._uuid(material.get('material_id'))
    ]


def lookup_anchor(response, preferred_group_id=None):
    """Select one verified existing version as the binding anchor."""
    report = lookup_receipt(response, [])
    groups = report['groups']
    if not groups:
        return {'material_ids': [], 'translation_group_id': None,
                'lookup_sha256': report['lookup_sha256']}
    selected = next((group for group in groups
                     if preferred_group_id and group.get('translation_group_id') == preferred_group_id), None)
    if selected is None:
        require(len(groups) == 1,
                'Multiple translation groups need an explicit translation group or anchor material')
        selected = groups[0]
    material_ids = _material_ids(selected)
    require(material_ids, 'Verified translation group has no material IDs')
    return {
        'material_ids': [material_ids[0]],
        'translation_group_id': selected['translation_group_id'],
        'lookup_sha256': report['lookup_sha256'],
    }


def usage_anchor(response, youtube_video_id):
    """Select a material ID from an exact YouTube material-usage response."""
    response = fireplay.payload(response)
    items = [row for row in response.get('items', [])
             if isinstance(row, dict) and row.get('youtube_video_id') == youtube_video_id]
    require(len(items) == 1, 'Material usage must include exactly one matching YouTube video')
    records = items[0].get('materialRecords', [])
    require(items[0].get('materialCount') == len(records),
            'Material usage returned an incomplete material set')
    material_ids = [row.get('materialId') for row in records
                    if isinstance(row, dict) and fireplay._uuid(row.get('materialId'))]
    require(material_ids, 'Exact YouTube material usage returned no material ID')
    return {'material_ids': [material_ids[0]], 'translation_group_id': None,
            'lookup_sha256': object_hash(response)}


def resolve_anchor(spec, video):
    """Resolve a binding anchor from explicit evidence before guessing."""
    explicit = list(dict.fromkeys(spec.get('translation_anchor_material_ids') or []))
    require(all(fireplay._uuid(value) for value in explicit),
            'Translation anchor material IDs must be real Fireplay material IDs')
    if explicit:
        return {'material_ids': explicit, 'source': 'explicit'}

    source_material_id = (video.get('resolved') or {}).get('material_id')
    if fireplay._uuid(source_material_id):
        return {'material_ids': [source_material_id], 'source': 'resolved_material'}

    lookup = spec.get('translation_lookup')
    if lookup:
        require(isinstance(lookup, dict), 'Translation lookup evidence must be an object')
        result = lookup_anchor(lookup.get('response', lookup),
                               spec.get('translation_group_id'))
        if result['material_ids']:
            return {**result, 'source': 'translation_lookup'}

    usage = spec.get('material_usage')
    video_id = video.get('youtube_video_id')
    if usage and video_id:
        return {**usage_anchor(usage, video_id), 'source': 'material_usage'}

    return {'material_ids': [], 'source': 'unresolved'}
