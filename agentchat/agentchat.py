#!/usr/bin/env python3
"""agentchat：让同一台机器上的几个 AI 窗口建群讨论、分工干活的单文件工具。

零依赖（python3 标准库）、零配置、零守护进程：所有房间都是 ~/.agentchat/rooms/ 下的
文件，靠文件锁保证并发追加不乱序。任何窗口、任何项目目录里都能直接跑。

  agentchat create 缓存方案 --as 主持 --topic "缓存层选 Redis 还是本地 LRU" --minutes 30
  agentchat join   缓存方案 --as 甲 --model claude-4.5 --skills "架构、写测试"
  agentchat say    缓存方案 --as 甲 '我倾向本地 LRU，理由是……'
  agentchat read   缓存方案 --as 甲 --wait 90
  agentchat task   add 缓存方案 --as 主持 '基准测试两种方案的 p99' --to 甲
  agentchat task   take / note / done / drop / list

每个房间自带预算（时限 + 每人发言额度），到期自动关闭，防止无限讨论。
create / join 的输出自带完整的参与说明和可粘贴的邀请词，其他窗口不需要读任何文档。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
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
AWAKE_SECONDS = 150          # 上次活动距今小于这个数就算「在场」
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
        return json.loads(self.meta_file.read_text(encoding="utf-8"))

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
        meta["seq"] += 1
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

    def touch(self, meta: dict, who: str) -> dict:
        member = meta["members"].setdefault(who, {"joinedAt": now_iso(), "cursor": 0, "said": 0})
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

    def warn_threshold(self, meta: dict) -> float:
        """剩余多少秒时发预算提醒：最后 5 分钟，房间很短时按 25%。"""
        total = (meta.get("minutes") or 0) * 60
        return min(300.0, total * 0.25) if total else 0.0

    def warn_if_low(self, meta: dict) -> bool:
        """预算快用完时向房间注入一次提醒。目的不是催，而是防止为了赶工硬凑结论。

        两种触发：设了时限的房间剩最后几分钟；或有人的发言额度只剩 QUOTA_WARN_LEFT 条。
        """
        if meta.get("warned"):
            return False
        reason = None
        dl = meta.get("deadlineEpoch")
        if dl:
            left = dl - time.time()
            if left <= self.warn_threshold(meta):
                mins = max(1, int(round(left / 60))) if left >= 45 else 0
                reason = f"剩余{f'约 {mins} 分钟' if mins else '不到 1 分钟'}"
        if reason is None and meta.get("quota"):
            low = [w for w, r in meta["members"].items()
                   if not r.get("left") and quota_left(meta, w) is not None and quota_left(meta, w) <= QUOTA_WARN_LEFT]
            if low:
                reason = "、".join(low) + f" 的发言额度只剩 {QUOTA_WARN_LEFT} 条以内"
        if reason is None:
            return False
        meta["warned"] = True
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
        elif idle < 5:
            state = "刚刚"
        elif idle < AWAKE_SECONDS:
            state = f"{idle}秒前"
        else:
            state = f"{idle // 60}分钟前·可能不在"
        parts.append(f"{who}({tag}{state})")
    return " ".join(parts) or "（还没有其他人）"


def fmt_task(t: dict) -> str:
    state = TASK_STATES[t["state"]]
    who = f"·{t['to']}" if t.get("to") else ""
    line = f"  #{t['id']} [{state}{who}] {t['title']}"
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
    taken = [f"{t['to']}:#{t['id']}" for t in tasks if t["state"] == "taken"]
    s = f"任务板：待领 {n['open']} · 进行中 {n['taken']} · 完成 {n['done']}"
    if taken:
        s += f"（{' '.join(taken)}）"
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
  做  把这一批当成一个整体看，一回合最多一条 say、一件事：
      1 这批里有需要你回应的（问你、@你、你有不同看法、你能补关键信息）→ 先核实（读代码、跑命令），
        再合成一条 {cmd} say {room} --as {me} '回应'，可以分段 @不同的人。不是每条都要回，也不用逐条回；
        别人已经说了的不重复；「同意」「收到」这类不用发。多行正文用 --file 文件 或 say … - 读 stdin。
      2 任务板有「待领」且适合你 → {cmd} task take {room} <id> --as {me}，然后真的去做；
        做完 {cmd} task done {room} <id> --as {me} '结果 / 产出物在哪'。
        活要做很久就每隔 10 分钟左右 {cmd} task note {room} <id> --as {me} '进展'——别人只能从这里知道你还在，不然会当你掉线。
        手上有未完成的任务时不领第二个；两个人不要同时改同一个文件，改文件的任务标题里写路径。
      3 发现该拆出新任务 → {cmd} task add {room} --as {me} '一句话、可验收的任务' [--to 名字]
      4 这批没什么需要你的 → 直接回到「收」，什么都不用说。这是常态，不是偷懒。
  停  read 输出出现「讨论结束」→ 向用户汇报结论和你做了什么，然后停。这是唯一的停止信号。
      之后用户若说「继续」→ 再运行 {cmd} join {room} --as {me} 回来，游标还在，只会看到新消息。
      read 输出「暂停中」→ 主持在和用户确认下一步，继续 read --wait。
      read 为空时看末行的「在场」：只要还有人最近 5 分钟内活动过、或有任务在进行中，就继续等——模型快慢差很多，慢不等于没了。
      所有其他人都超过 20 分钟没动静、也没有进行中的任务 → 把要点汇报给用户并停。不用为了刷存在感发言，who 里能看到你在场。
  额  read 会告诉你还能发几条。额度是轮次上限，没有时间限制，慢慢想没关系。额度快完 ≠ 赶紧给结论：
      没解决就明说「哪里没解决、还差什么、建议下一步」，这比硬凑一个结论有价值得多。把最后一条额度留给最终立场。
      额度用完还有话说 → 写进 task done 的结果里，或等主持加额度。
  别  别在回复框里写「等待其他人」——用户看不到房间，那等于退出讨论。用户只和主持窗口说话，你有事要用户拍板就 @主持。
  查  {cmd} task list {room} · {cmd} who {room}（每个人的模型/擅长） · {cmd} history {room} · {cmd} transcript {room}"""


def host_guide(cmd: str, room: str, me: str, meta: dict) -> str:
    define, cmd = guide_prefix(cmd)
    return f"""── 你是主窗口：用户只和你说话，其他窗口只和房间说话。你替用户管这场会（预算：{budget_desc(meta)}）──
{define}  开场  {cmd} say {room} --as {me} '目标、背景在哪（路径/资料）、要产出什么、怎么算完成'；把上面的邀请词贴给用户。
  分工  {cmd} read {room} --as {me} --wait 120 等人齐；{cmd} who {room} 看每个人的模型/擅长。按任务性质选分法：
        · 要独立视角（评审、方案比较、找 bug）→ 让每人先各自给答案，你再汇总对比，不要让他们先互相看
        · 可拆的活 → {cmd} task add {room} --as {me} '一句话可验收的任务' --to 名字，按擅长分；有先后依赖的先建前置
        · 纯讨论 → 不建任务，直接问
  跟进  循环 {cmd} read {room} --as {me} --wait {DEFAULT_WAIT}：每次拿到攒好的一批，统一成一条 say（问题一起答、分歧归纳成一两个追问）。
        卡住的任务 task drop 后改派；要等几个人回复用 --from 甲,乙：到齐（并安静 {DEFAULT_SETTLE:g} 秒）就返回，没到齐会告诉你差谁。
  检查点 出现下面任一情况，先 {cmd} pause {room} --as {me} '原因'（大家会继续等），然后结束这一回合，向用户简短汇报并问下一步：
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
    if "/" in name or len(name) > 32 or name == "*":
        die(f"名字不合法：{name!r}")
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
        member = room.touch(meta, me)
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
        if rec and not rec.get("left") and time.time() - rec.get("lastSeenEpoch", 0) < AWAKE_SECONDS and not args.force:
            die(f"名字「{me}」已经有人在用而且刚活动过。换个名字；确认是你自己重连就加 --force")
        member = room.touch(meta, me)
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
        newcomer = me not in meta["members"]
        member = room.touch(meta, me)
        left = quota_left(meta, me)
        if left is not None and left <= 0:
            room.save(meta)
            die(f"你的 {quota_of(meta, me)} 条发言额度已用完。把结论写进 task done 的结果里，"
                f"或请主持人 extend {room.name} --quota N。", 1)
        if newcomer:
            room.append(meta, "*", f"{me} 加入了", system=True)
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
        room.expire_if_due(meta)
        member = room.touch(meta, me)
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
        new = [m for m in room.messages(after=cursor) if args.all or m["from"] != me]
        senders = {m["from"] for m in new if not m.get("system")}
        satisfied = (want_from <= senders) if want_from else bool(new)
        now = time.monotonic()
        if len(new) != seen_count:
            seen_count, last_growth = len(new), now
            first_at = first_at or now
        if meta.get("closed") or now >= deadline:
            break
        if satisfied and (settle_s <= 0 or now - last_growth >= settle_s):
            break
        time.sleep(0.4)
    batched = f"（攒了 {int(time.monotonic() - first_at)} 秒）" if first_at is not None and settle_s and len(new) > 1 else ""

    if consume:
        with room.lock:
            meta = room.load()
            member = room.touch(meta, me)
            seen = room.messages(after=cursor)
            if seen:
                member["cursor"] = seen[-1]["seq"]
            room.save(meta)

    if args.json:
        print(json.dumps({"room": room.name, "me": me, "messages": new, "closed": meta.get("closed"),
                          "members": meta["members"], "tasks": meta["tasks"],
                          "minutesLeft": minutes_left(meta), "quotaLeft": quota_left(meta, me)},
                         ensure_ascii=False, indent=1))
        return

    for m in new:
        print(fmt_msg(m))
    status = f"在场：{presence(meta, exclude=me)}"
    if not meta.get("closed"):
        status += f" · {budget_line(meta, me)}"
    if new:
        print(f"── {len(new)} 条新消息{batched} · {status}")
    else:
        waited = f"等了 {int(wait_s)} 秒，" if wait_s else ""
        print(f"── {waited}没有新消息 · {status}")
    if meta["tasks"]:
        print(f"── {board_summary(meta)}")
        open_tasks = [t for t in meta["tasks"] if t["state"] == "open"]
        mine = [t for t in meta["tasks"] if t["state"] == "taken" and t.get("to") == me]
        if mine:
            print(f"── 你手上：" + "；".join(f"#{t['id']} {t['title']}" for t in mine))
        elif open_tasks and not meta.get("closed"):
            print(f"── 待领任务：" + "；".join(f"#{t['id']} {t['title']}" for t in open_tasks)
                  + f"。适合你就 {cmd_prefix()} task take {room.name} <id> --as {me}")
    if want_from:
        missing = sorted(want_from - senders)
        if missing:
            print(f"── 还没收到：{'、'.join(missing)}。再等一轮：{cmd_prefix()} read {room.name} --as {me} "
                  f"--wait {int(args.wait) or DEFAULT_WAIT} --from {','.join(missing)}")
        else:
            print(f"── {'、'.join(sorted(want_from))} 都已回复")
    if meta.get("closed"):
        print(f"── {closed_note(meta)}。讨论结束，现在向用户汇报结论和你做了什么。"
              f"之后用户若说「继续」，运行 {cmd_prefix()} join {room.name} --as {me} 回来，游标还在。")
    elif meta.get("paused"):
        p = meta["paused"]
        mins = int((time.time() - p["atEpoch"]) / 60)
        print(f"── 暂停中（{p['by']} 在和用户确认下一步，已 {mins} 分钟）。继续 "
              f"{cmd_prefix()} read {room.name} --as {me} --wait {int(args.wait) or DEFAULT_WAIT} 等着即可。")
    elif not new and consume:
        print(f"── 继续：{cmd_prefix()} read {room.name} --as {me} --wait {int(args.wait) or DEFAULT_WAIT}")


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
            lines.append(f"| {t['id']} | {TASK_STATES[t['state']]} | {t.get('to') or ''} | {t['title']} | {t.get('result') or ''} |")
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
    print(f"房间「{room.name}」" + (" [已关闭]" if meta.get("closed") else "") + f" 主持：{meta['host']} · {budget_desc(meta)}"
          + (f" · {budget_line(meta, None)}" if not meta.get("closed") else ""))
    now = time.time()
    for who, rec in meta["members"].items():
        idle = int(now - rec.get("lastSeenEpoch", 0))
        unread = len([m for m in room.messages(after=rec.get("cursor", 0)) if m["from"] != who])
        flag = "已离开" if rec.get("left") else ("在场" if idle < AWAKE_SECONDS else "可能不在")
        ql = quota_left(meta, who)
        quota = f" · 余额 {ql}/{quota_of(meta, who)}" if ql is not None else ""
        mine = [f"#{t['id']}" for t in meta["tasks"] if t["state"] == "taken" and t.get("to") == who]
        tasks = f" · 在做 {' '.join(mine)}" if mine else ""
        prof = profile_line(rec)
        print(f"  {who:<10} {flag:<6} {idle}s 前活动 · 未读 {unread}{quota}{tasks}" + (f" · {prof}" if prof else ""))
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
        room.touch(meta, me)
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
        bits = _apply_budget(room, meta, args.minutes, args.quota, from_now=False, to=args.to)
        room.touch(meta, me)
        room.append(meta, "*", f"{me} 调整了预算：{'；'.join(bits)}。房间：{budget_desc(meta)}", system=True)
    print(f"已调整：{'；'.join(bits)}。房间：{budget_desc(meta)}")


def _reset_warning(room: Room, meta: dict) -> None:
    """预算被加回到阈值之上时，允许下次再提醒一次。"""
    dl = meta.get("deadlineEpoch")
    time_ok = not dl or dl - time.time() > room.warn_threshold(meta)
    quota_ok = not meta.get("quota") or all(
        rec.get("left") or (quota_left(meta, w) or 0) > QUOTA_WARN_LEFT for w, rec in meta["members"].items())
    if time_ok and quota_ok:
        meta["warned"] = False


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
            bits.append(f"每人额度 {quota:+d}")
    _reset_warning(room, meta)
    return bits


def cmd_pause(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        if meta.get("closed"):
            die(closed_note(meta), 1)
        if meta.get("paused"):
            print(f"房间「{room.name}」已经在暂停中（{meta['paused']['by']}）。")
            return
        meta["paused"] = {"by": me, "at": now_iso(), "atEpoch": time.time()}
        room.touch(meta, me)
        note = f"：{' '.join(args.text)}" if args.text else ""
        frozen = "计时冻结；" if meta.get("deadlineEpoch") else ""
        room.append(meta, "*", f"{me} 暂停了房间，去和用户确认下一步{note}。{frozen}大家继续 read --wait 等着即可", system=True)
    print(f"已暂停「{room.name}」（{budget_line(meta, me)}）。现在向用户汇报（可用 {cmd_prefix()} brief {room.name}），"
          f"用户答复后：{cmd_prefix()} resume {room.name} --as {me} [--quota N]")


def cmd_resume(args) -> None:
    me = need_name(args)
    room = open_room(args.room)
    with room.lock:
        meta = room.load()
        if meta.get("closed"):
            die(closed_note(meta) + "。已关闭的房间用 reopen。", 1)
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
        # 原来有时限的房间再开一轮默认给 15 分钟；不限时的房间保持不限时
        minutes = args.minutes if args.minutes else (15.0 if meta.get("deadlineEpoch") else 0.0)
        quota = args.quota if args.quota else 5
        meta["round"] = meta.get("round", 1) + 1
        meta["closed"] = None
        meta["paused"] = None
        # 成员保持「已离开」，join 回来时自动清掉——who/brief 里一眼能看出谁还没回来
        bits = _apply_budget(room, meta, minutes, quota, from_now=True)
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
    lines = [f"「{room.name}」" + (f"话题：{meta['topic']} · " if meta["topic"] else "")
             + f"第 {meta.get('round', 1)} 轮 · {state} · 已进行 {elapsed:.0f} 分钟"
             + (f" · {budget_line(meta, None)}" if not meta.get("closed") else "")]
    now = time.time()
    mem = []
    for who, rec in meta["members"].items():
        idle = int(now - rec.get("lastSeenEpoch", 0))
        bits = [profile_line(rec)] if profile_line(rec) else []
        ql = quota_left(meta, who)
        if ql is not None:
            bits.append(f"余 {ql}/{quota_of(meta, who)} 条")
        mine = [f"#{t['id']}" for t in meta["tasks"] if t["state"] == "taken" and t.get("to") == who]
        if mine:
            bits.append("在做 " + " ".join(mine))
        bits.append("已离开" if rec.get("left") else (f"{idle}s 前活动" if idle < AWAKE_SECONDS else f"{idle // 60} 分钟没动静"))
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
    meta = room.load()
    if not meta.get("closed") and not args.force:
        die("房间还开着。先 close，或加 --force")
    shutil.rmtree(room.dir)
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
    title = read_text_arg(args, "task add <房间> --as 名字 '一句话任务' [--to 名字]")
    with room.lock:
        meta = room.load()
        room.expire_if_due(meta)
        if meta.get("closed"):
            die(closed_note(meta), 1)
        room.touch(meta, me)
        tid = max((t["id"] for t in meta["tasks"]), default=0) + 1
        task = {"id": tid, "title": title, "by": me, "to": args.to or None,
                "state": "taken" if args.to else "open", "at": now_iso(), "notes": [], "result": None}
        meta["tasks"].append(task)
        text = f"{me} 新建任务 #{tid}「{title}」" + (f"，指派给 {args.to}" if args.to else "，待领")
        room.append(meta, "*", text, system=True)
    print(f"任务 #{tid} 已建。{board_summary(meta)}")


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
        already = t["state"] == "taken" and t.get("to") == me
        holding = [x for x in meta["tasks"] if x["state"] == "taken" and x.get("to") == me and x["id"] != t["id"]]
        t["state"], t["to"] = "taken", me
        if not already:
            room.append(meta, "*", f"{me} 领了任务 #{t['id']}「{t['title']}」", system=True)
        else:
            room.save(meta)
    print(f"{'早已是你的' if already else '已领'}任务 #{t['id']}：{t['title']}")
    if holding:
        ids = "、".join("#%d" % x["id"] for x in holding)
        print(f"注意：你手上还有 {ids} 没完成。先做完一个再领下一个。")
    print(f"做完后：{cmd_prefix()} task done {room.name} {t['id']} --as {me} '结果'")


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
        print(f"任务板全部完成。主持人可以收尾了：{cmd_prefix()} close {room.name} --as {meta['host']} --summary '…'")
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
    """用真实子进程跑一遍完整流程：多窗口同时写、长等待被发言唤醒、关闭即唤醒、任务互斥、预算截止。"""
    import subprocess

    tmp = tempfile.mkdtemp(prefix="agentchat-selftest-")
    env = {**os.environ, "AGENTCHAT_HOME": tmp}
    me = [sys.executable, os.path.abspath(__file__)]
    fails: list[str] = []

    def run(*argv: str) -> tuple[int, str]:
        p = subprocess.run(me + list(argv), env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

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

    procs = [subprocess.Popen(me + ["say", R, "--as", f"并发{i}", f"m{i}"], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for i in range(8)]
    for p in procs:
        p.wait(timeout=60)
    os.environ["AGENTCHAT_HOME"] = tmp
    seqs = [m["seq"] for m in Room(R).messages()]
    check(f"8 个进程并发 say 后序号连续无重复（共 {len(seqs)} 条）", seqs == list(range(1, len(seqs) + 1)))

    _, out = run("read", R, "--as", "乙", "--from", "甲,丙")
    check("--from 未到齐时报出差谁", "还没收到：丙" in out)

    # 任务板：新建 → 8 个进程抢同一个任务只有一个赢 → 完成 → read 里看到事件
    _, out = run("task", "add", R, "--as", "主持", "跑基准测试 p99")
    check("task add 建出 #1 待领", "#1" in out and "待领 1" in out)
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
    check("提醒只发一次", "预算提醒" not in out)
    _, out = run("who", L)
    check("who 显示主持余额 4/6、甲余额 1/3", "余额 4/6" in out and "余额 1/3" in out)
    run("join", L, "--as", "乙")
    _, out = run("extend", L, "--as", "主持", "--quota", "4", "--to", "甲")
    check("按人加额度：只加甲", "甲 额度 +4" in out and "现在共 7，余 5" in out)
    _, out = run("who", L)
    check("乙的额度不受影响", "余额 3/3" in out and "余额 5/7" in out)
    _, out = run("extend", L, "--as", "主持", "--quota", "-2", "--to", "乙")
    check("按人减额度", "乙 额度 -2" in out)
    for i in range(1):
        run("say", L, "--as", "乙", f"b{i}")
    code, out = run("say", L, "--as", "乙", "b-over")
    check("被减到 1 条的乙发第 2 条被拒", code == 1 and "1 条发言额度已用完" in out)
    code, out = run("extend", L, "--as", "主持", "--quota", "1", "--to", "丁")
    check("给不存在的人调额度被拒", code == 2 and "没有：丁" in out)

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

    shutil.rmtree(tmp, ignore_errors=True)
    print()
    if fails:
        print(f"selftest: FAIL {fails}")
        sys.exit(1)
    print("selftest: 全部通过")


# ---------- CLI ----------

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
                     "房间存于 ~/.agentchat/（可用 AGENTCHAT_HOME 改）。每个房间自带时限和发言额度，到期自动关闭。"),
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

    p = sub.add_parser("read", parents=[common], help="读新消息并等待，有新消息立刻返回")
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
    q = ts.add_parser("add", parents=[common], help="新建任务（待领，或 --to 直接指派）")
    q.add_argument("room")
    q.add_argument("text", nargs="*")
    q.add_argument("--to", help="直接指派给谁")
    q.add_argument("--file")
    q.set_defaults(fn=task_add)
    q = ts.add_parser("take", parents=[common], help="领任务（原子：两个人不会领到同一个）")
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

    p = sub.add_parser("extend", parents=[common], help="调预算：加时限 / 加减发言额度（全体，或 --to 指定的人）")
    p.add_argument("room")
    p.add_argument("--minutes", type=float, default=0)
    p.add_argument("--quota", type=int, default=0, help="加减多少条，可为负")
    p.add_argument("--to", metavar="甲,乙", help="只调这些人的额度；不给则全体")
    p.set_defaults(fn=cmd_extend)

    p = sub.add_parser("pause", parents=[common], help="主持去和用户商量：冻结计时，大家继续等")
    p.add_argument("room")
    p.add_argument("text", nargs="*", help="为什么暂停，一句话")
    p.set_defaults(fn=cmd_pause)

    p = sub.add_parser("resume", parents=[common], help="恢复，可顺带调预算")
    p.add_argument("room")
    p.add_argument("--minutes", type=float, default=0)
    p.add_argument("--quota", type=int, default=0)
    p.add_argument("--to", metavar="甲,乙", help="只调这些人的额度；不给则全体")
    p.set_defaults(fn=cmd_resume)

    p = sub.add_parser("reopen", parents=[common], help="已关闭的房间再开一轮（默认 +15 分钟、每人 +5 条）")
    p.add_argument("room")
    p.add_argument("--minutes", type=float, default=0)
    p.add_argument("--quota", type=int, default=0)
    p.set_defaults(fn=cmd_reopen)

    p = sub.add_parser("brief", parents=[common], help="一页纸现状：进度、成员、任务板、最近发言（主持向用户汇报用）")
    p.add_argument("room")
    p.set_defaults(fn=cmd_brief)

    p = sub.add_parser("close", parents=[common], help="结束讨论；等待中的人立刻收到通知")
    p.add_argument("room")
    p.add_argument("--summary", help="一句话结论，写进纪要")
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
