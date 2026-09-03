#!/usr/bin/env python3
"""把 ParallelA2A 接入一个目标仓库。

    python3 init.py <目标仓库路径> [选项]

    --project NAME        项目名（默认取目录名）
    --lane-dir PATH       车道目录，相对仓库根（默认 dev/parallel）
    --arbiter LANE        仲裁车道号（默认 G）
    --tokens A,B,C        令牌名单（默认「结构令牌,文档令牌」）
    --verify CMD          提交前只读校验命令（默认空）
    --port N              broker 端口（默认按项目名哈希在 8700–8999 里取一个，避免多个项目都落在同一端口）
    --mode copy|link      工具怎么进仓库：copy 拷一份 bin/（默认，可提交进目标仓库）；
                          link 只放一个符号链接指向本库（适合本机多个项目共用一份工具）
    --force               覆盖已存在的模板产物（协作规则、职责、模板等——它们接入后归仲裁车道，慎用）
    --dry-run             只打印会做什么

做的事：
  1. 建 <lane-dir>/{职责,车道,消息}，写 parallel.json 与 .gitignore
  2. 把 bin/ 装到 <lane-dir>/bin/
  3. 渲染模板：协作规则、待命循环、台账模板、消息模板、职责总表、仲裁车道职责、职责模板
  4. 在仓库根 AGENTS.md 追加自举片段（没有就新建），写 .cursor/rules/parallel-lane-bootstrap.mdc
  5. 打印接下来要人做的事
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent
BIN = LIB / "bin"
TEMPLATES = LIB / "templates"
# 判断 AGENTS.md 是否已含自举片段用的标记。不能用项目名子串：一份写着「我们评估过 ParallelA2A
# 并否决了它」的 AGENTS.md 会被当成已接入而跳过追加，且 --force 也补不上。
MARKER = "<!-- ParallelA2A:bootstrap -->"

# 刻意不含 init.py：它靠 `__file__.parent.parent` 找 templates/，拷进目标仓库的
# <laneDir>/bin/ 之后那个位置是 <laneDir>/，模板不在那儿。用仓库内那份升级会先撞
# SameFileError（源与目标同一个文件）再撞模板缺失。升级只能从本库入口执行。
TOOL_FILES = ["a2a", "broker.py", "commitmsg.py", "grant.py", "guard.sh",
              "ownership.py", "pa_config.py", "roster.py", "status", "selftest.sh"]
PORT_RANGE = (8700, 8999)


def default_port(project: str) -> int:
    """按项目名稳定地选一个端口。同一台机器上多个项目各有各的 broker，
    都用 8765 的话第二个起不来，或者更糟——客户端连到别人的 broker。"""
    import hashlib
    digest = hashlib.sha1(project.encode("utf-8")).digest()
    span = PORT_RANGE[1] - PORT_RANGE[0] + 1
    return PORT_RANGE[0] + int.from_bytes(digest[:4], "big") % span


PLACEHOLDER_RE = re.compile(r"\{\{[A-Z_]+\}\}")


def render(text: str, ctx: dict[str, str]) -> str:
    for k, v in ctx.items():
        text = text.replace("{{" + k + "}}", v)
    leftover = sorted(set(PLACEHOLDER_RE.findall(text)))
    if leftover:
        raise RuntimeError(f"模板里有没替换的占位符：{leftover}")
    return text


def check_args(project: str, lane_dir: str, arbiter: str, tokens: list[str]) -> None:
    """入参校验。parallel.json 是渲染出来的，所以一个带引号的项目名会生成非法 JSON，
    而非法 JSON 会让 ownership.py 抛异常——装完之后仓库里每次提交都判不了。
    转义（下面的 *_JSON）解决了引号，这里再挡住那些无论怎么转义都不该放过的值。"""
    if not project.strip():
        sys.exit("--project 不能为空")
    if "\n" in project or "\r" in project:
        sys.exit("--project 不能含换行")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", arbiter):
        sys.exit(f"--arbiter 「{arbiter}」不是合法车道号：只允许字母数字与 . _ -，且不以符号开头。\n"
                 f"  它会进 laneIdPattern 正则与消息文件名，含空格或元字符会让归属表解析静默失准。")
    if not lane_dir:
        sys.exit("--lane-dir 不能为空")
    if Path(lane_dir).is_absolute() or ".." in Path(lane_dir).parts:
        sys.exit(f"--lane-dir 「{lane_dir}」必须是仓库内的相对路径，且不含 ..")
    if len(Path(lane_dir).parts) > 2:
        print(f"警告：--lane-dir 「{lane_dir}」深于两层，配置自动发现覆盖不到（门禁档也不看 PARALLEL_CONFIG）。"
              f"装钩子时必须带着它把路径钉进 git config：\n"
              f"  PARALLEL_CONFIG={lane_dir}/parallel.json bash {lane_dir}/bin/guard.sh install-hook\n"
              f"  a2a / broker 各窗口仍需 export PARALLEL_CONFIG={lane_dir}/parallel.json。")
    if not tokens:
        print("提示：未配置令牌（--tokens 为空）。没有令牌时协作规则 §5 整节不适用。")
    for t in tokens:
        if "`" in t or "\n" in t:
            sys.exit(f"令牌名「{t}」不能含反引号或换行：它要写进协作规则 §5 的 Markdown 表格。")


class Installer:
    def __init__(self, args: argparse.Namespace) -> None:
        self.root = Path(args.target).resolve()
        self.dry = args.dry_run
        self.force = args.force
        self.mode = args.mode
        lane_dir = args.lane_dir.strip("/")
        arbiter = args.arbiter
        tokens = [t.strip() for t in args.tokens.split(",") if t.strip()]
        project = args.project or self.root.name
        check_args(project, lane_dir, arbiter, tokens)
        port = args.port or default_port(project)
        a2a_dir = f"{lane_dir}/bin"
        self.lane_dir_rel = lane_dir
        self.a2a_dir_rel = a2a_dir
        self.arbiter = arbiter
        self.tokens = tokens
        self.ctx = {
            "PROJECT": project,
            "LANE_DIR": lane_dir,
            "A2A_DIR": a2a_dir,
            "ARBITER": arbiter,
            "PORT": str(port),
            # parallel.json 是按文本模板渲染的，所以进 JSON 的值必须自带引号并转义好；
            # 裸替换会让「项目名里有个引号」这种小事生成非法配置、装完无法提交。
            "PROJECT_JSON": json.dumps(project, ensure_ascii=False),
            "LANE_DIR_JSON": json.dumps(lane_dir, ensure_ascii=False),
            "ARBITER_JSON": json.dumps(arbiter, ensure_ascii=False),
            "LANE_ID_PATTERN_JSON": json.dumps(
                f"^({re.escape(arbiter)}|[A-Z]+-[A-Z0-9]+)$", ensure_ascii=False),
            "TOKENS_JSON": json.dumps(tokens, ensure_ascii=False),
            "VERIFY_JSON": json.dumps(args.verify or "", ensure_ascii=False),
            "TOKENS_TABLE": "\n".join(
                f"| `{t}` | <覆盖哪些改动：接入时由 `{arbiter}` 填> | <为什么一次只能一个人改> |" for t in tokens
            ) or "| （无） | 本项目未配置令牌 | |",
        }
        self.actions: list[str] = []

    # ---------- 基本操作 ----------

    def log(self, msg: str) -> None:
        self.actions.append(msg)
        print(("  [dry] " if self.dry else "  ") + msg)

    def write(self, rel: str, content: str, overwrite: bool | None = None) -> None:
        dst = self.root / rel
        exists = dst.exists()
        allow = self.force if overwrite is None else overwrite
        if exists and not allow:
            self.log(f"保留已有 {rel}（--force 才覆盖）")
            return
        self.log(("覆盖 " if exists else "写入 ") + rel)
        if not self.dry:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(content, encoding="utf-8")

    def mkdir(self, rel: str) -> None:
        dst = self.root / rel
        if not dst.exists():
            self.log(f"建目录 {rel}/")
            if not self.dry:
                dst.mkdir(parents=True, exist_ok=True)

    def template(self, name: str) -> str:
        return render((TEMPLATES / name).read_text(encoding="utf-8"), self.ctx)

    # ---------- 步骤 ----------

    def check_repo(self) -> None:
        if not self.root.is_dir():
            sys.exit(f"目标目录不存在：{self.root}")
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=self.root,
                           capture_output=True, text=True)
        if r.returncode != 0:
            print(f"警告：{self.root} 不是 git 仓库。归属闸与提交纪律都依赖 git，建议先 git init。")
        elif Path(r.stdout.strip()).resolve() != self.root:
            # 装在子目录里的配置对工具是不可见的：pa_config 的根永远是 git toplevel，写进
            # parallel.json 的 laneDir 是相对目标目录的，自证规则拿它和相对仓库根的路径比，永远对不上。
            # 结果是「装成功了，但 broker / a2a / 闸全当没接入」。曾经这里只是一句警告。
            top = r.stdout.strip()
            sys.exit(f"目标 {self.root} 不是仓库根（根在 {top}）。\n"
                     f"  配置发现以仓库根为基准，装在子目录里的 parallel.json 找不到，工具会静默用默认值。\n"
                     f"  请在仓库根接入，并用 --lane-dir 指定子路径，例如：\n"
                     f"    python3 init.py {top} --lane-dir {self.root.relative_to(Path(top).resolve()).as_posix()}/dev/parallel")

    def install_tools(self) -> None:
        dst = self.root / self.a2a_dir_rel
        if self.mode == "link":
            if dst.is_symlink() or dst.exists():
                if dst.is_symlink() and Path(os.readlink(dst)).resolve() == BIN.resolve():
                    self.log(f"符号链接已存在 {self.a2a_dir_rel} -> {BIN}")
                    return
                if not self.force:
                    self.log(f"保留已有 {self.a2a_dir_rel}（--force 才替换为符号链接）")
                    return
                self.log(f"移除已有 {self.a2a_dir_rel}")
                if not self.dry:
                    shutil.rmtree(dst) if dst.is_dir() and not dst.is_symlink() else dst.unlink()
            self.log(f"符号链接 {self.a2a_dir_rel} -> {BIN}")
            if not self.dry:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.symlink_to(BIN, target_is_directory=True)
            return
        if dst.is_symlink():
            # link 模式装过的仓库：目标是指向本库 bin/ 的符号链接，直接 copy2 会拷到同一个 inode
            # （SameFileError）。要改回 copy 必须先拆链接，而拆链接是 --force 级的动作。
            if not self.force:
                self.log(f"保留已有符号链接 {self.a2a_dir_rel}（当前是 link 模式；--force 才改成 copy）")
                return
            self.log(f"拆掉符号链接 {self.a2a_dir_rel}，改为拷贝")
            if not self.dry:
                dst.unlink()
        self.mkdir(self.a2a_dir_rel)
        for name in TOOL_FILES:
            src = BIN / name
            self.log(f"拷贝 bin/{name} -> {self.a2a_dir_rel}/{name}")
            if not self.dry:
                shutil.copy2(src, dst / name)
        version = (LIB / "VERSION").read_text(encoding="utf-8").strip() if (LIB / "VERSION").is_file() else "dev"
        self.write(f"{self.a2a_dir_rel}/VERSION", f"{version}\nsource: {LIB}\n", overwrite=True)

    def install_lane_dir(self) -> None:
        ld = self.lane_dir_rel
        for sub in ("职责", "车道", "消息"):
            self.mkdir(f"{ld}/{sub}")
        self.write(f"{ld}/parallel.json", self.template("parallel.json"))
        self.write(f"{ld}/.gitignore", "broker-state/\n__pycache__/\n")   # 用户可能加过行，跟 --force 走
        self.write(f"{ld}/协作规则.md", self.template("协作规则.md"))
        self.write(f"{ld}/待命循环.md", self.template("待命循环.md"))
        self.write(f"{ld}/车道/_模板.md", self.template("车道/_模板.md"))
        self.write(f"{ld}/消息/README.md", self.template("消息/README.md"))
        self.write(f"{ld}/职责/总表.md", self.template("职责/总表.md"))
        self.write(f"{ld}/职责/_模板.md", self.template("职责/_模板.md"))
        self.write(f"{ld}/职责/{self.arbiter}.md", self.template("职责/_仲裁车道.md"))

    def install_entrypoints(self) -> None:
        snippet = self.template("AGENTS.snippet.md")
        agents = self.root / "AGENTS.md"
        if agents.is_file():
            existing = agents.read_text(encoding="utf-8")
            if MARKER in existing:
                self.log("AGENTS.md 已含自举片段，跳过")
            else:
                self.log("AGENTS.md 末尾追加自举片段")
                if not self.dry:
                    agents.write_text(existing.rstrip("\n") + "\n\n" + snippet, encoding="utf-8")
        else:
            self.write("AGENTS.md", f"# {self.ctx['PROJECT']} · AI 代理须知\n\n" + snippet)
        self.write(".cursor/rules/parallel-lane-bootstrap.mdc", self.template("cursor-rule.mdc"))

    def next_steps(self) -> None:
        ld, a2a, arb = self.lane_dir_rel, self.a2a_dir_rel, self.arbiter
        print()
        print("接入完成。接下来要人（或仲裁车道）做的事：")
        print(f"  1. 打开 {ld}/协作规则.md §3，把归属表填满：每个车道一行，每个文件要有唯一的 canonical owner")
        print(f"     （允许「精确路径压过通配」这一种重叠；两条同等具体的条目盖住同一文件就是歧义，闸会拦住双方）。")
        print(f"     若代码集中在某个前缀下（如 src/），把它写进 {ld}/parallel.json 的 ownership.codePrefix，")
        print(f"     并把不该补前缀的顶级目录列进 ownership.topLevel。")
        print(f"  2. §5 令牌表：为每张令牌写清覆盖范围与理由。§9 波次表：写清谁能同时开。")
        print(f"  3. 每个车道写一份 {ld}/职责/<车道号>.md（照 _模板.md），并登记进 职责/总表.md。")
        print(f"  4. 自检：bash {a2a}/guard.sh selftest && python3 {a2a}/broker.py --selftest")
        print(f"  5. 装钩子（pre-commit 与 commit-msg，共用目录只装一次）：bash {a2a}/guard.sh install-hook")
        print(f"  6. 普查归属覆盖：bash {a2a}/guard.sh map；体检归属表歧义：bash {a2a}/guard.sh lint")
        print(f"  7. 开工：仲裁窗口起 broker `python3 {a2a}/broker.py`；每个车道新窗口第一句只发 `<车道号>`。")
        print(f"     `<车道号> 开工` 等简短写法也可；客户端支持时，会话标题自动设为车道号。")
        if not (self.root / "CLAUDE.md").exists():
            print(f"  提示：Claude Code 读的是 CLAUDE.md，可以 `ln -s AGENTS.md CLAUDE.md` 共用一份。")
        print(f"  提交这次接入（只带接入的路径）：")
        print(f"     git add {ld} AGENTS.md .cursor/rules/parallel-lane-bootstrap.mdc && "
              f"git commit -m \"接入 ParallelA2A 并行车道协作机制\" -- {ld} AGENTS.md .cursor/rules/parallel-lane-bootstrap.mdc")

    def run(self) -> None:
        print(f"ParallelA2A → {self.root}（车道目录 {self.lane_dir_rel}，仲裁 {self.arbiter}，"
              f"令牌 {self.tokens}，broker 端口 {self.ctx['PORT']}）")
        self.check_repo()
        self.install_tools()
        self.install_lane_dir()
        self.install_entrypoints()
        self.next_steps()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target")
    ap.add_argument("--project")
    ap.add_argument("--lane-dir", default="dev/parallel")
    ap.add_argument("--arbiter", default="G")
    ap.add_argument("--tokens", default="结构令牌,文档令牌")
    ap.add_argument("--verify", default="")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--mode", choices=["copy", "link"], default="copy")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    Installer(args).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
