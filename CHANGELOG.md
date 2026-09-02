# 变更记录

## 0.1.0 · 2026-09-02

从 RedWar 项目的 `dev/parallel/`（协作规则、broker、待命循环、模板）与 `Tools/parallel-guard/`（归属闸）提取并去项目化。

**工具**
- `init.py` 接入器：渲染模板、拷贝或链接 `bin/`、写 `AGENTS.md` 片段与 Cursor 规则；幂等，不覆盖已存在的模板产物。
- `broker.py`：令牌名单、端口、租约、状态目录来自 `parallel.json`；DataPart 类型前缀改为 `lane.`；新增 `lane.mail.peek`；重复 `acquire` 真正续租；端口被占时给出可操作的提示；**按 `data.project` 拒绝别的项目误连过来的请求，拒绝发生在分发之前、不落状态**。
- `a2a`：环境变量改为 `PARALLEL_*`；降级提示里的目录、仲裁车道名来自配置；新增 `peek`；每个请求带 `project`；`up` 打印对方项目名。
- `init.py`：未给 `--port` 时按项目名哈希在 8700–8999 里取端口，同机多项目不再都落在 8765。
- `ownership.py` / `guard.sh`：代码前缀、顶级目录、硬规则、横跨阈值、仲裁车道软拦全部配置化；模式改为 `hook / review / map / verify / install-hook / selftest`。
- `selftest.sh`：在临时仓库里用合成归属表跑 22 个用例，不再依赖任何具体项目。

**验证**
- 用 `examples/redwar.parallel.json` 对 RedWar 真实仓库（930 个文件）跑 `map`，输出与 RedWar 内嵌闸逐字节一致。

**文档**
- README、SKILL.md、通俗版、快速上手、速查卡、仲裁车道手册、归属表指南、故障排查、架构图（8 张 Mermaid）、设计原理、接入规范、协议、术语表、三份范例（职责 / 台账 / 消息）。
