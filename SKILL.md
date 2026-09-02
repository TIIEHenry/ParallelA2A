---
name: parallel-a2a
description: 多个 AI 窗口共用同一个仓库、同一个分支并行开发的协作机制。用于（1）把机制接入一个新项目；（2）用户说「你的职责是 <车道号>」时以车道身份工作；（3）用户 @ 待命循环文件时进入半常驻等待。
---

# ParallelA2A 技能

本库位于 `/home/clarence/Projects/ParallelA2A/`。三种触发场景，各自的动作不同。

## 场景 A：用户要把机制接入某个项目

用户会说「接入 ParallelA2A」「让这个项目支持多窗口并行」之类。做：

1. 确认目标仓库根路径、项目名、令牌名单（问不到就用默认：`结构令牌,文档令牌`）、项目已有的只读校验命令（没有就留空）。
2. 跑接入器：

   ```bash
   python3 /home/clarence/Projects/ParallelA2A/bin/init.py <仓库根> --project <名> --tokens "<A,B>" --verify "<命令>"
   ```

   不要手抄模板文件——接入器会渲染占位符并保护已存在的文件。
3. 读 `docs/接入规范.md`，按「接入方必须做的事」逐条落：
   - 填 `dev/parallel/协作规则.md` §3 归属表（每个车道一行，路径零重叠，形状要能被闸解析）；
   - 若代码集中在某前缀下，写 `parallel.json` 的 `ownership.codePrefix` 与 `ownership.topLevel`；
   - 填 §5 令牌表、§9 波次表；
   - 每个车道写 `dev/parallel/职责/<车道号>.md`，登记进 `职责/总表.md`。
4. 跑 `bash dev/parallel/bin/guard.sh selftest`、`python3 dev/parallel/bin/broker.py --selftest`、`bash dev/parallel/bin/guard.sh map`（普查有没有源文件掉在表外）。
5. 装钩子 `bash dev/parallel/bin/guard.sh install-hook`。
6. 用显式路径提交接入产物（接入器最后一行打印了命令）。

## 场景 B：用户说「你的职责是 `<车道号>`」

这是车道分派。**不要反问，不要在这里读本文件的其余部分**——立刻打开目标仓库的 `dev/parallel/协作规则.md`（车道目录以该仓库 `parallel.json` 的 `laneDir` 为准），按其 §0 六步自举。核心纪律三句话：

- 只写归属表分给你那一行的路径，范围外一个字节都不许改。
- 跨车道的事走文件（`dev/parallel/消息/`）或 broker（`a2a send`），投完即走，绝不阻塞等待别人。
- 提交只用 `git commit -m "…" -- <自己的路径>`；禁止 `git add -A` / `git add .` / `git commit -a`；绝不 `stash` / `checkout` / `reset` / `restore` / `clean`。

broker 客户端：`export PARALLEL_LANE=<车道号>`，`alias a2a="$(git rev-parse --show-toplevel)/dev/parallel/bin/a2a"`。退出码 3 表示 broker 不在，按规则 §5.1 降级走文件，不要重试，不要自己启动 broker。

交付后不下线：进入协作规则 §4.1 的待命循环（`a2a announce` + `a2a poll 90`）。

## 场景 C：用户把 `待命循环.md` @ 给你

用户不在窗口前。**第一个动作就是工具调用，不要回话。** 按那份文件执行：`announce` → `poll 90`（终端阻塞预算填 100 秒）→ 有信处理 / 无信做一件自主任务 → 回到 `announce`。任何面向用户的文字都等于结束回合。

## 这套机制的形状（给需要判断「适不适合」的场景）

适合：多个 agent 窗口、同一台机器、同一个仓库、任务能按**路径**切开（不同模块 / 不同文档 / 不同测试文件）。

不适合：两个人必须同时改同一个文件（先拆文件再接入）；跨机器（broker 只绑回环，没有鉴权）；需要代码评审门禁的合并流程（这套机制没有合并，提交即上主分支，质量靠归属、校验命令和仲裁车道的集成测试）。

工具全部无第三方依赖：python3 + bash + curl + git。
