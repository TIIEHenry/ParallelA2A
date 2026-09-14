[English](../examples/ledger-I-OVEN.md) | 简体中文

---

# 车道 `I-OVEN` · 烤炉温度曲线与出炉事件

> 这是一份**交付后**的台账范例，展示各段该写成什么样、写到什么粒度。真实项目里它在 `dev/parallel/车道/I-OVEN.md`，只有 `I-OVEN` 写。

规则见 [并行车道协作规则](../../templates/协作规则.md)。本文件只有本车道写。

| 项 | 值 |
| --- | --- |
| 开工 commit | `3f9c1e2` |
| 状态 | 已交付（待命循环中） |
| 持有令牌 | 无 |

## 目标

落地 T-012 温度曲线、T-013 出炉事件（见 [职责](职责-I-OVEN.md)）。`I-SHOP` 的 T-021 在等 `on_baked` 签名。

## 计划

| # | 步骤 | 涉及文件 | 状态 |
| --- | --- | --- | --- |
| 1 | 报到、建台账、读 §2 规格 | 本文件 | done |
| 2 | 定 `on_baked(loaf: Loaf) -> None` 签名并广播 `I-SHOP` | `src/oven/bake.py` 顶部注释 | done（09:12 已 `a2a send`） |
| 3 | `BakeProfile` 数据结构 + `MAX_STAGES = 4` | `src/oven/profile.py` | done |
| 4 | `bake()` 分段执行 + `on_stage` | `src/oven/bake.py` | done |
| 5 | 三条标准曲线测试 + 反例 | `tests/oven/test_bake.py` | done（6 用例，本地跑过，全绿） |
| 6 | `Loaf` 加 `baked_at` 字段（需结构令牌） | `src/oven/loaf.py` | done（持有 09:31–09:38，已 release） |
| 7 | verify、提交、交付说明 | — | done（`a41b7c0`） |

## 决策记录

只记别人需要知道的取舍。

| # | 决策 | 一句理由 | 落点 |
| --- | --- | --- | --- |
| D-1 | `on_baked` 只带 `loaf` 一个参数，不带 `profile` | 柜台不关心怎么烤的；要的话从 `loaf.profile_id` 反查 | `bake.py` 顶部注释；已广播 `I-SHOP` |
| D-2 | 回调里的异常吞掉并 `log.warning`，不向上抛 | 规格 §2 原文；否则一个订阅者出错会打断整炉 | `bake.py::_emit` |
| D-3 | `MAX_STAGES` 保持 4，写成常量 | 等 `G` 裁决 6 段；改一处即可 | `profile.py` |
| — | 来信 `I-SHOP`/出炉回调的函数名 → 回复 D-1 | | `a2a send` 09:12 |
| — | 来信 `G`/`MAX_STAGES` 裁决为 6 → 改常量、补一条 6 段测试、提交 `c02d9ee` | 待命循环第 3 轮处理 | `profile.py`、`test_bake.py` |

## 阻塞

| 消息文件 | 等谁 | 我的临时处置 |
| --- | --- | --- |
| （无。`MAX_STAGES` 未阻塞——按 4 做，常量一处改） | | |

## 交付说明

- **落地了什么**：T-012 温度曲线（分段、`on_stage`）、T-013 出炉事件（`on_baked`）；`Loaf.baked_at`。
- **动过的文件**：`src/oven/{bake,profile,loaf}.py`、`tests/oven/test_bake.py`。
- **新增/改动的测试用例**：`test_bake.py` 6 条（3 条标准曲线 + 3 条反例：段数超限必须抛、温度为负必须抛、空 profile 必须抛）。本地 `pytest tests/oven` 全绿。
- **任务状态变更**（由 `G` 回写任务总表）：T-012 done、T-013 done。
- **需要 `G` 落进真相源的结论**：D-1 的签名写进 `docs/设计.md` §2；D-2 的「吞异常」已是规格原文，无需改。
- **留下的债**：`on_stage` 尚无订阅者，`I-SHOP` 若要用需另开任务；`baked_at` 用的是 `time.monotonic()`，若将来要持久化需换成 wall clock（发消息给 `G` 备案）。
