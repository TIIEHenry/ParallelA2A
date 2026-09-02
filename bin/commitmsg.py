#!/usr/bin/env python3
"""commit-msg 钩子：给提交信息补 `Lane:` 与 `Parallel-Grant:` trailer。

    commitmsg.py <提交信息文件>

为什么必须是钩子而不是「文档要求大家手写」：
- `Parallel-Grant: <id>` 是临时归属的**消费凭据**。忘了写，那张授权就永远生效，
  §3.1 的「用一次就收回」退化成口头约定。
- pre-commit 看不到提交信息（那时它还没最终确定），所以这件事只能在 commit-msg 做。
- `Lane:` 让「这次提交是谁做的」留在历史里。设计原理 §3 记的那次事故——被扫走工作的
  车道反成嫌疑人，因为提交信息照着被扫的内容写——查起来靠的正是这个信息。

**绝不因为自己出错而挡住提交。** 这里只是补一行元数据，任何异常都放行：
一个会把人锁在门外的 trailer writer 比没有 trailer 糟得多。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pa_config  # noqa: E402


def staged_paths(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--no-renames", "-z"],
        cwd=root, capture_output=True, text=True,
    )
    return [p for p in proc.stdout.split("\0") if p]


def grant_trailers(root: Path, lane: str) -> list[str]:
    """本次提交要消费哪几张授权。

    配置从 HEAD 读，和闸完全同源——用工作区配置取 laneDir 的话，任何人改一下它就能让
    这里找不到 grants.json，于是 trailer 不写、授权不消费，变成永久授权。
    """
    cfg = pa_config.load_revision(root) or pa_config.load(root)
    grants = pa_config.load_grants(root, cfg["laneDir"], revision="HEAD",
                                   lane_pattern=cfg["laneIdPattern"],
                                   rules_file=cfg["rulesFile"])
    paths = set(staged_paths(root))
    out = []
    for g in grants:
        if g["lane"] == lane and g["path"] in paths and not pa_config.grant_consumed(root, g):
            out.append(f"{pa_config.GRANT_TRAILER}: {g['id']}")
    return out


def main() -> int:
    if len(sys.argv) < 2:
        return 0
    if os.environ.get(pa_config.ENV_GUARD) == "off":
        return 0
    target = Path(sys.argv[1])
    root = pa_config.repo_root()
    lane = os.environ.get(pa_config.ENV_LANE, "").strip()

    # —— 第一层：Lane:。纯元数据，出什么问题都放行 ——
    add: list[str] = []
    try:
        body = target.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"==> commit-msg：读不到提交信息（{exc}），本次跳过", file=sys.stderr)
        return 0
    if lane and f"{pa_config.LANE_TRAILER}: {lane}" not in body:
        add.append(f"{pa_config.LANE_TRAILER}: {lane}")

    # —— 第二层：Parallel-Grant:。它是授权的消费凭据，写不进去必须阻断 ——
    # 放行的后果不是「少一行元数据」，而是这张授权永远不会被收回：闸下次仍然认为它生效，
    # 「只放行一次」退化成永久授权。而 pre-commit 此刻已经放行过了，没有别的地方能兜住。
    fatal = ""
    if lane:
        try:
            for line in grant_trailers(root, lane):
                if line not in body and line not in add:
                    add.append(line)
        except Exception as exc:  # noqa: BLE001
            fatal = f"判断本次是否使用了临时归属授权时出错（{type(exc).__name__}: {exc}）"

    if not fatal and add:
        try:
            # trailer 段与正文之间要有一个空行，否则 `git interpret-trailers` 与各种
            # 工具都不会把它们当成 trailer。
            stripped = body.rstrip("\n")
            target.write_text(stripped + "\n\n" + "\n".join(add) + "\n", encoding="utf-8")
            for line in add:
                print(f"==> commit-msg：已补 {line}")
        except OSError as exc:
            if any(x.startswith(pa_config.GRANT_TRAILER) for x in add):
                fatal = f"写不进提交信息（{exc}）"
            else:
                print(f"==> commit-msg：补 {pa_config.LANE_TRAILER} 失败（{exc}），本次跳过",
                      file=sys.stderr)

    if fatal:
        print(f"==> commit-msg（拦截）：{fatal}", file=sys.stderr)
        print("    这次提交可能动用了临时归属授权，而消费凭据 "
              f"`{pa_config.GRANT_TRAILER}:` 没能写进提交信息。", file=sys.stderr)
        print("    放行的话那张授权永远不会被收回，「只放行一次」会变成永久授权。",
              file=sys.stderr)
        print(f"    修好之后重新提交；确实要跳过就 {pa_config.ENV_GUARD}=off。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
