#!/usr/bin/env python3
"""ParallelA2A 车道 broker：A2A v1.0 JSON-RPC 端点。

做三件 git 文件协议做不好的事：令牌原子仲裁、持久信箱、有界会合等待。
设计讨论仍走文档与车道台账——broker 只管「需要立刻知道答案」的短消息。

仅标准库。只监听回环地址，无鉴权，禁止暴露到外网。
令牌名单、端口、租约、状态目录全部来自 parallel.json（见 pa_config.py）。

  启动：python3 broker.py                 （在目标仓库任意目录下运行，自动找配置）
  自检：python3 broker.py --selftest

环境变量 PARALLEL_ADMIN_TOKEN（可选）：设了之后 `lane.token.break` 必须带同一个值，
只自报「我是仲裁车道」不再够。它不是安全边界——同一 Unix 用户下没有安全边界——
只是让「卡在等令牌的 agent 自己推理出 PARALLEL_LANE=G a2a break」这条路多一道门。
"""

from __future__ import annotations

import argparse
import fcntl
import hmac
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pa_config  # noqa: E402

PROTOCOL_VERSION = "1.0"
AGENT_VERSION = "1.0.0"
RPC_PATH = "/a2a/v1"
CARD_PATH = "/.well-known/agent-card.json"
NS = "lane"  # DataPart.type 的命名空间：lane.token.acquire / lane.mail.send / …

# A2A TaskState 子集（spec §4.1.3）
DONE = "TASK_STATE_COMPLETED"
REJECTED = "TASK_STATE_REJECTED"
FAILED = "TASK_STATE_FAILED"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Broker:
    """全部状态由一把 Condition 保护；等待者靠谓词重检唤醒，不做定向唤醒。"""

    def __init__(self, cfg: pa_config.Config, state_dir: Path | None = None,
                 admin_token: str | None = None) -> None:
        self.cfg = cfg
        b = cfg["broker"]
        self.tokens_known: tuple[str, ...] = cfg.tokens
        self.arbiter: str = cfg.arbiter
        self.lease_default: int = int(b["leaseSeconds"])
        self.max_wait: int = int(b["maxWaitSeconds"])
        self.awake_seconds: int = int(b["awakeSeconds"])
        self.ack_seconds: float = float(b["ackSeconds"])
        # 写成字符串 "已交付" 时 tuple() 会拆成单字「已/交/付」——那样几乎所有中文状态都停续。
        raw_states = b["noRenewStates"]
        if isinstance(raw_states, str):
            raw_states = [raw_states]
        if not isinstance(raw_states, (list, tuple)):
            raise ValueError("broker.noRenewStates 必须是字符串数组")
        self.no_renew_states: tuple[str, ...] = tuple(str(s).strip() for s in raw_states if str(s).strip())
        # 空串 = 未启用：break 退回「自报车道号等于仲裁车道」这一道检查。
        self.admin_token: str = admin_token if admin_token is not None else os.environ.get(pa_config.ENV_ADMIN, "")
        self.state_dir = state_dir or cfg.state_dir
        self.state_file = self.state_dir / "broker-state.json"
        self.journal_file = self.state_dir / "journal.jsonl"
        self.journal_max_bytes: int = int(b.get("journalMaxBytes") or 20 * 1024 * 1024)
        self.mail_max_per_lane: int = int(b.get("mailMaxPerLane") or 200)
        self.settle_seconds: float = max(0.0, float(b.get("settleSeconds") or 0))
        self.events_keep: int = max(1, int(b.get("eventsKeep") or 500))

        # 时长类判断（租约、认领、心跳 idle）用「稳定时钟」：monotonic 加一个启动时定下的偏移，
        # 数值像 epoch（能落盘、能跨重启比较），但进程活着期间 NTP 校时 / 休眠恢复的墙钟跳变
        # 不会让活着的持有者无声丢令牌，也不会让所有未 ack 的认领同时「过期」重投。
        # 重启后偏移重算——跨重启的跳变仍会影响，那是可接受的边界。展示字段仍用墙钟。
        self._mono_offset = time.time() - time.monotonic()

        # 同一状态目录只能有一个 broker：两份实例各有各的内存视图，会把同一张令牌发给两个车道，
        # 还会互相用旧视图覆盖对方刚落盘的状态（已 ack 的消息复活）。端口不同也拦不住这件事。
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock_fh = open(self.state_dir / "broker.lock", "a+")
        try:
            fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock_fh.seek(0)
            holder = self._lock_fh.read().strip() or "未知进程"
            raise RuntimeError(
                f"状态目录 {self.state_dir} 已被另一个 broker 占用（{holder}）。"
                f"每个状态目录只能起一份；若旧进程是被终端挪到后台没死透，先杀掉它。")
        self._lock_fh.seek(0)
        self._lock_fh.truncate()
        self._lock_fh.write(f"pid {os.getpid()} since {now_iso()}\n")
        self._lock_fh.flush()

        self.cv = threading.Condition()
        self.tokens: dict[str, dict] = {}
        self.waitq: dict[str, list[str]] = {t: [] for t in self.tokens_known}
        self.mailboxes: dict[str, list[dict]] = {}
        self.lanes: dict[str, dict] = {}
        # 房间事件流：令牌被谁拿走/放掉/到期/强拆、哪个车道换了状态。随 poll 一起回给每个车道，
        # 让它不必记得另外去查 tokens / lanes——agent 只会照着上一条命令的输出行动。
        self.events: list[dict] = []
        self.event_seq: int = 0
        # 每个车道的 poll 状态（事件游标、连续空轮数）。单独放，不进 self.lanes：
        # lanes 里「有没有这个车道」是点名判断「窗口起来没起来」的依据，只 poll 过的不算报到。
        self.pollstate: dict[str, dict] = {}
        self._load()

    def _now(self) -> float:
        """稳定时钟（见 __init__）。所有租约 / 认领 / 心跳的时刻与比较都用它。"""
        return time.monotonic() + self._mono_offset

    def close(self) -> None:
        """释放单实例锁。进程退出时内核会自动释放；这里给同进程内「模拟重启」的自检用。"""
        try:
            fcntl.flock(self._lock_fh, fcntl.LOCK_UN)
            self._lock_fh.close()
        except (OSError, ValueError):
            pass

    # ---------- 持久化 ----------

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"broker: 状态文件损坏，从空状态启动（{exc}）", file=sys.stderr)
            return
        # 手改过的状态文件可能把某一节写成 null 或数组；类型不对就当这一节是空的。
        tokens = saved.get("tokens")
        self.tokens = {k: v for k, v in tokens.items() if k in self.tokens_known and isinstance(v, dict)} \
            if isinstance(tokens, dict) else {}
        boxes = saved.get("mailboxes")
        self.mailboxes = {k: [m for m in v if isinstance(m, dict)]
                          for k, v in boxes.items() if isinstance(v, list)} if isinstance(boxes, dict) else {}
        lanes = saved.get("lanes")
        self.lanes = {k: v for k, v in lanes.items() if isinstance(v, dict)} if isinstance(lanes, dict) else {}
        events = saved.get("events")
        self.events = [e for e in events if isinstance(e, dict) and isinstance(e.get("seq"), int)] \
            if isinstance(events, list) else []
        ps = saved.get("pollState")
        self.pollstate = {k: v for k, v in ps.items() if isinstance(v, dict)} if isinstance(ps, dict) else {}
        try:
            self.event_seq = max(int(saved.get("eventSeq") or 0), max((e["seq"] for e in self.events), default=0))
        except (TypeError, ValueError):
            self.event_seq = max((e["seq"] for e in self.events), default=0)

    def _persist(self) -> None:
        """调用方必须持有 self.cv。等待队列是进程内状态，不落盘。"""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {"tokens": self.tokens, "mailboxes": self.mailboxes, "lanes": self.lanes,
                   "events": self.events, "eventSeq": self.event_seq, "pollState": self.pollstate}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def _journal(self, kind: str, detail: dict) -> None:
        """只追加的审计流水：sent / claimed / acked / token 事件全程留底。信箱本身是 claim → ack，
        流水是事后排查用的，不是找回消息的主路径。"""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"at": now_iso(), "kind": kind, **detail}, ensure_ascii=False)
        # 按大小轮转，保留最近三份。13 个车道每 90 秒一次带令牌的心跳 + 消息流，6 小时就是
        # 上万行；只追加不轮转的话它会一直长到有人注意到磁盘。
        try:
            if self.journal_file.is_file() and self.journal_file.stat().st_size >= self.journal_max_bytes:
                for i in (2, 1):
                    src = self.journal_file.with_suffix(f".{i}.jsonl")
                    if src.is_file():
                        os.replace(src, self.journal_file.with_suffix(f".{i + 1}.jsonl"))
                os.replace(self.journal_file, self.journal_file.with_suffix(".1.jsonl"))
        except OSError:
            pass
        with self.journal_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def _event(self, kind: str, by: str | None, text: str, **extra) -> None:
        """记一条给别的车道看的房间事件。调用方持有 self.cv 并负责 _persist。

        和 journal 的区别：journal 是事后排查的全量流水（含 claimed / acked / renewed 这种噪音），
        事件流只留「别人需要知道」的那几种，随下一次 poll 送到每个车道眼前。
        """
        self.event_seq += 1
        self.events.append({"seq": self.event_seq, "at": now_iso(), "kind": kind, "by": by, "text": text, **extra})
        if len(self.events) > self.events_keep:
            del self.events[: len(self.events) - self.events_keep]

    def _events_for(self, lane: str, rec: dict) -> list[dict]:
        """这个车道上次 poll 以来、别人做的事。自己做的事自己知道，不重复送。"""
        cursor = int(rec.get("eventCursor") or 0)
        return [e for e in self.events if e["seq"] > cursor and e.get("by") != lane]

    def _touch_progress(self, lane: str) -> None:
        """车道做了一件有产出的事（发信、拿到/放掉令牌、换状态）：空轮计数归零。调用方持有 self.cv。"""
        if lane:
            self.pollstate.setdefault(lane, {})["emptyPolls"] = 0

    def empty_polls(self, lane: str) -> int:
        return int((self.pollstate.get(lane) or {}).get("emptyPolls") or 0)

    # ---------- 令牌 ----------

    def _expire_stale(self) -> None:
        """租约到期即回收：持有者的窗口可能已经关掉，不能让令牌永久卡死。"""
        now = self._now()
        expired = False
        for name, held in list(self.tokens.items()):
            if held.get("expiresAt", 0) <= now:
                self._journal("token.expired", {"token": name, "holder": held.get("holder")})
                self._event("token.expired", None, f"「{name}」租约到期，从 {held.get('holder')} 手里回收", token=name)
                del self.tokens[name]
                expired = True
        if expired:
            self._persist()
            self.cv.notify_all()

    def _queue_lanes(self, token: str) -> list[str]:
        """等待队列对外只报车道名，按到达顺序去重。队列内部是每请求一张票。"""
        out: list[str] = []
        for ticket in self.waitq[token]:
            if ticket["lane"] not in out:
                out.append(ticket["lane"])
        return out

    def token_acquire(self, lane: str, token: str, wait_s: float, lease_s: int, reason: str) -> tuple[str, dict]:
        if token not in self.tokens_known:
            return FAILED, {"error": f"未知令牌 {token}", "known": list(self.tokens_known)}
        if not lane:
            return FAILED, {"error": "缺少车道号 lane"}
        deadline = time.monotonic() + min(wait_s, self.max_wait)
        # 队列元素是每请求一张票，不是车道名。按车道名排队时，同一车道的两个并发请求
        # 会共用一个队列位置：先返回的那个在 finally 里把它删掉，留下的那个既丢了位置，
        # 又会在令牌空出来时对空列表取 queue[0] 而拿到 IndexError。而「同一车道两个请求」
        # 一点都不罕见——待命循环让 agent 反复跑同一条命令，命令看起来卡住时它会重跑。
        ticket = {"requestId": str(uuid.uuid4()), "lane": lane, "deadline": deadline}
        with self.cv:
            queue = self.waitq[token]
            queue.append(ticket)
            try:
                while True:
                    self._expire_stale()
                    held = self.tokens.get(token)
                    if held and held["holder"] == lane:
                        # 重新 acquire 视为续租
                        self._renew(held, lease_s)
                        self._persist()
                        return DONE, {"token": token, "holder": lane, "note": "本车道已持有，已续租",
                                      "expiresAt": held["expiresIso"]}
                    # 仲裁点：空闲且排在队首才发放，保证 FIFO 公平且同刻只有一个赢家
                    if held is None and queue and queue[0] is ticket:
                        expires_epoch = self._now() + lease_s
                        self.tokens[token] = {
                            "holder": lane,
                            "reason": reason,
                            "since": now_iso(),
                            "leaseSeconds": lease_s,
                            "expiresAt": expires_epoch,
                            "expiresIso": _iso(expires_epoch),
                        }
                        queue.pop(0)
                        self._event("token.granted", lane, f"{lane} 拿到「{token}」" + (f"：{reason}" if reason else ""),
                                    token=token)
                        self._touch_progress(lane)
                        self._persist()
                        self._journal("token.granted", {"token": token, "lane": lane, "reason": reason})
                        self.cv.notify_all()
                        return DONE, {
                            "token": token,
                            "holder": lane,
                            "leaseSeconds": lease_s,
                            "expiresAt": _iso(expires_epoch),
                        }
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._drop_ticket(queue, ticket)
                        return REJECTED, {
                            "token": token,
                            "holder": held["holder"] if held else None,
                            "heldSince": held["since"] if held else None,
                            "queue": self._queue_lanes(token),
                            "advice": "未取得令牌。不要越界自己改，去做下一件不需要该令牌的事。",
                        }
                    # 也要在持有者租约到期那一刻醒来。只按自己的 deadline 睡的话，
                    # 令牌明明已经空出来了，排队的人还要一直睡到自己超时才发现。
                    wake = remaining
                    if held is not None:
                        wake = min(wake, max(held["expiresAt"] - self._now(), 0.01))
                    self.cv.wait(wake)
            finally:
                # 异常路径也要退票，否则队首被幽灵占住会拖死后面所有等待者
                self._drop_ticket(queue, ticket)

    def _renew(self, held: dict, lease_s: int | None = None) -> None:
        """把租约往后推一整段。不给 lease_s 就沿用持有者申请时选的那一段（旧状态文件没有
        这个字段时退回配置默认）。调用方持有 self.cv 并负责 _persist。"""
        span = lease_s if lease_s is not None else int(held.get("leaseSeconds") or 0)
        if span <= 0:
            span = self.lease_default
        held["leaseSeconds"] = span
        held["expiresAt"] = self._now() + span
        held["expiresIso"] = _iso(held["expiresAt"])

    def _drop_ticket(self, queue: list[dict], ticket: dict) -> None:
        """按身份退票（同一车道的两张票内容相近，不能按值删）。退掉队首要唤醒后面的人。"""
        for i, t in enumerate(queue):
            if t is ticket:
                del queue[i]
                self.cv.notify_all()
                return

    def token_release(self, lane: str, token: str) -> tuple[str, dict]:
        if token not in self.tokens_known:
            return FAILED, {"error": f"未知令牌 {token}", "known": list(self.tokens_known)}
        with self.cv:
            held = self.tokens.get(token)
            if held is None:
                return DONE, {"token": token, "note": "本就空闲"}
            if held["holder"] != lane:
                return REJECTED, {"token": token, "holder": held["holder"], "error": "只有持有者能释放"}
            del self.tokens[token]
            nxt = (self._queue_lanes(token) or [None])[0]
            self._event("token.released", lane, f"{lane} 放掉「{token}」" + (f"，队首是 {nxt}" if nxt else "，现在空闲"),
                        token=token)
            self._touch_progress(lane)
            self._persist()
            self._journal("token.released", {"token": token, "lane": lane})
            self.cv.notify_all()
            return DONE, {"token": token, "released": True,
                          "nextInQueue": (self._queue_lanes(token) or [None])[0]}

    def token_break(self, lane: str, token: str, admin_token: str) -> tuple[str, dict]:
        # 两道门：自报车道号得是仲裁车道；broker 启用了管理令牌时还得对上。
        # 后者只挡「agent 自己想到把 PARALLEL_LANE 改成 G」这条路，不是鉴权——
        # 同一 Unix 用户下 /proc 里什么都读得到，文档里明写了不要当安全边界用。
        if lane != self.arbiter:
            return REJECTED, {"error": f"只有仲裁车道 {self.arbiter} 能强拆令牌"}
        if self.admin_token and not hmac.compare_digest(admin_token or "", self.admin_token):
            return REJECTED, {
                "error": "强拆需要管理令牌",
                "advice": f"broker 启用了 {pa_config.ENV_ADMIN}。只有启动 broker 的那个窗口（仲裁车道）"
                          f"有它；在别的窗口里想到「我来 break 一下」几乎总是错的——去发消息给 {self.arbiter}。",
            }
        if token not in self.tokens_known:
            return FAILED, {"error": f"未知令牌 {token}", "known": list(self.tokens_known)}
        with self.cv:
            held = self.tokens.pop(token, None)
            self._event("token.broken", lane,
                        f"{lane} 强拆了「{token}」" + (f"（原持有者 {held['holder']}）" if held else "（本就空闲）"), token=token)
            self._persist()
            self._journal("token.broken", {"token": token, "by": lane, "was": held})
            self.cv.notify_all()
            return DONE, {"token": token, "brokenFrom": held["holder"] if held else None}

    def token_list(self) -> tuple[str, dict]:
        with self.cv:
            self._expire_stale()
            out = {}
            for name in self.tokens_known:
                held = self.tokens.get(name, {})
                holder = held.get("holder")
                rec = self.lanes.get(holder) if holder else None
                out[name] = {
                    "holder": holder,
                    "since": held.get("since"),
                    "reason": held.get("reason"),
                    "expiresAt": held.get("expiresIso"),
                    # 给仲裁车道判「要不要 break」用：持有者多久没心跳、最后报的状态是什么。
                    # 一个 idle 半小时、状态「已交付」还握着令牌的车道，就是该拆的那种。
                    "holderIdleSeconds": self._seconds_since_seen(holder) if holder else None,
                    "holderState": rec.get("state") if rec else None,
                    "queue": self._queue_lanes(name),
                }
            return DONE, {"tokens": out}

    # ---------- 信箱 ----------

    def mail_send(self, sender: str, to: str, subject: str, body: str, blocking_ref: str) -> tuple[str, dict]:
        if not to:
            return FAILED, {"error": "缺少收件车道 to"}
        message_id = str(uuid.uuid4())
        item = {
            "messageId": message_id,
            "from": sender,
            "to": to,
            "subject": subject,
            "body": body,
            "ref": blocking_ref,
            "at": now_iso(),
        }
        dropped: list[dict] = []
        with self.cv:
            box = self.mailboxes.setdefault(to, [])
            box.append(item)
            # 收件车道的窗口可能早就关了、永远不会再 poll：信箱只有 ack 能删，不设上限就无限长。
            # 超过上限丢最旧的，journal 留一行；正在被读（已认领未 ack）的也一样丢——它没人 ack。
            while len(box) > self.mail_max_per_lane:
                dropped.append(box.pop(0))
            self._touch_progress(sender)
            self._persist()
            # journal 不记 body：正文留在 state 里够用，journal 是流水不是归档。
            self._journal("mail.sent", {k: v for k, v in item.items() if k != "body"} | {"bodyChars": len(body or "")})
            for old in dropped:
                self._journal("mail.dropped", {"lane": to, "messageId": old["messageId"], "subject": old.get("subject"),
                                               "reason": f"信箱超过 {self.mail_max_per_lane} 条，丢最旧"})
            self.cv.notify_all()
            depth = len(box)
            awake = self._seconds_since_seen(to)
        out = {
            "messageId": message_id,
            "queueDepth": depth,
            "recipientLastSeenSeconds": awake,
            "advice": "已投递。立刻回到自己的活上，不要在这里等。",
        }
        if dropped:
            out["dropped"] = len(dropped)
            out["warning"] = f"收件车道 {to} 的信箱已满（{self.mail_max_per_lane}），丢了最旧的 {len(dropped)} 条——它多半早就不在了，别再往这儿发。"
        return DONE, out

    # 投递语义是 claim → ack，不是读后即删。
    # 曾经 poll 在返回 HTTP 响应之前就清空并落盘了信箱：curl 在那一刻断开（终端工具把命令
    # 挪到后台后杀掉、--max-time 到点），消息就只剩 journal 里一行，得人肉去翻。
    # 现在 poll 只是「认领」：打上 claimedAt 和一个新的 claimId，ackSeconds 内没有 ack 就视为
    # 对方没收到，下次 poll 原样重投并把 attempts 加一。同一条消息可能被收到两次，但不会消失。
    #
    # ack 必须带 claimId，不能只带 messageId：认领过期被重投之后，第一个认领者迟到的 ack
    # 会把第二个认领者正在读的那一份删掉——「消息不会消失」以另一种形状破掉。claimId 每次
    # 认领换新，旧的 ack 对不上就是空操作。

    def _claim_visible(self, item: dict, now: float) -> bool:
        claimed = item.get("claimedAt")
        return claimed is None or now - claimed >= self.ack_seconds

    def _next_claim_expiry(self, box: list[dict], now: float) -> float | None:
        """最早一个未 ack 的认领何时过期（秒）。等待者要在那一刻醒来，否则一个死掉的
        客户端认领的消息要等到下一个 poll 自己超时才会被重投。"""
        pending = [it["claimedAt"] + self.ack_seconds - now for it in box if it.get("claimedAt") is not None]
        return max(min(pending), 0.01) if pending else None

    def mail_poll(self, lane: str, wait_s: float, settle_s: float | None = None,
                  from_lanes: list[str] | None = None) -> tuple[str, dict]:
        """认领信箱里可见的消息。三个借自 agentchat 的形状：

        - 攒批：收到第一封后不立刻返回，再等 settle 秒没有新信才交出（只在 wait_s > 0 时）。
          几个车道的回合是错开的，A 的信到了立刻醒、B 的信 3 秒后才到，agent 就白烧一整轮。
        - 定向等待：fromLanes 给定时，等到这些车道都来过信才算满足；到 deadline 仍没到齐就照常
          返回手里有的，并在 missing 里说差谁。有界 + 自报缺谁，「等某封回信」就不再是死锁的形状。
        - 事件随行：不论有没有信，都带上这个车道上次 poll 以来别人做的事（令牌变更、状态变更）。
          事件本身不叫醒等待者——为了「有人放了令牌」烧一轮不值；它们搭消息或超时的车。
        """
        if not lane:
            return FAILED, {"error": "缺少车道号 lane"}
        wait_s = min(wait_s, self.max_wait)
        settle = (self.settle_seconds if settle_s is None else max(0.0, settle_s)) if wait_s > 0 else 0.0
        wanted = {s for s in (from_lanes or []) if s}
        started = time.monotonic()
        deadline = started + wait_s
        first_seen: float | None = None
        last_growth: float | None = None
        seen_count = 0
        with self.cv:
            rec = self.pollstate.setdefault(lane, {})
            while True:
                now = self._now()
                mono = time.monotonic()
                box = self.mailboxes.get(lane) or []
                visible = [it for it in box if self._claim_visible(it, now)]
                if len(visible) != seen_count:
                    seen_count, last_growth = len(visible), mono
                    first_seen = first_seen if first_seen is not None else mono
                senders = {it.get("from") for it in visible}
                satisfied = (wanted <= senders) if wanted else bool(visible)
                settled = settle <= 0 or (last_growth is not None and mono - last_growth >= settle)
                remaining = deadline - mono
                if (satisfied and settled) or remaining <= 0:
                    break
                wake = remaining
                if visible and settle > 0:
                    wake = min(wake, max(settle - (mono - last_growth), 0.01))
                expiry = self._next_claim_expiry(box, now)
                if expiry is not None:
                    wake = min(wake, expiry)
                self.cv.wait(wake)

            events = self._events_for(lane, rec)
            if self.events:
                rec["eventCursor"] = self.events[-1]["seq"]
            out: dict = {"messages": [], "count": 0, "redelivered": 0, "events": events}
            if visible:
                redelivered = 0
                for it in visible:
                    if it.get("claimedAt") is not None:
                        redelivered += 1
                    it["claimedAt"] = now
                    it["claimId"] = str(uuid.uuid4())
                    it["attempts"] = int(it.get("attempts") or 0) + 1
                rec["emptyPolls"] = 0
                self._journal("mail.claimed", {"lane": lane, "count": len(visible),
                                               "redelivered": redelivered,
                                               "messageIds": [it["messageId"] for it in visible]})
                out.update({
                    "messages": [self._public(it, with_claim=True) for it in visible],
                    "count": len(visible), "redelivered": redelivered,
                    "ackWithinSeconds": int(self.ack_seconds),
                    "advice": "读完后用每条的 claimId ack。a2a poll 默认打印后自动 ack；用了 --no-ack 就要自己 a2a ack。"
                              "不 ack 的消息会在 ackWithinSeconds 后重投。",
                })
                if first_seen is not None and settle > 0 and len(visible) > 1:
                    out["settledSeconds"] = int(mono - first_seen)
            elif wait_s > 0:
                # 只数真正等过的空轮：waitSeconds=0 的探一下不算。这是「连续两轮零产出不合法」
                # 那条纪律的机械版——数字放在这里，agent 和仲裁车道都看得见，不必各自在心里数。
                rec["emptyPolls"] = int(rec.get("emptyPolls") or 0) + 1
            out["emptyPolls"] = int(rec.get("emptyPolls") or 0)
            if wanted:
                missing = sorted(wanted - senders)
                out["waitedFor"] = sorted(wanted)
                out["missing"] = missing
                if missing:
                    out["advice"] = (f"还没收到 {'、'.join(missing)} 的信。不要为了等它们停工：先去做下一件不依赖它们的事，"
                                     "或再等一轮。" + (out.get("advice") or ""))
            self._persist()
            return DONE, out

    def mail_ack(self, lane: str, claim_ids: list[str]) -> tuple[str, dict]:
        """确认收到：按 claimId 从信箱删掉。幂等——重复 ack、ack 一个已不存在或已过期换代的
        claimId 都不是错，只是 acked=0。只有 poll 给过的 claimId 能 ack，所以 peek 到的删不掉。"""
        if not lane:
            return FAILED, {"error": "缺少车道号 lane"}
        wanted = {c.strip() for c in (claim_ids or []) if c and c.strip()}
        if not wanted:
            return FAILED, {"error": "缺少 claimIds（poll 返回的每条消息里都有）"}
        with self.cv:
            box = self.mailboxes.get(lane) or []
            keep = [it for it in box if it.get("claimId") not in wanted]
            acked = len(box) - len(keep)
            if acked:
                self.mailboxes[lane] = keep
                self._persist()
                self._journal("mail.acked", {"lane": lane, "count": acked,
                                             "messageIds": [it["messageId"] for it in box if it not in keep]})
            return DONE, {"acked": acked, "stale": len(wanted) - acked, "remaining": len(keep)}

    def mail_peek(self, lane: str) -> tuple[str, dict]:
        """只看不取：给「先看一眼再决定要不要消费」的场景，避免 poll 接管道时无声丢正文。
        已认领未 ack 的也列出来（带 claimed 字段），这样能看见「有一条正被谁读着」。
        不给 claimId——peek 完不能直接 ack，否则 peek 就成了消费。"""
        with self.cv:
            now = self._now()
            box = [dict(self._public(it), claimed=not self._claim_visible(it, now))
                   for it in (self.mailboxes.get(lane) or [])]
            return DONE, {"messages": box, "count": len(box)}

    @staticmethod
    def _public(item: dict, with_claim: bool = False) -> dict:
        """对外的消息形状：去掉内部的认领时刻；claimId 只随 poll 给出；attempts 留着——
        收信方看到 2 就知道这是重投。"""
        hidden = {"claimedAt"} if with_claim else {"claimedAt", "claimId"}
        out = {k: v for k, v in item.items() if k not in hidden}
        out["attempts"] = int(item.get("attempts") or 0)
        return out

    # ---------- 车道注册 ----------

    def _seconds_since_seen(self, lane: str) -> int | None:
        rec = self.lanes.get(lane)
        if not rec:
            return None
        return int(self._now() - rec.get("lastSeenEpoch", 0))

    def lane_announce(self, lane: str, state: str, note: str, held_tokens: list[str]) -> tuple[str, dict]:
        if not lane:
            return FAILED, {"error": "缺少车道号 lane"}
        with self.cv:
            prev = self.lanes.get(lane) or {}
            if prev.get("state") != state:
                # 只记状态变化，不记每 90 秒一次的心跳：事件流是给别人看的，心跳是噪音
                self._event("lane.state", lane, f"{lane} 状态 {prev.get('state') or '（新）'} → {state}"
                            + (f"：{note}" if note else ""), lane_id=lane, state=state)
            if prev.get("state") != state or (note and prev.get("note") != note):
                self._touch_progress(lane)
            self.lanes[lane] = {
                "state": state,
                "note": note,
                "lastSeen": now_iso(),
                "lastSeenEpoch": self._now(),
            }
            # 心跳顺带续租，但只续客户端点名的、且确实由本车道持有的。
            # 「顺带续租所有持有的令牌」不行：交付后忘了 release、又进了待命循环，
            # 那张令牌会被每 90 秒一次的心跳永久续下去——租约本来就是为这种窗口设的。
            # 所以两道闸：客户端要点名（表明它知道自己还握着），state 不能是交付/待命类。
            # state 与 noRenewStates 是整串精确比较，不是子串：子串会把「进行中，已交付第一批」
            # 判成停续（重构中途丢令牌），也拦不住「完成」这种同义词。状态就该是一个词，
            # 句子写进 note——规则和 a2a help 都这么说。
            renewed: list[str] = []
            not_renewed: dict[str, str] = {}
            stop = (state or "").strip() if (state or "").strip() in self.no_renew_states else None
            self._expire_stale()
            for name in held_tokens or []:
                held = self.tokens.get(name)
                if name not in self.tokens_known:
                    not_renewed[name] = "未知令牌"
                elif held is None:
                    not_renewed[name] = "已空闲（租约到期或已释放）——要用得重新 acquire"
                elif held["holder"] != lane:
                    not_renewed[name] = f"持有者是 {held['holder']}"
                elif stop:
                    not_renewed[name] = f"状态为「{stop}」，不续租；仍握着就 release 掉"
                else:
                    self._renew(held)
                    renewed.append(name)
            if renewed:
                self._journal("token.renewed", {"lane": lane, "tokens": renewed, "via": "announce"})
            self._persist()
            pending = len(self.mailboxes.get(lane) or [])   # 含已认领未 ack 的：它们还没被确认收到
            out = {"lane": lane, "state": state, "pendingMessages": pending}
            if held_tokens:
                out["renewed"] = renewed
                out["notRenewed"] = not_renewed
            # 没点名却还握着令牌：提醒一句。这是「忘了自己有令牌」最早能被发现的地方。
            silent = [n for n, h in self.tokens.items() if h["holder"] == lane and n not in (held_tokens or [])]
            if silent:
                out["holdingUnannounced"] = silent
                # 交付 / 待命状态下不存在「还在用」：这时唯一正确的动作是 release。
                # 曾经这里对所有状态都说「还在用就带上」，待命循环里的 agent 会照做，令牌一直挡着别人。
                if stop:
                    out["advice"] = (f"你状态是「{stop}」却还握着这些令牌。待命 / 交付后不该持有令牌，"
                                     f"立刻 a2a release；不要在 announce 里点名它们。")
                else:
                    out["advice"] = ("你还握着这些令牌但没在 announce 里点名，它们不会被续租。"
                                     "还在用就带上（a2a announce <状态> <备注> <令牌>…），用完了就 release。")
            return DONE, out

    def lane_list(self) -> tuple[str, dict]:
        with self.cv:
            out = {}
            for lane, rec in self.lanes.items():
                idle = int(self._now() - rec.get("lastSeenEpoch", 0))
                out[lane] = {
                    "state": rec.get("state"),
                    "note": rec.get("note"),
                    "idleSeconds": idle,
                    # 会合前先看这个：对方睡着了就别做阻塞等待，直接投信箱走人
                    "likelyAwake": idle < self.awake_seconds,
                    "pendingMessages": len(self.mailboxes.get(lane) or []),
                    # 连续多少轮 poll 空手而归、期间也没发信/换状态/动令牌。给仲裁车道看「谁在原地转」。
                    "emptyPolls": self.empty_polls(lane),
                }
            return DONE, {"lanes": out}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _as_list(value) -> list[str]:
    """列表字段既收 JSON 数组也收逗号分隔的字串（手写 curl 时省事）。"""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    # 数组也 strip：`a2a ack id1, id2` 逗号后带空格时，" id2" 对不上任何 id。
    return [str(v).strip() for v in value if str(v).strip()]


# ---------- A2A 报文封装 ----------

def make_task(state: str, mtype: str, payload: dict, context_id: str | None) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "contextId": context_id or str(uuid.uuid4()),
        "status": {"state": state, "timestamp": now_iso()},
        "artifacts": [
            {
                "artifactId": str(uuid.uuid4()),
                "name": f"{mtype}.response",
                "parts": [{"data": payload, "mediaType": "application/json"}],
            }
        ],
        "history": [],
        "metadata": {"parallel.messageType": mtype},
    }


SKILLS = [
    (f"{NS}.token.acquire", "申请令牌", "原子申请令牌，FIFO 排队，可有界等待。", ["lock", "arbitration"]),
    (f"{NS}.token.release", "释放令牌", "释放本车道持有的令牌，唤醒队首。", ["lock"]),
    (f"{NS}.token.list", "令牌台账", "查看各令牌的持有者与等待队列。", ["lock", "status"]),
    (f"{NS}.token.break", "强拆令牌", "仅仲裁车道可用，回收卡死的令牌；broker 启用管理令牌时须带 adminToken。", ["lock", "admin"]),
    (f"{NS}.mail.send", "投递消息", "向指定车道信箱投递短消息，投完即走。", ["messaging"]),
    (f"{NS}.mail.poll", "收取消息", "认领本车道信箱里的消息，可长轮询（收到后再安静 settleSeconds 攒成一批；"
                                   "fromLanes 指定等谁）；随带上次以来的房间事件；ackSeconds 内不 ack 会重投。", ["messaging"]),
    (f"{NS}.mail.ack", "确认消息", "确认已收到，按 poll 给的 claimIds 从信箱删除；过期换代的 claimId 是空操作。幂等。", ["messaging"]),
    (f"{NS}.mail.peek", "预览消息", "只看不取，信箱内容原样保留。", ["messaging"]),
    (f"{NS}.lane.announce", "登记状态", "上报本车道状态并刷新存活时间；可点名 heldTokens 顺带续租。", ["status"]),
    (f"{NS}.lane.list", "车道概览", "查看各车道状态与是否醒着，决定能否做阻塞会合。", ["status"]),
]


def agent_card(base_url: str, project: str, tokens: tuple[str, ...]) -> dict:
    return {
        "name": f"{project} Lane Broker",
        "description": (f"{project} 并行开发车道的令牌仲裁与信箱。承载需要立刻知道答案的短消息；"
                        f"设计结论仍走 git 文档。令牌：{'、'.join(tokens)}"),
        "version": AGENT_VERSION,
        "supportedInterfaces": [
            {"url": f"{base_url}{RPC_PATH}", "protocolBinding": "JSONRPC", "protocolVersion": PROTOCOL_VERSION}
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": [{"id": sid, "name": name, "description": desc, "tags": tags}
                   for sid, name, desc, tags in SKILLS],
    }


class Handler(BaseHTTPRequestHandler):
    broker: Broker = None  # type: ignore[assignment]
    server_version = "ParallelA2ALaneBroker/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stderr.write(f"[{now_iso()}] {fmt % args}\n")

    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        b = self.broker
        if self.path == CARD_PATH:
            host = self.headers.get("Host", f"127.0.0.1:{self.server.server_address[1]}")
            self._send_json(200, agent_card(f"http://{host}", b.cfg["project"], b.tokens_known))
            return
        if self.path == "/status":
            _, tokens = b.token_list()
            _, lanes = b.lane_list()
            self._send_json(200, {"project": b.cfg["project"], **tokens, **lanes})
            return
        self._send_json(404, {"error": "not found", "try": [CARD_PATH, RPC_PATH, "/status"]})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != RPC_PATH:
            self._send_json(404, {"error": f"JSON-RPC 端点在 {RPC_PATH}"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._send_json(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return

        rpc_id = req.get("id")
        if req.get("method") != "SendMessage":
            self._send_json(200, {
                "jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32601, "message": "Method not found；本 broker 只实现 SendMessage"},
            })
            return

        params = req.get("params") or {}
        message = params.get("message") or {}
        parts = message.get("parts") or []
        data = next((p["data"] for p in parts if isinstance(p.get("data"), dict)), None)
        if data is None:
            self._send_json(200, {
                "jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32602, "message": "params.message.parts 需含一个 DataPart"},
            })
            return

        config = params.get("configuration") or {}
        # 规范 §3.2.2：returnImmediately 未给时默认阻塞。data.waitSeconds 显式覆盖。
        # 非法值（"90秒"、None）在这里就要变成 FAILED，不能抛到 do_POST 外面把连接拆掉——
        # 拆掉连接客户端看到的是「broker 不可用」退出码 3，文档接着叫它降级走文件、不要重试。
        wait_s = 0.0
        wait_error: str | None = None
        try:
            if "waitSeconds" in data:
                wait_s = float(data["waitSeconds"])
                if wait_s < 0 or wait_s != wait_s:
                    raise ValueError("负数或 NaN")
            elif not config.get("returnImmediately"):
                wait_s = float(self.broker.cfg["broker"]["defaultBlockingWait"])
        except (TypeError, ValueError) as exc:
            wait_error = f"waitSeconds 必须是非负数字，收到 {data.get('waitSeconds')!r}（{exc}）。写「90」不要写「90秒」。"

        # 项目校验排在分发之前：撞了端口的另一个项目发来的 announce / send / acquire 一个都不能落进状态。
        # 客户端不带 project 时放行（兼容手写 curl），带了就必须一致。
        mine = self.broker.cfg["project"]
        theirs = data.get("project")
        if wait_error:
            state, payload = FAILED, {"error": wait_error}
        elif theirs is not None and theirs != mine:
            state, payload = FAILED, {
                "error": f"项目不匹配：这是「{mine}」的 broker，你的配置是「{theirs}」。",
                "advice": "两个项目撞了端口。改你项目 parallel.json 的 broker.port（每个项目一个端口），"
                          "重启你自己的 broker；不要用这一个。",
                "brokerProject": mine,
            }
        else:
            try:
                state, payload = self._dispatch(data, wait_s)
            except Exception as exc:  # 单个请求崩掉不能带走 broker
                state, payload = FAILED, {"error": f"{type(exc).__name__}: {exc}"}

        task = make_task(state, data.get("type", "?"), payload, message.get("contextId"))
        self._send_json(200, {"jsonrpc": "2.0", "id": rpc_id, "result": {"task": task}})

    def _dispatch(self, data: dict, wait_s: float) -> tuple[str, dict]:
        b = self.broker
        mtype = data.get("type", "")
        lane = data.get("lane", "")

        if mtype == f"{NS}.token.acquire":
            return b.token_acquire(
                lane, data.get("token", ""), wait_s,
                int(data.get("leaseSeconds", b.lease_default)), data.get("reason", ""),
            )
        if mtype == f"{NS}.token.release":
            return b.token_release(lane, data.get("token", ""))
        if mtype == f"{NS}.token.break":
            return b.token_break(lane, data.get("token", ""), str(data.get("adminToken") or ""))
        if mtype == f"{NS}.token.list":
            return b.token_list()
        if mtype == f"{NS}.mail.send":
            return b.mail_send(data.get("from", lane), data.get("to", ""),
                               data.get("subject", ""), data.get("body", ""), data.get("ref", ""))
        if mtype == f"{NS}.mail.poll":
            settle = data.get("settleSeconds")
            try:
                settle_f = None if settle is None or settle == "" else float(settle)
            except (TypeError, ValueError):
                return FAILED, {"error": f"settleSeconds 必须是数字，收到 {settle!r}"}
            return b.mail_poll(lane, wait_s, settle_f, _as_list(data.get("fromLanes")))
        if mtype == f"{NS}.mail.ack":
            return b.mail_ack(lane, _as_list(data.get("claimIds")))
        if mtype == f"{NS}.mail.peek":
            return b.mail_peek(lane)
        if mtype == f"{NS}.lane.announce":
            return b.lane_announce(lane, data.get("state", ""), data.get("note", ""),
                                   _as_list(data.get("heldTokens")))
        if mtype == f"{NS}.lane.list":
            return b.lane_list()
        return FAILED, {"error": f"未知消息类型 {mtype}", "known": [s[0] for s in SKILLS]}


def serve(cfg: pa_config.Config, host: str, port: int) -> None:
    try:
        Handler.broker = Broker(cfg)
    except RuntimeError as exc:
        print(f"broker: {exc}", file=sys.stderr)
        sys.exit(1)
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        # 最常见的原因是同一台机器上另一个项目的 broker 已经占了这个端口。
        # 不要接着用它——a2a 会把请求发给别人的 broker，被拒成「未知消息类型」，看起来像协议坏了。
        print(f"broker: 无法监听 {host}:{port}（{exc.strerror or exc}）。", file=sys.stderr)
        print("  若是端口被占：看看是不是别的项目的 broker（curl -s http://127.0.0.1:%d/status | head -c 200），"
              "然后改本项目 parallel.json 的 broker.port，或用 --port 另起一个。每个项目一个端口。" % port,
              file=sys.stderr)
        sys.exit(1)
    httpd.daemon_threads = True
    print(f"broker[{cfg['project']}]: http://{host}:{port}{RPC_PATH}  card={CARD_PATH}")
    print(f"  tokens={list(cfg.tokens)}  arbiter={cfg.arbiter}  state={Handler.broker.state_dir}")
    print(f"  config={cfg.path or '（未找到配置，使用默认值）'}")
    if Handler.broker.admin_token:
        print(f"  break 需要 {pa_config.ENV_ADMIN}（已启用）")
    else:
        print(f"  未设 {pa_config.ENV_ADMIN}：break 只靠自报车道号。启动前 export 一个随机值可加一道门。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbroker: 已停止")


def transcript(cfg: pa_config.Config, since: str = "", state_dir: Path | None = None) -> str:
    """把 journal 渲染成一份人能读的 Markdown 纪要：这一波谁拿过什么令牌、谁给谁发过什么、谁换了状态。

    此前要看「这一波发生了什么」得翻各车道台账 + 消息目录 + journal.jsonl 三处；agentchat 的
    transcript 一条命令出纪要，这里照搬。不读 broker 内存，只读文件——broker 没起来也能出。
    """
    sd = state_dir or cfg.state_dir
    files = [sd / "journal.3.jsonl", sd / "journal.2.jsonl", sd / "journal.1.jsonl", sd / "journal.jsonl"]
    rows: list[dict] = []
    for f in files:
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("at", "") >= since:
                rows.append(r)
    lines = [f"# 纪要：{cfg['project']}", ""]
    if not rows:
        lines.append(f"（{sd} 下没有流水" + (f"，或 {since} 之后没有事件" if since else "") + "）")
        return "\n".join(lines)
    lines += [f"- 时间：{rows[0]['at'][:19]} → {rows[-1]['at'][:19]}", f"- 事件：{len(rows)} 条（不含认领 / 确认 / 续租等噪音）", ""]
    tok = [r for r in rows if r["kind"].startswith("token.") and r["kind"] != "token.renewed"]
    if tok:
        lines += ["## 令牌", "", "| 时间 | 令牌 | 事件 | 车道 | 说明 |", "| --- | --- | --- | --- | --- |"]
        names = {"token.granted": "拿到", "token.released": "放掉", "token.expired": "到期回收", "token.broken": "强拆"}
        for r in tok:
            who = r.get("lane") or r.get("by") or r.get("holder") or ""
            note = r.get("reason") or (f"原持有者 {r['was']['holder']}" if isinstance(r.get("was"), dict) else "") or ""
            lines.append(f"| {r['at'][11:19]} | {r.get('token', '')} | {names.get(r['kind'], r['kind'])} | {who} | {note} |")
        lines.append("")
    mail = [r for r in rows if r["kind"] in ("mail.sent", "mail.dropped")]
    if mail:
        lines += ["## 消息", "", "| 时间 | 从 | 到 | 主题 | 备注 |", "| --- | --- | --- | --- | --- |"]
        for r in mail:
            if r["kind"] == "mail.dropped":
                lines.append(f"| {r['at'][11:19]} |  | {r.get('lane', '')} | {r.get('subject', '')} | 丢弃：{r.get('reason', '')} |")
            else:
                ref = f"ref {r['ref']}" if r.get("ref") else ""
                lines.append(f"| {r['at'][11:19]} | {r.get('from', '')} | {r.get('to', '')} | {r.get('subject', '')} | {ref} |")
        lines.append("")
    lines += ["## 全部流水（按时间）", ""]
    skip = {"mail.claimed", "mail.acked", "token.renewed"}
    for r in rows:
        if r["kind"] in skip:
            continue
        detail = {k: v for k, v in r.items() if k not in ("at", "kind")}
        lines.append(f"- {r['at'][:19]} `{r['kind']}` {json.dumps(detail, ensure_ascii=False)}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="parallel.json 路径（默认自动查找）")
    ap.add_argument("--host", help="覆盖配置里的 host（只应绑回环地址）")
    ap.add_argument("--port", type=int, help="覆盖配置里的 port")
    ap.add_argument("--selftest", action="store_true", help="起临时实例跑并发竞态与长轮询自检")
    ap.add_argument("--transcript", action="store_true", help="把 journal 渲染成 Markdown 纪要到 stdout（不需要 broker 在线）")
    ap.add_argument("--since", default="", help="配合 --transcript：只看这个 ISO 时间之后的（如 2026-09-02T14:00）")
    args = ap.parse_args()
    cfg = pa_config.load(path=Path(args.config) if args.config else None)
    if args.selftest:
        return selftest(cfg)
    if args.transcript:
        print(transcript(cfg, args.since))
        return 0
    serve(cfg, args.host or cfg["broker"]["host"], args.port or int(cfg["broker"]["port"]))
    return 0


def selftest(cfg: pa_config.Config) -> int:
    """验证：同刻争抢只有一个赢家；长轮询能被投递唤醒；peek 不消费；非持有者不能释放。"""
    import tempfile
    import urllib.request

    tmpdir = Path(tempfile.mkdtemp(prefix="parallel-broker-selftest-"))
    # admin_token 显式给空：自检不依赖运行者 shell 里有没有 export PARALLEL_ADMIN_TOKEN。
    Handler.broker = Broker(cfg, state_dir=tmpdir, admin_token="")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    token = cfg.tokens[0]
    arbiter = cfg.arbiter

    def call(data: dict, immediate: bool = True) -> dict:
        body = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {
                "message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER",
                            "parts": [{"data": data, "mediaType": "application/json"}]},
                "configuration": {"returnImmediately": immediate},
            },
        }).encode()
        rq = urllib.request.Request(f"{base}{RPC_PATH}", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(rq, timeout=cfg["broker"]["maxWaitSeconds"]) as resp:
            task = json.load(resp)["result"]["task"]
        return {"state": task["status"]["state"], "data": task["artifacts"][0]["parts"][0]["data"]}

    failures = []

    def isolate() -> None:
        """给下一组用例换一个全新 broker（空令牌、空信箱、空队列、独立状态目录）。

        这套自检是顺序脚本，所有用例共用一个实例。一个用例忘了 release，后面所有排队
        的用例就都在排它的队——FIFO 那例就是这么给出「一个赢家都没有」的假失败的。
        用例之间不隔离时，读到的是上一个用例的残留，而不是被测行为。
        """
        if Handler.broker is not None:
            Handler.broker.close()
        Handler.broker = Broker(cfg, state_dir=Path(tempfile.mkdtemp(prefix="parallel-broker-case-")),
                                admin_token="")

    with urllib.request.urlopen(f"{base}{CARD_PATH}", timeout=5) as resp:
        card = json.load(resp)
    required = {"name", "description", "version", "supportedInterfaces",
                "capabilities", "defaultInputModes", "defaultOutputModes", "skills"}
    missing = required - card.keys()
    print(f"[1] agent card 必填字段 … {'OK' if not missing else f'缺 {missing}'}")
    if missing:
        failures.append("agent card")

    isolate()   # [2]–[4] 是一条链：抢令牌 → 非持有者释放被拒 → 仲裁强拆
    results: list[dict] = []
    lock = threading.Lock()

    def racer(name: str) -> None:
        r = call({"type": f"{NS}.token.acquire", "lane": name, "token": token, "waitSeconds": 0})
        with lock:
            results.append({"lane": name, **r})

    threads = [threading.Thread(target=racer, args=(f"L-{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [r for r in results if r["state"] == DONE]
    ok_race = len(winners) == 1 and len(results) == 8
    print(f"[2] 8 路并发抢「{token}」，赢家数 = {len(winners)} … {'OK' if ok_race else 'FAIL'}")
    if not ok_race:
        failures.append("race")
    holder = winners[0]["lane"] if winners else None

    other = "L-0" if holder != "L-0" else "L-1"
    r = call({"type": f"{NS}.token.release", "lane": other, "token": token})
    ok_guard = r["state"] == REJECTED
    print(f"[3] 非持有者释放被拒 … {'OK' if ok_guard else 'FAIL'}")
    if not ok_guard:
        failures.append("release-guard")

    r = call({"type": f"{NS}.token.break", "lane": "L-5", "token": token})
    ok_break_guard = r["state"] == REJECTED
    r = call({"type": f"{NS}.token.break", "lane": arbiter, "token": token})
    ok_break = r["state"] == DONE and r["data"].get("brokenFrom") == holder
    print(f"[4] 只有仲裁车道 {arbiter} 能强拆 … {'OK' if ok_break_guard and ok_break else 'FAIL'}")
    if not (ok_break_guard and ok_break):
        failures.append("break")

    isolate()   # [5] 长轮询
    got: list[dict] = []

    def poller() -> None:
        got.append(call({"type": f"{NS}.mail.poll", "lane": "L-P", "waitSeconds": 20, "settleSeconds": 0}))

    th = threading.Thread(target=poller)
    started = time.monotonic()
    th.start()
    time.sleep(1.0)
    call({"type": f"{NS}.mail.send", "from": arbiter, "to": "L-P",
          "subject": "令牌已批准", "body": "去改吧"})
    th.join(timeout=25)
    elapsed = time.monotonic() - started
    ok_poll = bool(got) and got[0]["data"]["count"] == 1 and elapsed < 10
    print(f"[5] 长轮询被投递唤醒（{elapsed:.2f}s，应 ≈1s 而非 20s）… {'OK' if ok_poll else 'FAIL'}")
    if not ok_poll:
        failures.append("long-poll")

    isolate()   # [6] peek / poll 认领 / ack
    call({"type": f"{NS}.mail.send", "from": arbiter, "to": "L-Q", "subject": "s", "body": "b"})
    p1 = call({"type": f"{NS}.mail.peek", "lane": "L-Q"})
    p2 = call({"type": f"{NS}.mail.peek", "lane": "L-Q"})
    p3 = call({"type": f"{NS}.mail.poll", "lane": "L-Q", "waitSeconds": 0})
    p4 = call({"type": f"{NS}.mail.poll", "lane": "L-Q", "waitSeconds": 0})   # 已认领、未过期：不可见
    p5 = call({"type": f"{NS}.mail.peek", "lane": "L-Q"})                       # peek 仍看得见，带 claimed，无 claimId
    cid = p3["data"]["messages"][0].get("claimId", "") if p3["data"]["count"] else ""
    a1 = call({"type": f"{NS}.mail.ack", "lane": "L-Q", "claimIds": [" " + cid]})   # 数组元素也要 strip
    a2 = call({"type": f"{NS}.mail.ack", "lane": "L-Q", "claimIds": [cid]})         # 幂等
    p6 = call({"type": f"{NS}.mail.peek", "lane": "L-Q"})
    ok_peek = (p1["data"]["count"] == 1 and p2["data"]["count"] == 1
               and "claimId" not in p1["data"]["messages"][0]
               and p3["data"]["count"] == 1 and bool(cid) and p4["data"]["count"] == 0
               and p5["data"]["count"] == 1 and p5["data"]["messages"][0].get("claimed") is True
               and "claimId" not in p5["data"]["messages"][0]
               and a1["data"]["acked"] == 1 and a2["data"]["acked"] == 0 and a2["state"] == DONE
               and p6["data"]["count"] == 0)
    print(f"[6] peek 不消费也不给 claimId、poll 认领后不可见、按 claimId ack 删除且幂等 … {'OK' if ok_peek else 'FAIL'}")
    if not ok_peek:
        failures.append("peek-claim-ack")

    isolate()   # [7] 未知令牌
    r = call({"type": f"{NS}.token.acquire", "lane": "X", "token": "不存在的令牌", "waitSeconds": 0})
    ok_unknown = r["state"] == FAILED
    print(f"[7] 未知令牌被拒 … {'OK' if ok_unknown else 'FAIL'}")
    if not ok_unknown:
        failures.append("unknown-token")

    isolate()   # [8] 项目隔离
    # 另一个项目撞了端口：它的 announce 必须被拒，且不能在 lanes 里留下痕迹
    r = call({"type": f"{NS}.lane.announce", "lane": "Z-OTHER", "project": "别的项目", "state": "进行中"})
    _, lanes = Handler.broker.lane_list()
    ok_project = (r["state"] == FAILED and "项目不匹配" in r["data"].get("error", "")
                  and "Z-OTHER" not in lanes["lanes"])
    r2 = call({"type": f"{NS}.lane.announce", "lane": "Z-SAME", "project": cfg["project"], "state": "进行中"})
    ok_project = ok_project and r2["state"] == DONE
    print(f"[8] 别的项目的请求被拒且不落状态、本项目放行 … {'OK' if ok_project else 'FAIL'}")
    if not ok_project:
        failures.append("project-mismatch")

    # 租约到期必须当场唤醒排队者：只按自己的 deadline 睡的话，令牌早就空出来了，
    # 排队的人还要一直睡到自己超时才发现。
    isolate()   # [9] 租约唤醒
    token2 = cfg.tokens[-1]
    call({"type": f"{NS}.token.acquire", "lane": "L-LEASE", "token": token2,
          "waitSeconds": 0, "leaseSeconds": 1})
    started = time.monotonic()
    r = call({"type": f"{NS}.token.acquire", "lane": "L-NEXT", "token": token2,
              "waitSeconds": 3, "leaseSeconds": 60}, immediate=False)
    waited = time.monotonic() - started
    ok_lease = r["state"] == DONE and waited < 2.0
    print(f"[9] 租约到期当场唤醒排队者（{waited:.2f}s，应 ≈1s 而非 3s）… {'OK' if ok_lease else 'FAIL'}")
    if not ok_lease:
        failures.append("lease-wakeup")

    isolate()   # [10] 同车道并发
    # 同一车道两个并发 acquire：按车道名排队时它们共用一个队列位置，先返回的那个会把
    # 位置删掉，留下的那个在令牌空出来时对空列表取 queue[0] → IndexError。
    call({"type": f"{NS}.token.acquire", "lane": "L-HOLD", "token": token2,
          "waitSeconds": 0, "leaseSeconds": 600})
    dup: list[dict] = []

    def dup_racer(wait_s: int) -> None:
        r = call({"type": f"{NS}.token.acquire", "lane": "L-DUP", "token": token2,
                  "waitSeconds": wait_s, "leaseSeconds": 60}, immediate=False)
        with lock:
            dup.append({"wait": wait_s, **r})

    short = threading.Thread(target=dup_racer, args=(2,))
    long = threading.Thread(target=dup_racer, args=(8,))
    short.start()
    time.sleep(0.2)
    long.start()
    short.join(timeout=10)
    time.sleep(1.0)   # 让短的那个先超时退票
    call({"type": f"{NS}.token.release", "lane": "L-HOLD", "token": token2})
    long.join(timeout=10)
    survivor = next((d for d in dup if d["wait"] == 8), None)
    ok_dup = survivor is not None and survivor["state"] == DONE
    detail = "没有返回" if survivor is None else f"{survivor['state']} {survivor['data'].get('error', '')}"
    print(f"[10] 同车道两个并发 acquire，长的那个仍能拿到令牌（{detail}）… {'OK' if ok_dup else 'FAIL'}")
    if not ok_dup:
        failures.append("same-lane-queue")

    isolate()   # [11] 跨车道 FIFO
    # 票据化不能把 FIFO 弄丢：不同车道仍按到达顺序拿到。
    call({"type": f"{NS}.token.acquire", "lane": "F-HOLD", "token": token2,
          "waitSeconds": 0, "leaseSeconds": 600})
    order: list[str] = []

    def fifo_waiter(name: str) -> None:
        r = call({"type": f"{NS}.token.acquire", "lane": name, "token": token2,
                  "waitSeconds": 10, "leaseSeconds": 5}, immediate=False)
        if r["state"] == DONE:
            with lock:
                order.append(name)
            call({"type": f"{NS}.token.release", "lane": name, "token": token2})

    waiters = []
    for name in ("F-1", "F-2", "F-3"):
        t = threading.Thread(target=fifo_waiter, args=(name,))
        t.start()
        waiters.append(t)
        time.sleep(0.3)   # 拉开到达顺序
    call({"type": f"{NS}.token.release", "lane": "F-HOLD", "token": token2})
    for t in waiters:
        t.join(timeout=20)
    ok_fifo = order == ["F-1", "F-2", "F-3"]
    print(f"[11] 不同车道仍按到达顺序拿到令牌（{order}）… {'OK' if ok_fifo else 'FAIL'}")
    if not ok_fifo:
        failures.append("fifo")

    # 过期的持有关系落了盘，重启后不能复活成「还被人持有」。
    restart_dir = Path(tempfile.mkdtemp(prefix="parallel-broker-restart-"))
    b1 = Broker(cfg, state_dir=restart_dir)
    b1.token_acquire("R-OLD", token, 0, 1, "短租约")
    time.sleep(1.2)
    b1.close()                                       # 旧进程退出 = 释放单实例锁
    b2 = Broker(cfg, state_dir=restart_dir, admin_token="")   # 从同一份状态目录重启
    _, listed = b2.token_list()
    revived = listed["tokens"][token]["holder"]
    state_ok, payload = b2.token_acquire("R-NEW", token, 0, 60, "重启后申请")
    ok_restart = revived is None and state_ok == DONE
    print(f"[12] 重启后过期令牌不复活（holder={revived}，新申请={state_ok.replace('TASK_STATE_', '')}）"
          f"… {'OK' if ok_restart else 'FAIL'}")
    if not ok_restart:
        failures.append("restart-expiry")

    # 未 ack 的认领要重投：客户端在 poll 返回和 ack 之间死掉，消息不能只剩 journal 里一行。
    # 用 ackSeconds=1 的配置副本起实例，免得等 60 秒。
    fast_cfg = pa_config.Config(json.loads(json.dumps(cfg.data)), cfg.root, cfg.path)
    fast_cfg.data["broker"]["ackSeconds"] = 1
    Handler.broker = Broker(fast_cfg, state_dir=Path(tempfile.mkdtemp(prefix="parallel-broker-case-")),
                            admin_token="")
    call({"type": f"{NS}.mail.send", "from": arbiter, "to": "L-R", "subject": "重要", "body": "别丢"})
    first = call({"type": f"{NS}.mail.poll", "lane": "L-R", "waitSeconds": 0})       # 认领，不 ack
    started = time.monotonic()
    second = call({"type": f"{NS}.mail.poll", "lane": "L-R", "waitSeconds": 5, "settleSeconds": 0}, immediate=False)
    waited = time.monotonic() - started
    msg2 = second["data"]["messages"][0] if second["data"]["count"] else {}
    ok_redeliver = (first["data"]["count"] == 1 and second["data"]["count"] == 1
                    and msg2.get("messageId") == first["data"]["messages"][0]["messageId"]
                    and msg2.get("attempts") == 2 and second["data"].get("redelivered") == 1
                    and waited < 3.0)
    print(f"[13] 未 ack 的消息在 ackSeconds 后重投，且长轮询在到期那一刻醒来"
          f"（{waited:.2f}s，attempts={msg2.get('attempts')}）… {'OK' if ok_redeliver else 'FAIL'}")
    if not ok_redeliver:
        failures.append("redeliver")
    # 迟到的旧 ack 不能删掉重投后正在被读的那一份：第一次认领的 claimId 已经换代，是空操作。
    stale = call({"type": f"{NS}.mail.ack", "lane": "L-R",
                  "claimIds": [first["data"]["messages"][0]["claimId"]]})
    still = call({"type": f"{NS}.mail.peek", "lane": "L-R"})
    fresh_ack = call({"type": f"{NS}.mail.ack", "lane": "L-R", "claimIds": [msg2.get("claimId", "")]})
    ok_stale = (stale["data"]["acked"] == 0 and stale["data"]["stale"] == 1
                and still["data"]["count"] == 1 and fresh_ack["data"]["acked"] == 1)
    print(f"[14] 重投后，旧认领的 ack 是空操作、新认领的 ack 才删 … {'OK' if ok_stale else 'FAIL'}")
    if not ok_stale:
        failures.append("stale-ack")

    # 重启后认领状态也在：落了盘的 claimedAt 过期照样重投，不会因为重启变成「已送达」
    call({"type": f"{NS}.mail.send", "from": arbiter, "to": "L-R", "subject": "重启前", "body": "x"})
    call({"type": f"{NS}.mail.poll", "lane": "L-R", "waitSeconds": 0})              # 认领，不 ack
    prev_dir = Handler.broker.state_dir
    Handler.broker.close()
    b_re = Broker(fast_cfg, state_dir=prev_dir, admin_token="")
    time.sleep(1.1)
    _, again = b_re.mail_poll("L-R", 0)
    ok_restart_mail = again["count"] == 1 and again["messages"][0]["attempts"] == 2
    print(f"[15] 重启后未 ack 的消息仍会重投（attempts={again['messages'][0]['attempts'] if again['count'] else None}）"
          f"… {'OK' if ok_restart_mail else 'FAIL'}")
    if not ok_restart_mail:
        failures.append("redeliver-restart")

    isolate()   # [16] announce 续租
    call({"type": f"{NS}.token.acquire", "lane": "L-RN", "token": token, "waitSeconds": 0, "leaseSeconds": 2})
    call({"type": f"{NS}.token.acquire", "lane": "L-OTHER", "token": token2, "waitSeconds": 0, "leaseSeconds": 600})
    r = call({"type": f"{NS}.lane.announce", "lane": "L-RN", "state": "进行中", "note": "在改",
              "heldTokens": [token, token2, "不存在的令牌"]})
    time.sleep(1.5)   # 原租约 2 秒早该到了；续过就还在
    _, listed = Handler.broker.token_list()
    ok_renew = (r["data"].get("renewed") == [token]
                and token2 in r["data"].get("notRenewed", {})
                and "不存在的令牌" in r["data"].get("notRenewed", {})
                and listed["tokens"][token]["holder"] == "L-RN")
    print(f"[16] announce 点名的令牌续租；别人的、不存在的不续（renewed={r['data'].get('renewed')}）"
          f"… {'OK' if ok_renew else 'FAIL'}")
    if not ok_renew:
        failures.append("announce-renew")

    isolate()   # [17] 交付类状态不续租；没点名会被提醒
    call({"type": f"{NS}.token.acquire", "lane": "L-DONE", "token": token, "waitSeconds": 0, "leaseSeconds": 1})
    r1 = call({"type": f"{NS}.lane.announce", "lane": "L-DONE", "state": "已交付", "note": "待命中",
               "heldTokens": [token]})
    call({"type": f"{NS}.token.acquire", "lane": "L-SILENT", "token": token2, "waitSeconds": 0, "leaseSeconds": 600})
    r2 = call({"type": f"{NS}.lane.announce", "lane": "L-SILENT", "state": "进行中", "note": ""})
    # 整串精确匹配：状态是句子且恰好含「已交付」三个字，不该被判成停续
    r3 = call({"type": f"{NS}.lane.announce", "lane": "L-SILENT", "state": "进行中，已交付第一批", "note": "",
               "heldTokens": [token2]})
    time.sleep(1.2)
    _, listed = Handler.broker.token_list()
    ok_norenew = (r1["data"].get("renewed") == [] and token in r1["data"].get("notRenewed", {})
                  and listed["tokens"][token]["holder"] is None
                  and r2["data"].get("holdingUnannounced") == [token2]
                  and r3["data"].get("renewed") == [token2])
    print(f"[17] 「已交付」状态下心跳不续租、令牌自然到期；握着没点名的会被提醒；"
          f"状态含「已交付」的句子按精确匹配仍续 … {'OK' if ok_norenew else 'FAIL'}")
    if not ok_norenew:
        failures.append("announce-no-renew")

    # [18] 管理令牌：broker 启用后，只自报 G 不够；带对了才行；未启用时退回旧行为（[4] 已验）
    Handler.broker = Broker(cfg, state_dir=Path(tempfile.mkdtemp(prefix="parallel-broker-case-")),
                            admin_token="s3cret")
    call({"type": f"{NS}.token.acquire", "lane": "L-STUCK", "token": token, "waitSeconds": 0, "leaseSeconds": 600})
    b0 = call({"type": f"{NS}.token.break", "lane": arbiter, "token": token})
    b1 = call({"type": f"{NS}.token.break", "lane": arbiter, "token": token, "adminToken": "wrong"})
    b2 = call({"type": f"{NS}.token.break", "lane": "L-STUCK", "token": token, "adminToken": "s3cret"})
    b3 = call({"type": f"{NS}.token.break", "lane": arbiter, "token": token, "adminToken": "s3cret"})
    ok_admin = (b0["state"] == REJECTED and b1["state"] == REJECTED and b2["state"] == REJECTED
                and b3["state"] == DONE and b3["data"].get("brokenFrom") == "L-STUCK")
    print(f"[18] 启用管理令牌后：不带 / 带错 / 非仲裁带对 都被拒，仲裁带对才能拆 … {'OK' if ok_admin else 'FAIL'}")
    if not ok_admin:
        failures.append("admin-token")

    # [19] 同一状态目录第二个实例必须被拒：两份内存视图会把同一张令牌发给两个车道
    shared_dir = Path(tempfile.mkdtemp(prefix="parallel-broker-shared-"))
    first = Broker(cfg, state_dir=shared_dir, admin_token="")
    try:
        Broker(cfg, state_dir=shared_dir, admin_token="")
        ok_single = False
        detail = "第二个实例竟然起来了"
    except RuntimeError as exc:
        ok_single = "另一个 broker" in str(exc)
        detail = str(exc)[:40]
    first.close()
    print(f"[19] 同一状态目录拒绝第二个 broker 实例（{detail}…）… {'OK' if ok_single else 'FAIL'}")
    if not ok_single:
        failures.append("single-instance")

    isolate()   # [20] 非法 waitSeconds 是 FAILED，不是拆连接
    # 文档注释里的「90 秒」被 agent 抄进 argv 成 "90秒"，曾经这里 float() 在 try 外面，连接被拆，
    # 客户端看到退出码 3「broker 不可用」并按文档降级走文件——broker 其实好着。
    r = call({"type": f"{NS}.mail.poll", "lane": "L-W", "waitSeconds": "90秒"})
    ok_wait = r["state"] == FAILED and "waitSeconds" in r["data"].get("error", "")
    r2 = call({"type": f"{NS}.mail.poll", "lane": "L-W", "waitSeconds": 0})
    print(f"[20] waitSeconds=\"90秒\" 返回 FAILED 而非拆连接，broker 继续服务 … {'OK' if ok_wait and r2['state'] == DONE else 'FAIL'}")
    if not (ok_wait and r2["state"] == DONE):
        failures.append("bad-waitseconds")

    # [21] 信箱有上限：收件车道永远不 poll 时丢最旧的并留流水
    small_cfg = pa_config.Config(json.loads(json.dumps(cfg.data)), cfg.root, cfg.path)
    small_cfg.data["broker"]["mailMaxPerLane"] = 3
    Handler.broker = Broker(small_cfg, state_dir=Path(tempfile.mkdtemp(prefix="parallel-broker-case-")), admin_token="")
    last = {}
    for i in range(5):
        last = call({"type": f"{NS}.mail.send", "from": arbiter, "to": "L-GONE", "subject": f"s{i}", "body": "b"})
    _, box = Handler.broker.mail_peek("L-GONE")
    subjects = [m["subject"] for m in box["messages"]]
    ok_cap = subjects == ["s2", "s3", "s4"] and last["data"].get("dropped") == 1 and "warning" in last["data"]
    print(f"[21] 信箱超过 mailMaxPerLane 时丢最旧并警告发信方（剩 {subjects}）… {'OK' if ok_cap else 'FAIL'}")
    if not ok_cap:
        failures.append("mail-cap")

    # [22] 墙钟跳变不影响活着的租约：把 time.time 往前拨 1 小时，60 秒租约不该过期
    isolate()
    call({"type": f"{NS}.token.acquire", "lane": "L-CLK", "token": token, "waitSeconds": 0, "leaseSeconds": 60})
    real_time = time.time
    try:
        time.time = lambda: real_time() + 3600   # type: ignore[assignment]
        _, listed = Handler.broker.token_list()
        holder_after_jump = listed["tokens"][token]["holder"]
    finally:
        time.time = real_time   # type: ignore[assignment]
    ok_clock = holder_after_jump == "L-CLK"
    print(f"[22] 墙钟前拨 1 小时后活着的租约仍在（holder={holder_after_jump}）… {'OK' if ok_clock else 'FAIL'}")
    if not ok_clock:
        failures.append("clock-jump")

    # [23] 攒批：三封信间隔 0.6s 到达，settle 1.5s 的 poll 应一次拿到三封，而不是第一封到就返回
    isolate()

    def trickle() -> None:
        for i in range(3):
            time.sleep(0.6)
            call({"type": f"{NS}.mail.send", "from": arbiter, "to": "L-B", "subject": f"s{i}", "body": "b"})

    threading.Thread(target=trickle).start()
    started = time.monotonic()
    r = call({"type": f"{NS}.mail.poll", "lane": "L-B", "waitSeconds": 15, "settleSeconds": 1.5}, immediate=False)
    waited = time.monotonic() - started
    ok_settle = r["data"]["count"] == 3 and r["data"].get("settledSeconds") is not None and 2.5 < waited < 8
    print(f"[23] settle 1.5s 一次拿到陆续到达的 3 封（拿到 {r['data']['count']}，{waited:.1f}s，应≈3.3s）… {'OK' if ok_settle else 'FAIL'}")
    if not ok_settle:
        failures.append("settle")
    r0 = call({"type": f"{NS}.mail.send", "from": arbiter, "to": "L-B", "subject": "x", "body": "b"})
    started = time.monotonic()
    r = call({"type": f"{NS}.mail.poll", "lane": "L-B", "waitSeconds": 15, "settleSeconds": 0}, immediate=False)
    waited = time.monotonic() - started
    ok_settle0 = r["data"]["count"] == 1 and waited < 1.0
    print(f"[23b] settleSeconds=0 有信立刻返回（{waited:.2f}s）… {'OK' if ok_settle0 else 'FAIL'}")
    if not ok_settle0:
        failures.append("settle-zero")

    # [24] 定向等待：fromLanes 没到齐就一直等；到齐（并安静）才返回；超时报出差谁
    isolate()

    def two_replies() -> None:
        time.sleep(0.5)
        call({"type": f"{NS}.mail.send", "from": "I-A", "to": arbiter, "subject": "A 的回复", "body": ""})
        time.sleep(0.5)
        call({"type": f"{NS}.mail.send", "from": "I-B", "to": arbiter, "subject": "B 的回复", "body": ""})

    threading.Thread(target=two_replies).start()
    started = time.monotonic()
    r = call({"type": f"{NS}.mail.poll", "lane": arbiter, "waitSeconds": 15, "settleSeconds": 0,
              "fromLanes": ["I-A", "I-B"]}, immediate=False)
    waited = time.monotonic() - started
    ok_from = r["data"]["count"] == 2 and r["data"].get("missing") == [] and 0.8 < waited < 5
    print(f"[24] --from I-A,I-B 两封都到才返回（{waited:.1f}s，应≈1s）… {'OK' if ok_from else 'FAIL'}")
    if not ok_from:
        failures.append("from-lanes")
    call({"type": f"{NS}.mail.send", "from": "I-A", "to": arbiter, "subject": "只有 A", "body": ""})
    started = time.monotonic()
    r = call({"type": f"{NS}.mail.poll", "lane": arbiter, "waitSeconds": 2, "settleSeconds": 0,
              "fromLanes": "I-A,I-C"}, immediate=False)
    waited = time.monotonic() - started
    ok_missing = (r["data"]["count"] == 1 and r["data"].get("missing") == ["I-C"]
                  and "I-C" in r["data"].get("advice", "") and 1.5 < waited < 4)
    print(f"[24b] 没到齐时等满超时、交出手里有的并报「还没收到 I-C」（{waited:.1f}s）… {'OK' if ok_missing else 'FAIL'}")
    if not ok_missing:
        failures.append("from-lanes-missing")

    # [25] 事件随 poll 返回：别人的令牌/状态变更下次 poll 顺带看到；自己的不重复送；看过的不再送；事件本身不叫醒
    isolate()
    call({"type": f"{NS}.mail.poll", "lane": "I-E", "waitSeconds": 0})       # 把游标对到当前
    call({"type": f"{NS}.token.acquire", "lane": "I-F", "token": token, "waitSeconds": 0, "leaseSeconds": 600})
    call({"type": f"{NS}.lane.announce", "lane": "I-F", "state": "进行中", "note": "在改哈希"})
    call({"type": f"{NS}.lane.announce", "lane": "I-F", "state": "进行中", "note": "在改哈希"})   # 心跳，不是事件
    call({"type": f"{NS}.token.release", "lane": "I-F", "token": token})
    call({"type": f"{NS}.token.acquire", "lane": "I-E", "token": token2, "waitSeconds": 0, "leaseSeconds": 600})  # 自己的
    started = time.monotonic()
    r = call({"type": f"{NS}.mail.poll", "lane": "I-E", "waitSeconds": 1}, immediate=False)
    waited = time.monotonic() - started
    kinds = [e["kind"] for e in r["data"].get("events", [])]
    ok_events = (kinds == ["token.granted", "lane.state", "token.released"] and r["data"]["count"] == 0
                 and all(e["by"] == "I-F" for e in r["data"]["events"]) and waited >= 0.9)
    r2 = call({"type": f"{NS}.mail.poll", "lane": "I-E", "waitSeconds": 0})
    ok_events = ok_events and r2["data"].get("events") == []
    print(f"[25] 空 poll 带回别人的 3 条事件（{kinds}），自己的不送、心跳不算、看过不重送、事件不叫醒 … {'OK' if ok_events else 'FAIL'}")
    if not ok_events:
        failures.append("events")

    # [26] 空轮计数：连续空 poll 累加；发信 / 收到信 / 换状态归零；waitSeconds=0 的探一下不算；lanes 里能看到
    isolate()
    call({"type": f"{NS}.lane.announce", "lane": "I-Z", "state": "待命", "note": ""})
    call({"type": f"{NS}.mail.poll", "lane": "I-Z", "waitSeconds": 0})
    a = call({"type": f"{NS}.mail.poll", "lane": "I-Z", "waitSeconds": 1}, immediate=False)["data"]["emptyPolls"]
    b = call({"type": f"{NS}.mail.poll", "lane": "I-Z", "waitSeconds": 1}, immediate=False)["data"]["emptyPolls"]
    _, lanes_out = Handler.broker.lane_list()
    shown = lanes_out["lanes"]["I-Z"]["emptyPolls"]
    call({"type": f"{NS}.mail.send", "from": "I-Z", "to": arbiter, "subject": "有产出", "body": ""})
    c = call({"type": f"{NS}.mail.poll", "lane": "I-Z", "waitSeconds": 0})["data"]["emptyPolls"]
    ok_empty = (a, b, shown, c) == (1, 2, 2, 0)
    print(f"[26] 连续空轮计数 {a}→{b}，lanes 里显示 {shown}，发信后归零为 {c} … {'OK' if ok_empty else 'FAIL'}")
    if not ok_empty:
        failures.append("empty-polls")

    # [27] transcript 只读 journal 出纪要
    md = transcript(cfg, state_dir=Handler.broker.state_dir)
    ok_md = "## 消息" in md and "有产出" in md and "## 全部流水" in md and "mail.claimed" not in md
    print(f"[27] --transcript 从 journal 渲染 Markdown 纪要（含消息表、不含认领噪音）… {'OK' if ok_md else 'FAIL'}")
    if not ok_md:
        failures.append("transcript")

    httpd.shutdown()
    print()
    if failures:
        print(f"selftest: FAIL {failures}")
        return 1
    print("selftest: 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
