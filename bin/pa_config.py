"""ParallelA2A 配置发现与加载。broker.py / ownership.py 共用，只依赖标准库。

配置是一份 JSON（默认 `<仓库根>/dev/parallel/parallel.json`），描述一个项目如何接入并行车道机制：
车道号长什么样、有哪几张令牌、归属表在哪、路径前缀怎么补、提交前跑什么校验。
未给的键全部取 DEFAULTS——一个空的 `{}` 也是合法配置。

查找顺序：
  1. 环境变量 PARALLEL_CONFIG 指向的文件
  2. <仓库根>/dev/parallel/parallel.json
  3. <仓库根>/.parallel/parallel.json
  4. <仓库根>/parallel.json
  5. <仓库根>/*/parallel.json 与 <仓库根>/*/*/parallel.json 里**自证**的那一份，即它的
     `laneDir` 恰好指向它自己所在的目录。这一步是给 `init.py --lane-dir <自定义>` 兜底的：
     不做的话装到 `coord/` 就等于没装——工具找不到配置，回落到 dev/parallel 的默认值，
     归属表解析为空，于是每个车道的每次提交都被判越界。自证条件让误认几乎不可能。
仓库根用 `git rev-parse --show-toplevel` 取；不在 git 仓库里就用当前目录。
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

ENV_CONFIG = "PARALLEL_CONFIG"
ENV_LANE = "PARALLEL_LANE"
ENV_BROKER = "PARALLEL_BROKER"
ENV_GUARD = "PARALLEL_GUARD"
# broker 的管理令牌：起 broker 的窗口和跑 `a2a break` 的窗口都要有同一个值。不入库、不写文件。
ENV_ADMIN = "PARALLEL_ADMIN_TOKEN"

DEFAULTS: dict = {
    "project": "Project",
    "laneDir": "dev/parallel",
    "rulesFile": "协作规则.md",
    "arbiterLane": "G",
    # 首列只认这个形状的车道号，避免把别的「反引号 | 内容」表格（例如令牌表）当成归属行。
    "laneIdPattern": r"^(G|[A-Z]+-[A-Z0-9]+)$",
    "tokens": ["结构令牌", "文档令牌"],
    "verifyCommand": "",
    "broker": {
        "host": "127.0.0.1",
        "port": 8765,
        "leaseSeconds": 7200,
        "maxWaitSeconds": 300,
        "defaultBlockingWait": 30,
        "awakeSeconds": 120,
        # poll 取走的消息要在这么多秒内 ack，否则视为客户端没收到、下次 poll 重投。
        "ackSeconds": 60,
        # 长轮询收到第一条后再安静这么多秒才返回，让错开几秒到达的几封信攒成一批（0 = 有就返回）。
        # 几个车道的回合是错开的，逐封返回会让 agent 每封信烧一整轮。只对 waitSeconds > 0 的 poll 生效。
        "settleSeconds": 10,
        # 随 poll 一起返回的房间事件（令牌变更、车道状态变更）最多留多少条。
        "eventsKeep": 500,
        # announce 上报的 state 含这些字串之一时不再续租：交付后忘了 release 的令牌
        # 不该被待命循环的心跳永久续下去，让它按租约自然到期。
        "noRenewStates": ["待交付", "已交付", "待命"],
        # journal.jsonl 超过这个字节数就轮转（保留最近三份）；一个车道的信箱最多留这么多条，超了丢最旧。
        "journalMaxBytes": 20971520,
        "mailMaxPerLane": 200,
        # 相对仓库根；空串表示 <laneDir>/broker-state
        "stateDir": "",
    },
    "ownership": {
        # 归属表里的代码路径省略的前缀（RedWar 是 Client/Assets/_Project/Code/）。空串表示不补。
        "codePrefix": "",
        # 以这些开头的条目不补 codePrefix。空列表 + 空 codePrefix 时不做任何前缀处理。
        "topLevel": [],
        # 比归属表更硬的规则：某前缀只有某车道能改，连仲裁车道也拦。
        "hardRules": [],
        # 一次提交横跨这么多车道即拦，无论归属怎么算。
        "wideThreshold": 3,
        # 仲裁车道本来就要跨车道落地，逐文件越界对它只提示；横跨阈值仍然生效。
        "arbiterPerFileBlocks": False,
        # 普查时只把这些后缀当「有人写的源文件」报遗漏。
        "sourceSuffixes": [".cs", ".py", ".sh", ".md", ".yml", ".yaml", ".json", ".ts", ".js",
                           ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".toml"],
    },
}


# 归属表里「一行归属」长什么样：首列是反引号包着的车道号（后面可跟说明），第二列是路径条目。
# 定义放在这里而不是 ownership.py 里，因为点名（roster.py）也要按同一个形状认出「有哪些车道」。
# 两处各写一份正则的话，谁改了表的形状就会有一处先漂，而漂掉的那处不会报错——它只会少认出
# 几个车道，于是点名把没起来的窗口算成「不在花名册里」，静默漏报。
OWNERSHIP_ROW_RE = re.compile(r"^\|\s*`([^`]+)`[^|]*\|(.+)\|\s*$")


def ownership_rows(text: str, lane_pattern: str):
    """逐行产出 (车道号, 第二列原文)。首列不匹配车道号形状的行不是归属行——
    协作规则里的令牌表首列也是反引号，靠这一条把它排除掉。"""
    lane_re = re.compile(lane_pattern)
    for line in text.splitlines():
        m = OWNERSHIP_ROW_RE.match(line)
        if m and lane_re.match(m.group(1)):
            yield m.group(1), m.group(2)


def repo_root(start: Path | None = None) -> Path:
    cwd = start or Path.cwd()
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                             capture_output=True, text=True, check=True).stdout.strip()
        return Path(out)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return cwd.resolve()


def _declares_own_dir(cand: Path, root: Path) -> bool:
    """这份 parallel.json 的 laneDir 是否指向它自己所在的目录。

    用它来认领自定义车道目录：`coord/parallel.json` 里写着 `"laneDir": "coord"` 就是
    自证的。顺手排除了仓库里恰好也叫 parallel.json 的无关文件（依赖目录、别的工具的
    配置）——它们不会声明一个正好等于自身位置的 laneDir。
    """
    try:
        data = json.loads(cand.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    try:
        actual = cand.parent.relative_to(root).as_posix()
    except ValueError:
        return False
    return _data_declares_dir(data, actual)


def _data_declares_dir(data: dict, actual: str) -> bool:
    declared = str(data.get("laneDir") or "").strip("/")
    return bool(declared) and declared == actual


def find_config(root: Path) -> Path | None:
    env = os.environ.get(ENV_CONFIG)
    if env:
        return Path(env)
    for cand in (root / "dev/parallel/parallel.json",
                 root / ".parallel/parallel.json",
                 root / "parallel.json"):
        if cand.is_file():
            return cand
    # 自定义 laneDir：有限深度（两层）里找自证的那一份。深度足够覆盖 `coord/` 与
    # `dev/parallel/` 这类布局；更深的目录请用 PARALLEL_CONFIG 显式指定。
    # 多份自证时不能默取字母序第一份：install-hook 的 pin_config 走的是这条路，钉错文件
    # 比没钉更糟。与 find_config_in_revision 同样的零 / 一 / 多逻辑。
    found = [cand for pattern in ("*/parallel.json", "*/*/parallel.json")
             for cand in sorted(root.glob(pattern)) if _declares_own_dir(cand, root)]
    if len(found) > 1:
        rels = [c.relative_to(root).as_posix() for c in found]
        raise AmbiguousConfigError(f"工作区有多份自证的 parallel.json，无法选择：{rels}。"
                                   f"用 {ENV_CONFIG} 指明，或删掉多余的那份。")
    return found[0] if found else None


def _git_blob(root: Path, revision: str, rel: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f"{revision}:{rel}"],
        cwd=root, capture_output=True, text=True,
    )
    return proc.stdout if proc.returncode == 0 else None


def _is_git_repo(root: Path) -> bool:
    try:
        proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root,
                              capture_output=True, text=True)
    except FileNotFoundError:
        return False
    return proc.returncode == 0


def _status_xy(root: Path, rel: str) -> str:
    """`git status --porcelain` 对这一个路径的两个状态位：X 是暂存区相对 HEAD，Y 是工作区相对暂存区。
    没有改动返回两个空格。比较文件内容不够：工作区把文件删了、或改动只 `git add` 了没提交，
    单看工作区文本都会漏报。"""
    proc = subprocess.run(["git", "status", "--porcelain=v1", "--untracked-files=all", "--", rel],
                          cwd=root, capture_output=True, text=True)
    line = proc.stdout.split("\n", 1)[0] if proc.returncode == 0 else ""
    return line[:2] if len(line) >= 2 else "  "


def _uncommitted_note(root: Path, rel: str, revision: str, in_head: bool) -> str:
    """rel 相对 HEAD 有什么未提交的差异，用一句人话说出来；没有差异返回空串。"""
    xy = _status_xy(root, rel)
    x, y = xy[0], xy[1]
    if not in_head:
        if xy == "??":
            return f"{rel} 还没提交进 {revision}——门禁看不到它，按「没有」处理；提交后才生效"
        if x == "A":
            return f"{rel} 已暂存但还没提交进 {revision}——门禁看不到它，按「没有」处理；提交后才生效"
        return ""
    parts = []
    if x == "D":
        parts.append("暂存区里已删除")
    elif x == "M":
        parts.append("暂存区有未提交改动")
    if y == "D":
        parts.append("工作区里已删除")
    elif y == "M":
        parts.append("工作区有未提交改动")
    if not parts:
        return ""
    return f"{rel} {'、'.join(parts)}，这里按 {revision} 里已提交的版本；门禁也只认那一份"


def authority_text(root: Path, path: Path, revision: str = "HEAD") -> tuple[str | None, str]:
    """权威层文件（归属表、parallel.json、grants.json）的**已提交**内容。

    门禁从 HEAD 判定（0.1.1 起）。任何告诉人或 agent「你能改什么、有哪些车道」的工具都必须读
    同一份，否则就是双重真相：仲裁车道在工作区改了表还没提交，`a2a brief` 说「能改」，提交却被拦。
    这个函数是唯一的读法，让「HEAD 是权威」不再是每个读者各自记得的约定。

    返回 (text, note)：text 为 None 表示该修订里没有这个文件；note 非空时是要一并展示给读者的
    一句话——工作区或暂存区有未提交改动 / 已删除、或文件只在工作区还没提交。不在 git 仓库里时
    退回工作区内容。
    """
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return (path.read_text(encoding="utf-8") if path.is_file() else None), ""
    if not _is_git_repo(root):
        return (path.read_text(encoding="utf-8") if path.is_file() else None), ""
    committed = _git_blob(root, revision, rel)
    return committed, _uncommitted_note(root, rel, revision, committed is not None)


# 权限输入：改任何一个都会改变门禁的判定，所以它们和归属表同源同节奏——只认 HEAD 里已提交的。
# 其余键（broker、tokens、verifyCommand）是运行参数，改端口不该要求仲裁车道先提交一次。
# 这是「权威层尽量小」在配置这一层的最小形态；文件本身还没拆成两节，见设计原理 §9。
POLICY_KEYS = ("project", "laneDir", "rulesFile", "arbiterLane", "laneIdPattern", "ownership")


def load_authority(root: Path | None = None, revision: str = "HEAD") -> tuple[Config, str]:
    """给 brief / roster 这类「告诉人或 agent 权限现状」的工具用：权限字段取 HEAD，运行参数取工作区。

    只把归属表改成读 HEAD 不够——`rulesFile` 指向哪个文件、`laneIdPattern` 认哪些车道、
    `arbiterLane` 是谁、`hardRules` 有哪些，全部来自 parallel.json；工作区里改了这几个字段
    没提交，读者与门禁看到的仍是两个世界。

    返回 (cfg, note)。HEAD 里没有配置时退回工作区并说明（首次接入）；HEAD 里配置有歧义时也退回
    工作区，note 里带上歧义说明——读者工具不做门禁，不该在这里死掉。工作区配置解析不了时
    全部字段用 HEAD 的。
    """
    root = root or repo_root()
    working_err = ""
    try:
        working = load(root)
    except (AmbiguousConfigError, ValueError) as exc:
        working, working_err = None, str(exc)
    if not _is_git_repo(root):
        if working is None:
            raise ValueError(working_err)
        return working, ""
    try:
        committed = load_revision(root, revision)
    except AmbiguousConfigError as exc:
        if working is None:
            raise
        return working, str(exc)
    except ValueError as exc:
        # HEAD 里的配置 JSON 写坏了：门禁那边会失败开放。这里同样退回工作区，但要说出来。
        if working is None:
            raise
        return working, f"{revision} 里的 parallel.json 解析不了（{exc}），这里按工作区；门禁此刻会失败开放"
    if committed is None:
        if working is None:
            raise ValueError(working_err)
        note = (f"{revision} 尚无 parallel.json——门禁此刻按工作区配置判定（仅用于首次接入），提交后才锁定"
                if working.path is not None else "")
        return working, note
    if working is None:
        return committed, f"工作区 parallel.json 解析不了（{working_err}），这里全部按 {revision} 已提交版本"
    data = copy.deepcopy(working.data)
    changed = [k for k in POLICY_KEYS if data.get(k) != committed.data.get(k)]
    for k in POLICY_KEYS:
        data[k] = copy.deepcopy(committed.data[k])
    cfg = Config(data, root, committed.path)
    note = ""
    if changed:
        rel = committed.path.relative_to(root).as_posix() if committed.path else "parallel.json"
        note = (f"{rel} 的权限字段 {'、'.join(changed)} 有未提交改动，这里按 {revision} 里已提交的版本；"
                f"门禁也只认那一份")
    return cfg, note


GRANTS_FILE = "grants.json"
GRANTS_VERSION = 1
GRANT_TRAILER = "Parallel-Grant"
LANE_TRAILER = "Lane"


class GrantsError(ValueError):
    """grants.json 结构不合法。调用方要把它当成「策略无效」而不是「工具崩了」。"""


UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                     r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def protected_paths(lane_dir: str, rules_file: str) -> tuple[str, ...]:
    """永远不能被临时归属授权的路径。

    授权是仲裁车道发的，这几个文件恰恰是「谁能发授权、谁拥有什么」的定义本身：
    把 grants.json 或归属表授出去，等于把签发权本身授出去，之后任何约束都失去意义。
    """
    ld = lane_dir.rstrip("/")
    return (f"{ld}/{GRANTS_FILE}", f"{ld}/parallel.json", f"{ld}/{rules_file}")


def parse_grants(text: str, where: str, lane_pattern: str = "",
                 lane_dir: str = "", rules_file: str = "") -> list[dict]:
    """解析 grants.json，逐条校验。

    宁可在这里报错也不要静默跳过一条坏记录：跳过意味着一张本该生效的授权无声失效，
    申请方会得到「你没有权限」而不是「授权写坏了」，那是最难查的一类现象。
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise GrantsError(f"{where}: 不是合法 JSON（{exc}）") from exc
    if not isinstance(data, dict):
        raise GrantsError(f"{where}: 顶层必须是 JSON 对象")
    version = data.get("version")
    if version != GRANTS_VERSION:
        raise GrantsError(f"{where}: version 必须是 {GRANTS_VERSION}，实际是 {version!r}")
    items = data.get("grants")
    if not isinstance(items, list):
        raise GrantsError(f"{where}: grants 必须是数组")
    banned = protected_paths(lane_dir, rules_file) if lane_dir else ()
    out: list[dict] = []
    seen_ids: set[str] = set()
    for i, item in enumerate(items):
        at = f"{where}: grants[{i}]"
        if not isinstance(item, dict):
            raise GrantsError(f"{at} 必须是对象")
        for key in ("id", "lane", "path", "reason"):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                raise GrantsError(f"{at} 缺少非空字符串字段 {key}")
        if not UUID_RE.match(item["id"]):
            raise GrantsError(f"{at} 的 id 必须是 UUID：{item['id']!r}")
        if lane_pattern and not re.match(lane_pattern, item["lane"]):
            raise GrantsError(f"{at} 的 lane「{item['lane']}」不匹配车道号形状 {lane_pattern}")
        path = item["path"]
        if path.startswith("/") or ".." in PurePosixPath(path).parts:
            raise GrantsError(f"{at} 的 path 必须是仓库内相对路径，且不含 ..")
        if any(ch in path for ch in "*?["):
            raise GrantsError(f"{at} 的 path 必须是精确路径，不能带通配——"
                              f"临时归属是给一个具体文件开的口子")
        if path == ".git" or path.startswith(".git/"):
            raise GrantsError(f"{at} 不能授权 .git/ 下的路径")
        if path in banned:
            raise GrantsError(f"{at} 不能授权 {path}：它定义了「谁能发授权、谁拥有什么」，"
                              f"授出去等于把签发权本身授出去")
        if item["id"] in seen_ids:
            raise GrantsError(f"{at} 的 id 与前面的条目重复：{item['id']}")
        seen_ids.add(item["id"])
        out.append(item)
    return out


def load_grants(root: Path, lane_dir: str, revision: str | None = "HEAD",
                lane_pattern: str = "", rules_file: str = "",
                text: str | None = None) -> list[dict]:
    """读取临时归属授权。revision 为 None 表示读工作区（只给 lint / map 用）。

    门禁档必须从 HEAD 读，理由和归属表完全一样：工作区与索引全体共用、谁都能写。
    索引也不行——`git commit -- <路径>` 时钩子看到的是一份从 HEAD 派生的临时索引，
    「stage 即生效」既不安全，实际上也根本不成立。

    给了 text 就直接校验它（用于校验暂存版本，即正在被写进 HEAD 的那一份）。
    """
    rel = f"{lane_dir.rstrip('/')}/{GRANTS_FILE}"
    kw = {"lane_pattern": lane_pattern, "lane_dir": lane_dir, "rules_file": rules_file}
    if text is not None:
        return parse_grants(text, rel, **kw)
    if revision is None:
        path = root / rel
        if not path.is_file():
            return []
        return parse_grants(path.read_text(encoding="utf-8"), rel, **kw)
    blob = _git_blob(root, revision, rel)
    if blob is None:
        return []
    return parse_grants(blob, f"{revision}:{rel}", **kw)


def grant_consumed(root: Path, grant: dict) -> bool:
    """这张授权用掉了没有。

    判据：since..HEAD 里存在一个**碰过被授权路径**、且提交信息里有一行正好是
    `Lane: <被授权车道>`（或 `Parallel-Grant: <id>`）的提交。两个条件都要：

    - 只看 trailer 不看路径，别的车道在自己无关的提交里写一行 `Parallel-Grant: <id>` 就能
      把授权「用掉」——拒绝服务。它碰不到那个路径，所以按路径过滤后不算。
    - 只看 `Parallel-Grant:` 不看 `Lane:`，被授权车道用完后 `git commit --amend -m 新信息`
      就把 trailer 抹掉了、授权复活可再用。amend 时 commit-msg 钩子仍会补 `Lane:`
      （它只看环境变量），而那次提交的 diff 里路径还在，所以仍判已消费。

    不用内容锚（blob）：别人对该文件的改动会把授权误关。
    since 缺失或不可达（rebase 过）时退回全量历史。
    """
    lane_line = f"{LANE_TRAILER}: {grant['lane']}"
    grant_line = f"{GRANT_TRAILER}: {grant['id']}"
    base = ["git", "log", "--format=%B%x1e", "--no-renames"]
    tail = ["--", grant["path"]]
    proc = subprocess.run(base + [f"{grant['since']}..HEAD"] + tail if grant.get("since") else base + tail,
                          cwd=root, capture_output=True, text=True)
    if proc.returncode != 0:
        proc = subprocess.run(base + tail, cwd=root, capture_output=True, text=True)
    for message in proc.stdout.split("\x1e"):
        rows = {row.strip() for row in message.splitlines()}
        if lane_line in rows or grant_line in rows:
            return True
    return False


def commit_msg_hook_installed(root: Path) -> bool:
    """commit-msg 钩子在不在。没有它，`Parallel-Grant:` trailer 不会写入，
    授权就永远不会被消费——发出去一张等于永久授权。"""
    proc = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=root,
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return False
    hook = Path(proc.stdout.strip())
    if not hook.is_absolute():
        hook = root / hook
    hook = hook / "hooks" / "commit-msg"
    try:
        return hook.is_file() and "ParallelA2A" in hook.read_text(encoding="utf-8")
    except OSError:
        return False


GIT_CONFIG_PIN = "parallel.config"


class AmbiguousConfigError(ValueError):
    """HEAD 里有多份自证的 parallel.json。和「配置 JSON 写坏」不同：后者是闸判不了（失败开放），
    这个是策略被人为弄成了歧义（任何车道都能在自己地盘提交一份自证配置），要拦下并指路。"""


def pinned_config_rel(root: Path) -> str | None:
    """`git config parallel.config` 里钉住的配置路径（相对仓库根）。由 install-hook 写入。

    .git/config 不在树里、不随提交走、改它和改 .git/hooks 一样是显式动作——和 GUARD=off
    同级，所以可以当权限输入的来源。"""
    proc = subprocess.run(["git", "config", "--get", GIT_CONFIG_PIN], cwd=root,
                          capture_output=True, text=True)
    rel = proc.stdout.strip().strip("/")
    return rel or None


def find_config_in_revision(root: Path, revision: str = "HEAD") -> tuple[Path, dict] | None:
    """在 git revision 中发现配置，供提交钩子读取已发布的权限输入。

    工作区里的 parallel.json 不能决定本次提交的权限：否则车道只需临时把 arbiterLane
    改成自己，或把 rulesFile 指向自己写的文件，就能在不提交配置的情况下自授权。

    **这里不看 PARALLEL_CONFIG。** 它曾经被接受（「只换读哪个文件，仍从 HEAD 读」），
    但车道能把它指向任何一个自己有权提交的文件——比如自己的台账，里面写上
    `"arbiterLane": "<自己>"`，提交，然后每次提交时带上这个变量，闸就把它当仲裁车道，
    逐文件越界只提示不拦。非常规位置的配置由 install-hook 钉进 .git/config 来解决。

    查找顺序：git config parallel.config → 三个固定位置 → 两层内唯一自证的 parallel.json。
    """
    pin = pinned_config_rel(root)
    if pin:
        text = _git_blob(root, revision, pin)
        if text is not None:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError(f"{revision}:{pin}: 顶层必须是 JSON 对象")
            return root / pin, data

    fixed = ("dev/parallel/parallel.json", ".parallel/parallel.json", "parallel.json")
    for rel in fixed:
        text = _git_blob(root, revision, rel)
        if text is None:
            continue
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError(f"{revision}:{rel}: 顶层必须是 JSON 对象")
        return root / rel, data

    tree = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "-z", revision],
        cwd=root, capture_output=True, text=True,
    )
    if tree.returncode != 0:
        return None

    found: list[tuple[Path, dict]] = []
    for rel in sorted(p for p in tree.stdout.split("\0") if p):
        parts = Path(rel).parts
        if not parts or parts[-1] != "parallel.json" or not (2 <= len(parts) <= 3):
            continue
        text = _git_blob(root, revision, rel)
        if text is None:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict) and _data_declares_dir(data, Path(rel).parent.as_posix()):
            found.append((root / rel, data))
    if len(found) > 1:
        # 任何在自己地盘里能建两层内目录的车道都能提交一份「自证」的 parallel.json，
        # 让这里出现多份。不能挑一份，也不能抛异常让闸失败开放——用 install-hook 把真的那份钉住。
        rels = [str(path.relative_to(root)) for path, _ in found]
        raise AmbiguousConfigError(
            f"{revision} 中有多份自证的 parallel.json，无法选择：{rels}。"
            f"请仲裁车道跑 guard.sh install-hook 把正确的那份钉进 git config {GIT_CONFIG_PIN}")
    return found[0] if found else None


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, data: dict, root: Path, path: Path | None):
        self.data = data
        self.root = root
        self.path = path

    def __getitem__(self, key: str):
        return self.data[key]

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    @property
    def lane_dir(self) -> Path:
        return self.root / self.data["laneDir"]

    @property
    def rules_file(self) -> Path:
        return self.lane_dir / self.data["rulesFile"]

    @property
    def state_dir(self) -> Path:
        custom = self.data["broker"].get("stateDir") or ""
        return (self.root / custom) if custom else (self.lane_dir / "broker-state")

    @property
    def broker_url(self) -> str:
        env = os.environ.get(ENV_BROKER)
        if env:
            return env.rstrip("/")
        b = self.data["broker"]
        return f"http://{b['host']}:{b['port']}"

    @property
    def tokens(self) -> tuple[str, ...]:
        return tuple(self.data["tokens"])

    @property
    def arbiter(self) -> str:
        return self.data["arbiterLane"]


def load_revision(root: Path | None = None, revision: str = "HEAD") -> Config | None:
    """从已提交 revision 加载配置；不存在配置时返回 None，不静默套默认值。"""
    root = root or repo_root()
    found = find_config_in_revision(root, revision)
    if found is None:
        return None
    path, data = found
    return Config(_merge(DEFAULTS, data), root, path)


def load(root: Path | None = None, path: Path | None = None) -> Config:
    root = root or repo_root()
    path = path or find_config(root)
    data = {}
    if path is not None and path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{path}: 顶层必须是 JSON 对象")
    return Config(_merge(DEFAULTS, data), root, path)


if __name__ == "__main__":
    cfg = load()
    print(json.dumps({"root": str(cfg.root), "config": str(cfg.path), **cfg.data},
                     ensure_ascii=False, indent=2))
