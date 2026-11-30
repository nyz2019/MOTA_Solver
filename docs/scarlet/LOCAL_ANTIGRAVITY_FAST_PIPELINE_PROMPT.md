# 交接给本机 Windows 版 Antigravity 的提示词（极速零 OCR 自动化接口 + 《王女摇篮》中层推进）

> 将下方代码块内的全部内容直接复制发送给本机 Windows 版 Antigravity。
> 请先将 `MOTA_Solver/scarlet/` 最新代码（`d316686` 及之后，新增 `scarlet/fast_hud.py`、`scarlet/cradle_rules.py` 与 `/api/scarlet/auto_step`）同步到本地项目。

```markdown
# 任务目标：切换为极速零 OCR 自动化流水线（`FastHudDecoder` + `GridTileScanner` + `auto_step`），全自动推进《王女摇篮》中层并完成闭环求解

上游已完成极速自动化接口改造（`scarlet/fast_hud.py`、带精确 Pareto 剪枝的 `scarlet/solver.py`、`scarlet/cradle_rules.py` 及 `POST /api/scarlet/auto_step`）。
本轮**严禁再使用“每走一步都触发人工/模型慢速看图或通用 OCR”的笨重流程**，请改用纯像素模板 + 贴图哈希 + 缓存注册表的毫秒级自动化流水线，将《王女摇篮》推进至**中层（及后续楼层）**的规则补全与精确求解。

---

## 一、绝对红线（保持不变）

1. **禁止破解与侵入**：严禁解密 PCK / `GDEC` `.save`、严禁读写内存或注入 DLL；
2. **保护用户原存档**：1–183 号手动存档及预览必须保持 0 字节改动（结束时跑 SHA-256 复核）；单步实验优先用 `A`/`Backspace` 撤回，备用槽仅允许 195–199；
3. **禁止猜测**：任何未在图鉴/对照实验中 0 误差验证的怪物特技或技能保持 `UNKNOWN`；
4. **回传不含版权资产**：仅回传纯文本 JSON / Python 插件 / 模板文件 / Markdown 报告。

---

## 二、先同步并启用极速接口（彻底替代逐帧看图 / OCR）

请先同步上游 `scarlet/` 最新文件，重点使用以下 3 个接口：

### 1. 一次性标定像素字模（`scarlet/fast_hud.py` -> `FastHudDecoder`）
- 仅需用你已有的 **5–8 张**带真值标签的无损截图（或 `motaSave*.png`），调用 `FastHudDecoder.fit_from_samples(...)` 自动提取 `0–9` 与 `/` 字模并持久化到 `fast_out/font_templates.json`；
- 之后**所有状态读取一律调用 `decoder.decode_frame(image)`**（纯内存 `<15ms/帧`、零 OCR、零模型 Token）；
- 注意：优先尝试用 `mss` / `dxcam` 内存直抓（避免 Steam F12 磁盘 IO 延迟）；若 `exebox` 隔离桌面下仅 `steam_f12` 非黑屏，则保留 `steam_f12` 但**仅在状态变更点截帧，且截帧后直接交给 `FastHudDecoder` 和 `GridTileScanner` 自动解析，不再逐帧用大模型看图**！

### 2. 自动网格建图与跨层贴图缓存（`scarlet/fast_hud.py` -> `GridTileScanner`）
- 用 `GridTileScanner.scan_room(frame, cols=..., rows=...)` 在 ~45ms 内自动切分房间网格、计算每个格子的 4-bit 感知哈希并聚类所有相同贴图；
- 维护持久化的 `fast_out/tile_registry.json`（`tile_hash -> {label, kind, meta}`）：
  - 已知贴图（地板、墙、黄/蓝/红门、钥匙、血瓶、宝石、已登录怪物）**O(1) 自动识别生成 `world.json`**；
  - **仅当出现 `unknown_tile_hashes`（从未见过的新贴图）时**，才对这 1 个新贴图做一次识别/图鉴查询并注册进 `tile_registry.json`，后续跨层全部自动复用。

### 3. 求解加速与统一门控接口
- 调用 `solve_exact(world, rules, initial_state=s0, objective="min_hp_then_steps", dominance_fn=cradle_dominance_key)` 开启已证明无损的 Pareto 支配剪枝（节点数减半，2x+ 加速）；
- 可选启动本地 `scarlet/companion.py --serve` 并通过 `POST /api/scarlet/auto_step` 走标准 HTTP 闭环。

---

## 三、本轮业务目标：用极速流水线打通《王女摇篮》中层

1. **字模与贴图注册表冷启动**：
   - 生成 `fast_out/font_templates.json` 与 `fast_out/tile_registry.json`，并在本地实测报告 `FastHudDecoder` 的单帧毫秒耗时与准确率、`GridTileScanner` 的新旧贴图命中率；
2. **补全中层已抄录怪物特技的 0 误差公式**（基于上一轮图鉴已抄录的官方说明，每种只需 2–3 组对照实测 + `A` 撤回）：
   - `枯朽腐骨`（受地图技能伤害 `+25%`）
   - `虚张声势`（满血攻 `+30%`）
   - `淬火之刃`（破防每次额外 `+5` 伤）
   - `盾牌格挡`（物伤减免 `3 + 25%防御`）
   - 若遇到 `夜术士【焰火飞星】`，先翻图鉴补抄官方说明再做 2 组实测；
3. **自动扫描并求解《王女摇篮》中层**：
   - 用 `GridTileScanner` 自动扫描中层房间生成 `fast_out/cradle_mid_world.json`；
   - 更新 `fast_out/cradle_rules.py` 加入上述 0 误差已验证特技；
   - 运行 `solve_exact(..., dominance_fn=cradle_dominance_key)` 求出中层最优路线 `fast_out/cradle_mid_plan.json`（要求 `optimal_proven=True, replay_valid=True`），并做实机闭环重放校验（全程用 `FastHudDecoder` 自动核对检查点 HP/MP/属性误差为 0）。

---

## 四、交付物（打包为 `scarlet_fast_cradle_handoff.zip` 回传）

仅打包 `fast_out/`：
1. `fast_out/font_templates.json` & `fast_out/tile_registry.json`（可跨关复用的字模与贴图缓存）
2. `fast_out/cradle_mid_observations.json`（中层新增特技 0 误差对照样本）
3. `fast_out/cradle_mid_world.json`（`GridTileScanner` 自动生成的拓扑数据）
4. `fast_out/cradle_rules.py` & `fast_out/cradle_mid_plan.json`（升级后的规则插件与求解结果）
5. `fast_out/FAST_PIPELINE_REPORT.md`（记录：解码毫秒耗时、贴图缓存命中率、中层各特技 0 误差验证表、实机重放误差表、以及 1–183 号原存档 0 字节改动 SHA-256 结论）
```
