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

## 目录结构

```
classroom_service/
  clock.py      课堂钟状态机（running/paused、区间切分、快照恢复）
  content.py    字幕/投影片段内容值对象
  events.py     不可变事件与设备证据 Proof（含指纹）
  storage.py    追加写事件日志与拒绝审计日志（JSONL）
  index.py      录制索引投影、规范化 JSON 与摘要
  editing.py    剪辑单值对象、选段、三方合并与冲突（纯函数，不读服务状态）
  service.py    命令处理、证据校验、fencing、锁定与补充记录；剪辑/权限/发布
  playback.py   确定性回放转录、时间线、区间角色标注
  sim.py        模拟设备与可延迟送达的网络
  demo.py       端到端剧情演示（双屏、两个暂停周期）
  repro_check.py 两次独立运行 + 隔离模式重放的摘要比对
  tests/        55 个单元测试（含合并冲突、权限与并发）
examples/
  quickstart.py 最小 API 用法
  review_merge_demo.py 复习剪辑单：合并、发布、权限调整、重启重放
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
