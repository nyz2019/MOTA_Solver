# 交接给本机 Windows 版 Antigravity 的完整提示词

> 将下方代码块内的全部内容直接复制发送给本机 Windows 版 Antigravity（工作目录为仅包含《绯红编年史》游戏与存档的隔离文件夹，Steam 已处于离线模式）。

```markdown
# 任务目标：在本地 Windows（Steam 离线模式）通过硬件扫描码驱动 + 无损截帧看图，自动采集《绯红编年史》机制观测包

你现在运行在本地 Windows 环境下，工作目录仅包含《绯红编年史 ~ Chronicle of Scarlet ~》（`ChronicleOfScarlet.exe`）及用户存档目录，Steam 已切换至离线模式。
你的任务是编写并运行一个极轻的本地 Python 窗口控制与无损截帧脚本，利用你自带的**终端执行 + 直接看图能力**，自动采集该游戏（优先一个**固定开局的挑战模式**关卡）的真实“操作前/操作后”状态差分，输出结构化 JSON 观测包 `handoff_out/`，供上游 `MOTA_Solver/scarlet/rule_learner.py` 自动拟合精确战斗与技能规则。

---

## 一、绝对红线（必须严格遵守）

1. **禁止破解与侵入**：严禁解密 `ChronicleOfScarlet.exe` 内嵌 PCK、严禁解密 `GDEC` `.save` 文件、严禁读写游戏进程内存或注入 DLL。
2. **保护用户原始存档**：
   - 任何操作前，先只读备份用户的存档目录；
   - 单步受控实验**优先使用游戏官方自带的 `A` / `Backspace` 撤回键**（支持连撤最多 50 次关键操作：战斗、开门、释放技能），零存档污染；
   - 若需手动存/读档，只允许使用空闲高编号槽（195–199），**严禁覆盖用户原有 1–183 号手动槽与自动槽**。
3. **禁止猜测**：未从截图中清晰读出的字段填 `null`，绝不脑补经典魔塔公式或虚构技能效果。
4. **回传包不含版权资产**：最终打包的 `scarlet_local_handoff.zip` 只包含 `handoff_out/` 下的纯文本 JSON/Markdown（不含 EXE/DLL/PCK/加密 `.save` 或大批量游戏原图）。

---

## 二、解决 Godot 4 输入无响应的关键技术规范（务必按此实现）

此前通用 Computer Use / 虚拟键发给 Godot 4.2.1 窗口无响应，请**不要**使用普通 `pyautogui` 瞬时按键，而是按以下规范写一个本地脚本 `win_driver.py`（仅需 `pip install mss pillow pywin32`）：

1. **按 PID 绑定 HWND 并聚焦客户区**：
   - 找到 `ChronicleOfScarlet.exe` 的主窗口 HWND，获取客户区屏幕坐标（`win32gui.GetClientRect` + `ClientToScreen`）；
   - 发送按键前调用 `SetForegroundWindow`（必要时轻点一次客户区安全空白处确保焦点在游戏内）。
2. **必须使用 `ctypes` 调用 `user32.SendInput` 发送硬件扫描码（`KEYEVENTF_SCANCODE = 0x0008`）**：
   - 方向键（`↑↓←→`）必须额外附带 `KEYEVENTF_EXTENDEDKEY = 0x0001`（常用扫描码：`Up=0x48`, `Down=0x50`, `Left=0x4B`, `Right=0x4D`, `Space=0x39`, `Q=0x10`, `W=0x11`, `E=0x12`, `R=0x13`, `F=0x21`, `A=0x1E`, `S=0x1F`, `D=0x20`, `Z=0x2C`, `X=0x2D`, `G=0x22`, `Tab=0x0F`, `Esc=0x01`, `Backspace=0x0E`）；
   - **每次按键按下后必须保持 `60–80ms` 再发送抬起（`KEYEVENTF_KEYUP = 0x0002`）**，防止被 Godot 帧循环漏检。
3. **第一步必须先跑 3 秒输入自检**：
   - 截取游戏客户区无损 PNG（`before.png`）→ 发送一次 `Z`（角色转身）或 `X`（打开菜单再按 `Esc` 关闭）→ 等待 `250ms` → 再截取 `after.png` → 对比两图中心区域像素差分；
   - 如果差分几乎为 0，立刻停止并提示用户**以管理员权限重启 Antigravity / 终端**（解决 Windows UIPI 权限隔离），不要盲跑后续流程。

---

## 三、利用你的多模态看图能力自动采集（无需折腾 OCR）

截下的无损 PNG 直接用你的文件查看工具（看图）精准读取数值与中文文本！
单步实验统一执行固定循环：
`截 before.png → 发按键 → 等画面稳定(350ms) → 截 after.png → 发 A 撤回 → 确认回到 before 状态`

按 P0 优先级依次采集：

1. **固定开局挑战模式建档**：
   - 进入一个固定开局的挑战模式关卡（例如《绯染灾变》或当前可直接进入的挑战关）；
   - 按 `X` 打开角色/装备/天赋/技能详情页截帧，直接看图抄录：**关卡名、角色名、固定武器/装备名、固定天赋名、`Q/W/E` 技能完整官方描述文本**，然后按 `Esc` 退出。
2. **E01–E03 普通战斗样本（至少 6–10 组，用于训练 + 留出验证）**：
   - 查看目标怪物属性面板（记录精确 `hp`, `attack`, `defense`, `speed`, `traits` 特殊技能原词）及地图上的战损叠字 `observed_overlay_raw`；
   - 走上去触发战斗，记录战前/战后英雄的 `hp.current/max`、`second_bar.current/max`（MP 与战后回魔量）、`aux_gauge.value/percent_display`（血池）、以及 `attack/defense/shield/speed`（effective）；
   - 尽量覆盖不同攻防/护盾/速度的怪物，以及至少 1 组拾取宝石属性变化后再打同一怪物的对照；打完按 `A` 撤回。
3. **E08 过图地图技能 `Q` / `W` / `E`（每个可用槽位至少 2–3 组）**：
   - 分别对空地、相邻怪物、隔门/隔墙怪物（测 `W`）、直线怪物（配合 `Z` 转身测 `E` 推怪格数与伤害）释放，记录 MP 消耗、目标怪物掉血量、推怪格数、是否触发战后回魔，随后按 `A` 撤回。
4. **E04 / E05 / E09 门与钥匙、道具/宝石/药瓶、血池（`R`）与血点（`F`）**：
   - 各采集 1–2 组前后状态差分并按 `A` 撤回。

---

## 四、输出契约（100% 对接上游 `scarlet/rule_learner.py`）

在 `handoff_out/` 目录生成以下 3 个文件并打包为 `scarlet_local_handoff.zip`：

### 1. `handoff_out/transition_observations.json`
```json
{
  "schema_version": "1.0",
  "game_build": "21255699",
  "stage_name": "挑战模式名称",
  "fixed_loadout": {
    "character_id": "角色名",
    "weapon_name": "固定武器名",
    "equipment_names": ["装备1"],
    "talent_names": ["天赋1"],
    "map_skills": [
      {"slot": "Q", "name": "技能名", "mp_cost": 2, "raw_description": "官方描述"},
      {"slot": "W", "name": "技能名", "mp_cost": 1, "raw_description": "官方描述"},
      {"slot": "E", "name": "技能名", "mp_cost": 2, "raw_description": "官方描述"}
    ]
  },
  "observations": [
    {
      "observation_id": "OBS-B001",
      "experiment_id": "E02",
      "evidence": "observed",
      "controlled": true,
      "action": {"kind": "battle", "target_ref": "怪物名或坐标"},
      "enemy": {"name": "怪物名", "hp": 120, "attack": 35, "defense": 12, "speed": 10, "traits": []},
      "observed_overlay_raw": "地图战损叠字原文本",
      "before": {
        "hp": {"current": 3200, "max": 3200},
        "second_bar": {"current": 12, "max": 12},
        "aux_gauge": {"value": 6192, "percent_display": 193.5},
        "attributes": {
          "attack": {"effective": 78, "base": null, "base_cap": null},
          "defense": {"effective": 58, "base": null, "base_cap": null},
          "shield": {"effective": 202, "base": null, "base_cap": null},
          "speed": {"effective": 12, "base": null, "base_cap": null}
        },
        "resources": {"key_a": 12, "key_b": 2, "key_c": 0, "flower_icon": 3}
      },
      "after": {
        "hp": {"current": 3154, "max": 3200},
        "second_bar": {"current": 12, "max": 12},
        "aux_gauge": {"value": 6192, "percent_display": 193.5},
        "attributes": {
          "attack": {"effective": 78, "base": null, "base_cap": null},
          "defense": {"effective": 58, "base": null, "base_cap": null},
          "shield": {"effective": 202, "base": null, "base_cap": null},
          "speed": {"effective": 12, "base": null, "base_cap": null}
        },
        "resources": {"key_a": 12, "key_b": 2, "key_c": 0, "flower_icon": 3}
      },
      "effect_notes": "如：战后回魔+1 / 怪物被推2格 / 隔门击杀",
      "target_hp_delta": null,
      "pushed_tiles": null,
      "unknown_fields": []
    }
  ]
}
```
> 地图技能样本中，`action.kind` 填 `"cast_map_skill"`，并增加 `"skill_slot": "Q" | "W" | "E"`，补充 `target_hp_delta` 与 `pushed_tiles`。

### 2. `handoff_out/stage_snapshot.json`
记录该挑战模式初始可见房间的网格/邻接布局、初始角色属性、固定配装/天赋、以及可见怪物（含完整属性与特殊技能）、门、钥匙、道具、光环/小站的坐标。

### 3. `handoff_out/COLLECTION_REPORT.md`
说明：输入自检结果、总样本数、每项实验（E01–E09）完成与阻塞情况，以及确认原有 1–183 号存档文件字节未被修改的校验结论。
```
