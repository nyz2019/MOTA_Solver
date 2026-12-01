# 交接给本机 Windows 版 Antigravity 的极速拆塔提示词（无本地 Rust 环境适配 + 提速 5–10x 战术）

> 将下方代码块内的全部内容直接复制发送给本机 Windows 版 Antigravity。
> 请先将 `MOTA_Solver/scarlet/` 最新代码同步到本地项目。**本地无需安装 Rust**（默认直接兼容纯 Python；若想立享 50x+ 加速，可从 GitHub Actions `Build Precompiled scarlet_rs Extension` 下载预编译 `scarlet/_rust_core.pyd` 直接放入 `scarlet/` 目录即可自动生效）。

```markdown
# 任务目标：采用「整段宏连发 + 叠字零战斗拟合 + 自动走廊压缩」极速战术，快速打通《王女摇篮》剩余区域（东/南/北/下层 → 【权能之种】）

上一轮跨房重放已验证 `FastHudDecoder`（8.2ms，30/30 零误差）与 `GridTileScanner`（4.8ms，387 条贴图缓存）非常稳健，但在遗迹中层整体推进偏慢（卡了一个下午）。
**经排查，主要耗时并不在解码或算法，而在「每走 1 格都截一次 F12」「反复撞怪测试未验证特技」「手工拼多房间图」三处！**
本轮必须严格切换为以下 **4 项极速拆塔规范**，把单层探索+验技+求解+实机通关压到 **10–15 分钟内完成**。

---

## 一、绝对红线（保持不变）

1. **禁止破解与侵入**：严禁解密 PCK / `GDEC` `.save`、严禁读写内存或注入 DLL；
2. **保护用户原存档**：1–183 号手动存档及预览必须保持 0 字节改动（结束时 SHA-256 校验）；单步测试优先用 `A`/`Backspace` 撤回，备用槽仅允许 195–199；
3. **禁止猜测**：未 0 误差验证的怪物特技仍返回 `UNKNOWN`；
4. **回传不含版权资产**：仅打包纯文本 JSON / Python 插件 / 模板 / Markdown 报告。

---

## 二、本地无 Rust 环境说明（零配置自动兼容）

- 本机未安装 Rust，**不要在本地安装 `rustc`/`cargo`**；
- 同步最新 `scarlet/` 后，若 `scarlet/_rust_core.pyd` 不存在，`scarlet/solver.py` 会 100% 自动回退到纯 Python 精确求解器；
- 若用户已从 GitHub Actions 下载了预编译的 `scarlet/_rust_core.pyd` 放进本地 `scarlet/` 目录，则 `solve_exact` 会自动切换至 50x+ 原生 Rust 引擎（且支持超大地图的 `solve_cradle_beam_with_rust` 并行束搜索）。

---

## 三、4 大极速拆塔规范（务必严格执行，告别慢吞吞）

### 规范 1：整段宏按键连发 + 仅关键检查点截帧（减少 80% F12 耗时）
- **禁止每移动 1 格就截一次 `steam_f12`！**
- 使用新同步的 `scarlet.fast_hud.RoomGraphBuilder.build_compressed_room(...)`：
  - 进新房间只需截 **1 张全图** → `GridTileScanner` 自动切格 → `RoomGraphBuilder` 自动把空走廊压缩为 POI/路口图，并直接生成每条边对应的方向键宏 `macro_keys`（如 `["Right", "Right", "Down", "Down", "Down"]`）；
  - 执行路线时，把连续无弹窗移动直接按 **`90–110ms/步`** 批量连发；
  - **只在关键检查点截帧校验**（例如：进入新房间着陆点、核心战斗/技能释放后、最终终点），用 `FastHudDecoder` 8ms 验完立刻继续！

### 规范 2：优先用「地图显伤叠字 + 图鉴原文」零战斗拟合新特技
- 已证实地图显伤叠字与真实战斗战损 0 误差一致！
- 针对尚未验证的中层/东/南/北特技（`淬火之刃`、`虚张声势`、`盾牌格挡`、`焰火飞星`、`青年魔蝠` 25% 实机确认）：
  1. 先从图鉴确认公式原文（上一轮已抄录大部分，缺的仅补抄 `夜术士【焰火飞星】`）；
  2. **不需要反复走上去打死再撤回！** 在拾取宝石前后（如 `ATK 7->8`、`DEF 6->7`、`SHD 3->6->9`）直接从已截的房间全图读取该怪物的 **2–3 个不同属性叠字**即可一次性完成公式拟合与留出校验；
  3. 仅对疑似带战后特殊效果（如扣蓝/中毒/先手差异）的怪实机打 **1 次**并按 `A` 撤回确认即可！

### 规范 3：严格控制单次探索范围，按“房间 → 钥匙/机关 → 下层”闭环推进
- 不要在同一房间里无目的地做穷举 DFS 试探：
  - 先用 `GridTileScanner` 标出当前房间的**目标（封印法阵 / 权能祭坛 / 钥匙 / 门 / 下层楼梯）**；
  - 优先解除中层东房间 `[3,4]` 的 `4` 封印法阵或北房间 `[8,6]` 权能祭坛，明确通往【权能之种】的必经主线；
  - 跳过明显属于支线死胡同的超高战损精英怪（在 `world.json` 中标为 `excluded_unverified_entities` 或 `UNKNOWN`）。

### 规范 4：求解预算保护
- 无 Rust 扩展的纯 Python 环境下，单次跨房图控制在 **≤ 35 个压缩宏观顶点**，并始终开启 `dominance_fn=cradle_dominance_key`（设置 `max_expansions=150_000`）；
- 若房间过多导致纯 Python 超过 15 秒，拆分为“阶段 A（拿到关键钥匙/解封印）→ 阶段 B（直达下层/权能之种）”两段连续求解并做实机拼接验证。

---

## 四、本轮交付物（打包为 `scarlet_cradle_turbo_handoff.zip` 回传）

仅打包 `turbo_out/`：
1. `turbo_out/cradle_rules.py`（补全 0 误差验证的新特技：`淬火之刃` / `虚张声势` / `盾牌格挡` / `青年魔蝠 25%` / `焰火飞星` 等，未验证项仍诚实返回 `UNKNOWN`）
2. `turbo_out/cradle_turbo_observations.json`（新特技的叠字+实机校验样本）
3. `turbo_out/cradle_turbo_world.json` & `turbo_out/cradle_turbo_plan.json`（`RoomGraphBuilder` 自动压缩后的多房间/下层图与最优路线）
4. `turbo_out/tile_registry.json`（增量更新后的跨房贴图缓存）
5. `turbo_out/TURBO_REPORT.md`（记录：本轮总耗时、F12 截帧次数降幅、新特技 0 误差矩阵、实机宏连发检查点误差表、以及 1–183 号原存档 SHA-256 0 字节改动结论）
```
