---
name: parallel-a2a
description: 多个 AI 窗口共用同一个仓库、同一个分支并行开发的协作机制。用于（1）把机制接入一个新项目；（2）用户说「你的职责是 <车道号>」时以车道身份工作；（3）用户 @ 待命循环文件时进入半常驻等待。
---

# ParallelA2A 技能

本文件所在目录就是本库根，下文的 `bin/`、`docs/`、`templates/` 都相对它。三种触发场景，各自的动作不同。

## 场景 A：用户要把机制接入某个项目

用户会说「接入 ParallelA2A」「让这个项目支持多窗口并行」之类。做：

1. 确认目标仓库根路径、项目名、令牌名单（问不到就用默认：`结构令牌,文档令牌`）、项目已有的只读校验命令（没有就留空）。
2. 跑接入器：

   ```bash
   python3 <本库根>/bin/init.py <仓库根> --project <名> --tokens "<A,B>" --verify "<命令>"
   ```

   不要手抄模板文件——接入器会渲染占位符并保护已存在的文件。接入器只能从本库根跑：它靠自身位置找 `templates/`，所以目标仓库里的 `bin/` 刻意不含 `init.py`。
3. 读 `docs/接入规范.md`，按「接入方必须做的事」逐条落：
   - 填 `dev/parallel/协作规则.md` §3 归属表（每个车道一行，每个文件要有唯一的 canonical owner，形状要能被闸解析）；
   - 若代码集中在某前缀下，写 `parallel.json` 的 `ownership.codePrefix` 与 `ownership.topLevel`；
   - 填 §5 令牌表、§9 波次表；
   - 每个车道写 `dev/parallel/职责/<车道号>.md`，登记进 `职责/总表.md`。
4. 跑 `bash dev/parallel/bin/guard.sh selftest`、`python3 dev/parallel/bin/broker.py --selftest`、`bash dev/parallel/bin/guard.sh map`（普查有没有源文件掉在表外）、`bash dev/parallel/bin/guard.sh lint`（归属表有没有歧义）。
5. 装钩子 `bash dev/parallel/bin/guard.sh install-hook`。
6. 用显式路径提交接入产物（接入器最后一行打印了命令）。

## 场景 B：用户说「你的职责是 `<车道号>`」

这是车道分派。**不要反问，不要在这里读本文件的其余部分**——立刻打开目标仓库的 `dev/parallel/协作规则.md`（车道目录以该仓库 `parallel.json` 的 `laneDir` 为准），按其 §0 六步自举。核心纪律三句话：

- 只写归属表分给你那一行的路径，范围外一个字节都不许改。
- 跨车道的事走文件（`<laneDir>/消息/`）或 broker（`a2a send`），投完即走，绝不阻塞等待别人。
- 提交只用 `git commit -m "…" -- <自己的路径>`；禁止 `git add -A` / `git add .` / `git commit -a`；绝不 `stash` / `checkout` / `reset` / `restore` / `clean`。

broker 客户端：`export PARALLEL_LANE=<车道号>`，`alias a2a="$(git rev-parse --show-toplevel)/<laneDir>/bin/a2a"`（`<laneDir>` 读仓库 `parallel.json`，默认 `dev/parallel`；下文的 `dev/parallel/` 都指它）。退出码 3 表示 broker 不在，按规则 §5.1 降级走文件，不要重试，不要自己启动 broker。

交付后不下线：进入协作规则 §4.1 的待命循环（`a2a announce` + `a2a poll 90`）。

## 场景 C：用户把 `待命循环.md` @ 给你

用户不在窗口前。**第一个动作就是工具调用，不要回话。** 按那份文件执行：`announce` → `poll 90`（终端阻塞预算填 100 秒）→ 有信处理 / 无信做一件自主任务 → 回到 `announce`。任何面向用户的文字都等于结束回合。

## 适用范围（判断「该不该用这套」）

放弃 worktree 与分支换来即时可见性，这个取舍成立需要**四个前置条件同时满足**，缺一个就不该用：

1. **可信**——全部窗口是协作的，不设防越权。`lane` 是自报的，`PARALLEL_GUARD=off` 谁都能用，归属闸拦的是「忘了写路径」而不是「有人想绕」。
2. **同机**——broker 只绑回环、没有鉴权，不能跨机器。
3. **路径可拆**——任务能切成两两不重叠的路径。两个车道必须改同一个文件时，先拆文件再接入，否则归属表给不出唯一写者。
4. **构建无需隔离**——共用工作目录意味着共用构建产物。没有产物隔离的测试脚本时，测试只能归仲裁车道统一跑。

还要清楚它**不解决**什么：闸在提交那一刻判定，而覆盖发生在写文件那一刻——两个窗口同时编辑一个文件，工作区里就已经覆盖了，闸只能拦住「不能提交」。同理它没有合并与评审门禁，提交即上主分支，质量靠归属、校验命令和仲裁车道的集成测试。

工具全部无第三方依赖：python3 + bash + curl + git。
