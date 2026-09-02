#!/usr/bin/env python3
"""归属闸：把 git index 里的路径与协作规则 §3 归属表逐条比对。

    ownership.py <hook|review|map> [车道号]

由 guard.sh 调用，不直接给人用。车道号默认取环境变量 PARALLEL_LANE。

三档：
  hook   —— 由 .git/hooks/pre-commit 调用。此刻 git diff --cached 看到的就是本次要提交的
            内容（`git commit -- <路径>` 会先造一份只含那些路径的临时索引），越界即拦。
  review —— 手动跑时。看到的是共用索引的现状，里面可能有别的车道 stage 了、但你这次用
            pathspec 根本不会提交的文件。所以只体检不拦。
  map    —— 全仓普查（git ls-files）：每个车道占多少文件、有没有源文件掉在归属表外。不拦。

退出码：0 放行，1 拦截。其余退出码表示闸自身出错，guard.sh 会失败开放。

归属表是仲裁车道独占维护的 Markdown 表格，这里**解析**它而不是抄一份——抄了就会漂，
而漂掉的闸会在真出事的那次放行。表格行的形状：

    | `车道号` 可选说明 | `路径A`、`路径B/**`、`目录/{X,Y}.cs` |

路径条目支持：fnmatch 通配（`*` 跨 `/`）、花括号展开、同目录连写省略目录（见 normalize）。
项目相关的前缀补全、硬规则、阈值都来自 parallel.json（pa_config.py）。
"""
from __future__ import annotations

import fnmatch
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pa_config  # noqa: E402

# 像普通 Unix 工具那样对待管道被提前关闭（`… | head -3`）：静默退出，不吐 BrokenPipeError 回溯。
signal.signal(signal.SIGPIPE, signal.SIG_DFL)

MODE = sys.argv[1] if len(sys.argv) > 1 else "review"
if MODE not in ("hook", "review", "map"):
    sys.exit(f"ownership.py: 未知模式 {MODE}（hook|review|map）")
LANE = sys.argv[2] if len(sys.argv) > 2 else os.environ.get(pa_config.ENV_LANE, "")
HOOK = MODE == "hook"
MAP = MODE == "map"
SCOPE = "本次提交" if HOOK else "暂存区"

CFG = pa_config.load()
ROOT = CFG.root
RULES = CFG.rules_file
LANE_DIR = CFG["laneDir"].rstrip("/")
ARBITER = CFG.arbiter
OWN = CFG["ownership"]
CODE_PREFIX: str = OWN.get("codePrefix") or ""
TOP_LEVEL: tuple[str, ...] = tuple(OWN.get("topLevel") or [])
HARD_RULES: list[dict] = list(OWN.get("hardRules") or [])
WIDE_THRESHOLD: int = int(OWN.get("wideThreshold") or 3)
ARBITER_PER_FILE_BLOCKS: bool = bool(OWN.get("arbiterPerFileBlocks", False))
SOURCE_SUFFIXES = tuple(OWN.get("sourceSuffixes") or [])

UNOWNED = "未认领"
ROW_RE = re.compile(r"^\|\s*`([^`]+)`[^|]*\|(.+)\|\s*$")
CODE_SPAN_RE = re.compile(r"`([^`]+)`")
LANE_ID_RE = re.compile(CFG["laneIdPattern"])


def expand_braces(pattern: str) -> list[str]:
    """`Core/Sim/{A,B}.cs` → 两条。"""
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    out: list[str] = []
    for piece in m.group(1).split(","):
        out.extend(expand_braces(pattern[:m.start()] + piece.strip() + pattern[m.end():]))
    return out


def add_prefix(pattern: str) -> str:
    """按配置补代码前缀：有 codePrefix 且不以任何 topLevel 开头的条目才补。"""
    if not CODE_PREFIX:
        return pattern
    if TOP_LEVEL and pattern.startswith(TOP_LEVEL):
        return pattern
    if pattern.startswith(CODE_PREFIX):
        return pattern
    return CODE_PREFIX + pattern


def normalize(entry: str, inherited_dir: str) -> tuple[list[str], str]:
    """一条目录项 → 通配列表，外加它给下一条留下的目录。

    表里连写同一目录下的多个文件时会省略目录，只写文件名
    （`Core/Sim/Entities/EntityComponents.cs`、`SimEntityStore.cs`、`UnitKind.cs`）。
    不还原这个继承，那两个裸文件名会被当成仓库根下的文件，永远匹配不上——
    结果是它们的主人反而被闸拦住，正好拦错人。
    """
    entry = entry.strip().lstrip("/")
    if not entry or " " in entry:
        return [], inherited_dir   # 「既有 reviews 文件的状态划销」这类叙述，不是路径
    results: list[str] = []
    for pattern in expand_braces(entry):
        if "/" not in pattern and inherited_dir:
            # 继承是个启发式，会认错：仲裁行是 `docs/**`、`INDEX.md`、…，
            # 继承会把根目录的 INDEX.md 变成 docs/INDEX.md，于是根 INDEX.md 反而无主。
            # 两种解释都留下——多一条通配只会让归属判宽一点，判错主人才是真问题。
            results.append(inherited_dir + pattern)
            results.append(add_prefix(pattern))
        else:
            results.append(add_prefix(pattern))
    if "/" in entry:
        head = add_prefix(entry.rsplit("/", 1)[0])
        inherited_dir = head.replace("**", "").rstrip("/") + "/"
    return results, inherited_dir


def parse_table() -> dict[str, list[str]]:
    """车道号 → 该车道的路径通配列表。"""
    owners: dict[str, list[str]] = {}
    if not RULES.is_file():
        return owners
    for line in RULES.read_text(encoding="utf-8").splitlines():
        m = ROW_RE.match(line)
        if not m:
            continue
        lane, cell = m.group(1), m.group(2)
        if not LANE_ID_RE.match(lane):
            continue
        entries: list[str] = []
        inherited = ""
        for span in CODE_SPAN_RE.findall(cell):
            found, inherited = normalize(span, inherited)
            entries.extend(found)
        if entries:
            owners.setdefault(lane, []).extend(entries)
    return owners


def implicit(lane: str) -> list[str]:
    """§3 表下那句：每个车道另外独占自己的台账，与自己发出的消息文件。"""
    return [
        f"{LANE_DIR}/车道/{lane}.md",
        f"{LANE_DIR}/消息/*-{lane}-致-*",
        # 回复段写在别人发给自己的文件末尾，此时写者临时归被问方（§4）。
        f"{LANE_DIR}/消息/*-致-{lane}-*",
    ]


def matches(path: str, patterns: list[str]) -> bool:
    # fnmatch 的 `*` 会跨 `/`，这正是 `Tools/xxx/**` 想要的；没有通配的条目不受影响。
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


listing = ["git", "ls-files", "-z"] if MAP else ["git", "diff", "--cached", "--name-only", "-z"]
staged_raw = subprocess.run(listing, cwd=ROOT, capture_output=True, text=True, check=True).stdout
staged = [p for p in staged_raw.split("\0") if p]
if not staged:
    print(f"==> ownership-gate：{SCOPE}为空")
    sys.exit(0)

owners = parse_table()
if not owners and not MAP:
    print(f"==> ownership-gate：在 {RULES.relative_to(ROOT) if RULES.is_file() else RULES} "
          f"里没解析出归属表，只按台账与消息文件判定")


def owner_of(path: str) -> str:
    """这个文件归谁。命中多条时取**最具体**的那条：精确路径必须压过通配。"""
    best_lane, best_score = None, None
    for lane, patterns in list(owners.items()) + [(l, implicit(l)) for l in owners]:
        for pattern in patterns:
            if not fnmatch.fnmatch(path, pattern):
                continue
            score = (-pattern.count("*"), len(pattern))
            if best_score is None or score > best_score:
                best_lane, best_score = lane, score
    if best_lane:
        return best_lane
    m = re.match(re.escape(LANE_DIR) + r"/(?:车道|消息)/[^/]*?-?(" + LANE_ID_RE.pattern.strip("^$") + r")", path)
    return m.group(1) if m else UNOWNED


spread: dict[str, list[str]] = {}
for p in staged:
    spread.setdefault(owner_of(p), []).append(p)

# —— 归属覆盖普查：给仲裁车道用，不参与任何拦截 ——
if MAP:
    print(f"归属覆盖普查：{len(staged)} 个已跟踪文件")
    for lane in sorted(spread, key=lambda k: (-len(spread[k]), str(k))):
        print(f"    {str(lane):10} {len(spread[lane]):5}")
    orphans = [p for p in spread.get(UNOWNED, []) if p.endswith(SOURCE_SUFFIXES)]
    print()
    if not orphans:
        print("    源文件零遗漏：每一个源文件都落在 §3 归属表内。")
        sys.exit(0)
    print(f"    有 {len(orphans)} 个源文件不在任何车道名下——它们没有写者，改动无人负责：")
    for p in sorted(orphans):
        print(f"      {p}")
    sys.exit(0)


def print_spread() -> None:
    print(f"    {SCOPE}横跨 {len(spread)} 个车道：")
    for lane in sorted(spread):
        print(f"      {lane:10} {len(spread[lane])} 个")


# —— 硬规则排在所有分支之前：最硬的一条规则不该是最好绕的那条（不设车道号也拦） ——
for rule in HARD_RULES:
    prefix, owner = rule.get("prefix", ""), rule.get("lane", "")
    if not prefix or not owner:
        continue
    hit = [p for p in staged if p.startswith(prefix) or p == prefix.rstrip("/")]
    if hit and LANE != owner:
        print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）："
              f"{SCOPE}含 `{prefix}**`，只有 `{owner}` 能改（硬规则）")
        print()
        for p in hit:
            print(f"    {p}\n        属于 {owner}")
        print()
        print(f"需要改这些路径请发消息给 `{owner}`，或用 {pa_config.ENV_GUARD}=off 显式越权。")
        sys.exit(1 if HOOK else 0)

# —— 没设车道号：判不出「谁越界」，但判得出「这次带了几家的东西」——
if not LANE:
    if len(spread) <= 1:
        only = next(iter(spread), UNOWNED)
        print(f"==> ownership-gate：未设 {pa_config.ENV_LANE}，只做了跨车道体检")
        print(f"    {SCOPE}的 {len(staged)} 个路径全部属于 `{only}`——如果你不是 `{only}`，"
              f"你正在提交别人的工作。")
        print(f"    设了 {pa_config.ENV_LANE} 就能精确判：export {pa_config.ENV_LANE}=<你的车道号>")
        sys.exit(0)
    print(f"==> ownership-gate（拦截）：未设 {pa_config.ENV_LANE}，且{SCOPE}横跨多个车道")
    print()
    print_spread()
    print()
    print("共用一个工作目录就共用一个 git index：一次提交横跨多个车道，几乎总意味着")
    print("你把别人还没提交的工作一起带走了。")
    print()
    print("两条出路，各一条命令：")
    print(f"    export {pa_config.ENV_LANE}=<你的车道号>     # 之后闸能精确判出哪些不是你的")
    print(f"    {pa_config.ENV_GUARD}=off git commit ...     # 明确表示你就是要跨车道提交")
    sys.exit(1)

mine = owners.get(LANE, []) + implicit(LANE)
if LANE not in owners:
    print(f"==> ownership-gate：归属表里没有 `{LANE}` 这一行，只按台账与消息文件判定")

# 一次提交横跨阈值个及以上车道，无论归属怎么算都该停一下。
# 越界判定依赖归属表解析得准，而表里可能有散文解析不了；横跨度不依赖那个。仲裁车道也不例外。
WIDE = len(spread) >= WIDE_THRESHOLD

trespass = [p for p in staged if not matches(p, mine)]
if not trespass and not WIDE:
    print(f"==> ownership-gate：{SCOPE} OK（{len(staged)} 个路径全部在 `{LANE}` 的归属内）")
    if len(spread) > 1:
        print_spread()
    sys.exit(0)

if not trespass and WIDE:
    print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）："
          f"{len(staged)} 个路径都在 `{LANE}` 名下，但{SCOPE}横跨 {len(spread)} 个车道")
    print()
    print_spread()
    print()
    print(f"横跨 {WIDE_THRESHOLD} 个及以上车道的提交要显式确认——越界判定依赖归属表解析得准，")
    print("而表里可能有解析不了的散文；横跨度不依赖那个，所以它是更硬的那道判据。")
    print()
    print("    git commit -m \"...\" -- <收窄到一个车道的路径>")
    print(f"    {pa_config.ENV_GUARD}=off git commit ...     # 确实要一次跨这么多")
    sys.exit(1 if HOOK else 0)

arbiter_soft = LANE == ARBITER and not ARBITER_PER_FILE_BLOCKS
verdict = "拦截" if HOOK and (not arbiter_soft or WIDE) else "体检"
print(f"==> ownership-gate（{verdict}）：{SCOPE}里有 {len(trespass)} 个路径不属于 `{LANE}`")
print()
for p in trespass:
    print(f"    {p}\n        属于 {owner_of(p)}")
print()
if WIDE:
    print(f"    并且{SCOPE}横跨 {len(spread)} 个车道：")
    for lane in sorted(spread):
        print(f"      {lane:10} {len(spread[lane])} 个")
    print()
print("共用一个工作目录就共用一个 git index：别的车道 stage 了东西还没提交时，")
print("你这一次 git commit 会把它一起带走。")
print()
print("只提交你自己的，用显式路径绕开 index：")
print("    git commit -m \"...\" -- <你自己的路径> ...")
print()
print("新建的文件 pathspec 认不出来（它还没被跟踪），要先 add 同一批路径：")
print("    git add <你自己的新文件> && git commit -m \"...\" -- <同一批路径>")
print()
print("确实要连别人的一起提交，本次放行用：")
print(f"    {pa_config.ENV_GUARD}=off git commit ...")

if not HOOK:
    print()
    print("以上是暂存区体检，**不影响本次提交**：用 -- <路径> 提交时，")
    print("钩子会重新按那份临时索引判一次，届时只看你真正提交的那几个文件。")
    sys.exit(0)

if arbiter_soft and not WIDE:
    # 仲裁车道本来就要跨车道落地提案与回写任务表，而它那一行归属常掺叙述、解析必然不全。
    # 对它逐文件拦截只会逼它常年挂着 GUARD=off——那等于没有闸。但横跨阈值这一条对它同样生效。
    print()
    print(f"（`{ARBITER}` 是仲裁车道，逐文件越界对它只提示不拦；横跨 ≥{WIDE_THRESHOLD} 车道仍会拦。）")
    sys.exit(0)
sys.exit(1)
