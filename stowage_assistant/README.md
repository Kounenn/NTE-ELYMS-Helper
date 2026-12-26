# 异环「异象竞逐」(StowageTussle) 配装与商店决策助手

基于国服 `1.6.9` 客户端解包数据（`NTE_Data/1.6.9/DataTable/*.json`）与 4 局真实抓包校准构建的配装辅助工具链。

## 已核对与补全的关键规则

1. **精确旋转与锚点约定（48/48 PVE 预设 + 19 件 PVP 满盘 0 冲突验证）**
   - 坐标轴：`X = 行(0..rows-1)` 向下，`Y = 列(0..cols-1)` 向右；`RoundWarehouseSizeMap` 中 `X=列数(5/6/7)`、`Y=行数(3/4/5)`。
   - 旋转 `RotationState ∈ {0,1,2,3}` 为**包围盒顺时针 90°×k 旋转**：`(x, y)` 在 `(R, C)` 框内变为 `(y, R - 1 - x)`，且 `Anchor` 始终是旋转后包围盒的**左上角**（而非 `CenterAnchor`）；`ItemMountPointArray` 按同一变换旋转。
   - `tools/show_item.py` 已同步修正。
2. **玩家基础属性与回合规则**
   - 来自 `DT_StowageTussleMonster.json`（玩家即 3 只可选怪物之一：`Monster_1 分解者`、`Monster_2 空铠甲`、`Monster_3 棉绒绒`），含每回合 `RoundBaseMaxHP_Add`、`RoundFreeItemData`（第 2/5 回合免费选）与 `RoundMustItemData`（第 3/6 回合）。
3. **1+1 级联合并升级规则**
   - 从 `live3.pcap`（`pkt#21713/21845/22009`）实证：品质枚举 `0=白, 1=绿, 2=蓝, 3=紫, 4=橙`；2 件同名同品质道具自动合并为高 1 级品质并支持级联。
4. **纯标准库抓包协议解码（无需 scapy）**
   - 支持 `.pcap` / `.pcapng` 与 UE 0..7 位偏移扫描，完整解码：`FStowageTussleShopData`（含免费选 8 槽与常规 4 槽、已买标记）、`FStowageTussleItemData`（单件变动 36B 与整盘快照 `4+36*N`B）、`FLatticeWarehouseItemData`（移动/旋转 35B）、`StowageTussleGold`（精确金币余额）与 `FStowageTussleItemCoolDownData`。

## 模块结构

- `data.py`：加载全部 StowageTussle 表、69 件道具结构化效果/条件、3 只怪物、48 个 PVE 预设、36 个商店随机池与 `StowageTussleItemHasteCurve`。
- `geometry.py`：顺时针包围盒旋转、35 位整数 bitmask 预计算、有向连接图、ASCII 盘面渲染与 48 预设校验。
- `evaluator.py`：校准后的解析战斗评分器（属性、特性、连线急速、6 大元素反应、中毒/荆棘/吸血/减伤/强化/易伤/虚弱/疾病、技能施法耗时与 Lanchester TTK 胜率比）。
- `solver.py`：35 位 bitmask 盘面求解器（多起点贪心构造 + 模拟退火 + 局部最优精修，支持盘面+仓库子集择优）。
- `shop.py`：商店 4 选最优购买 / 免费选 / 级联合并 / 卖出腾资 / 刷新期望收益（基于 `DT_StowageTussleItemRandomPool` 真实概率）。
- `meta.py`：最强配装搜索器（仅使用各怪物合法随机池，预算约束演化 + 跨阵容内战循环赛 + PVE Boss 车轮战排行）。
- `pcap_state.py`：纯标准库 PCAP 状态提取器。
- `live_capture.py`：非管理员 Npcap 后台只读抓包控制器（UDP 30230）。
- `ui_calib.py`：多分辨率与任意纵横比自适应标定（UE5 ShortestSide 解析缩放 + 视觉网格自动检测并缓存到 `ui_profiles.json`）。
- `auto_play.py`：无碰撞多道具重排（支持经 3×7 仓库自动暂存解死锁、原位购买合并、右键旋转 `dragrot`）与外部键鼠执行器。
- `cli.py`：统一命令行入口与逐回合交互助手。

## 一键启动悬浮控制面板（推荐）

直接双击工作目录中的 **[启动异象竞逐助手.bat](../启动异象竞逐助手.bat)**（或 `launch_stowage_gui.bat`），在弹出的管理员权限（UAC）提示框中点 **「是」** 即可：
- 自动以同级管理员权限启动（无需再额外开 `elev_input.bat` 黑窗），可直接向管理员运行的《异环》发送 `SendInput` 键鼠拖拽与拖动右键旋转；
- 自动启动后台只读 Npcap 抓包并动态适配《异环》当前服务器 UDP 端口（无需写死 `30230`）；
- 提供置顶悬浮窗口：**实时商店同步 / 5×7 视觉盘面预览 / 「⚡ 单次代操」 / 「🤖 自动刷买循环」 / 「🔄 点击刷新并同步」 / 「📐 校准分辨率」 / 「🏆 最强榜」**；
- 内置 **3 档动态经济策略**（`智能留币冲上限` / `暴力花光金币 All-in` / `平衡EV`），每轮刷买实时计算对本回合全部 PVE 预设的胜率比与动态流派转阵，并校验抓包金币/已售回包；
- 执行代操过程中按 **ESC** 或点击红色 **「停止」** 按钮可立即释放鼠标并中止。

## 常用命令行

```powershell
# 在项目根目录运行

# 1. 运行完整回归校准测试
python -m stowage_assistant validate

# 2. 多分辨率自适应标定（任意窗口大小/全屏/带鱼屏，支持实时窗口或截图）
python -m stowage_assistant calibrate --show
python -m stowage_assistant calibrate                                  # 捕获当前游戏窗口并视觉自标定
python -m stowage_assistant calibrate --image path\to\shop.jpg         # 从截图视觉标定

# 3. 商店 4 选决策 + 最优摆盘（支持简写或 --state json 或 --pcap 抓包）
python -m stowage_assistant shop --monster 2 --round 3 --gold 25 --items K01:G --shop K03:W,G29:W,K05:W,G05:W --refresh-count 0
python -m stowage_assistant shop --monster 2 --round 10 --items K01:P,K05:P --pcap captures/live3.pcap --json

# 4. 外部键鼠自动购买与无碰撞摆盘（默认 --dry-run 预览，加 --execute 实际执行）
python -m stowage_assistant auto-shop --monster 2 --round 4 --gold 60 --items K01:G --shop G05:W,G07:W,G19:W,G08:W
python -m stowage_assistant auto-shop --monster 2 --round 4 --gold 60 --items K01:G --shop G05:W,G07:W,G19:W,G08:W --execute --auto-refresh

# 5. 实时只读抓包 + 外部一键自动买/摆交互模式
python -m stowage_assistant live --monster 2 --round 4

# 6. 自动搜索并排行 3 只怪物的最强配装
python -m stowage_assistant meta --monster all --round 10 --budget 320 --save stowage_assistant/meta_builds_r10.json

# 7. 从抓包提取最新商店、金币、盘面快照与冷却
python -m stowage_assistant parse-pcap captures/live3.pcap
```
