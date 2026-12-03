# 远程双屏课堂录制服务

主屏（讲师投影）与翻译屏（翻译员文字）的课堂服务，围绕一条**可暂停的逻辑课堂钟**
组织直播视图与课后录制索引。纯 Python 标准库实现，无真实音视频，事件溯源、
落盘可重启、回放可复现。

## 需求到实现的对应

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| 课堂钟暂停冻结、恢复继续 | `clock.py` `ClassroomClock` | 读数只累计 running 区间；暂停期间墙上时间流逝不影响读数 |
| 网络延迟：暂停前保存、恢复后送达 | `service.py` `deliver_late` + `events.Proof` | 事实以证据中的区间/课堂钟/拍号定位，而非送达时刻 |
| 甲/乙同钟同内容但分属上下片段 | 区间（interval）+ 拍号（beat）+ `playback.segment_role` | 甲=区间1尾部（late），乙=区间2开头（live），索引中是两条独立事实 |
| 双屏独立切换备份设备 | `service.py` `switch_device` | 每屏独立的 Assignment 栈与 epoch |
| 切换后旧设备不能发起新直播 | `_validate_proof` fencing（`DEVICE_FENCED`） | 直播必须由当前 epoch 的当前设备发起 |
| 已录制内容正确映射回原课堂 | 证据中的 epoch/区间/课堂钟 + `_check_epoch_active` | 旧设备切换前保存的事实仍可补录到原区间 |
| 录制不得以当前设备/最新时钟重解释旧内容 | 不可变事件日志 + 证据定位 + 拍号/时钟同序校验 | 状态只能由事件重放得到，索引是纯投影 |
| 锁定后迟到但证据有效 → 补充记录 | `lock` / `_write_supplement` | 原索引摘要不变，另出 `*.supplement-NNN.json` |
| 无法证明锁定前播放 → 拒绝 | `PROOF_AFTER_LOCK_WINDOW` 等 | 全部拒绝写入 `*.rejected.jsonl` 审计日志 |
| 服务自行保存并重启恢复 | `storage.EventStore`（fsync 追加日志）+ `_reload` | 重启后从事件日志重建，并重算索引摘要与锁定摘要比对 |
| 双屏 + 两个暂停周期的可复现回放 | `demo.py` / `playback.py` / `repro_check.py` | 转录与索引均有 SHA-256 摘要，跨进程逐字节一致 |
| 剪辑单三方合并、落后版本提交 | `editing.py` / `service.commit_edit_list` | 选段与顺序分别合并；冲突指出片段编号，当前剪辑单保持原样 |
| 片段编号不复用于另一次选用 | `service._validate_id_allocations` | 出发点没有的旧编号只能恢复同一选段，否则 `SEGMENT_ID_INVALID` |
| 面向班级发布复习版 | `service.publish_review` / `fetch_review` | 发布时固定片段内容与顺序；领取时按当前权限整份校验 |
| 教务设置/更新/取消班级名单 | `service.set_record_access` | 按被选中的原记录（屏幕+区间+拍号）判断，同文条目可不同权限 |
| 重启后旧版本可提交、编号仍受权限约束 | 事件重放 `EditListCommitted` / `RecordAccessSet` / `ReviewPublished` | 编辑版本、权限与发布全部来自事件日志 |
| 并发编辑/发布/领取状态完整 | `ClassroomService._lock` + `_serialized` | 每条命令在进程内串行化，读到的是一次完整状态 |
| 剪辑/权限不改写原录制 | 新事件类型不产生 `DisplayFact` | 原索引摘要与锁定后补充记录均不受影响 |

## 补课到达标流程

一门课关联一个原课堂和若干补课课堂（每场补课都用现有课堂服务真实开场）。
教务为原课与每场补课各设门槛，为每场补课登记开场前可预订的名额上限。

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| 课程登记：原课 + 补课场次 + 门槛/名额 | `MakeupCoordinator.configure_course` / `set_threshold` / `set_capacity` | 一条原子批次写入 `MakeupPlanConfigured` + 各场 `MakeupThresholdSet` |
| 按凭证编号录入/更正/撤销在线区间 | `put_credential` / `revoke_credential` | 凭证学员与课次固定，整条区间替换；区间为左闭右开墙钟秒 |
| 锁定后结算出勤秒数 | `attendance.attendance_seconds` | 只算 [开场, 锁定] 且课堂钟 running 的墙钟；暂停期不计 |
| 换设备/同时在线重叠只计一次 | `attendance.union_seconds` | 同一学员全部凭证按区间并集去重 |
| 课后补交/更正/撤销，结果随之更新 | `_settle` / `student_status` | 结算读课堂锁定的 `lock_wall` 边界，锁定后仍可重算 |
| 原课锁定且未达标才能申请 | `submit_application` | 未锁定 `CLASSROOM_NOT_LOCKED`；已达标 `STUDENT_ALREADY_PASSED` |
| 按提交先后填补第一个未开场空位 | `makeup.plan_bookings` | 按申请 `seq` 排序，取名单上第一个可容纳场次 |
| 已订座位保留，不因更偏好空位改订 | `plan_bookings` 跳过已有订位者 | 后来释放的空位只递给尚无订位的人 |
| 取消候补 / 取消未开场订位 | `cancel_application` / `cancel_seat` | 开场后订位冻结（`SEAT_FROZEN_AT_START`） |
| 原课更正达标 → 自动取消并立即递补 | `_settle` 的 `CANCEL_ON_PASS` 分支 | 取消候补 + 未开场订位，同一原子批次里按顺序递补 |
| 重新未达标可重新申请 | 新 `MakeupApplicationSubmitted`（新 `seq`） | 按新提交时间重新排队 |
| 候补场次全部开场 → 申请结束 | `_refresh_endings` | 状态转为 `exhausted` |
| 开场即冻结实际占席名单 | `start_session` + `MakeupSessionStarted` | 名单快照落课程日志；之后原课更正不会释放座位 |
| 已占席者其它场次不再受理 | `CourseState.accepts` | 进入任一占席名单后其余场次拒绝 |
| 补课锁定后仅占席学员可凭该场达标 | `course_passed` + `_session_seconds` | 未占席者该场秒数恒为 0 |
| 原课或占席那场单独达标即课程达标 | `makeup.course_passed` | 两堂课秒数不相加 |
| 教务查看秒数/安排/达标 | `student_status` / `status` / `application_status` | 只读查询，不在读侧触发写入 |
| 命令并发对应完整操作先后 | `CourseTransaction` + `_serialized` | 每条命令的全部效果单行原子落盘，锁内串行 |
| 中断重启保留已确认结果 | `storage.load` 跳过截断行 + `_restore_classrooms` | 截断命令视为未生效；已开场场次按快照补开课堂 |
| 已有录制/复习版继续可用 | 补课事件不产生 `DisplayFact` | 原索引、补充记录、剪辑单与发布均不受影响 |

```python
co = MakeupCoordinator(EventStore(".../course.events.jsonl"), classroom_factory)
co.configure_course("C-204", "C-204-ORIG", [
    {"session_id": "MK-A", "classroom_id": "C-204-MK-A", "capacity": 2},
    {"session_id": "MK-B", "classroom_id": "C-204-MK-B", "capacity": 2},
], original_threshold=120, session_thresholds={"C-204-MK-A": 60, "C-204-MK-B": 60})

co.put_credential("V-1", "stu-1", "C-204-ORIG", 0, 60)   # 左闭右开
co.put_credential("V-1", "stu-1", "C-204-ORIG", 0, 90)   # 更正（学员/课次固定）
co.revoke_credential("V-1")
orig.lock("director", wall_now=200)          # 锁定后才结算
co.refresh()
co.submit_application("stu-2", ["MK-A", "MK-B"])         # 有序名单 = 偏好
co.cancel_seat("stu-2", "MK-B")                          # 未开场的订位
co.start_session("MK-A", wall_now=300, screens={"main": "DEV-MKA"})
co.student_status("stu-2")                   # 秒数 / 安排 / 达标结果
```

补课状态与凭证都在同一课程日志中重放；结算与候补调度只依赖日志里的
顺序与快照，不读当前墙上时间，因此重启前后完全一致。


## 作业双评、仲裁与成绩公布流程

实训课后，教务让两名评阅人独立打分，对分歧项安排仲裁，再向作者公布成绩。
该流程作为 `GradebookCoordinator` 加在现有课堂后端之上：评阅状态写入独立的
`grading.events.jsonl` 事件日志（同样的追加 fsync 与 `CourseTransaction`
单行原子批次），课堂服务只用于确认登记时课堂已锁定。身份全部由可信调用方
作为参数提供（`registrar_id`/`reviewer_id`/`arbitrator_id`/`author_id`），
服务按身份执行领域规则，不做认证。

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| 为**已锁定课堂**登记一批作业与评分规则 | `GradebookCoordinator.register_batch` | 经课堂日志确认 `locked`，否则 `CLASSROOM_NOT_LOCKED`；作业编号全局唯一，作者非空，正文非空；每项满分正整数、允许分差非负 |
| 批次开始评阅后作业/作者/规则固定 | `GradingBatchStarted` + `grading.ItemRule` | 规则摘要 `rule_digest` 落事件；之后没有任何改写规格的入口，指派门禁要求 `grading` 状态 |
| 两名**不同**评阅人，只看匿名作业与规则 | `assign_reviewers` / `review_view` / `reviewer_tasks` | 视图只有匿名编号 `ANON-nnnn`、去身份正文与评分项（含满分/允许差）；不含作者、另一评阅人及其评分 |
| 每次有效指派提交**一份完整整数分项评分** | `submit_review` + `ReviewScoreSubmitted` | 必须恰好覆盖全部评分项；拒绝未知项、缺项、非整数（含布尔）与 `[0,满分]` 外分数；每指派至多一份 |
| 不超差项取平均**向下取整** | `grading.work_projection` | `(a+b)//2`；`abs(a-b) <= tolerance` 判一致，分差恰好等于允许值也算一致 |
| 超差项由教务另派一人仲裁 | `assign_arbitrator` | 评分对不齐 `SCORE_PAIR_INCOMPLETE`；无争议 `NO_DISPUTED_ITEM`；同一对已有生效仲裁时拒绝重复指派 |
| 仲裁人看匿名正文与**两份匿名评分**，只定超差项 | `arbitration_view` / `submit_arbitration` | 评分只以「评分单 1/2」出现；提交键必须恰好等于争议项且分数在范围内 |
| 仲裁时确认依据仍是当时看到的那一对评分 | `grading.pair_token` | 令牌对两条指派编号 + 全部分数 + 规则项取 SHA-256；仲裁提交回传令牌，服务同时核对指派所绑令牌与当前评分对，不符 `ARBITRATION_BASE_STALE` |
| 作者不能评/仲自己作业；两名评阅人不能仲裁同一份 | 指派校验 + 历史评阅人集合 | 多作者作业命中任一作者即拒（`AUTHOR_CANNOT_PARTICIPATE`）；仲裁人不得是该作业**任何一次**评阅指派的人 |
| 随时登记/撤销某人与某位作者的回避 | `set_recusal` + `RecusalChanged` | 回避关系按 `(person, author)` 维护当前态与历史；可先于作业登记 |
| 新增回避使涉及指派**立即失效**，已交评分/仲裁不再采用 | 同批 `AppointmentInvalidated` 级联事件 | 命中回避的评阅/仲裁指派记 `RECUSAL_ADDED`；仲裁所绑评分对中任一评阅失效则连带记 `BASE_PAIR_BROKEN`，与回避变更同一条原子批次 |
| 失效时保留另一名有效评阅人的评分 | 投影只取每个槽位最新且 `active` 的指派及其评分 | 例如槽位 1 失效后 RA-4（槽位 2）评分原样参与新评分对 |
| 旧仲裁作废，**即使替补打出完全相同分数** | 令牌含指派编号；替补是新 `RA-n` | 新对令牌必然不同；旧 `AR-n` 已失效，不能补交/沿用，必须为新对另派仲裁 |
| 撤销回避只恢复未来资格 | `set_recusal(active=False)` | 不复活任何旧指派；旧 `RA/AR` 编号的迟到提交仍按 `APPOINTMENT_INVALIDATED` 拒绝（测试覆盖重启后仍拒绝） |
| 全部定分后公布分项与总分 | `publish_grades` + `GradePublished` | 任一项未定分拒绝（`SCORES_NOT_FINAL`）；公布时快照分项/总分与每项依据链 |
| 只有作者能领取；成绩不披露评阅/仲裁身份 | `claim_grades` + `grading.grade_report` | 多作者中任一作者可领；报告仅含发布编号、作业号/匿名号、分项分数与满分、总分 |
| 采用的评分/仲裁后来失效 → 原发布编号立即停止领取 | `grading.check_publication_basis`，领取时实时校验 | 沿依据链展开（仲裁还校验其评分对两条评阅）；失效即 `PUBLICATION_STOPPED` 并写拒绝审计，`author_publications` 同步标 `claimable=false` |
| 教务核对历次发布所依据的评分/裁决及失效原因 | `publication_history` / `work_status` / `publication_record` | 每次发布的 `basis` 项→来源指派，以及每条依据当前状态与 `reason_code/detail`（命中哪条回避、被打破的令牌） |
| 重新定分后另行公布，新成绩使用新编号 | 再次 `publish_grades` | `PG-n` 全局递增、失败不占号；旧编号保持停止，新旧发布各自留痕 |
| 回避更正与提交/公布/领取交错看到完整状态 | `GradebookCoordinator._lock` + RLock 串行 | 每条命令的级联效果在同一原子行；读投影也在锁内；并发读线程与级联写交错后重放状态一致（有测试） |
| 重启继续未完成作业并保留确认状态 | `_reload` 重放 + `EventStore.load` 截断行忽略 | 批次、指派、评分、仲裁、失效原因、发布编号全部来自日志；新进程可直接续交/续裁/公布/领取 |
| 可复跑操作示例 | `examples/grading_demo.py` | 运行段演完整剧情并内置断言；`--replay` 新进程续跑 HW-03/HW-04；两次独立运行三份日志逐字节一致 |

```python
gb = GradebookCoordinator(EventStore("./data/grading.events.jsonl"), classroom_factory)
gb.register_batch("registrar", "C-301", "B-2025-FINAL", [
    {"work_id": "HW-01", "authors": ["stu-1"],
     "body": "已经去掉身份的作业正文……"},
], [
    {"item_id": "theory", "label": "理论题", "max_score": 40, "tolerance": 4},
    {"item_id": "practice", "label": "实践题", "max_score": 60, "tolerance": 6},
])
gb.start_batch("registrar", "B-2025-FINAL")

gb.assign_reviewers("registrar", "HW-01", "rev-a", "rev-b")   # RA-1 / RA-2
gb.submit_review("rev-a", "RA-1", {"theory": 30, "practice": 50})
gb.submit_review("rev-b", "RA-2", {"theory": 32, "practice": 58})
# theory 差 2 -> (30+32)//2 = 31；practice 差 8 > 6 -> 争议
a = gb.assign_arbitrator("registrar", "HW-01", "arb-1")       # AR-1，绑 pair_token
view = gb.arbitration_view("arb-1", a["arbitration_id"])      # 匿名正文 + 两份匿名评分
gb.submit_arbitration("arb-1", "AR-1", view["pair_token"], {"practice": 55})
pub = gb.publish_grades("registrar", "HW-01")                # PG-1，总分 86
gb.claim_grades("stu-1", pub["publication_id"])               # 作者领取，无 grader 身份

# 回避更正（多作者命中任一位即级联）；替补与重新仲裁/公布见 examples/grading_demo.py
gb.set_recusal("registrar", "rev-c", "stu-3", active=True)
gb.assign_substitute_reviewer("registrar", "HW-02", "rev-e")  # 新 RA 编号
```

评阅流程的落盘产物为 `grading.events.jsonl`（权威事件，含原子批次行）与
`grading.events.jsonl.rejected.jsonl`（被拒命令审计）；课堂锁定状态仍以
`<课堂号>.events.jsonl` 为准。示例剧情中的关键编号链：HW-01 走
`RA-1/RA-2 → AR-1 → PG-1`；HW-02 走 `RA-3/RA-4 → AR-2 → PG-2`，
回避后 `RA-3/AR-2` 失效、替补 `RA-5`（相同分数也产生新令牌）、
新仲裁 `AR-3`、新发布 `PG-3`；重启续跑产生 `PG-4/PG-5`。


## 目录结构

```
classroom_service/
  clock.py      课堂钟状态机（running/paused、区间切分、快照恢复）
  content.py    字幕/投影片段内容值对象
  events.py     不可变事件与设备证据 Proof（含指纹）；补课事件与原子批次
  storage.py    追加写事件日志与拒绝审计日志（JSONL，支持单行原子批次）
  index.py      录制索引投影、规范化 JSON 与摘要
  editing.py    剪辑单值对象、选段、三方合并与冲突（纯函数，不读服务状态）
  service.py    命令处理、证据校验、fencing、锁定与补充记录；剪辑/权限/发布
  attendance.py 出勤秒数结算（凭证 ∩ running ∩ [开场,锁定]，区间并集去重）
  makeup.py     补课值对象、课程状态、课程达标判定与候补调度（纯函数）
  course.py     补课协调器：课程设置/凭证/申请/订位/开场，事件重放与原子批次
  grading.py    作业评阅值对象、评阅状态投影、平均分取整、争议/令牌与依据链校验（纯函数）
  gradebook.py  评阅协调器：批次登记/双评/仲裁/回避级联/公布领取，事件重放与原子批次
  playback.py   确定性回放转录、时间线、区间角色标注
  sim.py        模拟设备与可延迟送达的网络
  demo.py       端到端剧情演示（双屏、两个暂停周期）
  repro_check.py 两次独立运行 + 隔离模式重放的摘要比对
  tests/        96 个单元测试（含合并冲突、权限、并发、补课、评阅仲裁、回避级联与中断恢复）
examples/
  quickstart.py 最小 API 用法
  review_merge_demo.py 复习剪辑单：合并、发布、权限调整、重启重放
  makeup_demo.py 教务视角：补课申请、候补订位、达标递补、课后更正、重启重放
  grading_demo.py 评阅视角：双评、仲裁令牌、回避失效与替补、新编号公布、重启续跑
```

## 运行

```bash
# 单元测试
python3 -m unittest discover -s classroom_service/tests

# 端到端演示（落盘到 ./classroom-data）
python3 -m classroom_service.demo run ./classroom-data

# 模拟服务重启后的新进程，仅从日志重建（-I 隔离模式）
python3 -I classroom_service/demo.py replay-only ./classroom-data

# 可复现性校验（两次独立运行 + 两次隔离重放，比对摘要）
python3 -m classroom_service.repro_check

# 复习剪辑单示例：两名助教合并 -> 发布 -> 教务改权限 -> 重启重放
python3 examples/review_merge_demo.py /tmp/review-data
python3 examples/review_merge_demo.py /tmp/review-data --replay

# 补课示例：课程设置 -> 凭证 -> 候补订位 -> 达标递补 -> 开场/课后更正
python3 examples/makeup_demo.py /tmp/makeup-data
python3 examples/makeup_demo.py /tmp/makeup-data --replay

# 作业双评示例：登记批次 -> 双评取整/仲裁令牌 -> 公布领取 -> 回避级联失效/替补 -> 重启续跑
python3 examples/grading_demo.py /tmp/grading-data
python3 examples/grading_demo.py /tmp/grading-data --replay
```

## 复习剪辑单与发布 API

剪辑单是有序片段列表；每个片段有本课堂内唯一编号，选取锁定索引中
「某屏幕 + 某运行区间 + 左闭右开的一段拍号」，至少命中一条原记录。
同一段素材可以被多个片段各用一次（编号独立）。

```python
svc = ClassroomService(store, data_dir=...)        # 录制锁定后
v1 = svc.commit_edit_list("ta-a", None, [          # 首次提交，无出发版本
    {"segment_id": 1, "selection": {"screen_id": "main", "interval_seq": 1,
                                    "beat_start": 1, "beat_end": 2}},
])
# 另一名助教拿着旧的 v1["edit_id"] 提交：自动合并，merged=True
svc.commit_edit_list("ta-b", v1["edit_id"], draft)

svc.set_record_access("registrar", "main", 1, 2, ["CLASS-A"])  # 名单为空 = 仅供编辑
svc.set_record_access("registrar", "main", 1, 2, granted=False) # 取消 = 所有班级可用
pub = svc.publish_review("CLASS-A")          # 全部条目可用才返回 publish_id
svc.fetch_review("CLASS-A", pub["publish_id"])  # 按当前权限领取固定内容
```

合并规则（`editing.merge_edit_lists`）：

- 同一片段两方改成相同结果 -> 只生效一次；改成不同结果 -> `EDIT_MERGE_CONFLICT`。
- 一方删除、另一方改了选段，或把该片段与仍在该方稿中的旧片段互换先后 -> 冲突。
- 任一方相对出发版本改动过的片段对先后必须保留；两方都沿用的保留；
  只有一方同时见过的两个片段沿用那一方顺序。
- 约束无解时按编号取字典序最小的拓扑序；形成环则报告涉及编号并拒绝。

发布与权限：

- `publish_review` 在任一被选记录对该班级不可用时整份拒绝，不产生发布编号。
- 发布时快照的片段与顺序固定；之后修改剪辑单不会改变已有发布编号。
- 领取时重新按**当前**权限校验整份复习版：任一记录被收回即整份
  `REVIEW_PUBLICATION_RETRACTED`（包括使用过去取得的编号）；恢复权限后原编号
  可继续领取。未涉及该记录的发布不受影响。
- 权限只按被选中的原记录判断（屏幕+区间+拍号），同文条目可以有不同权限。
- 选段校验只看锁定前成立的原索引；锁定后的补充记录既不参与命中，也不改变复习版。

## 落盘产物

- `classroom.events.jsonl`：权威不可变事件日志（每条 fsync）
- `classroom.events.jsonl.rejected.jsonl`：被拒命令的审计日志（含原因码）
- `<课堂号>.index.json` / `.sha256`：锁定时的录制索引及其摘要
- `<课堂号>.supplement-NNN.json`：锁定后产生的补充记录（每份独立、只追加）
- 剪辑单版本、班级可见名单、复习版发布均写入同一事件日志，重启后重放恢复
- `grading.events.jsonl`：作业批次、回避关系、评阅指派/评分、仲裁指派/裁决、
  失效事件与成绩发布的权威日志（命令级原子批次行）；
  `grading.events.jsonl.rejected.jsonl` 记录评阅流程被拒命令与原因码
- `transcript.txt` / `demo-result.json`：人类可读回放与机读结果

## 关键不变式（测试守护）

1. 暂停时 `live_view` 的课堂钟读数冻结，暂停期直播一律拒绝。
2. 迟到材料只按证据归位，绝不刷新当前直播画面、绝不改变既有事实顺序。
3. 旧设备的直播被 fencing；其切换前保存的证据仍可补录回原区间。
4. 锁定后索引摘要恒定；有效迟到材料只进补充记录，无效材料进拒绝审计。
5. 重启重放得到的转录摘要、索引摘要、事件数、补充数与运行时完全一致。
6. 剪辑单只引用锁定索引：补充记录不参与选段命中，也不改变已发布复习版的内容。
7. 复习版的内容与顺序固定在发布时；权限在每次领取时按当前状态重新校验整份。
8. 冲突提交不改变当前剪辑单；每次编辑、发布、领取都在锁内看到一次完整状态。
9. 评阅/仲裁/领取视图按调用身份与匿名边界裁剪：评阅人不见作者与另一评阅人，
   仲裁人只见两份匿名评分单，成绩报告不含任何评阅人/仲裁人身份。
10. 仲裁令牌绑定具体一对评分（指派编号+分数）；评分对一旦因回避级联改变，
    旧仲裁立即作废，替补即使给出相同分数也只能走新令牌、新仲裁。
11. 发布编号的可领取性在每次领取时沿依据链实时校验：任一采用的评分/仲裁
    失效，原编号立即停止领取；重新定分只产生新编号，历次发布与失效原因
    永久可审计；撤销回避不复活旧指派，旧编号迟到提交永远被拒。
