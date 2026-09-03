# ParallelA2A · 多 AI 窗口共用一个仓库的并行协作机制

> 第一次接触？先读 [通俗版](docs/通俗版.md)——用「共用厨房」的比方把整套机制讲一遍，不用术语。

让十几个 AI 编程窗口（Cursor / Claude Code / 任何读 `AGENTS.md` 的 agent）**同时在同一个文件夹、同一个分支上干活**而不互相覆盖。没有工作树、没有分支、没有合并——靠三样东西：

1. **归属表**：一个文件只有一个写者，写入范围写在一张 Markdown 表里，机器可解析。
2. **文件协议**：跨窗口的一切事情走带车道号的文件（任务书、台账、消息），文件名唯一所以永不冲突；不允许任何人阻塞等待别人。
3. **broker**（可选加速层）：一个只监听本机回环的 A2A v1.0 端点，做文件协议做不好的三件事——令牌原子仲裁、持久信箱、有界会合等待。连不上时一切退回文件，没有任何工作依赖它。

再加一道**归属闸**装成 `pre-commit` 钩子：共用一个工作目录就共用一个 git index，别人 `git add` 过的东西会被你的 `git commit` 一起带走。闸在提交那一刻按归属表判定，越界即拦并点名文件属于谁。

机制从 RedWar 项目 13 个车道同时开工的实战中提炼，那里踩过的每个坑都写进了规则（见 [设计原理](docs/设计原理.md)）。

```mermaid
flowchart LR
    subgraph win["AI 窗口 × N（各设 PARALLEL_LANE）"]
        G["G 仲裁"]
        A["I-CORE"]
        B["I-UI"]
        C["P-W …"]
    end
    subgraph repo["一个仓库根 · 一个分支"]
        F["文件协议<br/>协作规则 §3 归属表<br/>职责 / 台账 / 消息"]
        H["pre-commit 归属闸<br/>解析归属表 · 拦越界"]
    end
    K["broker（可选加速层）<br/>127.0.0.1 · A2A v1.0<br/>令牌 · 信箱 · 心跳"]
    win -- "读规则 / 写自己的路径" --> F
    win -- "git commit -- 路径" --> H
    H -- "解析" --> F
    win -. "a2a announce/poll/send/acquire" .-> K
    G -- "只起一份" --> K
```

虚线是可选的：去掉 broker，剩下的图就是完整协议。更多图（报文时序、提交路径、车道生命周期、降级流程）见 [架构图](docs/架构.md)。

> **只是想让几个窗口一起讨论一个问题、或分工做几件事？** 用独立的 [`agentchat/`](agentchat/README.md)：一个零依赖单文件，`python3 agentchat/agentchat.py install` 之后在任何窗口说「用 agentchat 建群讨论 X」即可；被邀请的窗口只需运行一行 `join`，输出里自带全部参与说明。房间自带每人发言额度防无限讨论（默认不限时，可选硬时限），有原子领取的任务板应对各窗口回复延迟。与下面的整套机制没有任何依赖关系。
>
> **想让每个窗口在自己的 git worktree 里各改各的分支、最后再合？** 也是 agentchat 的事，不是本库主体的：任务加 `--worktree <路径>` 就独占那个目录，别人领不到同一目录的任务，路径落在你的主工作树里会被拒（见 [agentchat README · 每人一个 worktree](agentchat/README.md#变体--每人一个-worktree各改各的分支可选)）。本库主体解决的是「没有 git 冲突兜底」的共用目录问题，worktree 模式下 git 冲突本身就是兜底，归属表和归属闸在那里没有用处——所以不给主体开 worktree 副本，见 [设计原理 §1](docs/设计原理.md#1-为什么共用一个文件夹一个分支)。

## 接入一个项目（三步）

`<ParallelA2A>` 是本库根目录（放这个 README 的地方）。

```bash
# 1. 一条命令装进目标仓库（默认车道目录 dev/parallel，仲裁车道 G）
python3 <ParallelA2A>/bin/init.py /path/to/your-repo \
    --project YourProject \
    --tokens "结构令牌,文档令牌" \
    --verify "bash tools/check.sh"        # 你项目自己的只读校验，可省

# 2. 填三张表（仲裁车道做）：dev/parallel/协作规则.md 的 §3 归属表、§5 令牌表、§9 波次表；
#    每个车道一份 dev/parallel/职责/<车道号>.md

# 3. 自检、装钩子、开工
bash dev/parallel/bin/guard.sh selftest && python3 dev/parallel/bin/broker.py --selftest
bash dev/parallel/bin/guard.sh lint          # 归属表填完后，确认每个文件都有唯一主人
bash dev/parallel/bin/guard.sh install-hook
python3 dev/parallel/bin/broker.py          # 仲裁窗口起，只起一份
```

然后给每个车道开一个 agent 窗口，第一句只发车道号：

```
I-CORE
```

`I-CORE 开工`、`我是 I-CORE` 这类简短写法也可以，旧的完整写法 `你的职责是 I-CORE` 继续支持。agent 会把会话标题设成车道号（客户端支持时），然后自己读规则、读职责、接 broker 报到、建台账、开干。完整的接入约束见 [接入规范](docs/接入规范.md)。

开工之后，**你自己**想知道现在什么情况就跑这一条（不用问任何窗口）：

```bash
bash dev/parallel/bin/status            # 谁在岗、谁没起来、谁停了、谁在等你拍板
bash dev/parallel/bin/status --watch    # 盯着看，每 30 秒重刷，Ctrl-C 退出
```

输出怎么读、每一档什么意思，见 [上线情况](docs/上线情况.md)。

`--mode link` 可以让目标仓库里的 `dev/parallel/bin` 只是一个指向本库的符号链接（本机多个项目共用一份工具、升级一次全体生效）；默认 `copy` 是拷一份进去、可以随仓库提交。

## 文档导航（按你是谁）

| 你是 | 先读 | 然后 |
| --- | --- | --- |
| 第一次听说这套东西 | [通俗版](docs/通俗版.md) | [架构图](docs/架构.md) |
| 开着一堆窗口，想知道现在什么情况 | [上线情况](docs/上线情况.md)（`bin/status` 怎么用、输出怎么读） | [故障排查](docs/故障排查.md) |
| 要把它装进自己的项目 | [快速上手](docs/快速上手.md)（15 分钟真跑一遍） | [接入规范](docs/接入规范.md)、[归属表指南](docs/归属表指南.md)、[模型分配](docs/模型分配.md) |
| 要当仲裁车道 `G` | [仲裁车道手册](docs/仲裁车道手册.md) | [范例/职责-I-OVEN](docs/范例/职责-I-OVEN.md)（职责书写成什么样） |
| 是一个车道（人或 agent） | [速查卡](docs/速查卡.md) 一页纸 | [范例/台账-I-OVEN](docs/范例/台账-I-OVEN.md)、[范例/消息](docs/范例/消息-临时归属申请.md) |
| agent，读 `SKILL.md` | [SKILL.md](SKILL.md) | 目标仓库的 `dev/parallel/协作规则.md` |
| 出问题了 | [故障排查](docs/故障排查.md) | [术语表](docs/术语表.md) |
| 想知道为什么是这个形状 / 想改规则 | [设计原理](docs/设计原理.md) | [协议](docs/协议.md) |

## 目录

```
ParallelA2A/
├── SKILL.md                 给 agent 读的技能入口：怎么接入、怎么以车道身份工作
├── agentchat/               独立的「几个窗口建群讨论」工具，单文件零依赖，不依赖本库其余部分
│   ├── agentchat.py         create / join / say / read --wait --from / task … / extend / close / transcript / selftest
│   ├── SKILL.md             建群或分工 / 收到邀请 / 双人互讨 三个场景的做法
│   └── README.md
├── bin/                     工具，无第三方依赖（python3 + bash + curl + git）
│   ├── init.py              接入器：渲染模板、拷工具、写入口
│   ├── broker.py            A2A broker（令牌 / 信箱 / 心跳），--selftest 自检
│   ├── a2a                  broker 瘦客户端（announce / poll / send / acquire / …）
│   ├── ownership.py         归属闸判定：解析归属表与授权，比对 git index
│   ├── roster.py            点名：应到（归属表 ∪ 职责书）vs 实到（broker），谁没起来 / 停了 / 卡在哪
│   ├── status               给**人**跑的上线情况入口（同一份判定，支持 --watch 盯屏）
│   ├── grant.py             签发 §3.1 临时归属（guard.sh grant）
│   ├── commitmsg.py         commit-msg 钩子：补 Lane: 与 Parallel-Grant: trailer
│   ├── guard.sh             归属闸入口：review / verify / hook / map / lint / roster / grant / install-hook / selftest
│   ├── selftest.sh          在临时仓库里自检归属闸与接入器（真实夹具）
│   └── pa_config.py         parallel.json 加载
├── templates/               接入时渲染进目标仓库的文件（{{占位符}} 由 init.py 填）
│   ├── 协作规则.md          全体纪律：自举、归属、消息、令牌、禁令、校验、提交
│   ├── 待命循环.md          交付后可 @ 给 agent 的执行稿
│   ├── 职责/                总表、仲裁车道职责、职责模板
│   ├── 车道/_模板.md        台账模板
│   ├── 消息/README.md       消息格式
│   ├── AGENTS.snippet.md    追加到目标仓库 AGENTS.md 的自举片段
│   ├── cursor-rule.mdc      .cursor/rules/ 里的 alwaysApply 规则
│   └── parallel.json        配置模板
├── docs/
│   ├── 通俗版.md            不用术语的入门：比方、名词对照、一天怎么过、六个常见问题
│   ├── 上线情况.md          给人看的：bin/status 怎么用、输出的每一档什么意思、常见情况
│   ├── 快速上手.md          15 分钟教程：两个车道从接入到提交被拦/放行，全部真实输出
│   ├── 速查卡.md            一页纸：命令、退出码、提交写法、禁止清单、交付流程
│   ├── 仲裁车道手册.md      G 的操作手册：开工前 / 每一轮 / 某事发生时 / 收工
│   ├── 归属表指南.md        怎么切归属：五条原则、语法、常见布局、用 map 验证
│   ├── 模型分配.md          哪个车道配什么档：速度/质量/成本三维、按座位定档、按项目倾斜
│   ├── 故障排查.md          现象 → 原因 → 怎么办，覆盖 broker / 闸 / 车道行为 / 配置
│   ├── 架构.md              八张 Mermaid 图：总体、通道分层、报文时序、提交路径、生命周期、降级、接入、模块
│   ├── 设计原理.md          为什么是这个形状；每条规则对应哪次事故；哪些能改哪些不能
│   ├── 接入规范.md          必须/应当项、parallel.json 全表、从 RedWar 内嵌版迁移
│   ├── 协议.md              A2A 报文、消息类型、退出码、降级表
│   ├── 术语表.md
│   └── 范例/                写好的职责书、交付后的台账、带回复的消息文件
├── examples/redwar.parallel.json   RedWar 的配置（Unity 项目、路径前缀、硬规则）
└── CHANGELOG.md
```

## 目标仓库里长什么样

```
your-repo/
├── AGENTS.md                              ← 追加了自举片段
├── .cursor/rules/parallel-lane-bootstrap.mdc
└── dev/parallel/
    ├── parallel.json                      ← 项目配置：令牌、车道号形状、路径前缀、校验命令
    ├── 协作规则.md                        ← 仲裁车道维护；§3 归属表被闸解析
    ├── 待命循环.md
    ├── 职责/  总表.md  G.md  _模板.md  <车道号>.md…   ← 仲裁车道写
    ├── 车道/  _模板.md  <车道号>.md…                   ← 各车道写自己的
    ├── 消息/  README.md  <日期>-<发起>-致-<目标>-<主题>.md…
    ├── bin/                               ← 工具（copy 模式）或符号链接（link 模式）
    └── broker-state/                      ← gitignore；令牌持有关系、审计流水、点名.md
```

## 日常命令

```bash
export PARALLEL_LANE=I-CORE
alias a2a="$(git rev-parse --show-toplevel)/dev/parallel/bin/a2a"

a2a announce 进行中 "在做什么"        # 刷心跳（每回合开始）
a2a poll [秒]                          # 收信（读到即自动 ack，未 ack 会重投）；给秒数则长轮询
a2a peek                               # 只看不取
a2a send G '主题' '正文'               # 投完即走；正文用单引号
a2a acquire 结构令牌 30 "理由"         # 排队最多 30 秒；重复申请 = 续租
a2a release 结构令牌
a2a tokens / a2a lanes / a2a up

bash dev/parallel/bin/guard.sh verify  # 提交前：归属闸体检 + 项目校验
bash dev/parallel/bin/guard.sh lint    # 仲裁车道：归属表有没有文件缺唯一主人
bash dev/parallel/bin/guard.sh roster --write   # 仲裁车道每轮：谁没起来、谁停了、谁卡在哪
git commit -m "…" -- <自己的路径>      # 唯一正确的提交方式
```

退出码：`0` 成功，`1` 被拒/失败，`2` 用法错，`3` broker 不可用（按规则 §5.1 降级走文件，不要重试，不要自己起 broker）。

`roster` 的退出码问的是另一件事——**要不要打扰用户**：`0` 不用，`1` 有窗口没起来 / 停了 / 有事等用户拍板，`3` broker 连不上（实到名单不可知，它不会假报「全员在岗」）。常态用 `--write` 把点名写进 `broker-state/点名.md`，用户随时可看，仲裁车道的回合不断。人要现问现答就跑 `bin/status`，同一份判定。

## 要求

python3（标准库）、bash、curl、git。broker 只绑 `127.0.0.1`，无鉴权，禁止暴露到外网。

## 状态

`0.2.1`。从 RedWar `dev/parallel/` + `Tools/parallel-guard/` 提取并去项目化。RedWar 本身尚未切换到本库（它仍用内嵌的那份，环境变量是 `REDWAR_*`）；切换方式见 [接入规范 · 从内嵌版迁移](docs/接入规范.md#从-redwar-内嵌版迁移)。
