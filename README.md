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

## 目录结构

```
classroom_service/
  clock.py      课堂钟状态机（running/paused、区间切分、快照恢复）
  content.py    字幕/投影片段内容值对象
  events.py     不可变事件与设备证据 Proof（含指纹）
  storage.py    追加写事件日志与拒绝审计日志（JSONL）
  index.py      录制索引投影、规范化 JSON 与摘要
  service.py    命令处理、证据校验、fencing、锁定与补充记录
  playback.py   确定性回放转录、时间线、区间角色标注
  sim.py        模拟设备与可延迟送达的网络
  demo.py       端到端剧情演示（双屏、两个暂停周期）
  repro_check.py 两次独立运行 + 隔离模式重放的摘要比对
  tests/        15 个单元测试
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
```

## 落盘产物

- `classroom.events.jsonl`：权威不可变事件日志（每条 fsync）
- `classroom.events.jsonl.rejected.jsonl`：被拒命令的审计日志（含原因码）
- `<课堂号>.index.json` / `.sha256`：锁定时的录制索引及其摘要
- `<课堂号>.supplement-NNN.json`：锁定后产生的补充记录（每份独立、只追加）
- `transcript.txt` / `demo-result.json`：人类可读回放与机读结果

## 关键不变式（测试守护）

1. 暂停时 `live_view` 的课堂钟读数冻结，暂停期直播一律拒绝。
2. 迟到材料只按证据归位，绝不刷新当前直播画面、绝不改变既有事实顺序。
3. 旧设备的直播被 fencing；其切换前保存的证据仍可补录回原区间。
4. 锁定后索引摘要恒定；有效迟到材料只进补充记录，无效材料进拒绝审计。
5. 重启重放得到的转录摘要、索引摘要、事件数、补充数与运行时完全一致。
