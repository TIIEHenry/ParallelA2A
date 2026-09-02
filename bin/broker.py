#!/usr/bin/env python3
"""ParallelA2A 车道 broker：A2A v1.0 JSON-RPC 端点。

做三件 git 文件协议做不好的事：令牌原子仲裁、持久信箱、有界会合等待。
设计讨论仍走文档与车道台账——broker 只管「需要立刻知道答案」的短消息。

仅标准库。只监听回环地址，无鉴权，禁止暴露到外网。
令牌名单、端口、租约、状态目录全部来自 parallel.json（见 pa_config.py）。

  启动：python3 broker.py                 （在目标仓库任意目录下运行，自动找配置）
  自检：python3 broker.py --selftest
"""

from __future__ import annotations

import argparse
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

    def __init__(self, cfg: pa_config.Config, state_dir: Path | None = None) -> None:
        self.cfg = cfg
        b = cfg["broker"]
        self.tokens_known: tuple[str, ...] = cfg.tokens
        self.arbiter: str = cfg.arbiter
        self.lease_default: int = int(b["leaseSeconds"])
        self.max_wait: int = int(b["maxWaitSeconds"])
        self.awake_seconds: int = int(b["awakeSeconds"])
        self.state_dir = state_dir or cfg.state_dir
        self.state_file = self.state_dir / "broker-state.json"
        self.journal_file = self.state_dir / "journal.jsonl"

        self.cv = threading.Condition()
        self.tokens: dict[str, dict] = {}
        self.waitq: dict[str, list[str]] = {t: [] for t in self.tokens_known}
        self.mailboxes: dict[str, list[dict]] = {}
        self.lanes: dict[str, dict] = {}
        self._load()

    # ---------- 持久化 ----------

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"broker: 状态文件损坏，从空状态启动（{exc}）", file=sys.stderr)
            return
        self.tokens = {k: v for k, v in saved.get("tokens", {}).items() if k in self.tokens_known}
        self.mailboxes = saved.get("mailboxes", {})
        self.lanes = saved.get("lanes", {})

    def _persist(self) -> None:
        """调用方必须持有 self.cv。等待队列是进程内状态，不落盘。"""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {"tokens": self.tokens, "mailboxes": self.mailboxes, "lanes": self.lanes}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def _journal(self, kind: str, detail: dict) -> None:
        """只追加的审计流水。信箱是读后即删的，靠这条流水保证消息不会真的消失。"""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"at": now_iso(), "kind": kind, **detail}, ensure_ascii=False)
        with self.journal_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    # ---------- 令牌 ----------

    def _expire_stale(self) -> None:
        """租约到期即回收：持有者的窗口可能已经关掉，不能让令牌永久卡死。"""
        now = time.time()
        for name, held in list(self.tokens.items()):
            if held.get("expiresAt", 0) <= now:
                self._journal("token.expired", {"token": name, "holder": held.get("holder")})
                del self.tokens[name]

    def token_acquire(self, lane: str, token: str, wait_s: float, lease_s: int, reason: str) -> tuple[str, dict]:
        if token not in self.tokens_known:
            return FAILED, {"error": f"未知令牌 {token}", "known": list(self.tokens_known)}
        if not lane:
            return FAILED, {"error": "缺少车道号 lane"}
        deadline = time.monotonic() + min(wait_s, self.max_wait)
        with self.cv:
            queue = self.waitq[token]
            if lane not in queue:
                queue.append(lane)
            try:
                while True:
                    self._expire_stale()
                    held = self.tokens.get(token)
                    if held and held["holder"] == lane:
                        # 重新 acquire 视为续租
                        held["expiresAt"] = time.time() + lease_s
                        held["expiresIso"] = _iso(held["expiresAt"])
                        self._persist()
                        return DONE, {"token": token, "holder": lane, "note": "本车道已持有，已续租",
                                      "expiresAt": held["expiresIso"]}
                    # 仲裁点：空闲且排在队首才发放，保证 FIFO 公平且同刻只有一个赢家
                    if held is None and queue[0] == lane:
                        expires_epoch = time.time() + lease_s
                        self.tokens[token] = {
                            "holder": lane,
                            "reason": reason,
                            "since": now_iso(),
                            "expiresAt": expires_epoch,
                            "expiresIso": _iso(expires_epoch),
                        }
                        queue.pop(0)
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
                        if lane in queue:
                            queue.remove(lane)
                        self.cv.notify_all()
                        return REJECTED, {
                            "token": token,
                            "holder": held["holder"] if held else None,
                            "heldSince": held["since"] if held else None,
                            "queue": list(queue),
                            "advice": "未取得令牌。不要越界自己改，去做下一件不需要该令牌的事。",
                        }
                    self.cv.wait(remaining)
            finally:
                # 异常路径也要退队，否则队首被幽灵占住会拖死后面所有等待者
                if lane in queue:
                    queue.remove(lane)
                    self.cv.notify_all()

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
            self._persist()
            self._journal("token.released", {"token": token, "lane": lane})
            self.cv.notify_all()
            return DONE, {"token": token, "released": True, "nextInQueue": (self.waitq[token] or [None])[0]}

    def token_break(self, lane: str, token: str) -> tuple[str, dict]:
        if lane != self.arbiter:
            return REJECTED, {"error": f"只有仲裁车道 {self.arbiter} 能强拆令牌"}
        if token not in self.tokens_known:
            return FAILED, {"error": f"未知令牌 {token}", "known": list(self.tokens_known)}
        with self.cv:
            held = self.tokens.pop(token, None)
            self._persist()
            self._journal("token.broken", {"token": token, "by": lane, "was": held})
            self.cv.notify_all()
            return DONE, {"token": token, "brokenFrom": held["holder"] if held else None}

    def token_list(self) -> tuple[str, dict]:
        with self.cv:
            self._expire_stale()
            return DONE, {
                "tokens": {
                    name: {
                        "holder": self.tokens.get(name, {}).get("holder"),
                        "since": self.tokens.get(name, {}).get("since"),
                        "reason": self.tokens.get(name, {}).get("reason"),
                        "expiresAt": self.tokens.get(name, {}).get("expiresIso"),
                        "queue": list(self.waitq[name]),
                    }
                    for name in self.tokens_known
                }
            }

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
        with self.cv:
            self.mailboxes.setdefault(to, []).append(item)
            self._persist()
            self._journal("mail.sent", item)
            self.cv.notify_all()
            depth = len(self.mailboxes[to])
            awake = self._seconds_since_seen(to)
        return DONE, {
            "messageId": message_id,
            "queueDepth": depth,
            "recipientLastSeenSeconds": awake,
            "advice": "已投递。立刻回到自己的活上，不要在这里等。",
        }

    def mail_poll(self, lane: str, wait_s: float) -> tuple[str, dict]:
        if not lane:
            return FAILED, {"error": "缺少车道号 lane"}
        deadline = time.monotonic() + min(wait_s, self.max_wait)
        with self.cv:
            while True:
                box = self.mailboxes.get(lane) or []
                if box:
                    self.mailboxes[lane] = []
                    self._persist()
                    self._journal("mail.delivered", {"lane": lane, "count": len(box)})
                    return DONE, {"messages": box, "count": len(box)}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return DONE, {"messages": [], "count": 0}
                self.cv.wait(remaining)

    def mail_peek(self, lane: str) -> tuple[str, dict]:
        """只看不取：给「先看一眼再决定要不要消费」的场景，避免 poll 接管道时无声丢正文。"""
        with self.cv:
            box = list(self.mailboxes.get(lane) or [])
            return DONE, {"messages": box, "count": len(box)}

    # ---------- 车道注册 ----------

    def _seconds_since_seen(self, lane: str) -> int | None:
        rec = self.lanes.get(lane)
        if not rec:
            return None
        return int(time.time() - rec.get("lastSeenEpoch", 0))

    def lane_announce(self, lane: str, state: str, note: str) -> tuple[str, dict]:
        if not lane:
            return FAILED, {"error": "缺少车道号 lane"}
        with self.cv:
            self.lanes[lane] = {
                "state": state,
                "note": note,
                "lastSeen": now_iso(),
                "lastSeenEpoch": time.time(),
            }
            self._persist()
            pending = len(self.mailboxes.get(lane) or [])
            return DONE, {"lane": lane, "state": state, "pendingMessages": pending}

    def lane_list(self) -> tuple[str, dict]:
        with self.cv:
            out = {}
            for lane, rec in self.lanes.items():
                idle = int(time.time() - rec.get("lastSeenEpoch", 0))
                out[lane] = {
                    "state": rec.get("state"),
                    "note": rec.get("note"),
                    "idleSeconds": idle,
                    # 会合前先看这个：对方睡着了就别做阻塞等待，直接投信箱走人
                    "likelyAwake": idle < self.awake_seconds,
                    "pendingMessages": len(self.mailboxes.get(lane) or []),
                }
            return DONE, {"lanes": out}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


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
    (f"{NS}.token.break", "强拆令牌", "仅仲裁车道可用，回收卡死的令牌。", ["lock", "admin"]),
    (f"{NS}.mail.send", "投递消息", "向指定车道信箱投递短消息，投完即走。", ["messaging"]),
    (f"{NS}.mail.poll", "收取消息", "读空本车道信箱，可长轮询等待新消息。", ["messaging"]),
    (f"{NS}.mail.peek", "预览消息", "只看不取，信箱内容原样保留。", ["messaging"]),
    (f"{NS}.lane.announce", "登记状态", "上报本车道状态并刷新存活时间。", ["status"]),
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
        length = int(self.headers.get("Content-Length") or 0)
        try:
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
        if "waitSeconds" in data:
            wait_s = float(data["waitSeconds"])
        else:
            wait_s = 0.0 if config.get("returnImmediately") else float(self.broker.cfg["broker"]["defaultBlockingWait"])

        # 项目校验排在分发之前：撞了端口的另一个项目发来的 announce / send / acquire 一个都不能落进状态。
        # 客户端不带 project 时放行（兼容手写 curl），带了就必须一致。
        mine = self.broker.cfg["project"]
        theirs = data.get("project")
        if theirs is not None and theirs != mine:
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
            return b.token_break(lane, data.get("token", ""))
        if mtype == f"{NS}.token.list":
            return b.token_list()
        if mtype == f"{NS}.mail.send":
            return b.mail_send(data.get("from", lane), data.get("to", ""),
                               data.get("subject", ""), data.get("body", ""), data.get("ref", ""))
        if mtype == f"{NS}.mail.poll":
            return b.mail_poll(lane, wait_s)
        if mtype == f"{NS}.mail.peek":
            return b.mail_peek(lane)
        if mtype == f"{NS}.lane.announce":
            return b.lane_announce(lane, data.get("state", ""), data.get("note", ""))
        if mtype == f"{NS}.lane.list":
            return b.lane_list()
        return FAILED, {"error": f"未知消息类型 {mtype}", "known": [s[0] for s in SKILLS]}


def serve(cfg: pa_config.Config, host: str, port: int) -> None:
    Handler.broker = Broker(cfg)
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
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbroker: 已停止")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="parallel.json 路径（默认自动查找）")
    ap.add_argument("--host", help="覆盖配置里的 host（只应绑回环地址）")
    ap.add_argument("--port", type=int, help="覆盖配置里的 port")
    ap.add_argument("--selftest", action="store_true", help="起临时实例跑并发竞态与长轮询自检")
    args = ap.parse_args()
    cfg = pa_config.load(path=Path(args.config) if args.config else None)
    if args.selftest:
        return selftest(cfg)
    serve(cfg, args.host or cfg["broker"]["host"], args.port or int(cfg["broker"]["port"]))
    return 0


def selftest(cfg: pa_config.Config) -> int:
    """验证：同刻争抢只有一个赢家；长轮询能被投递唤醒；peek 不消费；非持有者不能释放。"""
    import tempfile
    import urllib.request

    tmpdir = Path(tempfile.mkdtemp(prefix="parallel-broker-selftest-"))
    Handler.broker = Broker(cfg, state_dir=tmpdir)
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

    with urllib.request.urlopen(f"{base}{CARD_PATH}", timeout=5) as resp:
        card = json.load(resp)
    required = {"name", "description", "version", "supportedInterfaces",
                "capabilities", "defaultInputModes", "defaultOutputModes", "skills"}
    missing = required - card.keys()
    print(f"[1] agent card 必填字段 … {'OK' if not missing else f'缺 {missing}'}")
    if missing:
        failures.append("agent card")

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

    got: list[dict] = []

    def poller() -> None:
        got.append(call({"type": f"{NS}.mail.poll", "lane": "L-P", "waitSeconds": 20}))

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

    call({"type": f"{NS}.mail.send", "from": arbiter, "to": "L-Q", "subject": "s", "body": "b"})
    p1 = call({"type": f"{NS}.mail.peek", "lane": "L-Q"})
    p2 = call({"type": f"{NS}.mail.peek", "lane": "L-Q"})
    p3 = call({"type": f"{NS}.mail.poll", "lane": "L-Q", "waitSeconds": 0})
    p4 = call({"type": f"{NS}.mail.poll", "lane": "L-Q", "waitSeconds": 0})
    ok_peek = (p1["data"]["count"] == 1 and p2["data"]["count"] == 1
               and p3["data"]["count"] == 1 and p4["data"]["count"] == 0)
    print(f"[6] peek 不消费、poll 消费 … {'OK' if ok_peek else 'FAIL'}")
    if not ok_peek:
        failures.append("peek")

    r = call({"type": f"{NS}.token.acquire", "lane": "X", "token": "不存在的令牌", "waitSeconds": 0})
    ok_unknown = r["state"] == FAILED
    print(f"[7] 未知令牌被拒 … {'OK' if ok_unknown else 'FAIL'}")
    if not ok_unknown:
        failures.append("unknown-token")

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

    httpd.shutdown()
    print()
    if failures:
        print(f"selftest: FAIL {failures}")
        return 1
    print("selftest: 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
