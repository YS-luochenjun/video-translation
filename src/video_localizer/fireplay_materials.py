"""Pure Fireplay material policy and read-back checks; no journal or external I/O.

The intake/outbox owns operation identity, locks and at-most-once recovery.
These helpers validate already-unwrapped connector data without mutating it.
"""
import re
from datetime import datetime, timezone

from .common import object_hash, require


def verify_tags(expected, actual, locale, root=None, english_only=False):
    """Accept configured language aliases while retaining exact product tags."""
    from .languages import resolve
    from .common import WorkflowError
    actual = {tag for tag in actual if isinstance(tag, str)}
    if english_only:
        require(all(_english_tag(tag) for tag in actual), 'All video upload tags must be English')
    canonical = resolve(locale, root)['target_language']
    languages = set()
    for tag in actual:
        try:
            languages.add(resolve(tag, root)['target_language'])
        except WorkflowError:
            pass
    products = set(expected) - {locale}
    require(canonical in languages and products.issubset(actual),
            'Material read-back is missing language or product tags')


def _english_tag(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .&+'()/_-]*", value))


def _product_tag(value):
    value = value.strip() if isinstance(value, str) else ''
    return value if _english_tag(value) and len(value) <= 80 and len(value.split()) <= 2 else ''


def upload_metadata(record, spec, defaults, publication, attribution, source_name, locale):
    policy = publication['policy'].get('upload_metadata')
    product = publication['product_tag']
    if not policy:
        return {'display_name': f'{source_name}-{locale}',
                'tags': list(dict.fromkeys([locale, product] +
                         (['二创'] if attribution.get('creation_type') == 'derivative' else [])))}
    require(policy.get('version') in (1, 2, 3) and policy.get('authority') == 'user' and
            policy.get('authorization_ref'), 'Unsupported video upload metadata policy')
    metadata = spec.get('material_metadata') or {}
    category = _optional_name_part(metadata.get('category'), r'[^\r\n\t]{1,80}')
    pid = _optional_name_part(metadata.get('pid'), r'[A-Za-z0-9]+')
    dids = attribution.get('designer_dids') or ''
    designer_ids = attribution.get('designer_ids') or []
    if designer_ids and policy['version'] < 3:
        mapping = metadata.get('designer_did_map') or {}
        if (isinstance(mapping, dict) and set(mapping) == set(designer_ids)
                and all(isinstance(value, str) and re.fullmatch(r'D[0-9][A-Za-z0-9]*', value)
                        for value in mapping.values())
                and len(set(mapping.values())) == len(mapping)):
            dids = '+'.join(dict.fromkeys(mapping[identifier] for identifier in designer_ids))
    if policy.get('missing_content') == 'omit_unresolved_name_fields_and_tags':
        product = _product_tag(product)
    tags = [locale, product, record.get('code')]
    if attribution.get('creation_type') == 'derivative':
        tags.append(defaults['designer_selection']['tag'])
    identity_evidence = {}
    if policy['version'] == 3:
        pid, dids, identity_tags, identity_evidence = _verified_identity_tags(
            record.get('snapshot', {}).get('row', {}), metadata, designer_ids, dids, pid)
        tags.extend(identity_tags)
    elif policy['version'] == 2:
        requesters = record.get('snapshot', {}).get('row', {}).get('requesterIds') or []
        pid_map = metadata.get('requester_pid_map') or {}
        if isinstance(pid_map, dict) and pid_map:
            tags.extend(_optional_name_part(pid_map.get(identifier), r'[A-Za-z0-9]+')
                        for identifier in requesters)
        elif len(requesters) <= 1:
            tags.append(pid)
        if designer_ids:
            did_map = metadata.get('designer_did_map') or {}
            if isinstance(did_map, dict):
                tags.extend(_optional_name_part(did_map.get(identifier), r'D[0-9][A-Za-z0-9]*')
                            for identifier in designer_ids)
        else:
            tags.extend(dids.split('+'))
    tags = [tag.strip() for tag in tags if isinstance(tag, str) and tag.strip()]
    require(all(_english_tag(tag) for tag in tags), 'All video upload tags must be English')
    fields = {'language': locale, 'category': category.strip(), 'pid': pid,
              'did': dids, 'requirement_code': source_name}
    name_parts = [fields[field] for field in policy['name_fields'] if fields[field]]
    if 'title_marker' in metadata:
        marker = metadata['title_marker']
        quote = marker.get('source_quote') if isinstance(marker, dict) else None
        description = record.get('snapshot', {}).get('brief', {}).get('description') or ''
        require(isinstance(quote, str) and quote in description
                and re.fullmatch(r'在视频标题上标注文字\s*[“”「"]私[“”」"]', quote)
                and marker.get('content_version') == record.get('content_version')
                and bool(record.get('content_version')),
                'Title marker needs the explicit requirement quote and its current content version')
        name_parts.append('私')
    return {'display_name': policy['separator'].join(name_parts),
            'tags': list(dict.fromkeys(tags)), 'metadata_policy_version': policy['version'],
            **({'identity_tag_evidence': identity_evidence} if identity_evidence else {}),
            **({'metadata_evidence_ref': metadata['evidence_ref']}
               if isinstance(metadata.get('evidence_ref'), str) and metadata['evidence_ref'].strip()
               else {})}


def _optional_name_part(value, pattern):
    """Return a verified title component, or an empty component when lookup had no result."""
    if not isinstance(value, str):
        return ''
    value = value.strip()
    return value if re.fullmatch(pattern, value) else ''


def _verified_identity_tags(row, metadata, designer_ids, dids, pid):
    requesters = row.get('requesterIds') or []
    pid_tags, did_tags, evidence = [], [], {}
    if requesters:
        team = metadata.get('requester_pid_receipt')
        require(isinstance(team, dict) and
                ((team.get('team') == row.get('deptName') and isinstance(team.get('members'), list))
                 or (_identity_lookup_failed(team) and team.get('team') in (None, row.get('deptName')))),
                'Supply the actual studio_get_team_info requester_pid_receipt for the requirement group before return')
        missing = set(requesters)
        if not _identity_lookup_failed(team):
            for member in team['members']:
                if (not isinstance(member, dict) or member.get('user_id') not in requesters
                        or not isinstance(member.get('pid'), list)):
                    continue
                values = [_optional_name_part(value, r'[A-Za-z0-9]+') for value in member['pid']]
                pid_tags.extend(value for value in values if value)
                if any(values):
                    missing.discard(member['user_id'])
        pid = '+'.join(dict.fromkeys(pid_tags)) if not missing else ''
        evidence['pid'] = {'receipt_sha256': object_hash(team), 'unresolved_user_ids': sorted(missing)}
    elif pid:
        pid_tags.append(pid)
    if designer_ids:
        receipts = metadata.get('designer_did_receipts') or {}
        require(isinstance(receipts, dict), 'designer_did_receipts must be keyed by designer user ID')
        evidence['did'] = {'receipt_sha256_by_user': {}, 'unresolved_user_ids': []}
        for identifier in designer_ids:
            receipt = receipts.get(identifier)
            require(isinstance(receipt, dict) and (isinstance(receipt.get('items'), list)
                    or _identity_lookup_failed(receipt)),
                    'Supply the actual designer_did_query receipt for each selected designer before return')
            evidence['did']['receipt_sha256_by_user'][identifier] = object_hash(receipt)
            values = [] if _identity_lookup_failed(receipt) else [
                _optional_name_part(item.get('did'), r'D[0-9][A-Za-z0-9]*')
                for item in receipt['items'] if isinstance(item, dict) and item.get('designerId') == identifier]
            did_tags.extend(value for value in values if value)
            if not any(values):
                evidence['did']['unresolved_user_ids'].append(identifier)
        dids = '+'.join(dict.fromkeys(did_tags)) if not evidence['did']['unresolved_user_ids'] else ''
    elif dids:
        did_tags.extend(dids.split('+'))
    return pid, dids, pid_tags + did_tags, evidence


def _identity_lookup_failed(receipt):
    return bool((receipt.get('isError') is True or receipt.get('success') is False) and
                (receipt.get('error') or receipt.get('code') or receipt.get('message')))


def resolve_assignees(record, receipt, defaults):
    """Resolve current assignees from actual Fireplay members, without asking for IDs."""
    policy = defaults.get('designer_selection', {})
    require(policy.get('automatic_verified_user_ids') is True and policy.get('authority') == 'user'
            and policy.get('authorization_ref') and policy.get('source_quote'), 'Missing automatic designer resolution authority')
    directory = receipt.get('member_directory', {})
    try:
        observed = datetime.fromisoformat(directory['query_meta']['observed_at'].replace('Z', '+00:00'))
        age = (datetime.now(timezone.utc) - observed).total_seconds()
    except (KeyError, TypeError, ValueError):
        require(False, 'Read the current Fireplay member directory before resolving designers')
    require(-60 <= age <= 600, 'Refresh the current Fireplay member directory')
    assignees = record['snapshot']['row'].get('assigneeIds', [])
    members = directory.get('members', [])
    resolved = []
    for identifier in assignees:
        matches = [m for m in members if m.get('feishuUserId') == identifier]
        require(len(matches) == 1 and matches[0].get('username'),
                'Query Fireplay for each unresolved assignee; a partial/empty directory does not mean no designer. Do not ask the user for an ID')
        resolved.append(matches[0])
    designers = [m for m in resolved if m['username'].strip() not in policy.get('excluded_names', [])]
    value = {'authorization_ref': policy['authorization_ref'], 'source_quote': policy['source_quote'],
             'identity_evidence': {'member_receipt_sha256': object_hash(receipt),
                                   'observed_at': directory['query_meta']['observed_at'],
                                   'assignees': [{'id': m['feishuUserId'], 'name': m['username']} for m in resolved]}}
    if designers:
        value.update(designer_ids=[m['feishuUserId'] for m in designers],
                     designer_names=[m['username'] for m in designers], identity_route='verified_user_id',
                     identity_authorization_ref=policy['authorization_ref'], creation_type='derivative')
    else:
        value.update(unassigned=True, creation_type='unspecified')
    return value


def attribution_instruction():
    return ('设计师由Agent读取当前需求执行人及Fireplay真实成员目录自行确定，排除罗晨钧、邹彬，其余全部填为设计师并标二创。'
            '用requirement_field_options_query(include_members=true,member_ids=真实assigneeIds)查询并完整翻页；'
            '空目录或部分目录不表示没有设计师，继续按真实组/当前执行人查询或查看Fireplay原生页面，不要求用户提供DID/用户ID。'
            '回传spec可附designer_receipt实际成员响应，项目按feishuUserId/username核对后采用用户已授权的真实ID归属路径；'
            '首次准备回传先检查fireplay-status的return_context，复用本需求已核验的PID/DID回执；'
            '仅对缺项调用studio_get_team_info及designer_did_query，不按语种、原片或补交重复查询。'
            '将实际响应存入material_metadata.requester_pid_receipt及按设计师用户ID索引的designer_did_receipts，按真实用户ID提取并逐个打tag。'
            '标题DID、品类、PID、DID或英文产品tag无法核验时省略对应字段，继续回传；已核验的实际设计师归属仍写入。'
            '若已有真实DID映射也可使用命名归属。同一原片同批已入库且归属相同的素材，默认fireplay-dispatch合并归属写入并逐项读回。'
            '归属写入遵守实际接口的预览/执行及权限合同，读回designerIds和二创状态，不能把预览算成功。')


def publication(record, spec, defaults, sharing):
    policy = defaults.get('publication', {})
    require(policy.get('authority') == 'user' and policy.get('authorization_ref') and
            policy.get('share_to_requirement_group') is True,
            'Missing the user-approved Fireplay publication policy')
    options = sharing.get('departments', [])
    row = record['snapshot']['row']
    # Only use an ID actually returned by the sharing tool, never construct one.
    source_id = row['deptId']
    candidates = [d for d in options if d.get('deptName') == row.get('deptName') and
                  d.get('deptId') in (source_id, source_id[3:] if source_id.startswith('od-') else source_id)]
    require(len(candidates) == 1, 'Read current material_sharing_departments and resolve the exact requirement group')
    product = spec.get('product_tag')
    optional_product = (policy.get('upload_metadata', {}).get('missing_content') ==
                        'omit_unresolved_name_fields_and_tags')
    if product is None:
        for field in ('title', 'description'):
            text = record['snapshot']['brief'].get(field) or ''
            if '翻译' in text:
                product = _product_tag(text.split('翻译', 1)[0])
                if product:
                    break
    if product is None:
        product = ''
    if optional_product:
        product = _product_tag(product)
    else:
        require(isinstance(product, str) and
                (not product.strip() or
                 (1 <= len(product.strip().split()) <= 2 and
                  len(product.strip()) <= 80 and not re.search(r'https?://|[\n\r]', product))),
                'Product tag must be one- or two-word English tag when available')
    return {'policy': policy, 'shared_dept_id': candidates[0]['deptId'], 'dept_name': candidates[0]['deptName'],
            'product_tag': product.strip(), 'sharing_receipt_sha256': object_hash(sharing),
            'instruction': defaults.get('submission_instruction', '')}


def publication_identity(value):
    policy = {key: setting for key, setting in value.get('policy', {}).items() if key != 'youtube_auto_upload'}
    return {**{key: setting for key, setting in value.items()
               if key not in {'policy', 'instruction', 'youtube_status', 'library_only_note'}},
            'policy': policy}


def attribution(record, spec, defaults):
    """Validate an explicit attribution route and return its import-name suffix."""
    value = (resolve_assignees(record, spec['designer_receipt'], defaults) if 'designer_receipt' in spec else
             spec.get('attribution') or record.get('decision', {}).get('attribution'))
    if not value:
        require(not defaults.get('designer_selection', {}).get('automatic_verified_user_ids'),
                'Read Fireplay members and supply designer_receipt; do not ask the user for an ID or silently use legacy unassigned attribution')
        value = defaults.get('attribution', {})
    require(value.get('authorization_ref') and value.get('source_quote'),
            'Specify the human-confirmed designer DID(s), or explicitly choose unassigned attribution')
    dids = value.get('designer_dids')
    designer_ids = value.get('designer_ids')
    if designer_ids:
        require(not dids and isinstance(designer_ids, list) and
                all(isinstance(v, str) and v.strip() for v in designer_ids) and
                len(set(designer_ids)) == len(designer_ids), 'Invalid verified designer user IDs')
        require(value.get('identity_route') == 'verified_user_id' and
                value.get('identity_authorization_ref'),
                'Direct designer user IDs need explicit user authorization')
        require(set(designer_ids).issubset(set(record['snapshot']['row'].get('assigneeIds', []))),
                'Verified designer user IDs must be current requirement assignees')
    if dids:
        require(isinstance(dids, str) and re.fullmatch(r'D\d+(?:\+D\d+)*', dids), 'Invalid designer DID naming suffix')
        suffix = '_' + dids
    else:
        require(designer_ids or value.get('unassigned') is True,
                'Missing verified designer DID; resolve requirement assignees under the user attribution policy or record no designer')
        suffix = ''
    creation = value.get('creation_type', 'unspecified')
    require(creation in ('unspecified', 'original', 'derivative'), 'Invalid creation attribution')
    require(creation == 'unspecified' or dids or designer_ids, 'Creation attribution needs confirmed designer DID(s) or verified user IDs')
    if dids:
        suffix += {'unspecified': '', 'original': '_$', 'derivative': '_#'}[creation]
    return value, suffix


def verify_attribution(material, attribution, designer_message, creation_message):
    """Check the same direct-ID contract at attribution and final verification."""
    ids = attribution.get('designer_ids')
    if ids:
        require(set(ids).issubset(set(material.get('designerIds', []))), designer_message)
        creation = attribution.get('creation_type', 'unspecified')
        require(creation == 'unspecified' or material.get('creationType') == creation, creation_message)


def identity(attribution):
    """Compare the frozen business identity, leaving original authority untouched."""
    return (attribution.get('designer_dids') or '',
            tuple(sorted(attribution.get('designer_ids') or [])),
            attribution.get('creation_type', 'unspecified'),
            bool(attribution.get('unassigned')))
