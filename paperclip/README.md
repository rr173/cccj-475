# 纸艺教室 · 镂空纸窗剪裁单后端

用 Python 标准库（`http.server` + `sqlite3`）实现的本地 HTTP 后端：为大型镂空纸窗
生成可安全交给学员的剪裁与换夹指引，并通过本机请求模拟裁剪、换夹、翻面与中途
夹印限制变动（不控制任何硬件）。

> **余料配套发放（拼贴课）已并入本后端**：按已确认剪除步骤登记每刀余料与颜色，
> 批量申请套料（最多 8 套、每套最多 4 片），求解同块余料上的平移/直角旋转落点，
> 支持按片实取、余料拆分查看、报坏取消/判废/召回与缺片补配、并发串行化与重启
> 持久化。详见文末「余料配套发放」一节；示例 `scrap_demo.py`、测试
> `test_scrapkit.py`。
>
> **展板叠贴返修（拼贴课展板）已并入本后端**：在编号固定格面的展板上登记已发放
> 纸片的首次贴入、按格揭层的共边组旋转移贴、挂展/撤展/待撤展状态机，报坏联动
> 到具体板格与纸层（含被盖住的层）并自动撤展，污损随实物隔离、完好板可重新
> 挂展；每层保留原余料编号+基准格位与移动轨迹。详见文末「展板叠贴返修」一节；
> 本机 HTTP 用例 `board_demo.py`、测试 `test_boards.py`（27 项）。

## 运行

```bash
python3 server.py --port 8000 --db paperclip.db   # 启动后端
python3 demo.py                                    # 运行完整可跑示例（自起自停）
```

`demo.py` 演示：两处连桥（QA: 上岛↔下岛、QB: 下岛↔外框）、一次翻面、
中途夹印限制变动后从当前纸况重排、竞争剪裁单互斥（409）、版本校验（409）、
跳步拒绝与幂等重放、以及无解时上报仍在纸上的目标区域。

## 规则模型

- **样板**：W×H 整数格，`K`=保留格，`.`=待去除格；连接按共边（4-邻接）。
  保留格可以是多个“岛”（如窗花中被镂空包围的独立部分），每个岛最终都必须
  有自己的夹持锚点。
- **压夹**：占网格外边上一段 `{side: N/S/W/E, a, b}`，分正面/背面；
  夹印禁区按“面 + 基准段”记录（老师声明的是纸的某一面的某一段）。
- **裁剪**：一次仅移除一个连通的未剪去除区；其周边线只能经过未被压夹覆盖的边
  （压夹只占外边界，故只校验该区域落在外边界上的边）；剪完后每个保留格必须
  经尚在纸上的格（含尚未剪的去除格）连到至少一个当前压夹接触格 —— 支撑约束。
- **换夹**：先夹后松。规划器把“加若干新夹 + 松一个旧夹”作为一步换夹动作搜索，
  每个中间状态都校验支撑；确认时服务端逐步骤再次校验。
- **翻面**：压夹、目标、已剪事实按镜像（左右 V / 上下 H）对应；只有当另一面的
  夹持单独满足支撑（已实际接住纸张）才允许完成翻面。翻面后操作员使用视图坐标，
  服务端负责与纸面基准坐标互算。
- **剪裁单**：对同一张纸同时只有一张 `ACTIVE`；新单生成即取代旧单
  （`SUPERSEDED`），夹印限制变动使旧单作废（`INVALIDATED`）并从当前纸况重排，
  已剪区域不会回来。确认步骤必须按序并携带 `expected_version`（乐观并发），
  已确认步骤可幂等重放。规划失败时返回可执行前缀 + 无法继续时仍在纸上的目标区域。

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/papers` | 建纸：`{name,width,height,grid,initial_clamps?,forbidden?}` |
| GET | `/papers/{id}` | 纸况：朝上面、镜像状态、版本、压夹、禁区、剩余目标区域、ASCII 视图 |
| POST | `/papers/{id}/sheets` | 从当前纸况生成剪裁单（取代同纸 ACTIVE 旧单） |
| GET | `/sheets/{id}` | 剪裁单详情（步骤的视图/基准坐标、中文指引、确认状态） |
| POST | `/sheets/{id}/steps/{seq}/confirm` | 按序确认步骤，体：`{expected_version}` |
| POST | `/papers/{id}/restrictions` | 老师声明夹印禁区（当前面、视图坐标），作废旧单并重排 |
| GET | `/papers/{id}/events` | 审计事件流 |

步骤类型：`CUT`（连通去除区）、`CLAMP_ADD` / `CLAMP_REMOVE`（换夹，先夹后松）、
`FLIP`（翻面，需另一面夹持已接住纸张）。

## 设计取舍

- 规划为贪心：能直接剪就先剪（大块优先），否则搜索一步换夹，再否则尝试翻面
  （仅在翻面后能继续推进时采用，限次数防振荡）；都不行的区域即“无法继续”，
  连同仍在纸上的连通目标区域一起上报。
- 换夹搜索的候选为单边夹段，逐岛补齐锚点；新夹候选避开落夹瞬间仍被占用的边。
- 裁剪只按整个连通去除区下刀（不把区域切碎），与“一次实际裁剪仅移除一个
  连通的未剪去除区”一致。

---

# 余料配套发放（拼贴课）

窗花剪完后，把每一刀剪下的连通余料按**原纸张基准坐标**入库，老师按学员提交
有顺序的套料申请；系统在同一块余料上用“平移 + 允许的直角旋转”为每片找合规
落点（不镜像、不拼接、不压坏格、不占他人预约），整套配齐后按片实取、整套
发放，并支持报坏取消/判废/召回与缺片补配。

## 运行与验证

```bash
python3 server.py --port 8000 --db paperclip.db   # 启动后端（新表自动建立）
python3 scrap_demo.py                              # 可走通的 HTTP 示例（自起自停，含重启）
python3 test_scrapkit.py                           # 22 项 unittest（HTTP + 并发 + 重启 + 两个示例）
```

`scrap_demo.py` 的场景：12×10 样板五刀五块余料（朱红 H 形 7 格、藤紫 2×3、
靛蓝 2×2、草绿四连、赭石多米诺）；第一刀在被新单取代的剪裁单#1 上确认仍可
登记；6 套有序申请中 5 套整套录取、金色单格片进未配齐名单；实取红料左上格后
H 形拆成碎片，另一套预约仍在大碎片上办理；紫片报坏取消落点后补配到避开坏格
的新落点并发货；绿条发放后报坏 → 待召回；最后重启同一 db 核对套料单。

## 概念与状态机

- **余料 `scrap`**：唯一来源 `(sheet_id, seq)`，即一把已 `CONFIRMED` 的 `CUT`
  步骤；`UNIQUE(sheet_id, seq)` 保证每刀只入库一次，原剪裁单后来被
  `SUPERSEDED/INVALIDATED` 不影响登记。形状格直接取自该步骤的基准坐标 payload。
- **格级台账 `scrap_cells`**：每格 `status ∈ FREE/RESERVED/PICKED` 加
  `bad` 标记。预约只把格置为 `RESERVED`；**实取确认时才置 `PICKED` 出库**；
  报坏置 `bad=1`（可与任意状态并存，已实取/已发放也能补登）。
- **套料单 `kit`**：属于一个有序批次 `kit_batches`，带学员 `recipient` 与
  名单序 `ord`。状态：
  `UNMATCHED`（本批未整套录取，不占料）→ `RESERVED`（落点已预约、片未取齐）
  → `READY`（各片均实取合格，待发放）→ `DISTRIBUTED`（已发放）；
  未发期间报坏可使单片 `CANCELLED`（落点取消、完好格释放）或 `SCRAPPED`
  （已取片判废、耗用保留），套单转 `SHORT/RESERVED` 并可 `replenish`；
  已发套料报坏 → `RECALL_PENDING`（`recall.affected` 指出受影响片）→
  `RECALLED`。
- **片 `kit_piece` 与落点 `placement`**：每片保存需求色/归一化格形/允许旋转；
  每次落位一行 `placements`（旋转角、平移、实际基准格、`ACTIVE/PICKED/CANCELLED`、
  `damage_resolved`），套料单里保留全部历史落点与当前来源。

## 配料求解规则

- 片形先归一化到最小行/列为 0；候选 = 每个允许旋转角（0/90/180/270，纯旋转、
  无镜像）后的形状在**同色**余料格集内的全部平移；要求落点格全部属于该余料且
  当前 `FREE` 且非坏格。
- 一批最多 8 套、每套最多 4 片；联合回溯（MRV + 确定性候选序）在全局既有预约
  （库内 `RESERVED/PICKED/BAD`）之上求**最多整套数**；套数相同时按名单下标
  字典序取最靠前的可行子集（例如 (0,1) 不可行才退 (0,2)）。选中后一次性落库，
  未选中套进 `unmatched` 名单并附中文原因，不写任何预约格。
- 补配把全部缺片作为一组：同一求解器、**有解才一并预约**，无解返回 409 且
  不产生任何新落点。

## HTTP API（余料配套）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/scraps/register`（ alias `POST /scraps`） | 登记一刀余料：`{sheet_id, seq, color, note?, request_id?}`；仅已确认 CUT；重复 `(sheet,seq)` 幂等返回原余料 |
| GET | `/scraps` | 全部余料；每块按来源列出实取后剩余格的 4-邻接**碎片**，逐格标 `state=FREE/RESERVED`、`bad` 与 `reservation={kit_id,piece_ord,placement_id}`，附计数与报坏记录 |
| GET | `/scraps/{id}` | 单块余料详情（同上） |
| POST | `/scraps/{id}/damage`（alias `/report`） | 按基准格位补登污损：`{cells:[[r,c],...]}` 或 `{cell:[r,c]}`、`note?`、`request_id?`；自动取消/判废/召回相交片并返回 `affected` |
| POST | `/kits` | 提交有序批次：`{items:[{recipient?, pieces:[{color, cells|shape, rotations}]}], request_id?}`（也接受 `applications`/`student`）；返回 `batch_id, allocated_count, allocated[], unmatched[], kits[]` |
| GET | `/kits` | 全部套料单（含 UNMATCHED） |
| GET | `/kits/{id}` | 套料单：各片需求、状态、当前/历史落点、来源（余料/剪裁单/步骤/颜色）、`missing_pieces`、`affected_pieces`、`recall`、发放时间 |
| POST | `/kits/{id}/pieces/{ord}/pick`（alias `/confirm`） | 按片确认实取：`{request_id?}`；状态迁移幂等，重送不重复耗用；全部合格片取齐后套单转 `READY` |
| POST | `/kits/{id}/distribute`（alias `/issue`） | 整套合格片取齐后发放；否则 409 并列出未取片 |
| POST | `/kits/{id}/replenish` | 补齐缺片：`{pieces?:[ord...], request_id?}`；有解才原子预约新落点，无解 409 |
| POST | `/kits/{id}/recall` | 确认召回 `RECALL_PENDING → RECALLED`（重复调用幂等） |
| GET | `/ops` | 全局办理台账（自增 `seq` 即所有状态变更的一致办理顺序，含并发操作） |

所有写操作在同一把进程级 `LOCK` + `BEGIN IMMEDIATE` 事务内串行提交，配合
状态机迁移守卫与 `request_id` 幂等表，并发的预约/实取/报坏/发放只产生一个
一致顺序；取料确认以 `RESERVED→PICKED` 单次迁移保证重放不重复耗用
（`test_scrapkit.ConcurrencyTests` 用 8 线程同键重送、两批抢同一落点、
4 线程同批次键验证）。

## 设计取舍（余料部分）

- 占用真相以 `scrap_cells` 格状态为准，`placements` 只记录“哪片占了哪些格”；
  因此实取把一片从余料中移除后，碎片拆分只是查询时的连通分量计算，其他预约
  无需迁移即可在其所在碎片上继续办理。
- 求解器是小规模精确枚举（最多 2^8 个子集 × ≤32 片回溯，带节点预算），
  落点取第一个合规解；教室规模（≤8 套/≤4 片、余料为单刀连通区）足够，
  且优先保证“套数最多 + 名单靠前”的全局目标而非贪心先到先得。
- 污损是独立于库存状态的 `bad` 标记：已实取格保留 `PICKED`（耗用不回滚），
  已发放套料走召回而非改账；旧落点用 `damage_resolved` 与历史行隔离，
  补配后的新落点不会被旧格位的重复报坏误伤。

---

# 展板叠贴返修（多块展板 · 纸层台账 · 挂展状态机）

拼贴作品装在多块有编号、固定整数格面的展板上，新板为空。老师把**已发放套料单中
实际交付的纸片**首次贴到板上；返修时把来源板上一组共边相连的格按每格指定层数
从最上层连续揭取，整组顺时针直角旋转后移到另一块板。系统以**格级纸层台账**记录
每一层的原余料编号、原余料基准格位与实时污损状态，因此纸片被分开（同一片的不同
格落在不同板/格）或再次旋转后，仍能逐格说清实物去向。

## 运行与验证

```bash
python3 server.py --port 8000 --db paperclip.db   # 启动后端（新表自动建立）
python3 board_demo.py                                # 本机 HTTP 完整用例（自起自停，含重启）
python3 test_boards.py                               # 27 项 unittest（HTTP+并发+重启+示例）
```

`board_demo.py` 用五块余料夹具走完整故事：朱红多米诺+靛蓝 2×2 叠贴甲板 →
叠贴的一部分（两格各揭 2 层）旋 90° 移到乙板并把蓝方“分开” → 甲板挂展冻结
（改动 409）→ 非法移贴（超层/越界/不连通/同板）整次拒绝 → 补登朱红基准格
(2,3) 污损，精确指出它在乙板 (1,1) 被蓝层盖住的底层 → 丙板叠贴挂展后补登
藤紫 (9,3)，挂展中的丙板同事务自动转「待撤展」→ 确认撤回 → 含污损叠贴旋 90°
移到乙板隔离 → 丙板剩余完好层重新挂展（同套料召回在途也允许）→ 红/蓝叠贴再旋
180° 二次移到丁板 → 重放最早贴入/移贴 `request_id` 返回原回执 → 重启同 db 核对。

## 概念与状态机

- **展板 `boards`**：`code`（编号，唯一，可省略自动 `板#id`）、`width/height`
  （1~80 整数格）、状态：
  - `IDLE` 未挂展（新板、已正常撤展、已确认撤回）——可贴入/移贴；
  - `HANGING` 挂展中——纸层冻结，贴入与移贴（无论作为来源或目标板）一律 409；
  - `WITHDRAW_PENDING` 待撤展——报坏命中挂展板任一层时由报坏事务自动转入；
    必须先 `POST /boards/{id}/withdraw` 确认撤回才允许返修。
- **挂展资格 `can_hang`**（查询时实时计算，不存冗余标志）：板上至少有一层纸
  （`occupied_cells>0`）且全板所有纸层对应的 `scrap_cells.bad=0`（污损是独立
  于板台账的实时标记，补登即生效，被盖住的层同样计入）。`POST /boards/{id}/hang`
  再次校验，不满足返回 409 与 `hang_blockers`（`EMPTY` / `DAMAGED_LAYERS` 及
  逐格受影响层）。
- **纸层 `board_layers`**：一行一个纸层实例，主键稳定 `layer_id`；字段
  `board_id/r/c/pos`（同格自底向上序号）、`kit_id/piece_ord/placement_id`、
  `scrap_id/base_r/base_c`（原余料基准格）、`paste_id`（首次贴入凭证）、
  `move_id`（最近移贴凭证）、`trail_json`（每次移贴的
  `{move_id,from_board,from_cell,to_board,to_cell}` 轨迹）。移贴是**原地更新**
  这些行，不删不建，故层身份跨多次移动/旋转保持。
- **首次贴入凭证 `board_pastes`**：`UNIQUE(kit_id,piece_ord)` 保证一片已发放
  纸片只能首次贴入一次；凭证保存旋转角、目标左上角与逐格
  `{scrap_id,base_cell,board_cell,layer_id}` 映射。
- **移贴凭证 `board_moves`**：保存来源格组、每格揭层数（`peel`）、旋转角、
  目标左上角与逐格 `{src_cell,dst_cell,peel,layer_ids(底→顶)}`。
- **几何约定**：片形/格组先归一化到最小行列为 0；顺时针直角旋转与既有
  `rotated_shape` 同一矩阵约定 `(r,c)→(c,-r)` 后再归一化（纯旋转、无镜像）；
  `position=[r,c]` 永远指**旋转后格形外接框左上角**。贴入用“实际交付落点”
  `placements.cells_json`（该片从余料剪下的真实基准格集）归一化后旋转；
  移贴用来源板格组自身旋转。旋转是双射，逐格对应由
  `rotation_point_map/map_shape_to_board` 保留。
- **揭层与叠放顺序**：每格按 `pos` 取栈，指定正数 `k` 必须 `1≤k≤栈高`，
  取最顶层连续 `k` 层（切片保持原底→顶顺序）；来源格其余下层不动。移动层在
  目标格按原底→顶顺序追加到已有层之上（新 `pos` 从目标格当前最大序号 +1）。
  不同来源格映射到不同目标格。

## HTTP API（展板叠贴）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/boards` | 登记展板：`{code?,name?,width,height,request_id?}` → 201 `{op_seq,board}`；编号重复 409、格面非法 400 |
| GET | `/boards` | 全部展板（含每格底→顶纸层、`grid_view` 速览、`can_hang`、`hang_blockers`、events）与 `hangable_ids` |
| GET | `/boards/{id}` | 单块展板完整台账（逐格层列表：`layer_id`、`scrap_id`、`scrap_color`、`base_cell`、`bad`、`kit_id/piece_ord`、`from_bottom/from_top`、`trail`） |
| POST | `/boards/{id}/paste` | 首次贴入：`{kit_id,piece_ord,rotation∈{0,90,180,270},position:[r,c] 或 {r,c},request_id?}` |
| POST | `/boards/{id}/move` | 移贴（路径 id 为来源板）：`{target_board_id,cells:[[r,c]…共边组],peel:[k…] 与 cells 平行（也接受 `"r,c":k` 映射或 `layers:[{cell,layers}]`）,rotation,position,request_id?}` |
| POST | `/boards/{id}/hang` | 申请挂展；HANGING 重复调用幂等；空板/有污损层 409 |
| POST | `/boards/{id}/withdraw` | 撤展（HANGING→IDLE）或确认撤回（WITHDRAW_PENDING→IDLE）；IDLE 重复调用幂等 |

`POST /scraps/{id}/damage`（沿用原报坏入口）的响应新增 **`board_impacts`**：

```json
"board_impacts": [{
  "board_id": 2, "code": "乙", "status_before": "IDLE", "status_after": "IDLE",
  "auto_withdrawn": false,
  "hits": [{"layer_id": 1, "cell": [1,1], "pos_from_bottom": 1, "stack_height": 2,
            "scrap_id": 1, "base_cell": [2,3], "kit_id": 1, "piece_ord": 0}]
}]
```

挂展中的受影响板在**同一事务**内转为 `WITHDRAW_PENDING`（`auto_withdrawn=true`，
另记 `BOARD_AUTO_WITHDRAW` ops 与板事件）；原有的套料取消/判废/召回联动与
`kits.recall` 记录完全不变。`GET /scraps/{id}` 新增 `board_locations`，可从
原余料基准格反查其当前所在板格与层位。

### 贴入请求示例

```bash
curl -X POST localhost:8000/boards/1/paste -H 'Content-Type: application/json' -d '{
  "request_id": "paste-k1-red", "kit_id": 1, "piece_ord": 0,
  "rotation": 0, "position": [1,1]}'
# 201 {paste_id, op_seq, receipt:{mapping:[
#   {scrap_id:1,base_cell:[2,3],board_cell:[1,1],layer_id:1}, …]}, board:{…}}
```

### 移贴请求示例（两格各揭 2 层，旋 90°，左上角 [1,1]）

```bash
curl -X POST localhost:8000/boards/1/move -H 'Content-Type: application/json' -d '{
  "request_id": "move-A-B-1", "target_board_id": 2,
  "cells": [[1,1],[1,2]], "peel": [2,2],
  "rotation": 90, "position": [1,1]}'
# 201 {move_id, op_seq, receipt:{mapping:[
#   {src_cell:[1,1],dst_cell:[1,1],peel:2,layer_ids:[1,3]},
#   {src_cell:[1,2],dst_cell:[2,1],peel:2,layer_ids:[2,4]}]},
#  source_board:{…}, target_board:{…}}
```

## 一致性与纪律

- 所有展板写操作与报坏联动都在同一把进程级 `LOCK` + `BEGIN IMMEDIATE` 事务内
  串行提交；移贴先完成全部取证与校验（板状态、格组连通、层数、目标越界）再写，
  任一条件不满足整体回滚，**不会留下半次移贴**。`/ops` 的自增 `seq` 即并发办理
  与补登污损的一致顺序（`BOARD_CREATED/PASTED/MOVED/HUNG/WITHDRAW/CONFIRM_
  WITHDRAW/AUTO_WITHDRAW` 与 `SCRAP_DAMAGE_REPORTED` 同台账）。
- 贴入/移贴携带 `request_id` 时走 `idem` 幂等表：重送同一成功确认返回**原回执**
  （原 `paste_id/move_id/op_seq/映射` 快照），即使纸层之后又被移过或服务重启；
  失败请求不存幂等键，修正后可重试。
- 贴入前置：套料单已发放（`kits.distributed_at` 非空）且该片当前交付落点
  `kit_pieces.status=PICKED`、`placements.state=PICKED`；该片从未有过
  `board_pastes`；其实际交付格无 `bad=1`（已报坏的片不能首次贴入）。
- 污损标记不回滚任何库存/发放事实，也不阻止移贴——老师正是靠移贴把污损层转到
  未挂展板隔离；能否挂展只看目标板当前各层的实时 `bad`。因此受影响材料移走后，
  即使同一套料的其他片仍污损或套料处于 `RECALL_PENDING`，剩余完好板仍可挂展。
- 全部状态落 SQLite（新表随 `init_db` 自动 `CREATE TABLE IF NOT EXISTS`），
  重启后按板查询、幂等重放、召回记录均保持。`test_boards.py` 含 27 项
  （纯几何 5 + 登记/贴入/移贴/挂展返修/并发/重启 21 + 示例脚本 1），
  与 `test_scrapkit.py` 23 项合计 50 项全部通过。
