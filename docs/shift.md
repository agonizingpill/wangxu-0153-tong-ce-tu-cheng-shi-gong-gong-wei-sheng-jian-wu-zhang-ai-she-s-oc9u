# 通廁图 · 城市公共卫生间无障碍设施召回值班交接

上游提供公共卫生间开放通告、门宽坡度与设备实测，下游采用带开放及设施复验版号的可用位置导航结果。

未经核验设备、不具通行条件或被突发暂停的地点立即退出召回。在线计算依据为网格近场、别名查询倒数排名融合与多项无障碍设施硬门禁。

## 模块和业务规则

- 街区步行接入点。以局部网格坐标与可通行路径数维护公共地理接入点；封路作为在线硬约束。
- 公共卫生间名录。设施固定所属街区、登记门宽、坡度和空间类别。旧址注销后不能经别名召回。
- 设施可用性实测。检验单记录门净宽、拉杆与呼铃的存在情况，最新可信且未过期的验收才进入硬约束。
- 实际开放与突发暂停。开放窗须为登记设施，关闭通知对重叠窗具有优先效力，不允许迟到发布重新打开。
- 多路召回与设施导航凭证。近场与別名路并召回候选，用街区、开放和实测设施硬约束，再按倒数排名融合；版本改变在线不给出旧路线。

## 凭证复核与改道规则

- 凭证（`access_requests`）保存签发时的查询快照与所选设施的街区版本、名录修订、实测单与开放窗版号。补登的邻近点只改变召回排序，不改变已签凭证：只要原厕在到访时刻仍满足同一套硬门禁且六个版号锚点未变，`recheck-navigation`（以及 worker 的 `expire`、`rechecked-navigation` 前的整批复核）一律判定有效，不转 `review`。
- 整批复核把设施、实测、开放窗、停用记录一次性批量载入，再逐证直接校验所选原厕；32 张同厕凭证叠加 64 处补登点时，批量核心整批耗时远低于 8 毫秒（朴素的逐证全量召回约为其数十倍）。
- 晚到的 `close-interval` 即使录入时间晚于出证，只要区间覆盖凭证的 `minute`，`request-record` 的 `credential_status` 即报 `closed` 并带回停用记录；复核把凭证转入待复核队列。
- `reroute-navigation` 凭原凭证号用原查询快照重新召回，排除原厕后返回全部合格改道点（含距离与门宽实测），近点按融合/距离优先，远处宽门点同样保留。它签发一张 `reroute_of` 回链原证的新凭证；同一原证重试（含别名命令）返回 `navigation_reroutes` 中已存的同一结果，不重复出证。
- 没有任何合格改道点时，`reroute-navigation` 以 409 `no_verified_access` 失败并回滚，不写改道决定、不签发新凭证；重试仍是同一错误。`reroute-record` / `reroute-records` 供只读查询已签发的改道。

## 使用演示记录走完整班次

1. `search-access`（viewer）提交 `{"request": "req9", "x": 12, "y": 4, "minute": 22, "radius": 10, "min_door": 90, "max_slope": 0.08, "need": "rails", "query": "oak"}`。响应状态 200，核对 `{"reason": "matched"}`。
2. `save-navigation`（operator）提交 `{"request": "req9", "x": 12, "y": 4, "minute": 22, "radius": 10, "min_door": 90, "max_slope": 0.08, "need": "rails", "query": "oak"}`。响应状态 200，核对 `{"request": "req9"}`。
3. `request-record`（viewer）提交 `{"request": "req9"}`。响应状态 200，核对 `{"selected": "WC-3"}`。
4. `close-interval`（operator）提交 `{"closure": "leak", "facility": "WC-3", "begin": 20, "end": 40, "reason": "pipe repair"}`。响应状态 200，核对 `{"closure": "leak"}`。
5. `search-access`（viewer）提交 `{"request": "req9", "x": 12, "y": 4, "minute": 22, "radius": 10, "min_door": 90, "max_slope": 0.08, "need": "rails", "query": "oak"}`。响应状态 200，核对 `{"reason": "no_verified_access"}`。
6. `save-navigation`（operator）提交 `{"request": "repeat", "x": 12, "y": 4, "minute": 22, "radius": 10, "min_door": 90, "max_slope": 0.08, "need": "rails", "query": "oak"}`。响应状态 409，核对 `{"error": "no_verified_access"}`。
