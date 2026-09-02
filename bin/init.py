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
import shutil
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent
BIN = LIB / "bin"
TEMPLATES = LIB / "templates"
MARKER = "ParallelA2A"

TOOL_FILES = ["a2a", "broker.py", "guard.sh", "ownership.py", "pa_config.py", "selftest.sh", "init.py"]
PORT_RANGE = (8700, 8999)


def default_port(project: str) -> int:
    """按项目名稳定地选一个端口。同一台机器上多个项目各有各的 broker，
    都用 8765 的话第二个起不来，或者更糟——客户端连到别人的 broker。"""
    import hashlib
    digest = hashlib.sha1(project.encode("utf-8")).digest()
    span = PORT_RANGE[1] - PORT_RANGE[0] + 1
    return PORT_RANGE[0] + int.from_bytes(digest[:4], "big") % span


def render(text: str, ctx: dict[str, str]) -> str:
    for k, v in ctx.items():
        text = text.replace("{{" + k + "}}", v)
    leftover = [tok for tok in ("{{PROJECT}}", "{{LANE_DIR}}", "{{ARBITER}}", "{{A2A_DIR}}")
                if tok in text]
    if leftover:
        raise RuntimeError(f"模板里有没替换的占位符：{leftover}")
    return text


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
        elif Path(r.stdout.strip()) != self.root:
            print(f"警告：{self.root} 不是仓库根（根在 {r.stdout.strip()}）。车道目录会相对这里创建。")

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
        self.write(f"{ld}/.gitignore", "broker-state/\n__pycache__/\n", overwrite=True)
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
            self.write("AGENTS.md", f"# {self.ctx['PROJECT']} · AI 代理须知\n\n" + snippet, overwrite=True)
        self.write(".cursor/rules/parallel-lane-bootstrap.mdc", self.template("cursor-rule.mdc"), overwrite=True)

    def next_steps(self) -> None:
        ld, a2a, arb = self.lane_dir_rel, self.a2a_dir_rel, self.arbiter
        print()
        print("接入完成。接下来要人（或仲裁车道）做的事：")
        print(f"  1. 打开 {ld}/协作规则.md §3，把归属表填满：每个车道一行，路径零重叠。")
        print(f"     若代码集中在某个前缀下（如 src/），把它写进 {ld}/parallel.json 的 ownership.codePrefix，")
        print(f"     并把不该补前缀的顶级目录列进 ownership.topLevel。")
        print(f"  2. §5 令牌表：为每张令牌写清覆盖范围与理由。§9 波次表：写清谁能同时开。")
        print(f"  3. 每个车道写一份 {ld}/职责/<车道号>.md（照 _模板.md），并登记进 职责/总表.md。")
        print(f"  4. 自检：bash {a2a}/guard.sh selftest && python3 {a2a}/broker.py --selftest")
        print(f"  5. 装归属闸钩子（共用目录只装一次）：bash {a2a}/guard.sh install-hook")
        print(f"  6. 普查归属覆盖：bash {a2a}/guard.sh map")
        print(f"  7. 开工：仲裁窗口起 broker `python3 {a2a}/broker.py`；每个车道窗口第一句「你的职责是 <车道号>」。")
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
