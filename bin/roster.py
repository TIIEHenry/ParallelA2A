#!/usr/bin/env python3
"""点名：应到 vs 实到，以及没到的那些卡在哪。给仲裁车道每一轮跑一次。

    guard.sh roster [--idle 秒] [--write [路径]] [--json]

**为什么要它。** broker 的 `a2a lanes` 只列出 announce 过的车道：一个从没开窗口、或者开了
但自举失败（没走到 §0 第 4 步）的车道，在里面不是显示「离线」，而是**根本不出现**。所以
「谁没起来」这件事 broker 自己判不了，只能拿一份应到名单去比对——而仲裁车道靠记忆维护那份
名单，就是设计原理 §2 说的「抄一份，然后漂」。这里的应到名单从两个已经必须维护的地方来：
§3 归属表的车道行，和 `职责/<车道号>.md` 的文件名。两者不一致本身就是一条要报的异常。

**退出码只回答一个问题：要不要打扰用户。**

    0  没有需要用户动手的（可能仍有异常，都在输出里，仲裁车道自己处理）
    1  有需要用户动手的：窗口没起来 / 窗口停了 / 台账写明「待用户裁决」
    2  用法错
    3  broker 不可用——实到名单不可知，点名不完整

三者都是仲裁车道无论如何也解决不了的：只有用户能开窗口、能把待命循环 `@` 回去、能拍板。
其余（令牌该不该拆、消息没闭环、表不齐）仲裁车道自己就能处理，不该占用一次回合。

**绝不假绿。** broker 连不上时不说「全员在岗」——那正是「一个永远报绿的检查比没有更糟」
的形状。此时明说实到名单不可知，只报文件侧还能判出来的那几条。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pa_config  # noqa: E402

EXIT_OK = 0
EXIT_NEEDS_USER = 1
EXIT_USAGE = 2
EXIT_NO_BROKER = 3

# 待命循环每 90 秒 announce 一次，所以「多久没心跳算窗口停了」与忙不忙无关：
# 一个正在干重活的车道每完成一步也要刷心跳（§0 第 6 步）。10 分钟给足了余量，
# 且与 agentchat 的在场判定同一个数量级。
DEFAULT_IDLE = 600

# 盯屏默认间隔。比车道的心跳节奏（90 秒）短，这样一个窗口停掉之后不会在屏幕上假装还在。
WATCH_DEFAULT = 30

# 协作规则 §4 的闭环标记与待命循环第 3 节的裁决标记。两者都是规则里已经定义、
# 车道本来就会写的字样——点名不引入任何新的要维护的标记。
CLOSED_MARK = "（已闭环）"
NEEDS_USER_MARK = "待用户裁决"


def cfg_states(cfg: pa_config.Config) -> list[str]:
    """broker 的 noRenewStates：报到这些状态时心跳不再续租令牌，也就是说这些状态下
    「还握着令牌」本身就是错的（协作规则 §5）——不必等到 idle 超阈值才报。"""
    raw = cfg["broker"].get("noRenewStates") or []
    return [raw] if isinstance(raw, str) else [str(s) for s in raw]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _minutes(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    if seconds < 60:
        return f"{int(seconds)} 秒前"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    return f"{seconds / 3600:.1f} 小时前"


class Roster:
    def __init__(self, cfg: pa_config.Config, idle_limit: int, cfg_note: str = "") -> None:
        self.cfg = cfg
        self.idle_limit = idle_limit
        self.arbiter = cfg.arbiter
        self.lane_dir = cfg.lane_dir
        self.lane_re = re.compile(cfg["laneIdPattern"])
        self.broker_error = ""
        self.cfg_note = cfg_note      # parallel.json 的权限字段有未提交改动时的说明（load_authority 给的）
        self.rules_note = ""
        self.lanes: dict[str, dict] = {}
        self.tokens: dict[str, dict] = {}

    # ---------- 应到名单 ----------

    def from_rules(self) -> set[str]:
        # 读 HEAD 里已提交的归属表，和门禁同一份：仲裁车道在工作区给新车道加了行还没提交，
        # 那个车道此刻提交任何文件都会被拦——点名若按工作区把它算成「应到」，会把它报成「没起来」
        # 而真正的问题（表没提交）没人说。rules_note 随报告一起打印。
        text, self.rules_note = pa_config.authority_text(self.cfg.root, self.cfg.rules_file)
        if text is None:
            return set()
        return {lane for lane, _ in pa_config.ownership_rows(text, self.cfg["laneIdPattern"])}

    def from_duties(self) -> set[str]:
        duties = self.lane_dir / "职责"
        if not duties.is_dir():
            return set()
        return {p.stem for p in duties.glob("*.md") if self.lane_re.match(p.stem)}

    # ---------- 实到名单 ----------

    def query_broker(self) -> None:
        """一个 GET 拿回令牌与车道两张表。/status 把 token_list 与 lane_list 并在一起。"""
        url = self.cfg.broker_url.rstrip("/") + "/status"
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
            self.broker_error = f"连不上 {url}（{exc}）"
            return
        # 同一台机器上另一个项目的 broker 占着这个端口时，它会照常回一份 /status。
        # 拿它的车道表来点名，结论是「全体没起来」——比连不上更难看出错在哪。
        theirs = data.get("project")
        if theirs != self.cfg["project"]:
            self.broker_error = (f"{url} 上是另一个项目的 broker（它自报「{theirs}」，"
                                 f"本项目是「{self.cfg['project']}」）。改 parallel.json 的 broker.port")
            return
        self.lanes = data.get("lanes") or {}
        self.tokens = data.get("tokens") or {}

    # ---------- 文件侧的证据 ----------

    def ledger(self, lane: str) -> Path:
        return self.lane_dir / "车道" / f"{lane}.md"

    def ledger_text(self, lane: str) -> str:
        path = self.ledger(lane)
        try:
            return path.read_text(encoding="utf-8") if path.is_file() else ""
        except OSError:
            return ""

    def open_mail_to_arbiter(self) -> list[str]:
        """给仲裁车道的消息文件里，标题行还没标「（已闭环）」的。"""
        box = self.lane_dir / "消息"
        if not box.is_dir():
            return []
        out = []
        for path in sorted(box.glob(f"*-致-{self.arbiter}-*.md")):
            try:
                if CLOSED_MARK not in path.read_text(encoding="utf-8"):
                    out.append(path.name)
            except OSError:
                continue
        return out

    # ---------- 判定 ----------

    def build(self) -> dict:
        in_rules, in_duties = self.from_rules(), self.from_duties()
        expected = sorted(in_rules | in_duties)
        self.query_broker()

        absent, stopped, blocked_user, blocked_arbiter, present = [], [], [], [], []
        for lane in expected:
            rec = self.lanes.get(lane)
            ledger = self.ledger_text(lane)
            item = {"lane": lane, "hasLedger": bool(ledger),
                    "state": (rec or {}).get("state"), "note": (rec or {}).get("note"),
                    "idleSeconds": (rec or {}).get("idleSeconds"),
                    "pendingMessages": (rec or {}).get("pendingMessages") or 0}
            if self.broker_error:
                # 实到名单不可知：只有台账能说明问题的那几条还判得出来。
                if NEEDS_USER_MARK in ledger:
                    blocked_user.append(item)
                continue
            # 仲裁车道就是跑这条命令的那个窗口，按定义不可能「没起来」或「停了」。
            # 它心跳发陈是它自己忘了 announce，不是要用户动手的事——报进自己那一档。
            if lane == self.arbiter and (rec is None or (rec.get("idleSeconds") or 0) > self.idle_limit):
                item["staleSelf"] = True
                present.append(item)
            elif rec is None:
                absent.append(item)
            elif (rec.get("idleSeconds") or 0) > self.idle_limit:
                stopped.append(item)
            elif rec.get("state") == "阻塞":
                (blocked_user if NEEDS_USER_MARK in ledger else blocked_arbiter).append(item)
            else:
                present.append(item)

        # 报两类令牌：有人在排队的，和「持有者已经不在了却还握着」的。后者是仲裁车道手册里
        # a2a break 的典型场景，而它多半**没有**队列——排队要有人正阻塞在 acquire 上，
        # 而规则不许车道为一张令牌干等（§4）。只看队列就等于永远看不见卡死的令牌。
        no_renew = set(cfg_states(self.cfg))
        queues = []
        for name, t in sorted(self.tokens.items()):
            holder = t.get("holder")
            if not holder:
                continue
            idle = t.get("holderIdleSeconds")
            state = t.get("holderState")
            stuck = (idle is not None and idle > self.idle_limit) or (state in no_renew)
            if t.get("queue") or stuck:
                queues.append({"token": name, "queue": t.get("queue") or [], "holder": holder,
                               "holderIdleSeconds": idle, "holderState": state, "stuck": stuck})
        piled = [i for i in absent + stopped if i["pendingMessages"]]
        return {
            "at": _now_iso(),
            "project": self.cfg["project"],
            "brokerError": self.broker_error,
            "expected": expected,
            "rulesNote": self.rules_note,
            "configNote": self.cfg_note,
            "onlyInRules": sorted(in_rules - in_duties),
            "onlyInDuties": sorted(in_duties - in_rules),
            "absent": absent, "stopped": stopped,
            "blockedNeedsUser": blocked_user, "blockedNeedsArbiter": blocked_arbiter,
            "present": present, "tokenQueues": queues, "mailPiled": piled,
            "openMail": self.open_mail_to_arbiter(),
        }


def render(r: dict, cfg: pa_config.Config, idle_limit: int) -> tuple[str, int]:
    lane_dir = cfg.data["laneDir"]
    lines: list[str] = []
    add = lines.append

    add(f"点名 · {r['project']} · {r['at']}")
    head = f"应到 {len(r['expected'])}"
    if r["brokerError"]:
        add(f"{head}　实到不可知——broker 不可用：{r['brokerError']}")
        add(f"「谁在线」只有 broker 知道，没有文件等价物（协作规则 §5.1），所以下面只列"
            f"文件侧仍然判得出来的。broker 由 {cfg.arbiter} 的窗口起（`python3 {lane_dir}/bin/broker.py`，"
            f"全场只起一份）——连不上多半是它还没起，或者那个窗口已经关了。")
    else:
        add(f"{head}　实到 {len(r['expected']) - len(r['absent'])}　broker 在线")
    add("")

    need_user = r["absent"] + r["stopped"] + r["blockedNeedsUser"]
    if need_user:
        add(f"要用户动手（{len(need_user)}）")
        for i in r["absent"]:
            why = "台账也没建" if not i["hasLedger"] else "台账在，但 broker 从没收到过它的 announce"
            add(f"  没起来　{i['lane']}：在花名册里，broker 从没见过它——{why}")
            add(f"          → 开一个窗口，第一句只发「{i['lane']}」（会话标题也会设成它）")
        for i in r["stopped"]:
            state = i["state"] or "?"
            note = f"（{i['note']}）" if i["note"] else ""
            add(f"  停了　　{i['lane']}：最后一次心跳 {_minutes(i['idleSeconds'])}，状态「{state}」{note}")
            add(f"          待命循环每 90 秒 announce 一次，这么久没动 = 那个窗口的回合已经结束")
            add(f"          → 把 {lane_dir}/待命循环.md @ 给 {i['lane']} 的窗口，不用再说别的")
        for i in r["blockedNeedsUser"]:
            note = f"：{i['note']}" if i["note"] else ""
            add(f"  待裁决　{i['lane']}：台账里写着「{NEEDS_USER_MARK}」{note}")
            add(f"          → 读 {lane_dir}/车道/{i['lane']}.md 的「决策记录」，拍板后回它一条")
        add("")

    mine: list[str] = []
    mine_count = (len(r["blockedNeedsArbiter"]) + len(r["tokenQueues"]) + len(r["mailPiled"])
                  + (1 if r["openMail"] else 0) + len(r["onlyInDuties"]) + len(r["onlyInRules"])
                  + (1 if r.get("rulesNote") else 0) + (1 if r.get("configNote") else 0)
                  + sum(1 for i in r["present"] if i.get("staleSelf")))
    if r.get("configNote"):
        # 权限字段（仲裁车道、规则路径、车道号形状、归属参数）和归属表一样只认 HEAD。
        mine.append(f"  配置未提交　{r['configNote']}")
        mine.append(f"            → git commit -m \"parallel.json\" -- {lane_dir}/parallel.json")
    if r.get("rulesNote"):
        # 应到名单和门禁一样只认 HEAD。工作区改了表没提交，是「表不齐」最常见的真正原因。
        mine.append(f"  表未提交　{r['rulesNote']}")
        mine.append(f"            → git commit -m \"归属表\" -- {lane_dir}/{cfg.data['rulesFile']}")
    for i in r["blockedNeedsArbiter"]:
        note = f"：{i['note']}" if i["note"] else ""
        mine.append(f"  自报阻塞　{i['lane']} 状态「阻塞」{note}——台账没写「{NEEDS_USER_MARK}」，"
                    f"多半在等你")
    for q in r["tokenQueues"]:
        held = (f"「{q['token']}」在 {q['holder']} 手里，最后心跳 {_minutes(q['holderIdleSeconds'])}，"
                f"状态「{q['holderState'] or '?'}」")
        if q["queue"]:
            held = f"{'、'.join(q['queue'])} 在排队等它；" + held
        mine.append(f"  {'令牌卡住' if q['stuck'] else '等令牌　'}　{held}")
        if q["stuck"]:
            mine.append(f"            持有者要么已经不在，要么进了交付/待命——这些状态下心跳不续租，"
                        f"这张令牌只会一直挡着别人直到租约到期")
        mine.append(f"            → a2a tokens 看清楚；该拆就 a2a break {q['token']}"
                    f"（在起 broker 的窗口里跑；拆前后各发一条消息给原持有者）")
    for i in r["mailPiled"]:
        mine.append(f"  信箱堆积　{i['lane']} 有 {i['pendingMessages']} 封没取的信——它不在，发给它的都堆着")
    if r["openMail"]:
        mine.append(f"  未闭环　　{len(r['openMail'])} 封给 {cfg.arbiter} 的消息还没标「{CLOSED_MARK}」：")
        mine.extend(f"            {name}" for name in r["openMail"])
    for lane in r["onlyInDuties"]:
        mine.append(f"  表不齐　　{lane} 有职责书，§3 归属表里却没有它的行——它提交任何文件都会被闸拦")
    for lane in r["onlyInRules"]:
        mine.append(f"  表不齐　　{lane} 在归属表里，却没有 {lane_dir}/职责/{lane}.md——"
                    f"窗口起来了也不知道要做什么")
    stale_self = [i for i in r["present"] if i.get("staleSelf")]
    for i in stale_self:
        mine.append(f"  心跳发陈　你自己（{cfg.arbiter}）最后一次 announce 在 "
                    f"{_minutes(i['idleSeconds'])}——别的车道会把你判成睡着，"
                    f"阻塞会合前看你心跳的都会直接投信箱走人")
        mine.append(f"            → 每轮开头先 a2a announce 进行中 '<在做什么>'")
    if mine:
        add(f"{cfg.arbiter} 自己处理（{mine_count}）")
        lines.extend(mine)
        add("")

    if r["present"]:
        add(f"在岗（{len(r['present'])}）")
        for i in sorted(r["present"], key=lambda x: x["lane"]):
            note = f" · {i['note']}" if i["note"] else ""
            add(f"  {i['lane']:<10}{i['state'] or '?':<6}{_minutes(i['idleSeconds'])}{note}")
        add("")

    if r["brokerError"]:
        code = EXIT_NO_BROKER
    elif need_user:
        code = EXIT_NEEDS_USER
    else:
        code = EXIT_OK
        if not mine:
            add(f"全员在岗，没有异常（心跳阈值 {idle_limit} 秒）。")
    return "\n".join(lines).rstrip() + "\n", code


def once(cfg: pa_config.Config, args: argparse.Namespace, cfg_note: str = "") -> tuple[str, int]:
    result = Roster(cfg, args.idle, cfg_note).build()
    text, code = render(result, cfg, args.idle)
    if args.json:
        text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.write is not None:
        target = Path(args.write) if args.write else cfg.state_dir / "点名.md"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"<!-- guard.sh roster 每轮覆盖，不要手改 -->\n\n```\n{text}```\n",
                              encoding="utf-8")
            print(f"（已写入 {target}）", file=sys.stderr)
        except OSError as exc:
            print(f"点名：写不进 {target}——{exc}", file=sys.stderr)
    return text, code


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="guard.sh roster", description="点名：应到 vs 实到，没到的卡在哪",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--idle", type=int, default=DEFAULT_IDLE,
                    help=f"多久没心跳算「那个窗口停了」，秒（默认 {DEFAULT_IDLE}）")
    ap.add_argument("--write", nargs="?", const="", metavar="路径",
                    help="额外把这份点名写进文件（默认 <stateDir>/点名.md）。"
                         "常态用它：写文件不结束回合，仲裁车道一个字都不用对用户说")
    ap.add_argument("--watch", nargs="?", type=int, const=WATCH_DEFAULT, metavar="秒",
                    help=f"每隔几秒重刷一屏，Ctrl-C 退出（默认 {WATCH_DEFAULT}）。给人看的；"
                         f"agent 不要用，它会把回合卡在这里")
    ap.add_argument("-C", dest="chdir", metavar="仓库路径",
                    help="先切到这个目录再点名。人不在仓库里时用")
    ap.add_argument("--json", action="store_true", help="输出原始判定结果，给脚本用")
    args = ap.parse_args(argv)
    if args.idle <= 0:
        print("--idle 要是正整数秒", file=sys.stderr)
        return EXIT_USAGE
    if args.watch is not None and args.watch <= 0:
        print("--watch 要是正整数秒", file=sys.stderr)
        return EXIT_USAGE
    if args.chdir:
        try:
            os.chdir(args.chdir)
        except OSError as exc:
            print(f"点名：进不去 {args.chdir}——{exc}", file=sys.stderr)
            return EXIT_USAGE

    # 权限字段（仲裁车道、规则路径、车道号形状、归属参数）取 HEAD，和门禁同一份；运行参数取工作区。
    # 只把归属表改成读 HEAD 不够——rulesFile 指向哪、laneIdPattern 认谁，都由 parallel.json 决定。
    try:
        cfg, cfg_note = pa_config.load_authority()
    except (pa_config.AmbiguousConfigError, ValueError) as exc:
        print(f"点名：读不出 parallel.json——{exc}", file=sys.stderr)
        return EXIT_USAGE
    # 一个字段都没找到时不能套 DEFAULTS 往下走：那会点出「应到 0 · 实到不可知」，
    # 看起来像「这个项目没有车道」，其实是人站错了目录。人跑这个脚本的次数比 agent 多，
    # 而人最容易犯的就是这个错。
    if cfg.path is None:
        print(f"点名：{Path.cwd()} 下没找到 parallel.json——这里不是接入过 ParallelA2A 的仓库。\n"
              f"      cd 到仓库根再跑，或者加 -C <仓库路径>。", file=sys.stderr)
        return EXIT_USAGE

    if args.watch is None:
        text, code = once(cfg, args, cfg_note)
        print(text, end="")
        return code

    # 盯屏模式。每轮重新 load 配置：仲裁车道随时可能改 parallel.json（换端口、加令牌），
    # 盯着一份启动时的快照会让人看到一个早就不对的结论。
    try:
        while True:
            try:
                cfg, cfg_note = pa_config.load_authority()
            except (pa_config.AmbiguousConfigError, ValueError) as exc:
                text = f"点名：读不出 parallel.json——{exc}\n"
            else:
                text, _ = once(cfg, args, cfg_note)
            # 清屏 + 清回滚缓冲：留着上一屏的话，人会分不清哪几行是这次刷出来的。
            sys.stdout.write("\033[H\033[2J\033[3J")
            sys.stdout.write(text)
            sys.stdout.write(f"\n（每 {args.watch} 秒重刷，Ctrl-C 退出）\n")
            sys.stdout.flush()
            time.sleep(args.watch)
    except KeyboardInterrupt:
        print()
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
