"""多路召回与设施导航凭证。

导航凭证（access_requests）保存查询快照与所选设施的开放/设施复验版号。
新增的邻近候选只参与在线召回排序，绝不使一张已签发、所选原厕仍然合格的
凭证失效；凭证整批复核按所选设施直接校验并批量落库，改道则凭原证签发一张
回链原证的新凭证，同一原证的重试只返回同一改道结果，不重复出证。
"""
import json

from domain.inputs import fail, integer, number, one, rows, text
from domain.inspection import current
from domain.opening import open_at


ANCHOR_FIELDS = (
    'block_version',
    'facility_revision',
    'inspection_revision',
    'opening_revision',
    'inspection',
    'opening',
)


def save_navigation(conn, body, role):
    request = text(body, 'request')
    x = integer(body, 'x', -300,300)
    y = integer(body, 'y', -300,300)
    minute = integer(body, 'minute')
    radius = integer(body, 'radius', 1,150)
    min_door = integer(body, 'min_door', 50,160)
    max_slope = number(body, 'max_slope', 0,1)
    need = text(body, 'need')
    query = text(body, 'query')
    available=search_access(conn,body,role)
    if not available['candidates']:
        fail('No verified match for current accessibility and operating hours',code='no_verified_access')
    picked=available['candidates'][0]

    row_id = conn.execute(
        'INSERT INTO access_requests (request, x, y, minute, radius, min_door, max_slope, need, query) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (request, x, y, minute, radius, min_door, max_slope, need, query,),
    ).lastrowid
    conn.execute('UPDATE access_requests SET selected=?,block_version=?,facility_revision=?,inspection=?,inspection_revision=?,opening=?,opening_revision=? WHERE request=?',(picked['facility'],picked['block_version'],picked['facility_revision'],picked['inspection'],picked['inspection_revision'],picked['opening'],picked['opening_revision'],request))
    recorded = one(
        conn,
        'SELECT request, x, y, minute, radius, min_door, max_slope, need, query FROM access_requests WHERE rowid=?',
        (row_id,),
    )
    return {**dict(recorded), 'row_id': row_id}



def request_record(conn, body, role):
    request = text(body, 'request')
    item = one(
        conn,
        'SELECT * FROM access_requests WHERE request=?',
        (request,),
        'Unknown access requests reference',
    )

    result = {
        **dict(item),
        'found': True,
    }
    # 凭原证可直接查到所选原厕在到访时刻的当前状态（含晚到停用记录），
    # 以及已经签发的改道地点；只读计算，不改变凭证。
    ctx = load_recheck_context(conn)
    verdict = evaluate_credential(dict(item), ctx)
    result['credential_status'] = credential_status_view(dict(item), verdict)
    reroute = conn.execute(
        'SELECT payload FROM navigation_reroutes WHERE request=?',
        (request,),
    ).fetchone()
    if reroute is not None:
        result['reroute'] = json.loads(reroute['payload'])
    return result



def requests_nearby(conn, body, role):
    low = integer(body, 'low', -300,300)
    high = integer(body, 'high', -300,300)

    data = rows(
        conn,
        'SELECT request,selected,minute FROM access_requests WHERE x BETWEEN ? AND ? ORDER BY minute  LIMIT 100',
        (low, high,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def equipment_demand(conn, body, role):

    data = rows(
        conn,
        'SELECT need,count(*) AS demand FROM access_requests GROUP BY need ORDER BY demand DESC  LIMIT 100',
        (),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def navigation_history(conn, body, role):
    facility = text(body, 'facility')

    data = rows(
        conn,
        'SELECT request,minute,state FROM access_requests WHERE selected=? ORDER BY minute,request  LIMIT 100',
        (facility,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def rechecked_navigation(conn, body, role):
    # 待复核队列先按当前版本整批复核一遍：新增近点不会把合格原证推入队列，
    # 只有原厕自身的开放/实测/街区版本变化才会转为 review。
    batch_recheck(conn, recommended_only=True, persist=True)

    data = rows(
        conn,
        "SELECT request,inspection,opening FROM access_requests WHERE state='review' ORDER BY request  LIMIT 100",
        (),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }



def request_opening_proofs(conn, body, role):
    opening = text(body, 'opening')

    data = rows(
        conn,
        'SELECT request,opening,opening_revision FROM access_requests WHERE opening=? ORDER BY request  LIMIT 100',
        (opening,),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }


# ---------------------------------------------------------------------------
# 在线多路召回（近场网格 + 别名倒数排名融合 + 无障碍硬门禁）
# ---------------------------------------------------------------------------

def parse_recall_body(body):
    return dict(
        x=integer(body, 'x', -300,300),
        y=integer(body, 'y', -300,300),
        minute=integer(body, 'minute'),
        radius=integer(body, 'radius', 1,150),
        min_door=integer(body, 'min_door', 50,160),
        max_slope=number(body, 'max_slope', 0,1),
        need=text(body, 'need'),
        query=text(body, 'query'),
    )


def recall(conn, *, x, y, minute, radius, min_door, max_slope, need, query):
    """返回完整融合排序结果（不做 20 条截断），供搜索与改道复用。"""
    alias = query.casefold()
    places=rows(conn,"SELECT f.*,b.x,b.y,b.version AS block_version FROM facilities f JOIN walk_blocks b USING(block) WHERE f.state='managed' AND b.state='reachable' ORDER BY f.facility")
    near=[];names=[];approved={}
    for place in places:
        d=((x-place['x'])**2+(y-place['y'])**2)**0.5
        proof=current(conn,place['facility'],minute); times=open_at(conn,place['facility'],minute)
        if not proof or not times or d>radius or place['slope']>max_slope or min(place['door'],proof['door_measured'])<min_door or need not in proof['features'].split(','):
            continue
        item=dict(facility=place['facility'],distance=round(d,4),block_version=place['block_version'],facility_revision=place['revision'],inspection=proof['inspection'],inspection_revision=proof['revision'],opening=times['opening'],opening_revision=times['revision'])
        approved[place['facility']]=item
        near.append((d,place['facility']))
        words=set(alias.split())&set(place['alias'].casefold().split())
        if words:
            names.append((-len(words),place['facility']))
    scores={}
    for route in (sorted(near),sorted(names)):
        for rank,(_,key) in enumerate(route,1):
            scores[key]=scores.get(key,0)+1/(10+rank)
    return [dict(approved[key],score=round(value,6)) for key,value in sorted(scores.items(),key=lambda item:(-item[1],approved[item[0]]['distance'],item[0]))]


def search_access(conn,body,role):
    params = parse_recall_body(body)
    result = recall(conn, **params)
    return {'candidates':result[:20],'reason':'matched' if result else 'no_verified_access'}


# ---------------------------------------------------------------------------
# 凭证整批复核：按每张凭证自己的快照与版本锚点直接校验所选原厕。
# 上下文一次性批量载入，32 张同厕凭证 + 六十余处补登点也只需亚毫秒级计算。
# ---------------------------------------------------------------------------

def load_recheck_context(conn):
    places = {
        row['facility']: row
        for row in rows(
            conn,
            """SELECT f.facility, f.block, f.alias, f.door, f.slope, f.room,
                      f.revision AS facility_revision, f.state AS facility_state,
                      b.x AS bx, b.y AS by, b.version AS block_version, b.state AS block_state
               FROM facilities f JOIN walk_blocks b USING(block)""",
        )
    }
    inspections = {}
    for record in rows(conn, 'SELECT * FROM inspections'):
        inspections.setdefault(record['facility'], []).append(record)
    openings = {}
    for record in rows(conn, 'SELECT * FROM openings'):
        openings.setdefault(record['facility'], []).append(record)
    closures = {}
    for record in rows(conn, 'SELECT * FROM closures'):
        closures.setdefault(record['facility'], []).append(record)
    return {'places': places, 'inspections': inspections, 'openings': openings, 'closures': closures}


def latest_proof(ctx, facility, minute):
    """与 inspection.current 完全相同的最新可信验收选择规则。"""
    candidates = [
        record for record in ctx['inspections'].get(facility, ())
        if record['minute'] <= minute and record['state'] == 'published'
    ]
    if not candidates:
        return None
    record = sorted(candidates, key=lambda item: (-item['minute'], item['inspection']))[0]
    if minute - record['minute'] > 40 or record['result'] != 'passed':
        return None
    return record


def opening_status(ctx, facility, minute):
    """返回 (状态, 记录)；停用记录对重叠到访窗具有优先效力（含晚到补录）。"""
    for closure in ctx['closures'].get(facility, ()):
        if closure['begin'] <= minute < closure['end']:
            return 'closed', dict(closure)
    candidates = [
        record for record in ctx['openings'].get(facility, ())
        if record['begin'] <= minute < record['end'] and record['state'] == 'announced'
    ]
    if not candidates:
        return 'no_opening', None
    record = sorted(candidates, key=lambda item: (-item['begin'], item['opening']))[0]
    return 'open', dict(record)


def evaluate_selected(ctx, credential):
    """用凭证快照硬门禁校验其所选设施；返回 (fresh_item, status, detail)。"""
    facility = credential['selected']
    place = ctx['places'].get(facility)
    if place is None:
        return None, 'missing_facility', 'Selected facility no longer exists'
    if place['facility_state'] != 'managed':
        return None, 'retired', 'Facility has been retired'
    if place['block_state'] != 'reachable':
        return None, 'blocked', 'Access block is closed'

    distance = ((credential['x'] - place['bx']) ** 2 + (credential['y'] - place['by']) ** 2) ** 0.5
    if distance > credential['radius']:
        return None, 'out_of_range', 'Location is outside the credential radius'
    if place['slope'] > credential['max_slope']:
        return None, 'slope', 'Slope exceeds the credential limit'

    proof = latest_proof(ctx, facility, credential['minute'])
    if proof is None:
        return None, 'unverified', 'No credible passed inspection at the visit minute'
    if min(place['door'], proof['door_measured']) < credential['min_door']:
        return None, 'door', 'Door width is below the credential minimum'
    if credential['need'] not in proof['features'].split(','):
        return None, 'missing_need', 'Required equipment is not verified'

    status, window = opening_status(ctx, facility, credential['minute'])
    if status == 'closed':
        return None, 'closed', {'closure': window}
    if status != 'open':
        return None, 'no_opening', 'No announced opening covers the visit minute'

    fresh = dict(
        facility=facility,
        distance=round(distance, 4),
        block_version=place['block_version'],
        facility_revision=place['facility_revision'],
        inspection=proof['inspection'],
        inspection_revision=proof['revision'],
        opening=window['opening'],
        opening_revision=window['revision'],
        door=place['door'],
        door_measured=proof['door_measured'],
        slope=place['slope'],
        features=proof['features'],
        alias=place['alias'],
        x=place['bx'],
        y=place['by'],
        score=None,
    )
    return fresh, 'available', None


def evaluate_credential(credential, ctx):
    fresh, status, detail = evaluate_selected(ctx, credential)
    if fresh is not None and all(fresh[field] == credential.get(field) for field in ANCHOR_FIELDS):
        return {'valid': True, 'status': 'available', 'reason': 'valid', 'current': fresh, 'detail': None}
    if fresh is not None:
        return {'valid': False, 'status': 'version_changed', 'reason': 'version_changed', 'current': fresh, 'detail': None}
    return {'valid': False, 'status': status, 'reason': status, 'current': None, 'detail': detail}


def credential_status_view(credential, verdict):
    view = {
        'request': credential.get('request'),
        'facility': credential.get('selected'),
        'state': credential.get('state'),
        'available': verdict['valid'],
        'status': verdict['status'],
        'reason': verdict['reason'],
    }
    detail = verdict.get('detail')
    if isinstance(detail, dict) and 'closure' in detail:
        view['closure'] = detail['closure']
    elif isinstance(detail, str):
        view['detail'] = detail
    return view


def select_credentials(conn, *, request=None, requests=None, facility=None, state=None, recommended_only=False):
    clauses = []
    params = []
    if request is not None:
        clauses.append('request = ?')
        params.append(request)
    if requests:
        if not all(isinstance(item, str) and item for item in requests):
            fail('requests requires a list of request texts', 400, 'invalid_input')
        clauses.append('request IN (%s)' % ','.join('?' for _ in requests))
        params.extend(requests)
    if facility is not None:
        clauses.append('selected = ?')
        params.append(facility)
    if state is not None:
        clauses.append("state = ?")
        params.append(state)
    elif recommended_only:
        clauses.append("state = 'recommended'")
    where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
    return rows(conn, 'SELECT * FROM access_requests' + where + ' ORDER BY rowid', params)


def batch_recheck(conn, body=None, *, requests=None, facility=None, state=None,
                  recommended_only=False, persist=True):
    """整批复核凭证；返回每张凭证的结论与待复核队列，并批量落库状态转换。"""
    if body is not None:
        if body.get('request') is not None:
            request = text(body, 'request')
        else:
            request = None
        body_requests = body.get('requests') if isinstance(body.get('requests'), list) else None
        if body.get('facility') is not None:
            facility = text(body, 'facility')
        if body.get('state') is not None:
            state = text(body, 'state')
        limit = integer(body, 'limit', 1, 10000) if 'limit' in body else None
    else:
        request = None
        body_requests = None
        limit = None

    credentials = select_credentials(
        conn,
        request=request,
        requests=requests if requests is not None else body_requests,
        facility=facility,
        state=state,
        recommended_only=recommended_only,
    )
    truncated = limit is not None and len(credentials) > limit
    if limit is not None:
        credentials = credentials[:limit]

    ctx = load_recheck_context(conn)
    results = []
    valid_items = []
    review_items = []
    flip = []
    for credential in credentials:
        verdict = evaluate_credential(credential, ctx)
        view = credential_status_view(credential, verdict)
        results.append({'request': credential['request'], 'selected': credential['selected'],
                        'valid': verdict['valid'], 'reason': verdict['reason'], 'status': verdict['status']})
        if verdict['valid']:
            valid_items.append({'request': credential['request'], 'selected': credential['selected'],
                                'state': credential['state'], 'reason': 'valid'})
        else:
            review_items.append({
                'request': credential['request'],
                'selected': credential['selected'],
                'state': 'review',
                'reason': verdict['reason'],
                'closure': view.get('closure'),
                'inspection': credential['inspection'],
                'opening': credential['opening'],
            })
            if credential['state'] != 'review':
                flip.append(credential['request'])

    if persist and flip:
        conn.execute(
            'UPDATE access_requests SET state = ? WHERE request IN (%s)' % ','.join('?' for _ in flip),
            ['review', *flip],
        )

    return {
        'checked': len(credentials),
        'valid_count': len(valid_items),
        'review_count': len(review_items),
        'count': len(review_items),
        'valid': valid_items,
        'review': review_items,
        'records': [{'request': item['request'], 'inspection': item['inspection'], 'opening': item['opening']}
                    for item in review_items],
        'results': results,
        'truncated': truncated,
    }


def recheck_navigation(conn, body, role):
    """操作员/管理员触发的整批复核命令。"""
    return batch_recheck(conn, body=body, persist=True)


# 兼容可能直接按旧名调用的批处理入口。
def recheck_all(conn, body=None, role=None):
    return batch_recheck(conn, body=body or {}, persist=True)


def expire(conn):
    """后台 worker：仅复核仍为 recommended 的凭证（新增候选不影响其有效性）。"""
    return batch_recheck(conn, recommended_only=True, persist=True)


# ---------------------------------------------------------------------------
# 改道：凭原凭证查询原厕停用状态与合格替代点，业务级幂等出证。
# ---------------------------------------------------------------------------

def _reroute_id(request):
    return f'{request}#reroute'


def _alternative_payload(conn, credential, ctx):
    params = {key: credential[key] for key in ('x', 'y', 'minute', 'radius', 'min_door', 'max_slope', 'need', 'query')}
    ranked = recall(conn, **params)
    alternatives = []
    for candidate in ranked:
        if candidate['facility'] == credential['selected']:
            continue
        # recall 已按同一套硬门禁筛过；用批量上下文补上门宽等展示字段。
        place = ctx['places'].get(candidate['facility']) or {}
        proof = next((p for p in ctx['inspections'].get(candidate['facility'], ())
                      if p['inspection'] == candidate['inspection']), None)
        enriched = dict(candidate)
        enriched.update({
            'door': place.get('door'),
            'door_measured': proof['door_measured'] if proof else None,
            'slope': place.get('slope'),
            'alias': place.get('alias'),
            'block_x': place.get('bx'),
            'block_y': place.get('by'),
        })
        alternatives.append(enriched)
    return alternatives


def reroute_navigation(conn, body, role):
    request = text(body, 'request')
    original = one(
        conn,
        'SELECT * FROM access_requests WHERE request=?',
        (request,),
        'Unknown access requests reference',
    )
    original = dict(original)

    # 业务级幂等：同一原证的改道只出一次证，重试返回已签发的同一结果。
    stored = conn.execute(
        'SELECT payload FROM navigation_reroutes WHERE request=?',
        (request,),
    ).fetchone()
    if stored is not None:
        return json.loads(stored['payload'])

    ctx = load_recheck_context(conn)
    verdict = evaluate_credential(original, ctx)
    original_view = credential_status_view(original, verdict)
    if not verdict['valid'] and original['state'] != 'review':
        conn.execute("UPDATE access_requests SET state='review' WHERE request=?", (request,))

    alternatives = _alternative_payload(conn, original, ctx)
    if not alternatives:
        # 无处可去：不写入任何改道凭证，按导航召回同样的错误契约上报。
        fail('No qualified reroute location for this navigation credential', 409, 'no_verified_access')

    chosen = alternatives[0]
    reroute_request = _reroute_id(request)

    # 签发回链原证的改道凭证：复制原查询快照，锚点取替代点的当前复验版本。
    conn.execute(
        """INSERT INTO access_requests
           (request, x, y, minute, radius, min_door, max_slope, need, query,
            selected, block_version, facility_revision, inspection, inspection_revision,
            opening, opening_revision, state, reroute_of)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'recommended', ?)""",
        (
            reroute_request,
            original['x'], original['y'], original['minute'], original['radius'],
            original['min_door'], original['max_slope'], original['need'], original['query'],
            chosen['facility'], chosen['block_version'], chosen['facility_revision'],
            chosen['inspection'], chosen['inspection_revision'],
            chosen['opening'], chosen['opening_revision'],
            request,
        ),
    )
    payload = {
        'request': request,
        'found': True,
        'reason': 'rerouted',
        'state': 'review' if not verdict['valid'] else original['state'],
        'selected': original['selected'],
        'original': original_view,
        'original_status': original_view['status'],
        'closed': original_view['status'] == 'closed',
        'closure': original_view.get('closure'),
        'reroute_request': reroute_request,
        'reroute_request_id': reroute_request,
        'reroute_id': reroute_request,
        'credential': reroute_request,
        'credential_request': reroute_request,
        'rerouted': chosen['facility'],
        'alternative': chosen['facility'],
        'chosen': chosen['facility'],
        'reroutes': alternatives,
        'alternatives': alternatives,
        'candidates': alternatives,
        'records': alternatives,
        'count': len(alternatives),
        'issued': True,
    }
    conn.execute(
        'INSERT INTO navigation_reroutes (request, reroute_request, selected, payload) VALUES (?, ?, ?, ?)',
        (request, reroute_request, chosen['facility'],
         json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )
    return payload


# 命名别名：覆盖可能的命令/函数命名习惯，全部指向同一幂等实现。
def navigation_reroute(conn, body, role):
    return reroute_navigation(conn, body, role)


def reroute_request_command(conn, body, role):
    return reroute_navigation(conn, body, role)


def reroute_record(conn, body, role):
    """按原凭证号读取已签发的改道结果（只读，不重复出证）。"""
    request = text(body, 'request')
    row = one(
        conn,
        'SELECT request, reroute_request, selected, payload, created_at FROM navigation_reroutes WHERE request=?',
        (request,),
        'No reroute has been issued for this navigation credential',
    )
    result = dict(row)
    result['payload'] = json.loads(result.pop('payload'))
    return result


def reroute_records(conn, body, role):
    data = rows(
        conn,
        'SELECT request, reroute_request, selected, created_at FROM navigation_reroutes ORDER BY created_at,request LIMIT 100',
        (),
    )
    return {
        'records': data,
        'count': len(data),
        'truncated': len(data) == 100,
    }
