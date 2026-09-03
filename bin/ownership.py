#!/usr/bin/env python3
"""归属闸：把 git index 里的路径与协作规则 §3 归属表逐条比对。

    ownership.py <hook|review|map|lint> [车道号]

由 guard.sh 调用，不直接给人用。车道号默认取环境变量 PARALLEL_LANE。

四档：
  hook   —— 由 .git/hooks/pre-commit 调用。此刻 git diff --cached 看到的就是本次要提交的
            内容（`git commit -- <路径>` 会先造一份只含那些路径的临时索引），越界即拦。
            权限输入取 HEAD 中已发布的 parallel.json 与归属表，工作区改动不能给自己授权。
  review —— 手动跑时。看到的是共用索引的现状，里面可能有别的车道 stage 了、但你这次用
            pathspec 根本不会提交的文件。**所有分支一律返回 0**：拦不拦只由 hook 决定，
            这样「哪一档会拦」是一个变量说了算，不会再有分支漏掉判断。
  map    —— 全仓普查（git ls-files）：每个车道占多少文件、有没有源文件掉在归属表外。不拦。
  lint   —— 体检归属表本身：枚举实际文件，报出同等具体度下被多个车道同时命中的那些。
            那才是真歧义；「精确路径压过通配」是刻意允许的，不报。

退出码：
  0                放行
  EXIT_BLOCK(10)   明确判定为不合规（越界 / 归属表歧义）——**只有这一个码表示拦截**
  其余             闸自身出错，guard.sh 放行并报警

1 被刻意留空：它是 Python 未捕获异常的默认退出码（配置 JSON 写坏、正则非法、
本文件被改出语法错误都会返回 1）。曾经它同时表示「拦截」，于是仲裁车道改坏一个字符，
全体窗口的每次提交都被拦，屏幕上是一段 traceback 而不是判定结论——设计原理 §8 列为
不可动摇的「失败开放」实际上从未成立。拦截必须有自己的码，1 必须落进「闸坏了」那一档。

归属表是仲裁车道独占维护的 Markdown 表格，这里**解析**它而不是抄一份——抄了就会漂，
而漂掉的闸会在真出事的那次放行。表格行的形状：

    | `车道号` 可选说明 | `路径A`、`路径B/**`、`目录/{X,Y}.cs` |

路径条目支持：fnmatch 通配（`*` 跨 `/`）、花括号展开、同目录连写省略目录（见 normalize）。
项目相关的前缀补全、硬规则、阈值都来自 parallel.json（pa_config.py）。
"""
from __future__ import annotations

import fnmatch
import io
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pa_config  # noqa: E402


class _PipeSafeStdout(io.TextIOBase):
    """输出管道被提前关掉（`… 2>&1 | head`）时静默吞掉后续输出，**退出码不变**。

    曾经这里把 SIGPIPE 设回默认：一次拦截若要列出几百个越界路径、读端提前关闭，python 在打印
    拦截文案途中被信号杀死，退出码 141，guard.sh 按「闸判不了」放行——判定已经作出，被一个
    信号翻案成放行。现在 SIGPIPE 忽略，write 抛 BrokenPipeError 时标记死亡、后续写入丢弃，
    sys.exit(EXIT_BLOCK) 照常执行。少几行文案，不少一次拦截。"""

    def __init__(self, inner):
        self._inner = inner
        self.dead = False

    def _die(self) -> None:
        self.dead = True
        # 把 fd 1 指到 /dev/null：解释器退出时还会再 flush 一次底层缓冲，那次若再抛
        # BrokenPipeError，Python 会把退出码改成 120——又是一次「判定被翻案」。
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        except OSError:
            pass

    def write(self, text: str) -> int:
        if self.dead:
            return len(text)
        try:
            return self._inner.write(text)
        except BrokenPipeError:
            self._die()
            return len(text)

    def flush(self) -> None:
        if self.dead:
            return
        try:
            self._inner.flush()
        except BrokenPipeError:
            self._die()

    @property
    def encoding(self):
        return getattr(self._inner, "encoding", "utf-8")


signal.signal(signal.SIGPIPE, signal.SIG_IGN)
sys.stdout = _PipeSafeStdout(sys.stdout)  # type: ignore[assignment]

EXIT_BLOCK = 10   # 唯一表示「拦截」的退出码。1 留给 Python 未捕获异常，见模块文档。

MODE = sys.argv[1] if len(sys.argv) > 1 else "review"
if MODE not in ("hook", "review", "map", "lint"):
    print(f"ownership.py: 未知模式 {MODE}（hook|review|map|lint）", file=sys.stderr)
    sys.exit(2)
LANE = sys.argv[2] if len(sys.argv) > 2 else os.environ.get(pa_config.ENV_LANE, "")
HOOK = MODE == "hook"
MAP = MODE == "map"
LINT = MODE == "lint"
SCOPE = "本次提交" if HOOK else "暂存区"


def block_or_pass() -> int:
    """判定为不合规时该用哪个退出码：只有 hook 档真拦，其余档一律放行。"""
    return EXIT_BLOCK if HOOK else 0

ROOT = pa_config.repo_root()

# 门禁档（hook 与它的预演 review）只认**已提交**的权限输入：归属表与 parallel.json 都从
# HEAD 读。工作区和索引都是全体共用、谁都能写的——车道给自己那行加一条路径、把
# arbiterLane 改成自己、或把 wideThreshold 改成 99，都能就地拿到授权且不留痕迹。读索引
# 也堵不住：那只是多一条 `git add`，而 `git commit -- <路径>` 时钩子里看到的临时索引
# 本来就含着它改过的表。只有 HEAD 关得上这扇门——要让 HEAD 里的表变样，必须提交
# 归属表本身，而那次提交要先过闸（按 HEAD 里未篡改的表，那个文件属于仲裁车道）。
# 剩下的唯一出路是 PARALLEL_GUARD=off，那是显式签字，正是我们想要的边界。
#
# lint 与 map 不做门禁，读工作区：仲裁车道改完表最需要的动作就是**提交前**先 lint 一遍，
# 读 HEAD 的话它只能 lint 上一版。
#
# 门禁档**不看 PARALLEL_CONFIG**。它曾被接受（「只换读哪个文件，仍从 HEAD 读」），但车道
# 能把它指向任何一个自己有权提交的文件——自己的台账里写上 "arbiterLane": "<自己>"，提交，
# 之后每次提交带上这个变量，闸就把它当仲裁车道。非常规位置的配置由 install-hook 钉进
# git config parallel.config（.git/config 不在树里，改它和 GUARD=off 一样是显式动作）。
GATEKEEPING = HOOK or MODE == "review"
AUTHORITY_AT_HEAD = False
CFG_NOTE = ""


def _schema_blocked(exc: pa_config.SchemaError, where: str) -> None:
    """锚点的结构 / 版本不被本工具接受：拦并指路。这是策略无效不是闸崩了——锚点比工具新意味着
    里面可能有本工具不认识的权限字段，按默认值判等于静默放宽；v2 文件把权限字段写在顶层会被整个忽略。"""
    print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）：{where}的 parallel.json 不被本工具接受")
    print(f"    {exc}")
    print(f"    紧急放行只能显式使用 {pa_config.ENV_GUARD}=off。")
    sys.exit(block_or_pass() if GATEKEEPING else EXIT_BLOCK)


if GATEKEEPING:
    if os.environ.get(pa_config.ENV_CONFIG):
        print(f"==> ownership-gate：门禁档忽略 {pa_config.ENV_CONFIG}，权限输入只从 HEAD 的固定位置 / "
              f"git config {pa_config.GIT_CONFIG_PIN} 读")
    # 权限字段（POLICY_KEYS）取 HEAD、运行参数取工作区，和 brief / roster 用的是同一个函数——
    # 「HEAD 是权威」只在 pa_config.load_authority 里写一次。strict：歧义 / 结构不接受 / JSON 写坏
    # 都原样抛出，由这里决定拦还是失败开放。
    try:
        CFG, _authority_note = pa_config.load_authority(ROOT, strict=True)
    except pa_config.AmbiguousConfigError as exc:
        # 多份自证配置：任何车道都能在自己地盘里提交一份，这是被人为弄出来的歧义，不是闸崩了。
        # 拦下并指路（install-hook 钉住），不能让它变成 traceback → 退出码 1 → 全体放行。
        print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）：HEAD 里的配置有歧义")
        print(f"    {exc}")
        sys.exit(block_or_pass())
    except pa_config.SchemaError as exc:
        _schema_blocked(exc, "HEAD 里")
    # 配置 JSON 本身写坏（JSONDecodeError）不在上面两条里：仍走失败开放——那是仲裁车道手误，不该锁全体。
    AUTHORITY_AT_HEAD = CFG.authority is not None
    if not AUTHORITY_AT_HEAD:
        # 第一次接入时可能先装 hook、后提交配置。此时没有已发布权限可读，只能退回工作区；
        # 之后只要 HEAD 里有配置，闸就再也不信工作区里的权限输入。
        CFG_NOTE = "==> ownership-gate：HEAD 尚无 parallel.json，本次按工作区配置判定（仅用于首次接入）"
    elif _authority_note:
        # 只有权限字段的差异才值得说：改端口、加令牌不是门禁的事，也不该要求先提交。
        CFG_NOTE = "==> ownership-gate：parallel.json 有未提交改动，本次按 HEAD 里已提交的版本判定"
else:
    try:
        CFG = pa_config.load(ROOT)
    except pa_config.SchemaError as exc:
        _schema_blocked(exc, "工作区")
if CFG_NOTE:
    print(CFG_NOTE)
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
# 归属行的形状定义在 pa_config.ownership_rows 里，与点名（roster.py）共用一份。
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
    text = None
    if AUTHORITY_AT_HEAD:
        try:
            rel = RULES.resolve().relative_to(ROOT.resolve()).as_posix()
        except ValueError as exc:
            raise ValueError(f"归属表必须在仓库内：{RULES}") from exc
        # 和 brief / roster 同一个读法（pa_config.authority_text）：只认 CFG.authority 那个修订。
        text, _ = pa_config.authority_text(ROOT, RULES, CFG.authority or "HEAD")
        if text is None:
            # 不抛异常（那会变成 traceback + 失败开放，看的人分不出是闸坏了还是自己越界），
            # 也**不退回工作区**：这恰恰是唯一没有可信版本的时刻，不该在此刻去信一个谁都能
            # 写的文件。返回空表 = 只按隐含归属（自己的台账与消息）判，代价接近零：全部路径
            # 判为未认领，横跨判据不触发，而仲裁车道是 arbiter_soft，接入首提交照样过得去。
            print(f"==> ownership-gate：HEAD 尚无 {rel}，本次只按台账与消息文件判定"
                  f"（归属表要先提交才生效）")
            return owners
        parts = pa_config.uncommitted_parts(ROOT, rel)
        if parts:
            # 对仲裁车道是「记得提交」，对别的车道是「你改了也没用」。工作区删掉、只暂存没提交也算。
            print(f"==> ownership-gate：归属表有未提交改动（{'、'.join(parts)}），本次按 HEAD 里已提交的版本判定")
    if text is None:
        if not RULES.is_file():
            return owners
        text = RULES.read_text(encoding="utf-8")
    for lane, cell in pa_config.ownership_rows(text, CFG["laneIdPattern"]):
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


if MAP:
    listing = ["git", "ls-files", "-z"]
elif LINT:
    listing = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
else:
    # --no-renames 是必须的：git 默认开启重命名检测，而检测到的重命名在 --name-only 里
    # **只显示目标路径**。于是 `git mv 别人的/文件 我的/文件` 在闸眼里是一次自己地盘下的
    # 新增，放行——实际效果是删掉了别人的文件。破坏性更强的那个方向恰好是静默的。
    listing = ["git", "diff", "--cached", "--name-only", "--no-renames", "-z"]
staged_raw = subprocess.run(listing, cwd=ROOT, capture_output=True, text=True, check=True).stdout
staged = [p for p in staged_raw.split("\0") if p]
if not staged and not LINT:
    print(f"==> ownership-gate：{SCOPE}为空")
    sys.exit(0)

owners = parse_table()
if not owners:
    shown_rules = RULES.relative_to(ROOT) if RULES.is_file() else RULES
    if LINT:
        print(f"归属表体检：在 {shown_rules} 里没解析出任何车道，无法判断 canonical owner。")
        print("    这不是「零歧义」；请先填写 §3 归属表，再重新运行 lint。")
        sys.exit(EXIT_BLOCK)
    if not MAP:
        print(f"==> ownership-gate：在 {shown_rules} 里没解析出归属表，只按台账与消息文件判定")

# (车道, 通配列表) 的全集。LANE 即使不在表里也要带上自己的隐含项：新开的车道连自己的
# 台账都判不出来的话，它第一次提交就会被拦。
PATTERN_SETS: list[tuple[str, list[str]]] = (
    list(owners.items())
    + [(lane, implicit(lane)) for lane in sorted(set(owners) | ({LANE} if LANE else set()))]
)


def hits_of(path: str) -> tuple[list[str], list[str]]:
    """(canonical owner 列表, 命中的全部车道)。

    canonical owner 取**最具体**的那条：通配少者优先，同样少时取更长的——精确路径必须
    压过通配。同等具体度下命中多个车道时全部返回，那是归属表的歧义，由 lint 报出；
    判定时按「在列表里就算自己的」放行，不能让表的毛病把人锁在门外。

    fnmatch 的 `*` 会跨 `/`，这正是 `Tools/xxx/**` 想要的；没有通配的条目不受影响。
    """
    best_score: tuple[int, int] | None = None
    best: list[str] = []
    hit: set[str] = set()
    for lane, patterns in PATTERN_SETS:
        for pattern in patterns:
            if not fnmatch.fnmatch(path, pattern):
                continue
            hit.add(lane)
            score = (-pattern.count("*"), len(pattern))
            if best_score is None or score > best_score:
                best_score, best = score, [lane]
            elif score == best_score and lane not in best:
                best.append(lane)
    if best:
        return sorted(best), sorted(hit)
    m = re.match(re.escape(LANE_DIR) + r"/(?:车道|消息)/[^/]*?-?(" + LANE_ID_RE.pattern.strip("^$") + r")", path)
    return ([m.group(1)], [m.group(1)]) if m else ([], [])


RESOLVED: dict[str, list[str]] = {p: hits_of(p)[0] for p in staged}


def warn_shared_index_pollution() -> None:
    """部分提交（git commit -- 路径）时钩子看到的是临时索引；共用的真索引里可能还躺着本车道
    误 add / rm --cached / chmod 的**别人的**路径。它们不在本次提交里，闸拦不到，但下一个不带
    路径提交的人会把它们带走——比如把 G 的文件整个删掉。这里只提醒，不拦：拦的话拦错了人。"""
    if not (HOOK and LANE and os.environ.get("GIT_INDEX_FILE")):
        return
    env = {k: v for k, v in os.environ.items() if k != "GIT_INDEX_FILE"}
    proc = subprocess.run(["git", "diff", "--cached", "--name-only", "--no-renames", "-z"],
                          cwd=ROOT, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        return
    extra = [p for p in proc.stdout.split("\0") if p and p not in staged]
    foreign = [p for p in extra if LANE not in hits_of(p)[0]]
    if not foreign:
        return
    print(f"==> ownership-gate：共用索引里还有 {len(foreign)} 个不属于 `{LANE}` 的暂存改动，不在本次提交里：")
    for p in sorted(foreign)[:10]:
        print(f"      {p}")
    if len(foreign) > 10:
        print(f"      …… 另 {len(foreign) - 10} 个")
    print("    若是你 add / rm --cached 的，放回去：git restore --staged -- <路径>（只碰索引，不碰工作区）。")
    print("    若是别人正在暂存的，不用管。")


warn_shared_index_pollution()

# —— §3.1 临时归属：把授权直接写进 canonical owner ——
#
# 覆盖发生在这里，而不是在 is_mine() 里加一个例外分支。加例外的话 spread、UNOWNED_PATHS、
# 横跨度计数全都还按原主人算：一个被授权的**表外**文件仍会落进「无主路径」那一段，
# 引用 §3.1 让申请方去申请他刚刚申请完的东西。改 canonical owner 则下游全部自动正确。
#
# 门禁档读 HEAD（`{{ARBITER}}` 必须先提交 grants.json），lint / map 读工作区。
GRANTS: list[dict] = []
GRANTS_ERROR = ""
try:
    GRANTS = pa_config.load_grants(
        ROOT, LANE_DIR, revision=CFG.authority if AUTHORITY_AT_HEAD else None,
        lane_pattern=CFG["laneIdPattern"], rules_file=CFG["rulesFile"])
except pa_config.GrantsError as exc:
    # 记下来，但**不要**在这里拦所有人。
    #
    # 授权文件写坏确实是「策略无效」而不是「闸崩了」，但无效的范围只覆盖「依赖授权的
    # 那些提交」。歧义拦截之所以可以硬拦，是因为它有范围——只拦碰到歧义路径的提交。
    # 在这里无条件退出就成了「G 提交一份坏 JSON，13 个窗口全部停工」，和第一批修掉的
    # 退出码缺陷是同一个形状，只是文件换成了 grants.json。
    #
    # 所以：判定照常继续（等价于没有任何授权），被拦的申请方额外收到一句原因；
    # 真正 fail-closed 的位置在下面——谁正在把坏文件写进 HEAD，就拦谁。
    GRANTS_ERROR = str(exc)

ACTIVE_GRANTS: dict[str, list[dict]] = {}
CONSUMED_GRANTS: list[dict] = []
if not GRANTS_ERROR:
    for g in GRANTS:
        if pa_config.grant_consumed(ROOT, g):
            CONSUMED_GRANTS.append(g)
        else:
            ACTIVE_GRANTS.setdefault(g["path"], []).append(g)

# 硬规则优先于授权：hardRules 的定义就是「连仲裁车道也拦」，而授权是仲裁车道发的——
# 它不能授出自己都没有的权限。所以命中硬规则前缀的路径直接不接受授权。
def _under_hard_rule(path: str) -> bool:
    return any(path.startswith(r.get("prefix", "")) or path == r.get("prefix", "").rstrip("/")
               for r in HARD_RULES if r.get("prefix"))


GRANT_APPLIED: dict[str, dict] = {}

# 冲突检测与「套用授权」是两件事，条件不同：
#
# 冲突（同一路径多张未消费的授权）是**策略错误**，和这次提交是谁、碰没碰那个路径都无关。
# 所以它要在全部 active 授权上算——包括路径当前不在工作区的那些，那种条目照样会在文件
# 被创建出来的那一刻同时授权给两个人。lint 尤其依赖这一点：它不设车道号。
GRANT_CONFLICTS: dict[str, list[dict]] = {
    path: entries for path, entries in ACTIVE_GRANTS.items() if len(entries) > 1
}

# 套用授权则要求有具名车道：没设 PARALLEL_LANE 时不套用任何授权，否则匿名提交能改被
# 授权的文件，而 commit-msg 没有车道号也就不会写 trailer——授权用了却不消费，可以反复用。
if LANE:
    for path, entries in ACTIVE_GRANTS.items():
        if len(entries) > 1 or path not in RESOLVED:
            continue
        # 硬规则压过授权：hardRules 的定义就是「连仲裁车道也拦」，而授权是它发的，
        # 它不能授出自己都没有的权限。
        if _under_hard_rule(path):
            continue
        RESOLVED[path] = [entries[0]["lane"]]
        GRANT_APPLIED[path] = entries[0]


def owner_of(path: str) -> str:
    """给人看的归属：唯一主人就是它，歧义时把并列的都念出来。"""
    got = RESOLVED[path]
    if not got:
        return UNOWNED
    return got[0] if len(got) == 1 else "、".join(got) + "（歧义）"


def is_mine(path: str) -> bool:
    return bool(LANE) and LANE in RESOLVED[path]


# 给 map 普查表用的分组：含「未认领」与「歧义」这两类伪车道，普查本来就该看见它们。
spread: dict[str, list[str]] = {}
for p in staged:
    spread.setdefault(owner_of(p), []).append(p)

# 判定用的三个桶。无主路径与歧义路径都参与「谁能改」的判定，但它们**都不是车道**：
# 让它们进横跨度，就是让归属表自己的毛病（覆盖有缺口、两行同等具体）去推高
# 「一次提交横跨 N 个车道」这条最硬的判据。所以各自单独成段报告，而不是混进车道统计，
# 也不是从统计里静默排除。
LANE_SPREAD: dict[str, list[str]] = {}
UNOWNED_PATHS: list[str] = []
AMBIGUOUS_PATHS: list[str] = []
for p in staged:
    got = RESOLVED[p]
    if not got:
        UNOWNED_PATHS.append(p)
    elif len(got) > 1:
        AMBIGUOUS_PATHS.append(p)
    else:
        LANE_SPREAD.setdefault(got[0], []).append(p)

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

# —— 归属表自身的体检：报出真歧义 ——
# 「精确路径压过通配」是刻意允许的重叠（仲裁行要用 `dev/reviews/*` 做状态划销，同时
# 每个设计车道有自己的精确文件名），所以只报**同等具体度**下的多命中——那才是无法
# 机械判定谁是主人的情形。按实际文件枚举，不做 glob 交集运算：交集为空的两条通配也
# 可能永远不撞上同一个文件，报了只是噪音。
def print_grant_hygiene() -> str:
    """授权文件的体检结果。返回 "" 表示无致命问题。

    分层是刻意的：**门禁结论**（授权文件坏了、同一路径多张生效）会让 lint 返回 10，
    **卫生问题**（已消费的死条目、缺 ref）只打印。用完没删的条目不是无效策略，
    让它把 CI 变红等于把噪音升级成门禁。
    """
    if GRANTS_ERROR:
        print()
        print(f"    临时归属授权文件无效：{GRANTS_ERROR}")
        return GRANTS_ERROR
    if GRANT_CONFLICTS:
        print()
        print(f"    有 {len(GRANT_CONFLICTS)} 个路径同时挂着多张未消费的授权，"
              f"违反 §3.1「同一文件同一时刻只批一个」：")
        for path, entries in sorted(GRANT_CONFLICTS.items()):
            print(f"      {path}")
            for g in entries:
                print(f"          授权给 {g['lane']}（id {g['id']}）")
        return "重复授权"
    active = sum(len(v) for v in ACTIVE_GRANTS.values())
    if active or CONSUMED_GRANTS:
        print()
        print(f"    临时归属：{active} 张生效中，{len(CONSUMED_GRANTS)} 张已消费。")
    no_ref = [g for g in GRANTS if not (g.get("ref") or "").strip()]
    if no_ref:
        print(f"    建议补 ref：{len(no_ref)} 张授权没有留证的消息文件名。"
              f"§3.1 的留证在消息文件里，grants.json 只是执行层，而它的条目是会被清理的。")
        for g in no_ref[:10]:
            print(f"      {g['path']} → {g['lane']}（id {g['id']}）")
    if CONSUMED_GRANTS:
        print(f"    可清理：下面 {len(CONSUMED_GRANTS)} 张已经用掉，留着只是死数据"
              f"（不影响退出码）：")
        for g in CONSUMED_GRANTS[:10]:
            print(f"      {g['path']} → {g['lane']}（id {g['id']}）")
        if len(CONSUMED_GRANTS) > 10:
            print(f"      …… 另 {len(CONSUMED_GRANTS) - 10} 张")
    return ""


if LINT:
    print(f"归属表体检：{len(staged)} 个文件（已跟踪 + 未被忽略的未跟踪）")
    ambiguous: list[tuple[str, list[str]]] = []
    unowned: list[str] = []
    owned_count = 0
    decidable_overlap = 0
    for p in staged:
        best, hit = hits_of(p)
        if len(best) > 1:
            ambiguous.append((p, best))
        elif not best:
            unowned.append(p)
        else:
            owned_count += 1
            if len(hit) > 1:
                decidable_overlap += 1
    # fnmatch 把 [ ] 当字符类、? 当单字符：表里写 `file[0].txt` 匹配的是 file0.txt 而不是那个
    # 带方括号的文件名。不是绕过，是维护者直觉和闸不一致——只提示，不影响退出码。
    glob_chars = [(lane, pat) for lane, pats in owners.items() for pat in pats if "[" in pat or "?" in pat]
    if glob_chars:
        print()
        print(f"    提示：{len(glob_chars)} 条归属条目含 fnmatch 元字符 `[` 或 `?`，它们不是字面文件名：")
        for lane, pat in glob_chars[:10]:
            print(f"      {lane}: {pat}")
    print()
    if not ambiguous:
        print(f"    已判定归属的 {owned_count} 个文件不存在 canonical owner 歧义。")
        if decidable_overlap:
            print(f"    （{decidable_overlap} 个文件被多行命中，但精确路径压过通配，判定无歧义。）")
        if unowned:
            print(f"    另有 {len(unowned)} 个文件尚无 canonical owner；覆盖缺口由 guard.sh map 检查。")
        sys.exit(EXIT_BLOCK if print_grant_hygiene() else 0)
    print(f"    有 {len(ambiguous)} 个文件被多个**同等具体度**的条目同时命中——")
    print("    谁是写者无法机械判定，这些文件事实上没有唯一写者：")
    for p, got in sorted(ambiguous)[:40]:
        print(f"      {p}\n          同时命中 {'、'.join(got)}")
    if len(ambiguous) > 40:
        print(f"      …… 另 {len(ambiguous) - 40} 个")
    print()
    print("    修法：让其中一个车道的条目更具体（写到文件名），或把该路径从另一行删掉。")
    if unowned:
        print(f"    另有 {len(unowned)} 个文件尚无 canonical owner；覆盖缺口由 guard.sh map 检查。")
    print_grant_hygiene()
    sys.exit(EXIT_BLOCK)


def print_spread() -> None:
    print(f"    {SCOPE}横跨 {len(LANE_SPREAD)} 个车道：")
    for lane in sorted(LANE_SPREAD):
        print(f"      {lane:10} {len(LANE_SPREAD[lane])} 个")


def _print_paths(paths: list[str], limit: int = 20) -> None:
    for p in sorted(paths)[:limit]:
        print(f"      {p}")
    if len(paths) > limit:
        print(f"      …… 另 {len(paths) - limit} 个")


def print_unowned() -> None:
    """无主路径单独报：它是违规，但不是「别的车道的东西」。"""
    if not UNOWNED_PATHS:
        return
    print()
    print(f"    另有 {len(UNOWNED_PATHS)} 个路径不在归属表任何一行内——按 §3.1，"
          f"表外文件默认无写者，任何车道不得修改：")
    _print_paths(UNOWNED_PATHS)
    print(f"    要改它们：走消息向 `{ARBITER}` 申请临时归属，或请它补进归属表。")


# —— 源头拦：谁正在把一份坏的 grants.json 写进 HEAD，就拦谁 ——
# fail-closed 的正确位置在这里，而不是在「读到坏文件」那一刻拦所有人。命中的几乎总是
# 仲裁车道，而它用 `guard.sh grant` 写出来的文件本来就是合法的——手改出错才会碰到。
GRANTS_REL = f"{LANE_DIR}/{pa_config.GRANTS_FILE}"
if GRANTS_REL in staged:
    proc = subprocess.run(["git", "show", f":{GRANTS_REL}"], cwd=ROOT,
                          capture_output=True, text=True)
    if proc.returncode == 0:
        try:
            pa_config.load_grants(ROOT, LANE_DIR, lane_pattern=CFG["laneIdPattern"],
                                  rules_file=CFG["rulesFile"], text=proc.stdout)
        except pa_config.GrantsError as exc:
            print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）："
                  f"这次提交要把一份无效的 {pa_config.GRANTS_FILE} 写进历史")
            print()
            print(f"    {exc}")
            print()
            print(f"修好它再提交。`guard.sh grant` 写出来的文件是合法的，"
                  f"手改容易漏字段；`guard.sh lint` 会逐条校验。")
            sys.exit(block_or_pass())

# —— 这次提交要动用授权，但 commit-msg 钩子不在：拦 ——
# 没有那个钩子，`Parallel-Grant:` trailer 不会写入，授权用完也不会收回，
# 「只放行一次」直接退化成永久授权。这比拦下这一次提交糟得多。
# 注意范围：只拦**真的在用授权**的这一次。没用授权的提交由 guard.sh 打一行警告即可。
if HOOK and GRANT_APPLIED and not pa_config.commit_msg_hook_installed(ROOT):
    print("==> ownership-gate（拦截）：这次提交要动用临时归属授权，但 commit-msg 钩子没装")
    print()
    for path, g in sorted(GRANT_APPLIED.items()):
        print(f"    {path}\n        授权给 {g['lane']}（id {g['id']}）")
    print()
    print("没有 commit-msg 钩子，`Parallel-Grant:` trailer 不会写进提交信息，")
    print("这张授权用完也不会收回——「只放行一次」会变成永久授权。先装钩子：")
    print(f"    bash {LANE_DIR}/bin/guard.sh install-hook")
    sys.exit(EXIT_BLOCK)

if GRANT_CONFLICTS:
    print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）："
          f"{len(GRANT_CONFLICTS)} 个路径同时有多张未消费的临时归属授权")
    print()
    for path, entries in sorted(GRANT_CONFLICTS.items()):
        print(f"    {path}")
        for g in entries:
            print(f"        授权给 {g['lane']}（id {g['id']}）")
    print()
    print("§3.1 要求同一文件同一时刻只批一个申请方。请 `%s` 撤掉多余的那张。" % ARBITER)
    sys.exit(block_or_pass())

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
        sys.exit(block_or_pass())

# 同等具体度的多主人不是「工具崩了」，而是已经明确识别出的无效权限策略。若继续放行，
# 并列车道双方都会被 is_mine() 认作主人，「一个文件一个写者」会再次退化成口头纪律。
ambiguous_paths = {p: RESOLVED[p] for p in staged if len(RESOLVED[p]) > 1}
if ambiguous_paths:
    print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）："
          f"{SCOPE}含 {len(ambiguous_paths)} 个归属有歧义的路径")
    print()
    for p, got in sorted(ambiguous_paths.items()):
        print(f"    {p}\n        同时属于 {'、'.join(got)}")
    print()
    print("归属表在这里给不出唯一写者——这不是你越了界，是表的问题。")
    print(f"请 `{ARBITER}` 跑 `guard.sh lint` 看全量并改表：让其中一行更具体（写到文件名），")
    print("或者把该路径从另一行删掉。")
    print(f"紧急放行只能显式使用 {pa_config.ENV_GUARD}=off。")
    sys.exit(block_or_pass())

# —— 没设车道号：判不出「谁越界」，但判得出「这次带了几家的东西」——
if not LANE:
    if len(LANE_SPREAD) <= 1:
        only = next(iter(LANE_SPREAD), UNOWNED)
        owned = sum(len(v) for v in LANE_SPREAD.values())
        print(f"==> ownership-gate：未设 {pa_config.ENV_LANE}，只做了跨车道体检")
        if owned:
            print(f"    {SCOPE}里有主的 {owned} 个路径全部属于 `{only}`——如果你不是 `{only}`，"
                  f"你正在提交别人的工作。")
        print_unowned()
        print(f"    设了 {pa_config.ENV_LANE} 就能精确判：export {pa_config.ENV_LANE}=<你的车道号>")
        sys.exit(0)
    print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）："
          f"未设 {pa_config.ENV_LANE}，且{SCOPE}横跨多个车道")
    print()
    print_spread()
    print_unowned()
    print()
    print("共用一个工作目录就共用一个 git index：一次提交横跨多个车道，几乎总意味着")
    print("你把别人还没提交的工作一起带走了。")
    print()
    print("两条出路，各一条命令：")
    print(f"    export {pa_config.ENV_LANE}=<你的车道号>     # 之后闸能精确判出哪些不是你的")
    print(f"    {pa_config.ENV_GUARD}=off git commit ...     # 明确表示你就是要跨车道提交")
    sys.exit(block_or_pass())

if LANE not in owners:
    print(f"==> ownership-gate：归属表里没有 `{LANE}` 这一行，只按台账与消息文件判定")

# 一次提交横跨阈值个及以上车道，无论归属怎么算都该停一下。
# 越界判定依赖归属表解析得准，而表里可能有散文解析不了；横跨度不依赖那个。仲裁车道也不例外。
# 无主路径不进这个计数：它有自己的报告，不该把这条判据推高。
WIDE = len(LANE_SPREAD) >= WIDE_THRESHOLD

# 判定用 canonical owner，而不是「命中过我的任何一条通配」。两者不一致时后者永远放行
# 通配那一方：`shared/**` 的主人可以静默提交 `shared/specific.md`，哪怕那个文件精确地
# 属于别人。归属表指南推荐的「仲裁行通配 + 设计车道精确文件名」正是这种布局，所以这
# 不是边缘情形——保护只在一个方向上有效等于没有保护。
trespass = [p for p in staged if not is_mine(p)]
if not trespass and not WIDE:
    print(f"==> ownership-gate：{SCOPE} OK（{len(staged)} 个路径全部在 `{LANE}` 的归属内）")
    if len(LANE_SPREAD) > 1:
        print_spread()
    sys.exit(0)

if not trespass and WIDE:
    print(f"==> ownership-gate（{'拦截' if HOOK else '体检'}）："
          f"{len(staged)} 个路径都在 `{LANE}` 名下，但{SCOPE}横跨 {len(LANE_SPREAD)} 个车道")
    print()
    print_spread()
    print()
    print(f"横跨 {WIDE_THRESHOLD} 个及以上车道的提交要显式确认——越界判定依赖归属表解析得准，")
    print("而表里可能有解析不了的散文；横跨度不依赖那个，所以它是更硬的那道判据。")
    print()
    print("    git commit -m \"...\" -- <收窄到一个车道的路径>")
    print(f"    {pa_config.ENV_GUARD}=off git commit ...     # 确实要一次跨这么多")
    sys.exit(block_or_pass())

arbiter_soft = LANE == ARBITER and not ARBITER_PER_FILE_BLOCKS
verdict = "拦截" if HOOK and (not arbiter_soft or WIDE) else "体检"
others = [p for p in trespass if RESOLVED[p]]
print(f"==> ownership-gate（{verdict}）：{SCOPE}里有 {len(trespass)} 个路径不属于 `{LANE}`")
if others:
    print()
    for p in others:
        print(f"    {p}\n        属于 {owner_of(p)}")
print_unowned()
if GRANTS_ERROR:
    # 只有真的被拦了才说这句：没申请过授权的车道不该被这条噪音打扰。
    print()
    print(f"    另：{LANE_DIR}/{pa_config.GRANTS_FILE} 无效，本次判定当作没有任何临时归属。")
    print(f"    如果你持有 `{ARBITER}` 批准的授权，这就是你被拦的原因——把这句告诉它：")
    print(f"      {GRANTS_ERROR}")
print()
if WIDE:
    print(f"    并且{SCOPE}横跨 {len(LANE_SPREAD)} 个车道：")
    for lane in sorted(LANE_SPREAD):
        print(f"      {lane:10} {len(LANE_SPREAD[lane])} 个")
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
sys.exit(EXIT_BLOCK)
