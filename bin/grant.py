#!/usr/bin/env python3
"""签发 §3.1 临时归属：把一条授权写进 <laneDir>/grants.json。

    grant.py <车道号> <路径> --reason <为什么> [--ref <消息文件名>]
    grant.py --list

由 guard.sh grant 调用。**只写工作区**——闸从 HEAD 读授权，所以仲裁车道写完还要提交，
和「改归属表 → lint → 提交」是同一个节奏。这不是多余的一步：工作区和索引全体共用、
谁都能写，能在本地生效的授权等于没有授权。

授权的消费不靠时钟也不靠文件内容，靠提交信息里的 `Parallel-Grant: <id>` trailer——
commit-msg 钩子会自动补上。用掉一次就自动收回，没有人需要记得去销账。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pa_config  # noqa: E402


def head_sha(root: Path) -> str:
    proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def main() -> int:
    ap = argparse.ArgumentParser(prog="guard.sh grant", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("lane", nargs="?", help="被授权的车道号")
    ap.add_argument("path", nargs="?", help="被授权的**精确**路径（不接受通配）")
    ap.add_argument("--reason", default="", help="为什么是这个车道（§3.1 的判据）")
    ap.add_argument("--ref", default="", help="留证的消息文件名，例如 2026-09-02-I-A-致-G-申请.md")
    ap.add_argument("--list", action="store_true", help="列出工作区里的授权及其状态")
    args = ap.parse_args()

    cfg = pa_config.load()
    root, lane_dir = cfg.root, cfg["laneDir"].rstrip("/")
    grants_path = root / lane_dir / pa_config.GRANTS_FILE

    try:
        existing = pa_config.load_grants(root, lane_dir, revision=None,
                                        lane_pattern=cfg["laneIdPattern"],
                                        rules_file=cfg["rulesFile"])
    except pa_config.GrantsError as exc:
        return fail(f"{grants_path} 无效：{exc}\n  先修好它再签发。")

    if args.list:
        if not existing:
            print(f"{grants_path.relative_to(root) if grants_path.exists() else grants_path}：没有授权")
            return 0
        for g in existing:
            state = "已消费" if pa_config.grant_consumed(root, g) else "生效中"
            print(f"  [{state}] {g['lane']:10} {g['path']}")
            print(f"            id={g['id']}  ref={g.get('ref') or '（无，§3.1 要求留证）'}")
        return 0

    if not args.lane or not args.path:
        ap.print_usage(sys.stderr)
        return fail("要同时给出车道号与路径")
    if not args.reason.strip():
        return fail("--reason 是必填的：§3.1 批准的判据是「申请方是否已经是该缺陷所在机制的写者」，"
                    "把它写下来")

    # 只去掉一个明确的 "./" 前缀。用 lstrip("./") 是错的——它按字符集剥离，
    # 会把 ".github/workflows/ci.yml" 变成 "github/workflows/ci.yml"，
    # 于是授权落在一个不存在的路径上，而硬规则那条防线看起来「通过」了。
    lane, path = args.lane, args.path
    while path.startswith("./"):
        path = path[2:]
    if not re.match(cfg["laneIdPattern"], lane):
        return fail(f"「{lane}」不匹配本项目的车道号形状 {cfg['laneIdPattern']}")
    if any(ch in path for ch in "*?["):
        return fail("路径必须精确到文件：临时归属是给一个具体文件开的口子，不是给一片目录")
    if path == ".git" or path.startswith(".git/"):
        return fail("不能授权 .git/ 下的路径")
    if path in pa_config.protected_paths(lane_dir, cfg["rulesFile"]):
        return fail(f"不能授权 {path}：它定义了「谁能发授权、谁拥有什么」，"
                    f"授出去等于把签发权本身授出去")

    for g in existing:
        if g["path"] == path and not pa_config.grant_consumed(root, g):
            return fail(f"{path} 已经有一张生效中的授权（给 {g['lane']}，id {g['id']}）。\n"
                        f"  §3.1 要求同一文件同一时刻只批一个。要改批给别人，先删掉那一条。")

    entry = {
        "id": str(uuid.uuid4()),
        "lane": lane,
        "path": path,
        "reason": args.reason.strip(),
        "ref": args.ref.strip(),
        "since": head_sha(root),
    }
    payload = {"version": pa_config.GRANTS_VERSION, "grants": existing + [entry]}
    grants_path.parent.mkdir(parents=True, exist_ok=True)
    grants_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    rel = grants_path.relative_to(root)
    print(f"已写入 {rel}：{path} → {lane}（id {entry['id']}）")
    if not entry["ref"]:
        print("  提示：没有 --ref。§3.1 的留证在消息文件里，grants.json 只是执行层，"
              "而它的条目是会被清理的。")
    print()
    print("还没有生效——闸从 HEAD 读授权。提交它：")
    # 第一次签发时 grants.json 还没被跟踪，`commit -- <路径>` 认不出未跟踪文件
    # （协作规则 §8 的老坑），所以这里始终把 add 一起给出来。
    print(f"    git add {rel} && git commit -m \"批准 {lane} 临时修改 {path}\" -- {rel}")
    print(f"然后告诉 {lane}：它下一次提交 {path} 就会被放行，且**只放行一次**。")
    return 0


def fail(msg: str) -> int:
    print(f"guard.sh grant: {msg}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
