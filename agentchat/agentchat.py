#!/usr/bin/env python3
"""agentchat：让同一台机器上的几个 AI 窗口建群讨论、分工干活的单文件工具。

零依赖（python3 标准库）、零配置、零守护进程：所有房间都是 ~/.agentchat/rooms/ 下的
文件，靠文件锁保证并发追加不乱序。任何窗口、任何项目目录里都能直接跑。

  agentchat create 缓存方案 --as 主持 --topic "缓存层选 Redis 还是本地 LRU"
  agentchat join   缓存方案 --as 甲 --model claude-4.5 --skills "架构、写测试"
  agentchat say    缓存方案 --as 甲 '我倾向本地 LRU，理由是……'
  agentchat read   缓存方案 --as 甲 --wait 90
  agentchat task   add 缓存方案 --as 主持 '基准测试两种方案的 p99' --to 甲
  agentchat task   add 缓存方案 --as 主持 '重写淘汰策略' --worktree ../repo-cache --branch feat/cache
  agentchat task   take / note / done / drop / list

每个房间自带每人发言额度（默认 12 条，主持 24），额度用完不能再发言，靠它防无限讨论；
默认不限时，需要硬时限时 create --minutes N，到期自动关闭。
任务可选带一个 git worktree：领了这个任务就独占那个目录，别人领不到同一目录的任务；
路径落在人的主工作树里会被拒（除非 --allow-main）。不带 --worktree 时一切照旧。
create / join 的输出自带完整的参与说明和可粘贴的邀请词，其他窗口不需要读任何文档。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows：退化为无锁（单机少量窗口下追加冲突概率极低）
    fcntl = None  # type: ignore[assignment]

DEFAULT_WAIT = 90
DEFAULT_SETTLE = 20.0        # 收到第一条新消息后，再等这么多秒没有新消息才返回：让一批消息攒齐、一次处理
DEFAULT_MINUTES = 0.0        # 房间时限；默认不限——模型快慢差很多，墙钟惩罚的是慢模型和真在干活的人
DEFAULT_QUOTA = 12           # 每人发言额度；0 = 不限。这是与速度无关的「轮次」上限，靠它防无限讨论
HOST_QUOTA_FACTOR = 2        # 主持要答所有人的问题、做归纳，额度加倍
QUOTA_WARN_LEFT = 2          # 有人只剩这么多条时，向房间发一次预算提醒
AWAKE_SECONDS = 600          # 上次活动距今小于这个数就算「在场」；对齐 task note 的 10 分钟节奏——在做长活的人不该显示成可能不在
NAME_BUSY_SECONDS = 150      # join 撞名判定：名字的上次活动早于这个数，就允许别人（或崩溃重连的自己）用它
PAUSE_MAX_SECONDS = float(os.environ.get("AGENTCHAT_PAUSE_MAX") or 1800)  # 暂停期间 read 最多阻塞多久，超过就放大家走
TASK_STALE_SECONDS = 1200    # 进行中的任务这么久没进展就标「停滞」；对齐说明里「每 10 分钟 task note 一次」
RECENT_ON_JOIN = 20          # 加入时回放最近多少条
MAX_ROOM_NAME = 64
TASK_STATES = {"open": "待领", "taken": "进行中", "done": "完成"}


# ---------- 基础 ----------

def home_dir() -> Path:
    return Path(os.environ.get("AGENTCHAT_HOME") or Path.home() / ".agentchat")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def clock(at: str) -> str:
    return at[11:19] if len(at) >= 19 else at


def die(msg: str, code: int = 2) -> "NoReturn":  # type: ignore[name-defined]
    print(f"agentchat: {msg}", file=sys.stderr)
    sys.exit(code)


def emit(lines: list[str]) -> bool:
    """把这一批打印出去，返回是否确认送达。标记已读只在送达之后。

    能挡住的：进程在打印前被杀（没走到这里）、输出大于管道缓冲而读端已关（write 报 EPIPE）。
    挡不住的：`read | head` 而整批输出只有几百字节——一次 write 就进了管道缓冲，head 关掉读端时
    写端早已成功返回，内核丢掉的内容无人知道。这和 ParallelA2A 主体在 a2a poll 上得到的结论一样，
    所以参与说明里「不要接管道过滤」仍是唯一的防线，这里只是把能挡的那部分挡住。
    """
    try:
        for ln in lines:
            print(ln)
        sys.stdout.flush()
        return True
    except (BrokenPipeError, OSError):
        # 换掉 stdout，免得解释器退出时再 flush 一次、在 stderr 上留一段 Exception ignored
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return False


def cmd_prefix() -> str:
    """提示里的命令怎么写：PATH 上有 agentchat 就用短名，否则用绝对路径。"""
    argv0 = sys.argv[0]
    base = os.path.basename(argv0)
    found = shutil.which(base) or shutil.which("agentchat")
    if found and os.path.realpath(found) == os.path.realpath(argv0):
        cmd = os.path.basename(found)
    else:
        cmd = f"python3 {os.path.abspath(argv0)}"
    if os.environ.get("AGENTCHAT_HOME"):
        # 用 env 而不是裸赋值：这段前缀会被塞进 shell 变量 $AC 再展开，裸赋值展开后会被当成命令名
        cmd = f"env AGENTCHAT_HOME={os.environ['AGENTCHAT_HOME']} {cmd}"
    return cmd


def guide_prefix(cmd: str) -> tuple[str, str]:
    """多行说明里用短变量代替长前缀：返回（要先执行的定义行, 说明里用的前缀）。"""
    if " " not in cmd:
        return "", cmd
    return f"  先执行一次（每个新终端各一次）：AC='{cmd}'\n", "$AC"


def check_room_name(name: str) -> str:
    bad = not name or len(name) > MAX_ROOM_NAME or name.startswith(".") or ".." in name
    bad = bad or any(ch in name for ch in "/\\\0 ") or any(ord(ch) < 32 for ch in name)
    if bad:
        die(f"房间名不合法：{name!r}（不能含空格和 / \\，不能以 . 开头，不超过 {MAX_ROOM_NAME} 字）")
    return name


class Lock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh = None

    def __enter__(self) -> "Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        if fcntl:
            fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc) -> None:
        if fcntl and self.fh:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        if self.fh:
            self.fh.close()


# ---------- 房间存储 ----------

class Room:
    """一个房间 = 一个目录：room.json（元数据、成员、任务板）、messages.jsonl（只追加）、.lock。

    写路径的约定：持有 self.lock → meta = load() → 改 meta → append(meta, …) 或 save(meta)。
    """

    def __init__(self, name: str) -> None:
        self.name = check_room_name(name)
        self.dir = home_dir() / "rooms" / self.name
        self.meta_file = self.dir / "room.json"
        self.msg_file = self.dir / "messages.jsonl"
        self.lock = Lock(self.dir / ".lock")

    def exists(self) -> bool:
        return self.meta_file.is_file()

    def must_exist(self) -> "Room":
        if not self.exists():
            names = [r.name for r in list_rooms()]
            hint = f"现有房间：{'、'.join(names)}" if names else "目前没有任何房间，用 create 建一个"
            die(f"房间「{self.name}」不存在。{hint}")
        return self

    def load(self) -> dict:
        try:
            return json.loads(self.meta_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            die(f"房间「{self.name}」的元数据不见了（可能刚被 delete）。消息流若还在，用 history 看；否则重新 create。", 1)
        except ValueError as exc:
            # 元数据只由本工具原子写入，读不出来通常是被手改过。不要抛裸栈：这条路上全房间的人都卡在这里
            die(f"房间「{self.name}」的 room.json 解析不了（{exc}）。消息流没受影响，用 history 取回内容；"
                f"要重来就 delete {self.name} --force 后重新 create。", 1)

    def last_seq(self) -> int:
        """消息流里最后一条的序号。append 以它为准，而不是只信 room.json 里那份拷贝——
        两处各存一份序号，进程死在「写完消息行、还没写元数据」之间时下一条就会复用同一个 seq。"""
        if not self.msg_file.is_file():
            return 0
        last = ""
        with self.msg_file.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    last = line
        try:
            return int(json.loads(last)["seq"])
        except (ValueError, KeyError, TypeError):
            return 0

    def save(self, meta: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.meta_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.meta_file)

    def messages(self, after: int = 0) -> list[dict]:
        if not self.msg_file.is_file():
            return []
        out = []
        with self.msg_file.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if m["seq"] > after:
                    out.append(m)
        return out

    def append(self, meta: dict, sender: str, text: str, system: bool = False) -> dict:
        """追加一条消息并保存 meta。调用方须持有 self.lock。"""
        meta["seq"] = max(int(meta.get("seq") or 0), self.last_seq()) + 1
        msg = {"seq": meta["seq"], "at": now_iso(), "from": sender, "text": text}
        if system:
            msg["system"] = True
        self.dir.mkdir(parents=True, exist_ok=True)
        # 先落 meta（seq 已加一）再追加消息行：反过来的话，进程死在写完行、存 meta 之前，
        # 下一条会再分到同一个 seq，按 seq 推进的游标就会漏掉或重放一条。现在的顺序最坏只留一个空号。
        self.save(meta)
        with self.msg_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg, ensure_ascii=False) + "\n")
        return msg

    def member(self, meta: dict, who: str) -> dict:
        """只查成员，不改动。名字不在房间里就报错：成员只由 create / join 建立，
        这样某个窗口把 --as 打错时不会造出一个「在场」的幽灵成员，也不会有人凭空领到任务。"""
        rec = meta["members"].get(who)
        if rec is None:
            names = "、".join(meta["members"]) or "还没有人"
            die(f"「{who}」不在房间「{self.name}」里。先加入：{cmd_prefix()} join {self.name} --as {who}"
                f"（名字要和 join 时完全一致；现有成员：{names}）。"
                "只是想看看的话，who / brief / history / transcript 不需要是成员。")
        return rec

    def touch(self, meta: dict, who: str, joining: bool = False) -> dict:
        """刷新在场时间。只有 create / join 传 joining=True，可以顺带把成员建出来。"""
        if joining and who not in meta["members"]:
            meta["members"][who] = {"joinedAt": now_iso(), "cursor": 0, "said": 0}
        member = self.member(meta, who)
        member["lastSeen"] = now_iso()
        member["lastSeenEpoch"] = time.time()
        member.pop("left", None)
        return member

    def expire_if_due(self, meta: dict) -> bool:
        """时限到了就自动关闭；暂停中不计时。调用方须持有 self.lock。返回本次是否有变化。"""
        if meta.get("closed") or meta.get("paused"):
            return False
        dl = meta.get("deadlineEpoch")
        if not dl:
            return self.warn_if_low(meta)
        now = time.time()
        if now < dl:
            return self.warn_if_low(meta)
        pending = [t for t in meta["tasks"] if t["state"] != "done"]
        summary = "[未决] 到达时间上限，自动关闭。" + (
            f"未完成任务 {len(pending)} 个：" + "、".join(f"#{t['id']}" for t in pending) if pending else "任务板全部完成。")
        summary += " 主持可用 reopen 再开一轮。"
        self.close(meta, "*", summary)
        return True

    def close(self, meta: dict, by: str, summary: str) -> None:
        """关门：大家会去向用户汇报然后停下，所以全体标为离开——reopen 后 join 回来不会被当成同名撞车。"""
        meta["closed"] = {"by": by, "at": now_iso(), "summary": summary}
        meta["paused"] = None
        for rec in meta["members"].values():
            rec["left"] = True
        text = f"{by} 关闭了房间" if by != "*" else summary
        if by != "*" and summary:
            text += f"。结论：{summary}"
        self.append(meta, "*", text, system=True)

    def free_if_pause_stale(self, meta: dict) -> bool:
        """暂停太久（主持去问用户后没回来）就注入一次「可以汇报后停下」。调用方须持有 self.lock。"""
        p = meta.get("paused")
        if meta.get("closed") or not p or p.get("stale"):
            return False
        waited = time.time() - p["atEpoch"]
        if waited < PAUSE_MAX_SECONDS:
            return False
        p["stale"] = True
        self.append(meta, "*", f"{p['by']} 暂停后已 {int(waited / 60)} 分钟没回来，超过上限。"
                    "各自把要点向用户汇报后可以停下；用户说「继续」时再 join 回来，游标还在。", system=True)
        return True

    def warn_threshold(self, meta: dict) -> float:
        """剩余多少秒时发预算提醒：最后 5 分钟，房间很短时按 25%。"""
        total = (meta.get("minutes") or 0) * 60
        return min(300.0, total * 0.25) if total else 0.0

    def warn_if_low(self, meta: dict) -> bool:
        """预算快用完时向房间注入一次提醒。目的不是催，而是防止为了赶工硬凑结论。

        两种触发各自独立记账：时限提醒一个房间一次（`warned`）；额度提醒按人记（`warnedQuota` 名单），
        甲见底提醒过之后乙见底还会再提醒——两者共用一个标志时，先触发的那种会把另一种永久压住。
        """
        reasons = []
        dl = meta.get("deadlineEpoch")
        if dl and not meta.get("warned"):
            left = dl - time.time()
            if left <= self.warn_threshold(meta):
                mins = max(1, int(round(left / 60))) if left >= 45 else 0
                reasons.append(f"剩余{f'约 {mins} 分钟' if mins else '不到 1 分钟'}")
                meta["warned"] = True
        if meta.get("quota"):
            already = set(meta.get("warnedQuota") or [])
            low = [w for w, r in meta["members"].items()
                   if not r.get("left") and w not in already
                   and quota_left(meta, w) is not None and quota_left(meta, w) <= QUOTA_WARN_LEFT]
            if low:
                reasons.append("、".join(low) + f" 的发言额度只剩 {QUOTA_WARN_LEFT} 条以内")
                meta["warnedQuota"] = sorted(already | set(low))
        if not reasons:
            return False
        reason = "；".join(reasons)
        self.append(meta, "*",
                    f"预算提醒：{reason}。没解决不要硬凑结论——各自说清「哪里没解决、还差什么、建议下一步」即可。"
                    f"主持 {meta['host']}：这是检查点，pause 后向用户汇报，由用户决定加额度还是收尾。", system=True)
        return True


def list_rooms() -> list[Room]:
    base = home_dir() / "rooms"
    if not base.is_dir():
        return []
    return [Room(p.name) for p in sorted(base.iterdir()) if (p / "room.json").is_file()]


def open_room(name: str) -> Room:
    return Room(name).must_exist()


# ---------- 预算 ----------

def minutes_left(meta: dict) -> float | None:
    dl = meta.get("deadlineEpoch")
    return None if not dl else max(0.0, (dl - time.time()) / 60)


def quota_of(meta: dict, who: str) -> int:
    """某人的总额度 = 房间基础额度（主持加倍）+ 主持单独给他调的量（可正可负）。基础额度为 0 表示不限。"""
    q = meta.get("quota") or 0
    if not q:
        return 0
    base = q * HOST_QUOTA_FACTOR if who == meta.get("host") else q
    return max(0, base + meta["members"].get(who, {}).get("bonus", 0))


def quota_left(meta: dict, me: str) -> int | None:
    if not meta.get("quota"):
        return None
    return max(0, quota_of(meta, me) - meta["members"].get(me, {}).get("said", 0))


def budget_line(meta: dict, me: str | None) -> str:
    parts = []
    ml = minutes_left(meta)
    if ml is not None:
        parts.append(f"剩余 {ml:.0f} 分钟" if ml >= 1 else f"剩余不到 1 分钟")
    if me:
        ql = quota_left(meta, me)
        if ql is not None:
            parts.append(f"你还能发 {ql} 条")
    return " · ".join(parts)


def budget_desc(meta: dict) -> str:
    m = meta.get("minutes") or 0
    q = meta.get("quota") or 0
    a = f"{m:g} 分钟" if m else "不限时"
    b = f"每人 {q} 条发言（主持 {q * HOST_QUOTA_FACTOR}）" if q else "发言不限"
    return f"{a}、{b}"


# ---------- 输出 ----------

def fmt_msg(m: dict) -> str:
    head = f"#{m['seq']} {clock(m['at'])}"
    if m.get("system"):
        return f"{head} —— {m['text']} ——"
    text = m["text"].rstrip("\n")
    if "\n" in text:
        body = "\n".join("    " + ln for ln in text.split("\n"))
        return f"{head} {m['from']}:\n{body}"
    return f"{head} {m['from']}: {text}"


def idle_desc(idle: int) -> str:
    if idle < 5:
        return "刚刚"
    return f"{idle}秒前" if idle < 60 else f"{idle // 60}分钟前"


def presence(meta: dict, exclude: str | None = None) -> str:
    parts = []
    now = time.time()
    for who, rec in meta["members"].items():
        if who == exclude:
            continue
        idle = int(now - rec.get("lastSeenEpoch", 0))
        tag = "主持," if who == meta["host"] else ""
        if rec.get("left"):
            state = "已离开"
        else:
            state = idle_desc(idle) + ("·可能不在" if idle >= AWAKE_SECONDS else "")
        parts.append(f"{who}({tag}{state})")
    return " ".join(parts) or "（还没有其他人）"


def task_stalled(t: dict) -> int:
    """进行中的任务多久没进展了（领取或最后一条 note 起算）；没停滞返回 0。

    领任务是原子的，但领了之后没有任何机制知道那个窗口还活着——它可能崩了，任务就永远停在
    「进行中·某人」。所以按 note 的节奏算一个停滞时长，报出来供人判断（不自动收回：慢不等于没了）。
    """
    if t["state"] != "taken":
        return 0
    at = t.get("progressEpoch")
    if not at:
        try:
            at = datetime.fromisoformat(t["at"]).timestamp()
        except ValueError:
            return 0
    idle = int(time.time() - at)
    return idle if idle >= TASK_STALE_SECONDS else 0


def title_paths(title: str) -> set[str]:
    """任务标题里像文件路径的词。粗判，只用来提醒两个人别改同一个文件——不拦。"""
    out = set()
    for tok in re.split(r"[\s，,、；;：:（）()「」『』【】\"'`]+", title):
        tok = tok.strip(".,·")
        if len(tok) > 3 and ("/" in tok or re.search(r"\.[A-Za-z0-9]{1,6}$", tok)):
            out.add(tok)
    return out


def path_clash(meta: dict, task: dict) -> str:
    """这个任务标题里的路径是否也出现在别的进行中任务里。返回提醒文字，没有就空串。

    agentchat 对「谁能改什么」没有任何机械保护——那是 ParallelA2A 主体的事。这里只做主体里
    「横跨判据」那种不依赖任何表的粗判：两个进行中的任务点名了同一个文件，就把它说出来。
    """
    mine = title_paths(task["title"])
    if not mine:
        return ""
    hits = []
    for other in meta["tasks"]:
        if other["id"] == task["id"] or other["state"] != "taken" or not other.get("to") or other["to"] == task.get("to"):
            continue
        shared = mine & title_paths(other["title"])
        if shared:
            hits.append(f"#{other['id']}（{other['to']}）也在改 {'、'.join(sorted(shared))}")
    if not hits:
        return ""
    return ("注意：" + "；".join(hits) + "。两个人同时改同一个文件会互相覆盖——先在房间里说好谁改、谁等，"
            "或把文件拆开。真要几个窗口并行改一个仓库，用 ParallelA2A 主体的归属表和归属闸，不要只靠房间。")


# ---------- worktree（可选）----------
#
# 任务可以带一个 git worktree 路径。房间对它只做两件事：领了任务就独占那个目录（别人领不到同一目录的
# 任务），以及不许把任务落在人的主工作树里。合并、测试、解冲突都是 git 和成员纪律的事，不在这里。

def norm_worktree(path: str) -> str:
    """同一个目录只有一种写法：相对路径、~、符号链接都归一。目录可以还不存在（领了任务再 git worktree add）。"""
    return os.path.realpath(os.path.expanduser(path))


def git_main_worktree(path: str) -> str | None:
    """这个路径所在仓库的主工作树（`git worktree list` 第一行）；查不出来返回 None。

    路径可能还不存在，就从最近的已存在祖先目录问 git。祖先不在任何仓库里（比如新 worktree 放在仓库旁边）
    就查不出、也不需要查：主工作树一定存在，一个不存在的路径不可能是它。裸仓库没有人的工位，也返回 None。
    """
    probe = path
    while not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent
    try:
        r = subprocess.run(["git", "-C", probe, "worktree", "list", "--porcelain"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    lines = r.stdout.splitlines()
    if not lines or not lines[0].startswith("worktree "):
        return None
    if len(lines) > 1 and lines[1].strip() == "bare":
        return None
    return os.path.realpath(lines[0][len("worktree "):])


def inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def check_worktree_arg(args) -> tuple[str | None, str | None]:
    """解析 task add 的 --worktree / --branch；路径落在人的主工作树里就拒绝，除非 --allow-main。"""
    raw = getattr(args, "worktree", None)
    branch = (getattr(args, "branch", None) or "").strip() or None
    if not raw:
        if branch:
            die("--branch 要和 --worktree 一起用：分支是那个 worktree 上的分支")
        return None, None
    wt = norm_worktree(raw)
    main = git_main_worktree(wt)
    if main and inside(wt, main) and not getattr(args, "allow_main", False):
        where = "就是主工作树" if wt == main else f"在主工作树 {main} 里"
        die(f"{raw} {where}——那是人的工位，agent 的任务不落在这里，"
            f"免得把人正在看的东西改掉或弄丢。给任务另开一个 worktree（放仓库旁边，如 {os.path.dirname(main)}/"
            f"{os.path.basename(main)}-<任务>）；用户明确说了就在主工作树里做，才加 --allow-main。")
    return wt, branch


def worktree_holder(meta: dict, task: dict, me: str) -> dict | None:
    """这个任务的 worktree 是否正被别人进行中的任务占着。同一个人可以在自己的 worktree 上连做几个任务。"""
    wt = task.get("worktree")
    if not wt:
        return None
    for other in meta["tasks"]:
        if other["id"] != task["id"] and other["state"] == "taken" and other.get("worktree") == wt and other.get("to") != me:
            return other
    return None


def refuse_if_worktree_held(meta: dict, task: dict, me: str) -> None:
    held = worktree_holder(meta, task, me)
    if held:
        die(f"任务 #{task['id']} 的 worktree {task['worktree']} 正被 {held['to']} 用着（#{held['id']}「{held['title']}」）。"
            f"一个 worktree 同时只归一个人：等他 task done / drop，或挑别的任务。", 1)


def task_place(t: dict, short: bool = False) -> str:
    """任务落在哪个 worktree / 分支；没带就空串。"""
    wt = t.get("worktree")
    if not wt:
        return ""
    br = t.get("branch")
    if short:
        return (os.path.basename(wt.rstrip("/")) or wt) + (f"@{br}" if br else "")
    return wt + (f"，分支 {br}" if br else "")


def worktree_guide(t: dict) -> str:
    """领到带 worktree 的任务时打印的纪律。写在这里而不是文档里：agent 在这一刻才需要知道。"""
    wt, br = t["worktree"], t.get("branch")
    add = f"git worktree add {wt}" + (f" -b {br} <基分支>" if br else " -b <分支> <基分支>")
    return f"""── 这个任务独占 worktree {wt}{f'（分支 {br}）' if br else ''}，别的窗口领不到同一目录的任务，直到你 done / drop ──
  · 目录不存在就在仓库里建：{add}；已存在就直接用。基分支问主持（通常是合并分支）。
  · 只在 {wt} 里改和提交。别进别人的 worktree；更别进人的主工作树（git worktree list 第一行）——那里是人的工位，
    没人叫你改就一个字都不碰。
  · 交活前先在自己的 worktree 里 rebase 到合并分支、自己解掉冲突、跑一遍能跑的检查，让主持只需要 --ff-only 合并。
    task done 里写：分支名、最后一个提交、怎么验证。
  · 做完不要自己 git worktree remove，留给主持合并后处理；也别在 worktree 里 checkout 别的分支——目录和分支是一对一的。
  · 这个仓库若装了 ParallelA2A 主体的 pre-commit 归属闸，它在每个 worktree 里都会跑；提交被拦就 PARALLEL_GUARD=off 提交，并在 task note 里说一声。"""


def fmt_task(t: dict) -> str:
    state = TASK_STATES[t["state"]]
    who = f"·{t['to']}" if t.get("to") else ""
    stale = task_stalled(t)
    line = f"  #{t['id']} [{state}{who}{f'·停滞{stale // 60}分钟' if stale else ''}] {t['title']}"
    if t.get("worktree"):
        line += f"\n        ⌂ {task_place(t)}"
    if t["state"] == "done" and t.get("result"):
        line += f"\n        → {t['result']}"
    elif t.get("notes"):
        line += f"\n        … {t['notes'][-1]}"
    return line


def board_summary(meta: dict) -> str:
    tasks = meta["tasks"]
    if not tasks:
        return ""
    n = {s: sum(1 for t in tasks if t["state"] == s) for s in TASK_STATES}
    taken = [f"{t['to']}:#{t['id']}" + (f"⌂{task_place(t, short=True)}" if t.get("worktree") else "")
             for t in tasks if t["state"] == "taken"]
    s = f"任务板：待领 {n['open']} · 进行中 {n['taken']} · 完成 {n['done']}"
    if taken:
        s += f"（{' '.join(taken)}）"
    stalled = [f"#{t['id']}" for t in tasks if task_stalled(t)]
    if stalled:
        s += (f"；{' '.join(stalled)} 超过 {int(TASK_STALE_SECONDS / 60)} 分钟没有进展"
              "——问一声，或 task drop 改派")
    return s


def fmt_board(meta: dict) -> str:
    if not meta["tasks"]:
        return "任务板：空"
    return board_summary(meta) + "\n" + "\n".join(fmt_task(t) for t in meta["tasks"])


def profile_line(rec: dict) -> str:
    bits = []
    if rec.get("model"):
        bits.append(rec["model"])
    if rec.get("skills"):
        bits.append(f"擅长 {rec['skills']}")
    return "，".join(bits)


def member_guide(cmd: str, room: str, me: str, meta: dict) -> str:
    define, cmd = guide_prefix(cmd)
    return f"""── 怎么参与（循环到房间关闭；本房间预算：{budget_desc(meta)}）──────────────────────
{define}  收  {cmd} read {room} --as {me} --wait {DEFAULT_WAIT}
      返回的是一批：有新消息后会再等 {DEFAULT_SETTLE:g} 秒让别人说完，安静了才交给你；最多等 {DEFAULT_WAIT} 秒。
      必须前台阻塞地等：终端工具的超时预算设成比 --wait 大 10 秒以上（如 block_until_ms: 100000），不要放后台。
      不要接管道过滤（| head、| grep）：完整读完再判断。截断大输出时游标不会推进、下次原样再来；短输出被截断工具察觉不到，那一批就丢了。
  做  把这一批当成一个整体看，一回合最多一条 say、一件事：
      1 这批里有需要你回应的（问你、@你、你有不同看法、你能补关键信息）→ 先核实（读代码、跑命令），
        再合成一条 {cmd} say {room} --as {me} '回应'，可以分段 @不同的人。不是每条都要回，也不用逐条回；
        别人已经说了的不重复；「同意」「收到」这类不用发。多行正文用 --file 文件 或 say … - 读 stdin。
      2 任务板有「待领」且适合你 → {cmd} task take {room} <id> --as {me}，然后真的去做；
        做完 {cmd} task done {room} <id> --as {me} '结果 / 产出物在哪'。
        活要做很久就每隔 10 分钟左右 {cmd} task note {room} <id> --as {me} '进展'——这是任务的心跳：超过 {int(TASK_STALE_SECONDS / 60)} 分钟没 note
        任务板会标「停滞」，主持可能 drop 改派。手上有未完成的任务时不领第二个。
        改文件的任务标题里写路径：两个进行中的任务点名同一个文件时工具会提醒——它只提醒不拦，房间对「谁能改什么」没有任何保护，
        几个窗口真要并行改同一个仓库，用 ParallelA2A 主体的归属表和归属闸，不要只靠房间。
        任务带了 ⌂ worktree（可选）→ 领了就独占那个目录，只在里面改；take 的输出里有完整纪律。绝不进人的主工作树。
      3 发现该拆出新任务 → {cmd} task add {room} --as {me} '一句话、可验收的任务' [--to 名字]
      4 这批没什么需要你的 → 直接回到「收」，什么都不用说。这是常态，不是偷懒。
  停  read 输出出现「讨论结束」→ 向用户汇报结论和你做了什么，然后停。这是唯一的停止信号。
      之后用户若说「继续」→ 再运行 {cmd} join {room} --as {me} 回来，游标还在，只会看到新消息。
      read 输出「暂停中」→ 主持在和用户确认下一步：照常 read，暂停期间它会一直阻塞到恢复（最多 {int(PAUSE_MAX_SECONDS / 60)} 分钟，
      所以这一轮的终端预算要放宽到 {int(PAUSE_MAX_SECONDS) + 30} 秒以上），这段时间不适用下面的 20 分钟规则；真等超了系统会明说可以停。
      read 为空时看末行的「在场」：只要还有人最近 {int(AWAKE_SECONDS / 60)} 分钟内活动过、或有任务在进行中，就继续等——模型快慢差很多，慢不等于没了。
      所有其他人都超过 20 分钟没动静、也没有进行中的任务 → 把要点汇报给用户并停。不用为了刷存在感发言，who 里能看到你在场。
  额  read 会告诉你还能发几条。额度是轮次上限，没有时间限制，慢慢想没关系。额度快完 ≠ 赶紧给结论：
      没解决就明说「哪里没解决、还差什么、建议下一步」，这比硬凑一个结论有价值得多。把最后一条额度留给最终立场。
      额度用完还有话说 → 写进 task done 的结果里，或等主持加额度。主持窗口已经没了、又没人能加额度 → 任一参与者
      {cmd} extend {room} --as 自己 --quota N --force（这是唯一的逃生口，先在 task note 里写明为什么用了它）。
  别  别在回复框里写「等待其他人」——用户看不到房间，那等于退出讨论。用户只和主持窗口说话，你有事要用户拍板就 @主持。
      close / pause / resume / extend / reopen 只有 {meta['host']} 能用：别自己跑，也别照抄别处打印的这几条命令；
      要收尾、要额度、要改方向就在 say 里 @{meta['host']}。所有命令的 --as 一律用 {me}，换个写法工具会拒。
  查  {cmd} task list {room} · {cmd} who {room}（每个人的模型/擅长） · {cmd} history {room} · {cmd} transcript {room}"""


def host_guide(cmd: str, room: str, me: str, meta: dict) -> str:
    define, cmd = guide_prefix(cmd)
    return f"""── 你是主窗口：用户只和你说话，其他窗口只和房间说话。你替用户管这场会（预算：{budget_desc(meta)}）──
{define}  开场  {cmd} say {room} --as {me} '目标、背景在哪（路径/资料）、要产出什么、怎么算完成'；把上面的邀请词贴给用户。
  分工  {cmd} read {room} --as {me} --wait 120 等人齐；{cmd} who {room} 看每个人的模型/擅长。按任务性质选分法：
        · 要独立视角（评审、方案比较、找 bug）→ 让每人先各自给答案，你再汇总对比，不要让他们先互相看
        · 可拆的活 → {cmd} task add {room} --as {me} '一句话可验收的任务' --to 名字，按擅长分；有先后依赖的先建前置
        · 纯讨论 → 不建任务，直接问
        · 各改各的分支（可选）→ 任务加 --worktree <路径> --branch <分支>：领了它的人独占那个目录，别人领不到同一目录的任务；
          路径落在主工作树（人的工位）里会被拒，用户明确要求才 --allow-main。粒度按「一个任务 = 一个分支 = 一次合并、能独立验证」切，
          别切太细——合并是最不可靠的一步。合并（--ff-only，做任务的人先 rebase）和跑测试留给你，或 task add 给一个专门的测试成员。
  跟进  循环 {cmd} read {room} --as {me} --wait {DEFAULT_WAIT}：每次拿到攒好的一批，统一成一条 say（问题一起答、分歧归纳成一两个追问）。
        卡住的任务 task drop 后改派；要等几个人回复用 --from 甲,乙：到齐（并安静 {DEFAULT_SETTLE:g} 秒）就返回，没到齐会告诉你差谁。
  检查点 出现下面任一情况，先 {cmd} pause {room} --as {me} '原因'（大家会阻塞等你恢复，最多 {int(PAUSE_MAX_SECONDS / 60)} 分钟，
        超了系统就放他们汇报后停下），然后结束这一回合，向用户简短汇报并问下一步：
        · read 里出现「预算提醒」而问题还没解决   · 任务板全部完成 / 观点已收敛   · 有事要用户拍板
        · 所有人都超过 20 分钟没动静、也没有进行中的任务（谁在做什么、多久没动看 who；慢模型正在干活不算没进展）
        汇报内容用 {cmd} brief {room} 的输出整理；问题最多三个（加额度？收尾？改方向/加任务？）。
        用户答复后：{cmd} resume {room} --as {me} [--quota 5]，把用户的指示 say 进房间，继续跟进。
  额度  你可以按人调：{cmd} extend {room} --as {me} --quota 5 --to 甲（主力多给）、--quota -3 --to 乙（跑题的收回）；
        不带 --to 是全体。谁余多少看 who。额度分配是你的工具，不必每次都问用户；但加到快用完了还没解决，就该进检查点。
  收尾  {cmd} say {room} --as {me} '[结论] …'——没解决就写 '[未决] 哪里没解决、还差什么、建议下一步'，不硬凑。
        → {cmd} close {room} --as {me} --summary '一句话' → {cmd} transcript {room} > 纪要-{room}.md 交给用户。
        用户之后想再来一轮：{cmd} reopen {room} --as {me} --quota 5，让用户去各窗口说「继续」（他们会 join 回来）。
  纪律  只在检查点和收尾时向用户说话，其余时间前台阻塞 read（终端预算 > --wait）。额度是硬上限；没有时间限制，别催慢的人。"""


def invite_text(cmd: str, room: str) -> str:
    return f"""── 邀请词（原样复制到其他窗口；把 <名字> 换掉，<模型> 和 <擅长> 填你知道的，不知道可删）────
加入讨论群「{room}」：运行 `{cmd} join {room} --as <名字> --model <模型> --skills '<擅长什么>'`，然后严格按输出里的「怎么参与」参与；讨论结束前不要停下来等我。"""


# ---------- 参数辅助 ----------

def need_name(args) -> str:
    name = args.name or os.environ.get("AGENTCHAT_NAME")
    if not name:
        die("不知道你是谁。加 --as <名字>，或先 export AGENTCHAT_NAME=<名字>")
    bad = name == "*" or len(name) > 32 or any(ch in name for ch in ",/\\\0") or any(ch.isspace() for ch in name)
    if bad:
        die(f"名字不合法：{name!r}（不超过 32 字，不能含逗号、空格和 / \\——逗号会被 --from / --to 当成分隔符，"
            "空格会拆散输出里可粘贴的命令）")
    return name


def read_text_arg(args, usage: str) -> str:
    if getattr(args, "file", None):
        return Path(args.file).read_text(encoding="utf-8").strip()
    words = args.text or []
    if words == ["-"]:
        return sys.stdin.read().strip()
    text = " ".join(words).strip()
    if not text:
        die(f"正文为空。用法：{usage}")
    return text


def set_profile(member: dict, args) -> None:
    if getattr(args, "model", None):
        member["model"] = args.model
    if getattr(args, "skills", None):
        member["skills"] = args.skills


def check_host(meta: dict, me: str, args, action: str) -> None:
    """主持专属命令的身份闸。防的是参与者照抄提示里的命令误触，不是防人——所以留 --force 出口。"""
    if me == meta.get("host") or getattr(args, "force", False):
        return
    die(f"{action} 是主持人 {meta['host']} 的命令，你是 {me}。要收尾、加额度、改方向就在 say 里 @{meta['host']}，"
        f"由他去问用户；确定要替主持人执行（比如他的窗口已经没了）就加 --force。")


def closed_note(meta: dict) -> str:
    c = meta["closed"]
    who = "系统" if c["by"] == "*" else c["by"]
    return f"房间已由 {who} 在 {clock(c['at'])} 关闭" + (f"：{c['summary']}" if c.get("summary") else "")


# ---------- 子命令：房间 ----------

def cmd_create(args) -> None:
    me = need_name(args)
    room = Room(args.room)
    if room.exists():
        meta = room.load()
        state = "已关闭，换个房间名或 delete 它" if meta.get("closed") else "还开着，用 join 加入，或 close 后换名"
        die(f"房间「{room.name}」已存在（{state}）")
    minutes = DEFAULT_MINUTES if args.minutes is None else max(0.0, args.minutes)
    quota = DEFAULT_QUOTA if args.quota is None else max(0, args.quota)
    meta = {
        "name": room.name,
        "topic": args.topic or "",
        "host": me,
        "createdAt": now_iso(),
        "closed": None,
        "paused": None,
        "round": 1,
        "warned": False,
        "minutes": minutes,
        "deadlineEpoch": time.time() + minutes * 60 if minutes else None,
        "quota": quota,
        "seq": 0,
        "members": {},
        "tasks": [],
    }
    with room.lock:
        member = room.touch(meta, me, joining=True)
        set_profile(member, args)
        created = room.append(meta, "*", f"{me} 创建了房间" + (f"，话题：{meta['topic']}" if meta["topic"] else "")
                              + f"。预算：{budget_desc(meta)}", system=True)
        member["cursor"] = created["seq"]
        room.save(meta)
    cmd = cmd_prefix()
    print(f"已创建房间「{room.name}」，你是主持人 {me}。"
          + (f"话题：{meta['topic']}" if meta["topic"] else "（没有话题，开场时说清楚）")
          + f" 预算：{budget_desc(meta)}。")
    print()
    print(invite_text(cmd, room.name))
    print()
    print(host_guide(cmd, room.name, me, meta))


def cmd_invite(args) -> None:
    room = open_room(args.room)
    print(invite_text(cmd_prefix(), room.name))


def pick_room_for_join(args) -> Room:
    if args.room:
        return open_room(args.room)
    open_rooms = [r for r in list_rooms() if not r.load().get("closed")]
    if len(open_rooms) == 1:
        return open_rooms[0]
    if not open_rooms:
        die("没有开着的房间。让发起人先 create，或者你来 create")
    die("有多个房间开着，指定一个：" + "、".join(r.name for r in open_rooms))


def cmd_join(args) -> None:
    me = need_name(args)
    room = pick_room_for_join(args)
    with room.lock:
        meta = room.load()
        room.expire_if_due(meta)
        if meta.get("closed"):
            die(closed_note(meta), 1)
        rec = meta["members"].get(me)
        rejoin = rec is not None
        if rec and not rec.get("left") and time.time() - rec.get("lastSeenEpoch", 0) < NAME_BUSY_SECONDS and not args.force:
            die(f"名字「{me}」已经有人在用而且刚活动过。换个名字；确认是你自己重连就加 --force")
        member = room.touch(meta, me, joining=True)
        set_profile(member, args)
        recent = room.messages()[-RECENT_ON_JOIN:]
        if rejoin:
            room.save(meta)
        else:
            prof = profile_line(member)
            joined = room.append(meta, "*", f"{me} 加入了" + (f"（{prof}）" if prof else ""), system=True)
            # 游标压到自己的「加入了」之后：回放里已经给过历史，read 只该给新东西
            member["cursor"] = joined["seq"]
            room.save(meta)
    cmd = cmd_prefix()
    print(f"{'重新' if rejoin else ''}加入房间「{room.name}」，你是 {me}"
          + (f"（{profile_line(member)}）" if profile_line(member) else "") + f"。主持人：{meta['host']}。"
          + (f"话题：{meta['topic']}" if meta["topic"] else ""))
    print(f"在场：{presence(meta, exclude=me)} · {budget_line(meta, me)}")
    if recent:
        print(f"\n最近 {len(recent)} 条：")
        for m in recent:
            print(fmt_msg(m))
    if meta["tasks"]:
        print()
        print(fmt_board(meta))
    print()
    print(member_guide(cmd, room.name, me, meta))
    if not rejoin:
        print(f"\n现在就开始：{cmd} read {room.name} --as {me} --wait {DEFAULT_WAIT}"
              "（如果上面回放里已经有主持人的开场问题，先 say 你的回答再 read）")


def cmd_say(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    text = read_text_arg(args, "say <房间> '正文'  或  say <房间> --file 文件  或  say <房间> - < 文件")
    with room.lock:
        meta = room.load()
        room.expire_if_due(meta)
        if meta.get("closed"):
            die(closed_note(meta) + "。不能再发言；向用户汇报吧。", 1)
        member = room.touch(meta, me)
        left = quota_left(meta, me)
        if left is not None and left <= 0:
            room.save(meta)
            die(f"你的 {quota_of(meta, me)} 条发言额度已用完。把结论写进 task done 的结果里，"
                f"或请主持人 extend {room.name} --quota N。", 1)
        member["said"] = member.get("said", 0) + 1
        msg = room.append(meta, me, text)
        room.warn_if_low(meta)
    tail = budget_line(meta, me)
    ql = quota_left(meta, me)
    warn = "（这是最后一条额度了）" if ql == 0 else ""
    print(f"#{msg['seq']} 已发出到「{room.name}」{warn}。{tail}。在场：{presence(meta, exclude=me)}")
    print(f"接下来：{cmd_prefix()} read {room.name} --as {me} --wait {DEFAULT_WAIT}")


def cmd_read(args, consume: bool = True) -> None:
    me = need_name(args)
    room = open_room(args.room)
    want_from = {s.strip() for s in (args.wait_from or "").split(",") if s.strip()}
    wait_s = max(0.0, float(args.wait or 0)) if consume else 0.0
    settle_s = max(0.0, float(getattr(args, "settle", 0) or 0)) if wait_s else 0.0
    started = time.monotonic()
    deadline = started + wait_s

    with room.lock:
        meta = room.load()
        changed = room.expire_if_due(meta)
        # peek 不刷在场时间：人类观察者用某个名字看一眼，不该伪造那个窗口还醒着
        member = room.touch(meta, me) if consume else room.member(meta, me)
        if consume or changed:
            room.save(meta)
        cursor = member.get("cursor", 0)

    # 攒批：满足条件后不立刻返回，而是等到 settle 秒内没有新消息（或到 --wait 上限）。
    # 几个窗口的回合是错开的，逐条返回会让 agent 逐条应答、白白烧轮次和额度。
    last_growth = None
    seen_count = 0
    first_at = None
    while True:
        meta = room.load()
        dl = meta.get("deadlineEpoch")
        if dl and not meta.get("closed") and not meta.get("paused"):
            left = dl - time.time()
            if left <= 0 or (not meta.get("warned") and left <= room.warn_threshold(meta)):
                with room.lock:
                    meta = room.load()
                    room.expire_if_due(meta)
        # 显示与游标推进必须用同一份快照：退出循环后若再读一次文件，这期间落盘的消息会被标成已读却从未显示
        arrived = room.messages(after=cursor)
        new = [m for m in arrived if args.all or m["from"] != me]
        senders = {m["from"] for m in new if not m.get("system")}
        satisfied = (want_from <= senders) if want_from else bool(new)
        now = time.monotonic()
        if len(new) != seen_count:
            seen_count, last_growth = len(new), now
            first_at = first_at or now
        if meta.get("closed"):
            break
        paused = meta.get("paused") if wait_s else None
        if paused and not new:
            # 暂停期间且没东西给你看：忽略 --wait 一直等到恢复。主持正在和用户确认下一步，每 --wait 秒醒一次
            # 只为打印一行「暂停中」是白烧回合。有消息（含刚才那条「暂停了房间」）时照常返回，agent 才有机会
            # 看到提示、把这一轮的终端预算放宽；超过 PAUSE_MAX_SECONDS 就注入一条把大家放走。
            if paused.get("stale"):
                break
            if time.time() - paused["atEpoch"] >= PAUSE_MAX_SECONDS:
                with room.lock:
                    stale_meta = room.load()
                    room.free_if_pause_stale(stale_meta)
                continue
            time.sleep(0.4)
            continue
        if now >= deadline:
            break
        if satisfied and (settle_s <= 0 or now - last_growth >= settle_s):
            break
        time.sleep(0.4)
    batched = f"（攒了 {int(time.monotonic() - first_at)} 秒）" if first_at is not None and settle_s and len(new) > 1 else ""

    def commit_read(delivered: bool) -> None:
        """先确认这一批完整送出去了，再标记已读。

        顺序很重要：反过来（先推游标再打印）就是至多一次投递——输出被截断、或者进程在打印前被杀，
        消息已经算读过却一个字都没到 agent 眼前。宁可重复不可静默丢失。
        """
        if not consume:
            return
        with room.lock:
            fresh = room.load()
            member = room.touch(fresh, me)          # 在场时间照刷：空等 90 秒也要让别人看到我还在
            if delivered and arrived:
                member["cursor"] = arrived[-1]["seq"]
            room.save(fresh)

    if args.json:
        payload = json.dumps({"room": room.name, "me": me, "messages": new, "closed": meta.get("closed"),
                              "paused": meta.get("paused"), "members": meta["members"], "tasks": meta["tasks"],
                              "minutesLeft": minutes_left(meta), "quotaLeft": quota_left(meta, me)},
                             ensure_ascii=False, indent=1)
        commit_read(emit([payload]))
        return

    out = [fmt_msg(m) for m in new]
    status = f"在场：{presence(meta, exclude=me)}"
    if not meta.get("closed"):
        status += f" · {budget_line(meta, me)}"
    if new:
        span = f"#{new[0]['seq']}" if len(new) == 1 else f"#{new[0]['seq']}–#{new[-1]['seq']}"
        out.append(f"── {len(new)} 条新消息 {span}{batched} · {status}")
    else:
        waited = f"等了 {int(wait_s)} 秒，" if wait_s else ""
        out.append(f"── {waited}没有新消息 · {status}")
    if meta["tasks"]:
        out.append(f"── {board_summary(meta)}")
        open_tasks = [t for t in meta["tasks"] if t["state"] == "open"]
        mine = [t for t in meta["tasks"] if t["state"] == "taken" and t.get("to") == me]
        if mine:
            out.append(f"── 你手上：" + "；".join(f"#{t['id']} {t['title']}" + (f" ⌂ {task_place(t)}" if t.get("worktree") else "")
                                                for t in mine))
            with_wt = [t for t in mine if t.get("worktree")]
            if with_wt:
                # 直接被指派的人没跑过 take、没见过 worktree 纪律；take 对自己的任务是幂等的，借它打印
                out.append(f"── 带 worktree 的任务只在自己的 worktree 里改，不进人的主工作树；完整纪律：{cmd_prefix()} task take "
                           f"{room.name} {with_wt[0]['id']} --as {me}（对自己的任务重复 take 无副作用）")
            stale = [t for t in mine if task_stalled(t)]
            if stale:
                ids = "、".join("#%d" % t["id"] for t in stale)
                out.append(f"── {ids} 超过 {int(TASK_STALE_SECONDS / 60)} 分钟没更新进展，"
                           f"别人只能从 task note 知道你还在：{cmd_prefix()} task note {room.name} "
                           f"{stale[0]['id']} --as {me} '进展'")
        elif open_tasks and not meta.get("closed"):
            out.append(f"── 待领任务：" + "；".join(f"#{t['id']} {t['title']}" + (f" ⌂ {task_place(t, short=True)}" if t.get("worktree") else "")
                                                  for t in open_tasks)
                       + f"。适合你就 {cmd_prefix()} task take {room.name} <id> --as {me}")
    if want_from:
        missing = sorted(want_from - senders)
        if missing:
            out.append(f"── 还没收到：{'、'.join(missing)}。再等一轮：{cmd_prefix()} read {room.name} --as {me} "
                       f"--wait {int(args.wait) or DEFAULT_WAIT} --from {','.join(missing)}")
        else:
            out.append(f"── {'、'.join(sorted(want_from))} 都已回复")
    if meta.get("closed"):
        out.append(f"── {closed_note(meta)}。讨论结束，现在向用户汇报结论和你做了什么。"
                   f"之后用户若说「继续」，运行 {cmd_prefix()} join {room.name} --as {me} 回来，游标还在。")
    elif meta.get("paused"):
        p = meta["paused"]
        mins = int((time.time() - p["atEpoch"]) / 60)
        cap = int(PAUSE_MAX_SECONDS / 60)
        if p.get("stale"):
            out.append(f"── 暂停已超过 {cap} 分钟，{p['by']} 还没回来。把要点向用户汇报后可以停下；"
                       f"用户说「继续」时 {cmd_prefix()} join {room.name} --as {me} 回来，游标还在。")
        else:
            out.append(f"── 暂停中（{p['by']} 在和用户确认下一步，已 {mins} 分钟）。继续 "
                       f"{cmd_prefix()} read {room.name} --as {me} --wait {int(args.wait) or DEFAULT_WAIT}："
                       f"暂停期间 read 会一直等到恢复（最多 {cap} 分钟，所以终端超时预算要放宽到 "
                       f"{int(PAUSE_MAX_SECONDS) + 30} 秒以上），且不适用「20 分钟没动静就散会」。")
    elif not new and consume:
        out.append(f"── 继续：{cmd_prefix()} read {room.name} --as {me} --wait {int(args.wait) or DEFAULT_WAIT}")
    commit_read(emit(out))


def cmd_peek(args) -> None:
    args.wait = 0
    args.wait_from = None
    cmd_read(args, consume=False)


def cmd_history(args) -> None:
    room = open_room(args.room)
    meta = room.load()
    msgs = room.messages()
    if args.n and args.n > 0:
        msgs = msgs[-args.n:]
    if args.json:
        print(json.dumps({"room": meta, "messages": msgs}, ensure_ascii=False, indent=1))
        return
    print(f"房间「{room.name}」 主持：{meta['host']}" + (f" 话题：{meta['topic']}" if meta["topic"] else "")
          + (" [已关闭]" if meta.get("closed") else ""))
    for m in msgs:
        print(fmt_msg(m))
    print(f"── 共 {len(msgs)} 条 · 成员：{presence(meta)}")


def cmd_transcript(args) -> None:
    room = open_room(args.room)
    meta = room.load()
    lines = [f"# 纪要：{room.name}", ""]
    if meta["topic"]:
        lines += [f"- 话题：{meta['topic']}"]
    members = "、".join(f"{w}（{profile_line(r)}）" if profile_line(r) else w for w, r in meta["members"].items())
    lines += [f"- 主持：{meta['host']}", f"- 成员：{members}",
              f"- 时间：{meta['createdAt'][:19]} → {(meta.get('closed') or {}).get('at', '进行中')[:19]}",
              f"- 预算：{budget_desc(meta)}"]
    if meta.get("closed") and meta["closed"].get("summary"):
        lines += ["", "## 结论", "", meta["closed"]["summary"]]
    if meta["tasks"]:
        lines += ["", "## 任务板", "", "| # | 状态 | 负责 | 任务 | 结果 |", "| --- | --- | --- | --- | --- |"]
        for t in meta["tasks"]:
            title = t["title"] + (f"（worktree {task_place(t)}）" if t.get("worktree") else "")
            lines.append(f"| {t['id']} | {TASK_STATES[t['state']]} | {t.get('to') or ''} | {title} | {t.get('result') or ''} |")
    lines += ["", "## 发言记录", ""]
    for m in room.messages():
        if m.get("system"):
            lines.append(f"*{clock(m['at'])} {m['text']}*")
        else:
            lines.append(f"**{m['from']}** ({clock(m['at'])}，#{m['seq']})")
            lines.append("")
            lines.append(m["text"])
        lines.append("")
    print("\n".join(lines))


def cmd_who(args) -> None:
    room = open_room(args.room)
    meta = room.load()
    left = "" if meta.get("closed") else budget_line(meta, None)
    print(f"房间「{room.name}」" + (" [已关闭]" if meta.get("closed") else "") + f" 主持：{meta['host']} · {budget_desc(meta)}"
          + (f" · {left}" if left else ""))
    now = time.time()
    for who, rec in meta["members"].items():
        idle = int(now - rec.get("lastSeenEpoch", 0))
        unread = len([m for m in room.messages(after=rec.get("cursor", 0)) if m["from"] != who])
        flag = "已离开" if rec.get("left") else ("在场" if idle < AWAKE_SECONDS else "可能不在")
        ql = quota_left(meta, who)
        quota = f" · 余额 {ql}/{quota_of(meta, who)}" if ql is not None else ""
        mine = [f"#{t['id']}" + (f"⌂{task_place(t, short=True)}" if t.get("worktree") else "")
                for t in meta["tasks"] if t["state"] == "taken" and t.get("to") == who]
        tasks = f" · 在做 {' '.join(mine)}" if mine else ""
        prof = profile_line(rec)
        print(f"  {who:<10} {flag:<6} {idle_desc(idle)}活动 · 未读 {unread}{quota}{tasks}" + (f" · {prof}" if prof else ""))
    if meta["tasks"]:
        print(fmt_board(meta))


def cmd_rooms(args) -> None:
    rooms = list_rooms()
    if not rooms:
        print("没有任何房间。")
        return
    rows = []
    for r in rooms:
        meta = r.load()
        msgs = r.messages()
        last = clock(msgs[-1]["at"]) if msgs else "-"
        rows.append((bool(meta.get("closed")), r.name, meta, len(msgs), last))
    rows.sort(key=lambda t: (t[0], t[1]))
    for closed, name, meta, n, last in rows:
        state = "已关闭" if closed else "开放  "
        print(f"{state} {name:<20} 主持 {meta['host']:<8} 成员 {len(meta['members'])} · {n} 条 · 最近 {last}"
              + (f" · {meta['topic']}" if meta["topic"] else ""))


def cmd_close(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        if meta.get("closed"):
            print(f"房间「{room.name}」早已关闭：{closed_note(meta)}")
            return
        check_host(meta, me, args, "close")
        # 不 touch：关门时全体标为离开，刷在场时间只会让「谁还在」更不准
        room.close(meta, me, args.summary or "")
    print(f"房间「{room.name}」已关闭。正在 read --wait 的人会立刻收到通知。")
    print(f"存档：{cmd_prefix()} transcript {room.name} > 纪要-{room.name}.md")


def cmd_extend(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    if not args.minutes and not args.quota:
        die("要延长什么？--minutes N 和/或 --quota N")
    with room.lock:
        meta = room.load()
        if meta.get("closed"):
            die(closed_note(meta) + "。已关闭的房间用 reopen 再开一轮。", 1)
        check_host(meta, me, args, "extend")
        bits = _apply_budget(room, meta, args.minutes, args.quota, from_now=False, to=args.to)
        if me in meta["members"]:   # --force 时执行者可能根本不在房间里（人在别的终端替主持收拾）
            room.touch(meta, me)
        room.append(meta, "*", f"{me} 调整了预算：{'；'.join(bits)}。房间：{budget_desc(meta)}", system=True)
    print(f"已调整：{'；'.join(bits)}。房间：{budget_desc(meta)}")


def _reset_warning(room: Room, meta: dict) -> None:
    """预算被加回到阈值之上时，允许下次再提醒一次——时限和各人的额度分别判断。"""
    dl = meta.get("deadlineEpoch")
    if not dl or dl - time.time() > room.warn_threshold(meta):
        meta["warned"] = False
    if meta.get("quota"):
        meta["warnedQuota"] = [w for w in (meta.get("warnedQuota") or [])
                               if w in meta["members"] and (quota_left(meta, w) or 0) <= QUOTA_WARN_LEFT]


def _parse_to(meta: dict, to: str | None) -> list[str]:
    names = [s.strip() for s in (to or "").split(",") if s.strip()]
    unknown = [n for n in names if n not in meta["members"]]
    if unknown:
        die(f"房间里没有：{'、'.join(unknown)}。现有成员：{'、'.join(meta['members'])}")
    return names


def _apply_budget(room: Room, meta: dict, minutes: float, quota: int, from_now: bool, to: str | None = None) -> list[str]:
    bits = []
    if minutes:
        base = time.time() if from_now else max(meta.get("deadlineEpoch") or 0, time.time())
        meta["deadlineEpoch"] = base + minutes * 60
        meta["minutes"] = (meta.get("minutes") or 0) + minutes
        bits.append(f"时限 +{minutes:g} 分钟")
    if quota:
        targets = _parse_to(meta, to)
        if not meta.get("quota"):
            die("这个房间发言不限，没有额度可调")
        if targets:
            for who in targets:
                rec = meta["members"][who]
                rec["bonus"] = rec.get("bonus", 0) + quota
                bits.append(f"{who} 额度 {quota:+d}（现在共 {quota_of(meta, who)}，余 {quota_left(meta, who)}）")
        else:
            if meta["quota"] + quota <= 0:
                # 0 在这里表示「不限额」：把 12 减成 0 会让全员发言不再受限，和「收回额度」正相反。
                die(f"每人额度只有 {meta['quota']}，减 {-quota} 会到 0 以下（0 = 不限额）。要收回某人的用 --to。")
            meta["quota"] = meta["quota"] + quota
            bits.append(f"每人额度 {quota:+d}（主持 {quota * HOST_QUOTA_FACTOR:+d}）")
    _reset_warning(room, meta)
    return bits


def cmd_pause(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        if meta.get("closed"):
            die(closed_note(meta), 1)
        check_host(meta, me, args, "pause")
        if meta.get("paused"):
            print(f"房间「{room.name}」已经在暂停中（{meta['paused']['by']}）。")
            return
        meta["paused"] = {"by": me, "at": now_iso(), "atEpoch": time.time()}
        # 不 touch：暂停就是主持离开房间去找用户，刷在场时间会让参与者以为他还在
        note = f"：{' '.join(args.text)}" if args.text else ""
        frozen = "计时冻结；" if meta.get("deadlineEpoch") else ""
        room.append(meta, "*", f"{me} 暂停了房间，去和用户确认下一步{note}。{frozen}大家继续 read --wait 等着即可"
                    f"（暂停期间 read 会一直等到恢复，最多 {int(PAUSE_MAX_SECONDS / 60)} 分钟；这段时间不适用"
                    "「20 分钟没动静就散会」）", system=True)
    print(f"已暂停「{room.name}」（{budget_line(meta, me)}）。现在向用户汇报（可用 {cmd_prefix()} brief {room.name}），"
          f"用户答复后：{cmd_prefix()} resume {room.name} --as {me} [--quota N]")
    print(f"参与者会阻塞等你恢复；超过 {int(PAUSE_MAX_SECONDS / 60)} 分钟没 resume，系统会让他们汇报后停下。")


def cmd_resume(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        if meta.get("closed"):
            die(closed_note(meta) + "。已关闭的房间用 reopen。", 1)
        check_host(meta, me, args, "resume")
        if not meta.get("paused"):
            if args.minutes or args.quota:
                bits = _apply_budget(room, meta, args.minutes, args.quota, from_now=False, to=args.to)
                room.append(meta, "*", f"{me} 调整了预算：{'；'.join(bits)}。房间：{budget_desc(meta)}", system=True)
                print(f"房间没在暂停，已按 extend 处理：{'；'.join(bits)}")
                return
            die("房间没在暂停中。要调预算用 extend。", 1)
        frozen = time.time() - meta["paused"]["atEpoch"]
        if meta.get("deadlineEpoch"):
            meta["deadlineEpoch"] += frozen
        meta["paused"] = None
        bits = _apply_budget(room, meta, args.minutes, args.quota, from_now=False, to=args.to)
        if me in meta["members"]:
            room.touch(meta, me)
        extra = f"，并调整预算：{'；'.join(bits)}" if bits else ""
        room.append(meta, "*", f"{me} 恢复了房间（暂停了 {int(frozen / 60)} 分钟，计时已补回）{extra}。现在：{budget_desc(meta)}",
                    system=True)
    print(f"已恢复「{room.name}」。{budget_line(meta, me)}。把用户的指示 say 进房间，然后继续 read。")


def cmd_reopen(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        if not meta.get("closed"):
            die("房间还开着，不需要 reopen；要加预算用 extend。", 1)
        check_host(meta, me, args, "reopen")
        # 原来有时限的房间再开一轮默认给 15 分钟；不限时的房间保持不限时
        minutes = args.minutes if args.minutes else (15.0 if meta.get("deadlineEpoch") else 0.0)
        quota = args.quota if args.quota else 5
        meta["round"] = meta.get("round", 1) + 1
        meta["closed"] = None
        meta["paused"] = None
        # 成员保持「已离开」，join 回来时自动清掉——who/brief 里一眼能看出谁还没回来
        bits = _apply_budget(room, meta, minutes, quota, from_now=True)
        if me in meta["members"]:
            room.touch(meta, me)
        room.append(meta, "*", f"{me} 重新开放了房间，第 {meta['round']} 轮开始：{'，'.join(bits)}。现在：{budget_desc(meta)}",
                    system=True)
    print(f"「{room.name}」第 {meta['round']} 轮已开：{budget_desc(meta)} · {budget_line(meta, me)}")
    print("先 say 一条这一轮要解决什么；然后让用户在其他窗口说一句「继续」——他们会 join 回来，游标还在，只会看到新消息。")
    print(f"其他窗口的命令：{cmd_prefix()} join {room.name} --as <名字>")


def cmd_brief(args) -> None:
    """给主持向用户汇报用的一页纸。"""
    room = open_room(args.room)
    meta = room.load()
    if meta.get("closed"):
        state = "已关闭"
    elif meta.get("paused"):
        state = f"暂停中（{meta['paused']['by']}）"
    else:
        state = "进行中"
    elapsed = (time.time() - datetime.fromisoformat(meta["createdAt"]).timestamp()) / 60
    left = "" if meta.get("closed") else budget_line(meta, None)
    lines = [f"「{room.name}」" + (f"话题：{meta['topic']} · " if meta["topic"] else "")
             + f"第 {meta.get('round', 1)} 轮 · {state} · 已进行 {elapsed:.0f} 分钟" + (f" · {left}" if left else "")]
    now = time.time()
    mem = []
    for who, rec in meta["members"].items():
        idle = int(now - rec.get("lastSeenEpoch", 0))
        bits = [profile_line(rec)] if profile_line(rec) else []
        ql = quota_left(meta, who)
        if ql is not None:
            bits.append(f"余 {ql}/{quota_of(meta, who)} 条")
        mine = [f"#{t['id']}" + (f"⌂{task_place(t, short=True)}" if t.get("worktree") else "")
                for t in meta["tasks"] if t["state"] == "taken" and t.get("to") == who]
        if mine:
            bits.append("在做 " + " ".join(mine))
        bits.append("已离开" if rec.get("left")
                    else (f"{idle_desc(idle)}活动" if idle < AWAKE_SECONDS else f"{idle // 60} 分钟没动静"))
        mem.append(f"  {who}{'（主持）' if who == meta['host'] else ''}：" + "，".join(bits))
    lines += ["成员："] + mem
    if meta["tasks"]:
        lines.append(fmt_board(meta))
    talk = [m for m in room.messages() if not m.get("system")]
    if talk:
        lines.append(f"最近发言（共 {len(talk)} 条，列最后 {min(8, len(talk))} 条，每条截 160 字）：")
        for m in talk[-8:]:
            text = " ".join(m["text"].split())
            lines.append(f"  {clock(m['at'])} {m['from']}: {text[:160]}{'…' if len(text) > 160 else ''}")
    if meta.get("closed"):
        lines.append(closed_note(meta))
    print("\n".join(lines))


def cmd_leave(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        if me in meta["members"]:
            meta["members"][me]["left"] = True
            room.append(meta, "*", f"{me} 离开了", system=True)
    print(f"已离开「{room.name}」。")


def cmd_delete(args) -> None:
    room = open_room(args.room)
    # 持锁删：不然同时有人 say，append 里的 mkdir 会把目录重建成一个没有 room.json 的半残房间。
    # 锁文件本身在目录里，所以先把内容删干净、锁释放后再删空目录。
    with room.lock:
        meta = room.load()
        if not meta.get("closed") and not args.force:
            die("房间还开着。先 close，或加 --force")
        for p in room.dir.iterdir():
            if p != room.lock.path:
                p.unlink()
    shutil.rmtree(room.dir, ignore_errors=True)
    print(f"已删除房间「{room.name}」的全部记录。")


# ---------- 子命令：任务板 ----------

def find_task(meta: dict, tid: int) -> dict:
    for t in meta["tasks"]:
        if t["id"] == tid:
            return t
    die(f"没有任务 #{tid}。现有：" + ("、".join(f"#{t['id']}" for t in meta["tasks"]) or "无"))


def task_add(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    title = read_text_arg(args, "task add <房间> --as 名字 '一句话任务' [--to 名字] [--worktree 路径 [--branch 分支]]")
    worktree, branch = check_worktree_arg(args)   # 会调 git，放在锁外
    with room.lock:
        meta = room.load()
        room.expire_if_due(meta)
        if meta.get("closed"):
            die(closed_note(meta), 1)
        room.touch(meta, me)
        # 名字打错就会变成「进行中·某个不存在的人」，永远没人做也没人想到 drop——所以和 extend --to 一样校验
        targets = _parse_to(meta, args.to)
        if len(targets) > 1:
            die("--to 只能指派给一个人；要分给几个人就建几个任务")
        to = targets[0] if targets else None
        tid = max((t["id"] for t in meta["tasks"]), default=0) + 1
        task = {"id": tid, "title": title, "by": me, "to": to, "state": "taken" if to else "open",
                "at": now_iso(), "progressEpoch": time.time(), "notes": [], "result": None}
        if worktree:
            task["worktree"] = worktree
            if branch:
                task["branch"] = branch
            if to:
                refuse_if_worktree_held(meta, task, to)
        meta["tasks"].append(task)
        clash = path_clash(meta, task)
        text = (f"{me} 新建任务 #{tid}「{title}」" + (f"（worktree {task_place(task)}）" if worktree else "")
                + (f"，指派给 {to}" if to else "，待领"))
        room.append(meta, "*", text, system=True)
    print(f"任务 #{tid} 已建。{board_summary(meta)}")
    if worktree:
        print(f"worktree：{task_place(task)}。领到它的人独占这个目录；同一目录上还有任务要排队。")
    if clash:
        print(clash)


def task_take(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        room.expire_if_due(meta)
        if meta.get("closed"):
            die(closed_note(meta), 1)
        room.touch(meta, me)
        t = find_task(meta, args.id)
        if t["state"] == "done":
            die(f"任务 #{t['id']} 已完成（{t.get('to')}）", 1)
        if t["state"] == "taken" and t.get("to") != me:
            die(f"任务 #{t['id']} 已被 {t['to']} 领走。挑别的，或让对方 task drop", 1)
        refuse_if_worktree_held(meta, t, me)   # 和领任务在同一把锁里：两个人不可能同时拿到一个 worktree
        already = t["state"] == "taken" and t.get("to") == me
        holding = [x for x in meta["tasks"] if x["state"] == "taken" and x.get("to") == me and x["id"] != t["id"]]
        t["state"], t["to"] = "taken", me
        t["progressEpoch"] = time.time()
        clash = path_clash(meta, t)
        if not already:
            room.append(meta, "*", f"{me} 领了任务 #{t['id']}「{t['title']}」"
                        + (f"，独占 worktree {task_place(t)}" if t.get("worktree") else ""), system=True)
        else:
            room.save(meta)
    print(f"{'早已是你的' if already else '已领'}任务 #{t['id']}：{t['title']}")
    if holding:
        ids = "、".join("#%d" % x["id"] for x in holding)
        print(f"注意：你手上还有 {ids} 没完成。先做完一个再领下一个。")
    if clash:
        print(clash)
    if t.get("worktree"):
        print(worktree_guide(t))
    print(f"做完后：{cmd_prefix()} task done {room.name} {t['id']} --as {me} '结果'；"
          f"做很久就每隔 {int(TASK_STALE_SECONDS / 120)} 分钟左右 task note 一次，超过 {int(TASK_STALE_SECONDS / 60)} 分钟没动静会被标成停滞")


def task_drop(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        room.touch(meta, me)
        t = find_task(meta, args.id)
        if t["state"] != "taken":
            die(f"任务 #{t['id']} 不在进行中（{TASK_STATES[t['state']]}）", 1)
        prev = t["to"]
        t["state"], t["to"] = "open", None
        reason = f"：{' '.join(args.text)}" if args.text else ""
        room.append(meta, "*", f"{me} 把任务 #{t['id']}「{t['title']}」放回待领（原 {prev}）{reason}", system=True)
    print(f"任务 #{t['id']} 已放回待领。")


def task_note(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    note = read_text_arg(args, "task note <房间> <id> --as 名字 '进展'")
    with room.lock:
        meta = room.load()
        room.touch(meta, me)
        t = find_task(meta, args.id)
        t["notes"].append(f"{clock(now_iso())} {me}: {note}")
        t["progressEpoch"] = time.time()    # note 就是任务的心跳：停滞时长从这里重新起算
        room.append(meta, "*", f"{me} 更新任务 #{t['id']}「{t['title']}」进展：{note}", system=True)
    print(f"任务 #{t['id']} 进展已记。")


def task_done(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    result = read_text_arg(args, "task done <房间> <id> --as 名字 '结果 / 产出物在哪'")
    with room.lock:
        meta = room.load()
        room.touch(meta, me)
        t = find_task(meta, args.id)
        if t["state"] == "done":
            die(f"任务 #{t['id']} 早已完成", 1)
        if t["state"] == "taken" and t.get("to") != me and not args.force:
            die(f"任务 #{t['id']} 是 {t['to']} 在做；确定替他完成就加 --force", 1)
        t["state"], t["to"], t["result"], t["doneAt"] = "done", me, result, now_iso()
        remaining = [x for x in meta["tasks"] if x["state"] != "done"]
        text = f"{me} 完成任务 #{t['id']}「{t['title']}」：{result}"
        if not remaining:
            text += "。任务板已全部完成"
        room.append(meta, "*", text, system=True)
    print(f"任务 #{t['id']} 已完成。{board_summary(meta)}")
    if not remaining:
        if me == meta["host"]:
            print(f"任务板全部完成，可以收尾了：{cmd_prefix()} close {room.name} --as {me} --summary '…'")
        else:
            # 不在这里打印带主持名字的 close：照抄一条现成命令的代价太低，房间会被参与者关掉
            print(f"任务板全部完成。在下一条 say 里 @{meta['host']} 让他收尾，不要自己 close。")
    print(f"接下来：{cmd_prefix()} read {room.name} --as {me} --wait {DEFAULT_WAIT}")


def task_list(args) -> None:
    room = open_room(args.room)
    meta = room.load()
    if args.json:
        print(json.dumps(meta["tasks"], ensure_ascii=False, indent=1))
        return
    print(fmt_board(meta))


SKILL_DIRS = (".cursor/skills", ".claude/skills", ".codex/skills", ".agents/skills")


def _link(link: Path, target: Path, what: str) -> None:
    if link.is_symlink() or link.exists():
        if link.is_symlink() and os.path.realpath(link) == os.path.realpath(target):
            print(f"已装好 {what}：{link} -> {target}")
            return
        print(f"跳过 {what}：{link} 已存在且不是指向本工具的链接，需要的话手动处理", file=sys.stderr)
        return
    link.symlink_to(target)
    print(f"已安装 {what}：{link} -> {target}")


def cmd_install(args) -> None:
    """装两样东西：PATH 上的 `agentchat` 命令；各 agent 工具的 skills 目录里的 `agentchat` 技能。

    技能就是本目录本身（SKILL.md + agentchat.py 在一起），整个目录软链过去，agent 一听到
    「建群讨论」「分工做」「继续」或看到邀请词就会自动加载，不用再提路径。
    """
    src = Path(os.path.abspath(__file__))
    skill_dir = src.parent
    src.chmod(src.stat().st_mode | 0o111)

    if not args.skills_only:
        path_dirs = [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
        candidates = [Path(args.dir)] if args.dir else [Path.home() / ".local" / "bin", Path.home() / "bin"]
        target_dir = next((d for d in candidates if d in path_dirs), None)
        if target_dir is None:
            print("~/.local/bin 和 ~/bin 都不在 PATH 上，没装命令。用 --dir 指定一个在 PATH 上的目录，"
                  f"或手动：ln -s {src} <PATH上的目录>/agentchat", file=sys.stderr)
        else:
            target_dir.mkdir(parents=True, exist_ok=True)
            _link(target_dir / "agentchat", src, "命令")

    if not args.no_skills:
        if not (skill_dir / "SKILL.md").is_file():
            print(f"跳过技能：{skill_dir} 里没有 SKILL.md", file=sys.stderr)
        else:
            found = [Path.home() / d for d in SKILL_DIRS if (Path.home() / d).is_dir()]
            if not found:
                print("没找到任何 skills 目录（~/.cursor/skills、~/.claude/skills、~/.codex/skills、~/.agents/skills），"
                      "没装技能。装了对应工具后重跑 install。")
            for d in found:
                _link(d / "agentchat", skill_dir, "技能")
    print("\n之后在任何窗口说「建群讨论 X」「你们几个分工把 X 做了」，或把邀请词贴进去，agent 就会自己用 agentchat。")


# ---------- 自检 ----------

def selftest(_args) -> None:
    """用真实子进程跑一遍完整流程：多窗口同时写、长等待被发言唤醒、关闭即唤醒、任务互斥、预算截止、worktree 独占。"""
    tmp = tempfile.mkdtemp(prefix="agentchat-selftest-")
    env = {**os.environ, "AGENTCHAT_HOME": tmp}
    me = [sys.executable, os.path.abspath(__file__)]
    fails: list[str] = []

    def run(*argv: str, extra_env: dict | None = None) -> tuple[int, str]:
        p = subprocess.run(me + list(argv), env={**env, **(extra_env or {})},
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def spawn(*argv: str) -> "subprocess.Popen":
        return subprocess.Popen(me + list(argv), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def check(label: str, ok: bool) -> None:
        print(f"[{'OK' if ok else 'FAIL'}] {label}")
        if not ok:
            fails.append(label)

    R = "测试"
    _, out = run("create", R, "--as", "主持", "--topic", "自检话题", "--model", "opus")
    check("create 默认不限时、每人 12 条（主持 24），输出含邀请词与主窗口流程",
          "邀请词" in out and "你是主窗口" in out and "不限时、每人 12 条发言（主持 24）" in out)
    run("join", R, "--as", "甲", "--model", "sonnet", "--skills", "写测试")
    _, out = run("join", "--as", "乙")
    check("只有一个开放房间时 join 可省房间名", f"加入房间「{R}」" in out)
    code, out = run("join", R, "--as", "甲")
    check("同名在线者再 join 被拒", code == 2 and "已经有人在用" in out)
    _, out = run("who", R)
    check("who 显示模型与擅长", "sonnet" in out and "写测试" in out and "opus" in out)
    run("say", R, "--as", "主持", "开场：请各自表态")
    _, out = run("read", R, "--as", "甲")
    check("甲 read 收到开场，且不含自己的「加入了」", "开场" in out and "甲 加入了" not in out)
    _, out = run("read", R, "--as", "甲")
    check("read 消费后再读为空", "没有新消息" in out)

    def late() -> None:
        time.sleep(1.0)
        run("say", R, "--as", "甲", "甲的观点")
        run("say", R, "--as", "乙", "乙的观点")

    threading.Thread(target=late).start()
    t0 = time.monotonic()
    _, out = run("read", R, "--as", "主持", "--wait", "15", "--from", "甲,乙", "--settle", "0")
    dt = time.monotonic() - t0
    check(f"主持 read --from 甲,乙 --settle 0 在两人回复后立刻返回（{dt:.1f}s，应≈1s 而非 15s）", "都已回复" in out and dt < 6)

    t0 = time.monotonic()
    _, out = run("read", R, "--as", "主持", "--wait", "1")
    dt = time.monotonic() - t0
    check(f"无消息时等满 --wait 才返回（{dt:.1f}s）", "没有新消息" in out and 0.9 < dt < 4)

    # 攒批：三条消息间隔 0.8s 到达；settle 2 秒应该一次拿到全部三条，而不是第一条到就返回
    def trickle() -> None:
        for i in range(3):
            time.sleep(0.8)
            run("say", R, "--as", "甲", f"陆续{i}")

    threading.Thread(target=trickle).start()
    t0 = time.monotonic()
    _, out = run("read", R, "--as", "主持", "--wait", "15", "--settle", "2")
    dt = time.monotonic() - t0
    got = sum(1 for i in range(3) if f"陆续{i}" in out)
    check(f"攒批：settle 2 秒一次拿到陆续到达的 3 条（拿到 {got} 条，{dt:.1f}s，应≈4.5s）", got == 3 and "攒了" in out and 3 < dt < 9)

    # 成员只由 create / join 建立：打错 --as 不该造出一个「在场」的幽灵成员
    code, out = run("say", R, "--as", "并发0", "m0")
    check("没 join 的名字 say 被拒（不再隐式入群）", code == 2 and "不在房间" in out)
    code, out = run("read", R, "--as", "甲窗口", "--wait", "0")
    check("--as 打错的 read 也被拒，不造幽灵成员", code == 2 and "不在房间" in out)
    code, out = run("join", R, "--as", "丁,戊")
    check("名字含逗号被拒（逗号是 --from / --to 的分隔符）", code == 2 and "逗号" in out)

    for p in [spawn("join", R, "--as", f"并发{i}") for i in range(8)]:
        p.wait(timeout=60)
    for p in [spawn("say", R, "--as", f"并发{i}", f"m{i}") for i in range(8)]:
        p.wait(timeout=60)
    os.environ["AGENTCHAT_HOME"] = tmp
    seqs = [m["seq"] for m in Room(R).messages()]
    check(f"8 个进程并发 join 再并发 say 后序号连续无重复（共 {len(seqs)} 条）", seqs == list(range(1, len(seqs) + 1)))

    _, out = run("read", R, "--as", "乙", "--from", "甲,丙")
    check("--from 未到齐时报出差谁", "还没收到：丙" in out)

    # 任务板：新建 → 8 个进程抢同一个任务只有一个赢 → 完成 → read 里看到事件
    _, out = run("task", "add", R, "--as", "主持", "跑基准测试 p99")
    check("task add 建出 #1 待领", "#1" in out and "待领 1" in out)
    procs = [spawn("join", R, "--as", f"抢{i}") for i in range(8)]
    for p in procs:
        p.wait(timeout=60)
    procs = [subprocess.Popen(me + ["task", "take", R, "1", "--as", f"抢{i}"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) for i in range(8)]
    outs = [p.communicate(timeout=60)[0] for p in procs]
    winners = [o for o in outs if "已领任务" in o]
    check(f"8 个进程抢同一任务只有一个赢家（{len(winners)}）", len(winners) == 1)
    winner = Room(R).load()["tasks"][0]["to"]
    code, out = run("task", "done", R, "1", "--as", "乙", "冒充完成")
    check("非领取者 done 被拒", code == 1 and "在做" in out)
    _, out = run("task", "done", R, "1", "--as", winner, "p99 = 12ms")
    check("领取者 done 成功并提示任务板全部完成", "任务板全部完成" in out)
    _, out = run("read", R, "--as", "甲")
    check("read 里能看到任务事件与任务板摘要", "完成任务 #1" in out and "任务板：" in out)
    _, out = run("task", "add", R, "--as", "主持", "写结论", "--to", "甲")
    _, out = run("read", R, "--as", "甲", "--wait", "0")
    check("指派给我的任务在 read 里标为「你手上」", "你手上：#2" in out)
    code, out = run("task", "add", R, "--as", "主持", "没人能做的活", "--to", "甲窗口")
    check("task add --to 不在房间的人被拒（否则永远「进行中」没人做）", code == 2 and "房间里没有" in out)
    _, out = run("task", "done", R, "2", "--as", "甲", "结论已写")
    check("非主持完成最后一个任务时不打印可照抄的 close 命令", "任务板全部完成" in out and f"close {R}" not in out and "@主持" in out)

    def closer() -> None:
        time.sleep(1.0)
        run("close", R, "--as", "主持", "--summary", "自检结论")

    run("read", R, "--as", "乙")   # 先读空，否则下面的 read 会因为积压的任务事件立刻返回
    threading.Thread(target=closer).start()
    t0 = time.monotonic()
    _, out = run("read", R, "--as", "乙", "--wait", "15")
    dt = time.monotonic() - t0
    check(f"关闭房间立刻唤醒等待者并提示结束（{dt:.1f}s）", "讨论结束" in out and dt < 6)
    code, out = run("say", R, "--as", "甲", "关门后发言")
    check("关闭后 say 被拒", code == 1 and "已由" in out)
    _, out = run("transcript", R)
    check("transcript 含结论、任务板与全部发言", "自检结论" in out and "甲的观点" in out and "m7" in out and "| 1 | 完成" in out)

    # 预算：额度用完 say 被拒；时限到自动关闭并唤醒等待者；extend 能续
    Q = "配额"
    run("create", Q, "--as", "主持", "--quota", "2", "--minutes", "0.03")
    run("join", Q, "--as", "甲")
    run("say", Q, "--as", "甲", "1")
    _, out = run("say", Q, "--as", "甲", "2")
    check("最后一条额度有提醒", "最后一条额度" in out)
    code, out = run("say", Q, "--as", "甲", "3")
    check("额度用完 say 被拒", code == 1 and "额度已用完" in out)
    run("extend", Q, "--as", "主持", "--quota", "1")
    code, out = run("say", Q, "--as", "甲", "4")
    check("extend 后可再发", code == 0)
    run("read", Q, "--as", "主持")
    t0 = time.monotonic()
    _, out = run("read", Q, "--as", "主持", "--wait", "15")
    dt = time.monotonic() - t0
    check(f"时限到自动关闭并唤醒等待者（{dt:.1f}s，应≈1.8s 而非 15s）", "自动关闭" in out and "讨论结束" in out and dt < 8)
    code, out = run("join", Q, "--as", "丙")
    check("自动关闭后 join 被拒", code == 1 and "自动关闭" in out)

    # 额度提醒：quota 3，甲发 1 条后只剩 2 → 房间里出现一次预算提醒；主持额度是 6，发同样多不触发
    L = "额度"
    run("create", L, "--as", "主持", "--quota", "3")
    run("join", L, "--as", "甲")
    run("say", L, "--as", "主持", "h1")
    run("say", L, "--as", "主持", "h2")
    _, out = run("read", L, "--as", "甲")
    check("主持发 2 条（额度 6）不触发额度提醒", "预算提醒" not in out)
    run("say", L, "--as", "甲", "a1")
    _, out = run("read", L, "--as", "主持")
    check("甲只剩 2 条时房间收到一次预算提醒", "预算提醒" in out and "甲 的发言额度" in out)
    run("say", L, "--as", "甲", "a2")
    _, out = run("read", L, "--as", "主持")
    check("同一个人的额度提醒只发一次", "预算提醒" not in out)
    _, out = run("who", L)
    check("who 显示主持余额 4/6、甲余额 1/3", "余额 4/6" in out and "余额 1/3" in out)
    run("join", L, "--as", "乙")
    run("say", L, "--as", "乙", "b0")
    _, out = run("read", L, "--as", "主持")
    check("另一个人见底仍会提醒（额度提醒按人记账，不是房间级单标志）", "预算提醒" in out and "乙 的发言额度" in out)
    _, out = run("extend", L, "--as", "主持", "--quota", "4", "--to", "甲")
    check("按人加额度：只加甲", "甲 额度 +4" in out and "现在共 7，余 5" in out)
    _, out = run("who", L)
    check("乙的额度不受影响", "余额 2/3" in out and "余额 5/7" in out)
    _, out = run("extend", L, "--as", "主持", "--quota", "-2", "--to", "乙")
    check("按人减额度", "乙 额度 -2" in out)
    code, out = run("say", L, "--as", "乙", "b-over")
    check("被减到 1 条的乙再发被拒", code == 1 and "1 条发言额度已用完" in out)
    _, out = run("extend", L, "--as", "主持", "--quota", "2")
    check("全体加额度时说清主持是 2 倍", "每人额度 +2（主持 +4）" in out)
    code, out = run("extend", L, "--as", "主持", "--quota", "1", "--to", "丁")
    check("给不存在的人调额度被拒", code == 2 and "没有：丁" in out)

    # 主持专属命令的身份闸：防的是参与者照抄提示误触，所以留 --force
    code, out = run("extend", L, "--as", "甲", "--quota", "5")
    check("非主持 extend 被拒并提示 --force", code == 2 and "主持人 主持 的命令" in out and "--force" in out)
    code, out = run("close", L, "--as", "甲", "--summary", "参与者顺手关门")
    check("非主持 close 被拒", code == 2 and "--force" in out)
    code, out = run("close", L, "--as", "甲", "--summary", "主持窗口没了，替他收尾", "--force")
    check("--force 能替主持收尾", code == 0)
    code, out = run("reopen", L, "--as", "甲", "--quota", "2")
    check("非主持 reopen 被拒", code == 2 and "--force" in out)

    # 时限提醒（可选 --minutes）：0.1 分钟 = 6 秒的房间，阈值 25% = 1.5 秒，所以 4.5 秒左右应收到提醒且房间还没关
    W = "预警"
    run("create", W, "--as", "主持", "--minutes", "0.1")
    t0 = time.monotonic()
    _, out = run("read", W, "--as", "主持", "--wait", "10", "--settle", "0")
    dt = time.monotonic() - t0
    check(f"预算提醒在到期前注入且房间未关（{dt:.1f}s，应≈4.5s）", "预算提醒" in out and "讨论结束" not in out and 3 < dt < 6)

    # 暂停冻结计时：3 秒的房间，立刻暂停，过 2.5 秒还开着；恢复后约 3 秒才关
    P = "暂停"
    run("create", P, "--as", "主持", "--minutes", "0.05")
    _, out = run("pause", P, "--as", "主持", "去问用户")
    check("pause 提示 brief/resume", "brief" in out and "resume" in out)
    time.sleep(2.5)
    _, out = run("read", P, "--as", "主持")
    check("暂停期间不会到期，read 标出暂停中", "讨论结束" not in out and "暂停中" in out)
    run("resume", P, "--as", "主持")
    t0 = time.monotonic()
    # --from 一个不存在的人：不因系统消息（预算提醒）提前返回，只在关闭或超时返回
    _, out = run("read", P, "--as", "主持", "--wait", "10", "--from", "无人")
    dt = time.monotonic() - t0
    check(f"resume 后计时补回，约 3 秒后到期（{dt:.1f}s）", "讨论结束" in out and 1.5 < dt < 6)

    # 暂停期间的等待：读到「暂停了房间」那条会照常返回（agent 借此放宽终端预算），
    # 之后没东西可看时忽略 --wait 一直阻塞到 resume——不再每 --wait 秒醒一次只为打印一行「暂停中」
    P2 = "暂停等待"
    run("create", P2, "--as", "主持")
    run("join", P2, "--as", "甲")
    run("pause", P2, "--as", "主持", "去问用户")
    _, out = run("read", P2, "--as", "甲", "--wait", "1", "--settle", "0")
    check("暂停通知本身照常返回，并给出终端预算提示", "暂停了房间" in out and "暂停中" in out and "终端超时预算" in out)
    code, out = run("pause", P2, "--as", "甲")
    check("非主持 pause 被拒", code == 2 and "--force" in out)

    def resumer() -> None:
        time.sleep(3.0)
        run("resume", P2, "--as", "主持")

    threading.Thread(target=resumer).start()
    t0 = time.monotonic()
    _, out = run("read", P2, "--as", "甲", "--wait", "1", "--settle", "0")
    dt = time.monotonic() - t0
    check(f"暂停中 read 忽略 --wait 1，一直等到 resume（{dt:.1f}s，应≈3s）", "恢复了房间" in out and 2 < dt < 8)

    run("pause", P2, "--as", "主持", "再去问一次")
    run("read", P2, "--as", "甲", "--wait", "0")
    t0 = time.monotonic()
    _, out = run("read", P2, "--as", "甲", "--wait", "1", "--settle", "0", extra_env={"AGENTCHAT_PAUSE_MAX": "2"})
    dt = time.monotonic() - t0
    check(f"暂停超过上限后系统放大家走（{dt:.1f}s，应≈2s）", "超过上限" in out and "可以停下" in out and 1 < dt < 8)

    # 投递顺序：输出没完整送出去就不标已读。模拟 `read | head -1`：读端只收一行就关掉。
    # 只有输出大于管道缓冲（64KB）时写端才会收到 EPIPE——小报文一次 write 就进了缓冲，
    # head 关掉读端时写端早已成功返回。所以这里用 6 条 20KB 的消息；小输出被截断的那种
    # 丢失是修不掉的（ParallelA2A 主体在 a2a poll 上得到同样结论），靠说明里「不要接管道」防。
    D = "投递"
    run("create", D, "--as", "主持")
    run("join", D, "--as", "甲")
    big = Path(tmp) / "big.txt"
    for i in range(6):
        big.write_text(f"长消息{i} " + "字" * 20000, encoding="utf-8")
        run("say", D, "--as", "主持", "--file", str(big))
    p = subprocess.Popen(me + ["read", D, "--as", "甲", "--wait", "0"], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    first = p.stdout.readline()
    p.stdout.close()
    p.wait(timeout=60)
    _, out = run("read", D, "--as", "甲", "--wait", "0")
    check("read | head 截断大输出后游标不推进，下次原样再来", "长消息0" in first and "长消息0" in out and "长消息5" in out)
    _, out = run("read", D, "--as", "甲", "--wait", "0")
    check("完整读过之后才算已读", "没有新消息" in out)
    _, out = run("history", D)
    check("消息序号连续（seq 以消息流为准，不信 room.json 里的拷贝）",
          [m["seq"] for m in Room(D).messages()] == list(range(1, len(Room(D).messages()) + 1)))

    # 任务板：两个进行中的任务点名同一个文件时提醒；久没 note 标停滞
    run("task", "add", D, "--as", "主持", "重写 src/cache.py 的淘汰策略", "--to", "甲")
    run("join", D, "--as", "乙")
    _, out = run("task", "add", D, "--as", "主持", "给 src/cache.py 加基准测试", "--to", "乙")
    check("两个进行中任务改同一文件时提醒（只提醒不拦）", "任务 #2 已建" in out and "也在改 src/cache.py" in out and "归属表" in out)
    room_d = Room(D)
    with room_d.lock:
        m = room_d.load()
        m["tasks"][0]["progressEpoch"] = time.time() - TASK_STALE_SECONDS - 60
        room_d.save(m)
    _, out = run("task", "list", D)
    check("久没进展的任务标为停滞", "停滞" in out and "没有进展" in out)
    _, out = run("read", D, "--as", "甲", "--wait", "0")
    check("持有者 read 时被提醒去 task note", "没更新进展" in out and "task note" in out)
    run("task", "note", D, "1", "--as", "甲", "还在做")
    _, out = run("task", "list", D)
    check("note 之后停滞标记消失（note 就是任务的心跳）", "停滞" not in out)

    # delete 持锁：并发 say 不能把目录重建成半残房间
    run("close", D, "--as", "主持")
    procs = [spawn("say", D, "--as", "甲", f"关门后{i}") for i in range(4)]
    code, out = run("delete", D)
    for p in procs:
        p.wait(timeout=60)
    check("delete 后目录不残留", code == 0 and not Room(D).dir.exists())
    code, out = run("read", D, "--as", "甲", "--wait", "0")
    check("对已删除房间的命令是一句话而不是 traceback", code == 2 and "不存在" in out and "Traceback" not in out)

    # reopen：关闭的房间再开一轮，游标保留，参与者 join 回来只看到新消息
    _, out = run("reopen", R, "--as", "主持", "--minutes", "1", "--quota", "2")
    check("reopen 开出第 2 轮", "第 2 轮" in out)
    code, out = run("say", R, "--as", "主持", "第二轮：只讨论遗留的 X")
    check("reopen 后可发言", code == 0)
    _, out = run("join", R, "--as", "甲")
    check("参与者 join 回来是重新加入", "重新加入" in out)
    _, out = run("read", R, "--as", "甲")
    check("回来后只看到新消息", "第二轮" in out and "开场：请各自表态" not in out)
    _, out = run("brief", R)
    check("brief 含轮次、成员、任务板、最近发言", "第 2 轮" in out and "成员：" in out and "任务板" in out and "最近发言" in out)

    # worktree（可选）：不带 --worktree 的任务和从前一样；带了就独占目录、不许落在人的主工作树里
    K = "工作树"
    wt_a = os.path.join(tmp, "repo-cache")     # 还不存在：领了任务再 git worktree add，这是常态
    run("create", K, "--as", "主持")
    run("join", K, "--as", "甲")
    run("join", K, "--as", "乙")
    run("join", K, "--as", "丙")
    _, out = run("task", "add", K, "--as", "主持", "普通任务，没有 worktree")
    check("不带 --worktree 的任务输出里没有 worktree 字样（可选，不打扰）", "任务 #1 已建" in out and "worktree" not in out)
    _, out = run("task", "add", K, "--as", "主持", "重写淘汰策略", "--worktree", wt_a, "--branch", "feat/cache")
    check("task add --worktree --branch 建出任务并显示位置", "任务 #2 已建" in out and wt_a in out and "分支 feat/cache" in out)
    run("task", "add", K, "--as", "主持", "给淘汰策略加测试", "--worktree", os.path.join(tmp, "x", "..", "repo-cache"))
    _, out = run("task", "take", K, "2", "--as", "甲")
    check("领到带 worktree 的任务时打印 worktree 纪律", "独占 worktree" in out and "主工作树" in out and "rebase" in out)
    code, out = run("task", "take", K, "3", "--as", "乙")
    check("同一 worktree（相对路径写法也归一）被别人占着时 take 被拒", code == 1 and "正被 甲 用着" in out and "#2" in out)
    code, out = run("task", "add", K, "--as", "主持", "指派到被占的 worktree", "--worktree", wt_a, "--to", "丙")
    check("task add --to 指派到被占的 worktree 也被拒", code == 1 and "正被 甲 用着" in out)
    code, out = run("task", "take", K, "3", "--as", "甲")
    check("同一个人可以在自己的 worktree 上连做第二个任务（只提醒手上还有活）", code == 0 and "手上还有 #2" in out)
    run("task", "drop", K, "3", "--as", "甲", "先做完 #2")
    _, out = run("who", K)
    check("who 里在做的任务带 worktree 简写", "#2⌂repo-cache@feat/cache" in out)
    _, out = run("read", K, "--as", "甲", "--wait", "0")
    check("持有者 read 时「你手上」带 worktree，并指向 take 看纪律", "⌂" in out and "task take" in out and "重复 take 无副作用" in out)
    _, out = run("read", K, "--as", "乙", "--wait", "0")
    check("待领任务列表里带 worktree 简写", "待领任务：" in out and "⌂ repo-cache" in out)
    run("task", "done", K, "2", "--as", "甲", "feat/cache 已 rebase，最后提交 abc123")
    code, out = run("task", "take", K, "3", "--as", "乙")
    check("持有者 done 之后 worktree 释放，别人能领同目录的任务", code == 0 and "已领任务 #3" in out)
    code, out = run("task", "add", K, "--as", "主持", "只有分支", "--branch", "x")
    check("--branch 不带 --worktree 被拒", code == 2 and "--worktree 一起用" in out)
    _, out = run("transcript", K)
    check("纪要任务板标出 worktree", f"（worktree {wt_a}，分支 feat/cache）" in out)

    if shutil.which("git"):
        repo = os.path.join(tmp, "repo")
        gitenv = {**env, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "init", "-q", repo], check=True, env=gitenv)
        subprocess.run(["git", "-C", repo, "commit", "-q", "--allow-empty", "-m", "init"], check=True, env=gitenv)
        linked = os.path.join(tmp, "repo-linked")
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", linked, "-b", "linked"], check=True, env=gitenv)
        code, out = run("task", "add", K, "--as", "主持", "落在人的工位上", "--worktree", repo)
        check("--worktree 指向主工作树（人的工位）被拒并提示 --allow-main", code == 2 and "就是主工作树" in out and "--allow-main" in out)
        code, out = run("task", "add", K, "--as", "主持", "落在人的工位里面", "--worktree", os.path.join(repo, "src", "new"))
        check("--worktree 指向主工作树内部（哪怕目录还不存在）也被拒", code == 2 and "在主工作树" in out)
        code, out = run("task", "add", K, "--as", "主持", "从 worktree 绕回主工作树", "--worktree", os.path.join(linked, "..", "repo"))
        check("经 linked worktree 相对路径绕回主工作树仍被认出", code == 2 and "就是主工作树" in out)
        code, out = run("task", "add", K, "--as", "主持", "在 linked worktree 里做", "--worktree", linked)
        check("--worktree 指向 linked worktree 放行", code == 0 and "已建" in out)
        code, out = run("task", "add", K, "--as", "主持", "用户点头在主工作树里做", "--worktree", repo, "--allow-main")
        check("--allow-main 放行主工作树（用户明确指定的情形）", code == 0 and "已建" in out)
        code, out = run("task", "add", K, "--as", "主持", "仓库旁边的新目录", "--worktree", os.path.join(tmp, "repo-new"))
        check("仓库旁边还不存在的目录不在任何仓库里，放行", code == 0 and "已建" in out)
    else:
        print("[SKIP] 没有 git，跳过主工作树保护的用例")

    shutil.rmtree(tmp, ignore_errors=True)
    print()
    if fails:
        print(f"selftest: FAIL {fails}")
        sys.exit(1)
    print("selftest: 全部通过")


# ---------- CLI ----------

HOST_ONLY_FORCE = "不是主持人也执行（这几条是主持专属，闸是防照抄提示误触的）"


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--as", dest="name", metavar="名字", help="你在房间里的名字（或设 AGENTCHAT_NAME）")
    common.add_argument("--json", action="store_true", help="机器可读输出")

    profile = argparse.ArgumentParser(add_help=False)
    profile.add_argument("--model", help="你是什么模型，如 claude-4.5-opus / gpt-5")
    profile.add_argument("--skills", help="你擅长什么，一句话，供分工参考")

    ap = argparse.ArgumentParser(
        prog="agentchat",
        description=("让几个 AI 窗口建群讨论、分工干活。零依赖、零配置、零守护进程；"
                     "房间存于 ~/.agentchat/（可用 AGENTCHAT_HOME 改）。每个房间自带每人发言额度防无限讨论；"
                     "默认不限时，create --minutes N 可加硬时限，到期自动关闭。"),
        epilog="先跑 create 或 join，输出里有完整的参与说明和邀请词。自检：agentchat selftest",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="cmd", metavar="子命令")

    p = sub.add_parser("create", parents=[common, profile], help="建群并打印邀请词 + 主持流程")
    p.add_argument("room")
    p.add_argument("--topic", help="讨论话题一句话")
    p.add_argument("--minutes", type=float, help=f"时限（分钟，默认 {DEFAULT_MINUTES:g}，0 = 不限）")
    p.add_argument("--quota", type=int, help=f"每人发言额度（默认 {DEFAULT_QUOTA}，0 = 不限）")
    p.set_defaults(fn=cmd_create)

    p = sub.add_parser("join", parents=[common, profile], help="加入房间；只有一个开放房间时可不写房间名")
    p.add_argument("room", nargs="?")
    p.add_argument("--force", action="store_true", help="名字已在线时仍以该名字重连")
    p.set_defaults(fn=cmd_join)

    p = sub.add_parser("say", parents=[common], help="发言（正文、--file、或 - 读 stdin）")
    p.add_argument("room")
    p.add_argument("text", nargs="*")
    p.add_argument("--file", help="从文件读正文")
    p.set_defaults(fn=cmd_say)

    p = sub.add_parser("read", parents=[common],
                       help=f"读新消息并等待；有新消息后再安静 {DEFAULT_SETTLE:g} 秒攒成一批返回（--settle 0 则有就返回）")
    p.add_argument("room")
    p.add_argument("--wait", type=float, default=0, metavar="秒", help=f"最多等多少秒（建议 {DEFAULT_WAIT}）")
    p.add_argument("--settle", type=float, default=DEFAULT_SETTLE, metavar="秒",
                   help=f"有新消息后再安静多少秒才返回，让一批攒齐（默认 {DEFAULT_SETTLE:g}，0 = 有就返回）")
    p.add_argument("--from", dest="wait_from", metavar="甲,乙", help="等到这些人都发过言才返回")
    p.add_argument("--all", action="store_true", help="也显示自己发的")
    p.set_defaults(fn=cmd_read)

    p = sub.add_parser("peek", parents=[common], help="只看未读，不标记已读、不等待")
    p.add_argument("room")
    p.add_argument("--all", action="store_true")
    p.set_defaults(fn=cmd_peek)

    p = sub.add_parser("task", help="任务板：add / take / drop / note / done / list")
    ts = p.add_subparsers(dest="tcmd", metavar="动作")
    q = ts.add_parser("add", parents=[common], help="新建任务（待领，或 --to 直接指派；可选 --worktree 让任务独占一个 git worktree）")
    q.add_argument("room")
    q.add_argument("text", nargs="*")
    q.add_argument("--to", help="直接指派给谁")
    q.add_argument("--file")
    q.add_argument("--worktree", metavar="路径",
                   help="任务在哪个 git worktree 里做（可以还不存在）。领了它的人独占这个目录；落在人的主工作树里会被拒")
    q.add_argument("--branch", metavar="分支", help="那个 worktree 上的分支名，只是记下来给领任务的人看")
    q.add_argument("--allow-main", action="store_true", help="用户明确要求在主工作树（人的工位）里做时才加")
    q.set_defaults(fn=task_add)
    q = ts.add_parser("take", parents=[common], help="领任务（原子：两个人不会领到同一个任务、同一个 worktree）")
    q.add_argument("room")
    q.add_argument("id", type=int)
    q.set_defaults(fn=task_take)
    q = ts.add_parser("drop", parents=[common], help="把任务放回待领")
    q.add_argument("room")
    q.add_argument("id", type=int)
    q.add_argument("text", nargs="*", help="原因")
    q.set_defaults(fn=task_drop)
    q = ts.add_parser("note", parents=[common], help="记一条进展")
    q.add_argument("room")
    q.add_argument("id", type=int)
    q.add_argument("text", nargs="*")
    q.add_argument("--file")
    q.set_defaults(fn=task_note)
    q = ts.add_parser("done", parents=[common], help="完成任务，写结果")
    q.add_argument("room")
    q.add_argument("id", type=int)
    q.add_argument("text", nargs="*")
    q.add_argument("--file")
    q.add_argument("--force", action="store_true", help="替别人完成")
    q.set_defaults(fn=task_done)
    q = ts.add_parser("list", parents=[common], help="看任务板")
    q.add_argument("room")
    q.set_defaults(fn=task_list)
    p.set_defaults(fn=None, task_parser=p)

    p = sub.add_parser("history", parents=[common], help="看全部消息")
    p.add_argument("room")
    p.add_argument("-n", type=int, default=0, help="只看最后 n 条")
    p.set_defaults(fn=cmd_history)

    p = sub.add_parser("transcript", parents=[common], help="导出 Markdown 纪要到 stdout")
    p.add_argument("room")
    p.set_defaults(fn=cmd_transcript)

    p = sub.add_parser("who", parents=[common], help="成员、模型/擅长、是否在场、余额、在做什么")
    p.add_argument("room")
    p.set_defaults(fn=cmd_who)

    p = sub.add_parser("rooms", parents=[common], help="列出所有房间")
    p.set_defaults(fn=cmd_rooms)

    p = sub.add_parser("invite", parents=[common], help="再打印一次邀请词")
    p.add_argument("room")
    p.set_defaults(fn=cmd_invite)

    p = sub.add_parser("extend", parents=[common], help="调预算：加时限 / 加减发言额度（全体，或 --to 指定的人）；主持专属")
    p.add_argument("room")
    p.add_argument("--minutes", type=float, default=0)
    p.add_argument("--quota", type=int, default=0, help="加减多少条，可为负")
    p.add_argument("--to", metavar="甲,乙", help="只调这些人的额度；不给则全体")
    p.add_argument("--force", action="store_true", help=HOST_ONLY_FORCE)
    p.set_defaults(fn=cmd_extend)

    p = sub.add_parser("pause", parents=[common],
                       help=f"主持去和用户商量：大家的 read 阻塞等到 resume（最多 {int(PAUSE_MAX_SECONDS / 60)} 分钟），"
                            "有时限的房间计时冻结；主持专属")
    p.add_argument("room")
    p.add_argument("text", nargs="*", help="为什么暂停，一句话")
    p.add_argument("--force", action="store_true", help=HOST_ONLY_FORCE)
    p.set_defaults(fn=cmd_pause)

    p = sub.add_parser("resume", parents=[common], help="恢复，可顺带调预算；主持专属")
    p.add_argument("room")
    p.add_argument("--minutes", type=float, default=0)
    p.add_argument("--quota", type=int, default=0)
    p.add_argument("--to", metavar="甲,乙", help="只调这些人的额度；不给则全体")
    p.add_argument("--force", action="store_true", help=HOST_ONLY_FORCE)
    p.set_defaults(fn=cmd_resume)

    p = sub.add_parser("reopen", parents=[common], help="已关闭的房间再开一轮（默认 +15 分钟、每人 +5 条）；主持专属")
    p.add_argument("room")
    p.add_argument("--minutes", type=float, default=0)
    p.add_argument("--quota", type=int, default=0)
    p.add_argument("--force", action="store_true", help=HOST_ONLY_FORCE)
    p.set_defaults(fn=cmd_reopen)

    p = sub.add_parser("brief", parents=[common], help="一页纸现状：进度、成员、任务板、最近发言（主持向用户汇报用）")
    p.add_argument("room")
    p.set_defaults(fn=cmd_brief)

    p = sub.add_parser("close", parents=[common], help="结束讨论；等待中的人立刻收到通知（主持专属）")
    p.add_argument("room")
    p.add_argument("--summary", help="一句话结论，写进纪要")
    p.add_argument("--force", action="store_true", help=HOST_ONLY_FORCE)
    p.set_defaults(fn=cmd_close)

    p = sub.add_parser("leave", parents=[common], help="离开房间")
    p.add_argument("room")
    p.set_defaults(fn=cmd_leave)

    p = sub.add_parser("delete", parents=[common], help="删除房间记录（需已关闭或 --force）")
    p.add_argument("room")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_delete)

    p = sub.add_parser("install", help="装命令（软链到 ~/.local/bin）+ 装技能（软链到 ~/.cursor|.claude|.codex/skills）")
    p.add_argument("--dir", help="命令链接放哪个目录（须在 PATH 上）")
    p.add_argument("--skills-only", action="store_true", help="只装技能")
    p.add_argument("--no-skills", action="store_true", help="只装命令")
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser("selftest", help="在临时目录跑一遍完整流程")
    p.set_defaults(fn=selftest)
    return ap


def main() -> None:
    ap = build_parser()
    args = ap.parse_args()
    if not getattr(args, "cmd", None):
        ap.print_help()
        return
    if args.fn is None:  # `agentchat task` 不带动作
        args.task_parser.print_help()
        return
    for attr in ("name", "json"):
        if not hasattr(args, attr):
            setattr(args, attr, None)
    args.fn(args)


if __name__ == "__main__":
    main()
