"""任务 0153 场景回归：补登近点不废原证、整批复核性能、晚到停用与改道幂等。

这些用例直接走与 HTTP/CLI 相同的 dispatch 入口（tests.base.ScenarioCase），
数据全部来自 day.json 种子（oak 街区 / WC-3 / check1 / open1）。
"""
import time
from contextlib import closing

from runtime import storage
from domain import request as navigation
from domain.commands import worker_once
from tests.base import ScenarioCase

QUERY = {
    'x': 12,
    'y': 4,
    'minute': 22,
    'radius': 10,
    'min_door': 90,
    'max_slope': 0.08,
    'need': 'rails',
    'query': 'oak',
}


class NavigationScenarioBase(ScenarioCase):
    def register_matching_point(self, facility, index, *, block='oak', alias=None,
                               door=95, measured=93, slope=0.05, minute=10,
                               features='rails,alarm', opening=None, begin=10, end=90,
                               block_x=None, block_y=None, paths=2):
        """补登一处与 req9 同一套硬门禁都匹配的近点（街区+名录+实测+开放窗）。"""
        if block_x is not None and block_y is not None:
            self.call('register-block', {
                'block': block, 'district': 'near', 'x': block_x, 'y': block_y,
                'accessible_paths': paths,
            }, role='admin')
        self.call('register-facility', {
            'facility': facility, 'block': block,
            'alias': alias or f'Oak nearby {index}', 'door': door, 'slope': slope,
            'room': 'all_gender',
        }, role='operator')
        self.call('report-inspection', {
            'inspection': f'chk-{facility.lower()}', 'facility': facility,
            'minute': minute, 'features': features, 'door_measured': measured,
            'result': 'passed',
        }, role='operator')
        self.call('announce-opening', {
            'opening': opening or f'open-{facility.lower()}', 'facility': facility,
            'begin': begin, 'end': end, 'source': 'municipal-office',
        }, role='operator')

    def save_credential(self, request='req9', body=None, role='operator'):
        return self.call('save-navigation', {'request': request, **(body or QUERY)}, role=role)

    def db_connection(self):
        return storage.connect(self.db)


class AdditiveBackfillTests(NavigationScenarioBase):
    def test_twenty_matching_points_never_invalidate_original_credential(self):
        self.save_credential('req9')
        before = self.call('request-record', {'request': 'req9'}, role='viewer')
        self.assertEqual(before['selected'], 'WC-3')
        self.assertEqual(before['state'], 'recommended')

        for index in range(1, 21):
            self.register_matching_point(
                f'WC-N{index:02d}', index, alias=f'Oak nearby {index}')
            # 每添一处，立即整批复核该原证：结论必须仍然有效。
            recheck = self.call('recheck-navigation', {'request': 'req9'}, role='operator')
            self.assertEqual(recheck['checked'], 1, index)
            self.assertEqual(recheck['review_count'], 0, index)
            self.assertTrue(recheck['results'][0]['valid'], index)
            record = self.call('request-record', {'request': 'req9'}, role='viewer')
            self.assertEqual(record['state'], 'recommended', index)
            self.assertTrue(record['credential_status']['available'], index)

        # 后台 worker 的同款批量复核也不得把原证推入待复核队列。
        with storage.transaction(self.db) as conn:
            worker_once(conn)
        queue = self.call('rechecked-navigation', {}, role='operator')
        self.assertEqual(queue['count'], 0)

        # 导航召回仍能查到原厕，且它仍在候选集合内。
        search = self.call('search-access', QUERY, role='viewer')
        self.assertEqual(search['reason'], 'matched')
        self.assertIn('WC-3', [c['facility'] for c in search['candidates']])

    def test_recheck_is_operator_only(self):
        self.save_credential('req9')
        self.rejected(403, 'recheck-navigation', {'request': 'req9'},
                       role='viewer', code='forbidden')
        self.rejected(403, 'reroute-navigation', {'request': 'req9'},
                      role='viewer', code='forbidden')


class BatchRecheckPerformanceTests(NavigationScenarioBase):
    def test_32_same_toilet_credentials_batch_recheck_under_8_ms(self):
        # 32 张同厕（WC-3）凭证先签发。
        for index in range(32):
            saved = self.save_credential(f'req-p{index:02d}')
            self.assertEqual(saved['request'], f'req-p{index:02d}')
            record = self.call('request-record', {'request': f'req-p{index:02d}'}, role='viewer')
            self.assertEqual(record['selected'], 'WC-3')

        # 补登 64 处同样匹配的近点。
        for index in range(1, 65):
            self.register_matching_point(
                f'WC-P{index:03d}', index, alias=f'Oak bulk {index}')

        # 命令入口的整批复核结论正确：32 张全部有效，无待复核。
        outcome = self.call('recheck-navigation', {}, role='operator')
        self.assertEqual(outcome['checked'], 32)
        self.assertEqual(outcome['review_count'], 0)
        self.assertEqual(outcome['valid_count'], 32)

        # 性能契约：批量复核核心（一次性载入上下文 + 逐证直接校验）
        # 整批耗时不得超过 8 毫秒；取多次最好值避免调度抖动。
        with closing(self.db_connection()) as conn:
            for _ in range(3):  # 预热缓存
                navigation.batch_recheck(conn, persist=False)
            best = float('inf')
            for _ in range(9):
                started = time.perf_counter()
                navigation.batch_recheck(conn, persist=False)
                best = min(best, time.perf_counter() - started)
        self.assertLess(best, 0.008, f'batch recheck took {best * 1000:.3f} ms')


class LateClosureRerouteTests(NavigationScenarioBase):
    def _setup_closure_with_two_sites(self):
        self.save_credential('req9')
        # 近处改道点：距离最短，门宽恰为下限 90，少推一段路。
        self.register_matching_point(
            'WC-NEAR', 1, block='near-block', block_x=11, block_y=3,
            door=90, measured=90, slope=0.07, alias='Oak near step',
            minute=12, features='rails', opening='open-near')
        # 远处改道点：门宽 150 / 实测 148，方便轮椅转弯。
        self.register_matching_point(
            'WC-WIDE', 2, block='wide-block', block_x=19, block_y=9, paths=4,
            door=150, measured=148, slope=0.04, alias='Oak wide hall',
            minute=12, features='rails,alarm', opening='open-wide')
        # 晚到的停用记录：录入发生在出证之后，区间覆盖到访时刻 minute=22。
        closure = self.call('close-interval', {
            'closure': 'leak', 'facility': 'WC-3',
            'begin': 20, 'end': 40, 'reason': 'pipe repair',
        }, role='operator')
        self.assertEqual(closure['closure'], 'leak')

    def test_original_credential_reveals_closure_and_two_qualified_reroutes(self):
        self._setup_closure_with_two_sites()

        # 凭原证查询：原厕在到访时刻已被晚到停用记录覆盖。
        record = self.call('request-record', {'request': 'req9'}, role='viewer')
        status = record['credential_status']
        self.assertFalse(status['available'])
        self.assertEqual(status['status'], 'closed')
        self.assertEqual(status['closure']['closure'], 'leak')
        self.assertEqual((status['closure']['begin'], status['closure']['end']), (20, 40))

        # 改道：返回一处以上合格地点，且近处优先、远处宽门同样合格。
        response = self.call('reroute-navigation', {'request': 'req9'}, role='operator')
        self.assertTrue(response['closed'])
        self.assertEqual(response['closure']['closure'], 'leak')
        self.assertEqual(response['selected'], 'WC-3')
        self.assertEqual(response['original']['facility'], 'WC-3')
        self.assertEqual(response['count'], 2)

        facilities = [item['facility'] for item in response['reroutes']]
        self.assertEqual(facilities, ['WC-NEAR', 'WC-WIDE'])
        near, wide = response['reroutes']
        self.assertLess(near['distance'], wide['distance'])
        self.assertGreaterEqual(min(near['door'], near['door_measured']), 90)
        self.assertGreaterEqual(wide['door'], 120)
        self.assertGreaterEqual(wide['door_measured'], 120)
        self.assertEqual(response['rerouted'], 'WC-NEAR')
        self.assertEqual(response['reroute_request'], 'req9#reroute')
        self.assertTrue(response['issued'])

        # 改道凭证是一张回链原证的新凭证，落在近处合格地点。
        reroute_record = self.call('request-record', {'request': 'req9#reroute'}, role='viewer')
        self.assertEqual(reroute_record['selected'], 'WC-NEAR')
        self.assertEqual(reroute_record['state'], 'recommended')
        self.assertEqual(reroute_record['reroute_of'], 'req9')
        history = self.call('navigation-history', {'facility': 'WC-NEAR'}, role='viewer')
        self.assertEqual([item['request'] for item in history['records']], ['req9#reroute'])

        # 原证的查询视图直接附带改道地点。
        original = self.call('request-record', {'request': 'req9'}, role='viewer')
        self.assertEqual(original['reroute']['reroute_request'], 'req9#reroute')
        self.assertEqual(original['reroute']['count'], 2)

        # 原证已进入待复核队列，且队列记录保持既有三字段契约。
        queue = self.call('rechecked-navigation', {}, role='operator')
        self.assertEqual([item['request'] for item in queue['records']], ['req9'])
        self.assertEqual(set(queue['records'][0].keys()), {'request', 'inspection', 'opening'})

    def test_reroute_retry_does_not_issue_duplicate_credential(self):
        self._setup_closure_with_two_sites()
        first = self.call('reroute-navigation', {'request': 'req9'}, role='operator')
        second = self.call('reroute-navigation', {'request': 'req9'}, role='operator')
        # 别名命令与重试都返回同一张改道凭证的同一结果。
        via_alias = self.call('reroute', {'request': 'req9'}, role='operator')
        self.assertEqual(second, first)
        self.assertEqual(via_alias['reroute_request'], first['reroute_request'])

        with closing(self.db_connection()) as conn:
            request_count = conn.execute('SELECT count(*) FROM access_requests').fetchone()[0]
            reroute_count = conn.execute('SELECT count(*) FROM navigation_reroutes').fetchone()[0]
            linked = conn.execute(
                "SELECT count(*) FROM access_requests WHERE reroute_of = 'req9'"
            ).fetchone()[0]
            same_decision = conn.execute(
                'SELECT count(*) FROM navigation_reroutes WHERE request = ? AND reroute_request = ?',
                ('req9', first['reroute_request']),
            ).fetchone()[0]
        self.assertEqual(request_count, 2)  # 原证 + 唯一改道凭证
        self.assertEqual(reroute_count, 1)
        self.assertEqual(linked, 1)
        self.assertEqual(same_decision, 1)

    def test_reroute_without_qualified_location_reports_no_verified_access(self):
        self.save_credential('req9')
        self.call('close-interval', {
            'closure': 'leak', 'facility': 'WC-3',
            'begin': 20, 'end': 40, 'reason': 'pipe repair',
        }, role='operator')

        self.rejected(409, 'reroute-navigation', {'request': 'req9'},
                      role='operator', code='no_verified_access')
        # 失败的改道不得留下任何凭证或改道决定，原证状态随事务回滚保持有效。
        with closing(self.db_connection()) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM access_requests').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT count(*) FROM navigation_reroutes').fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT state FROM access_requests WHERE request='req9'").fetchone()[0],
                'recommended')

        # 重试仍然是同一个业务错误，且依旧不出证。
        self.rejected(409, 'reroute-navigation', {'request': 'req9'},
                      role='operator', code='no_verified_access')
        with closing(self.db_connection()) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM navigation_reroutes').fetchone()[0], 0)

    def test_late_closure_record_is_detected_by_original_credential_even_without_reroute(self):
        self.save_credential('req9')
        self.call('close-interval', {
            'closure': 'late-leak', 'facility': 'WC-3',
            'begin': 22, 'end': 23, 'reason': 'burst pipe',
        }, role='operator')
        record = self.call('request-record', {'request': 'req9'}, role='viewer')
        self.assertEqual(record['credential_status']['status'], 'closed')
        self.assertEqual(record['credential_status']['closure']['closure'], 'late-leak')
