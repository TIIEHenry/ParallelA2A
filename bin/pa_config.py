"""ParallelA2A 配置发现与加载。broker.py / ownership.py 共用，只依赖标准库。

配置是一份 JSON（默认 `<仓库根>/dev/parallel/parallel.json`），描述一个项目如何接入并行车道机制：
车道号长什么样、有哪几张令牌、归属表在哪、路径前缀怎么补、提交前跑什么校验。
未给的键全部取 DEFAULTS——一个空的 `{}` 也是合法配置。

查找顺序：
  1. 环境变量 PARALLEL_CONFIG 指向的文件
  2. <仓库根>/dev/parallel/parallel.json
  3. <仓库根>/.parallel/parallel.json
  4. <仓库根>/parallel.json
仓库根用 `git rev-parse --show-toplevel` 取；不在 git 仓库里就用当前目录。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path

ENV_CONFIG = "PARALLEL_CONFIG"
ENV_LANE = "PARALLEL_LANE"
ENV_BROKER = "PARALLEL_BROKER"
ENV_GUARD = "PARALLEL_GUARD"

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


def repo_root(start: Path | None = None) -> Path:
    cwd = start or Path.cwd()
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                             capture_output=True, text=True, check=True).stdout.strip()
        return Path(out)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return cwd.resolve()


def find_config(root: Path) -> Path | None:
    env = os.environ.get(ENV_CONFIG)
    if env:
        return Path(env)
    for cand in (root / "dev/parallel/parallel.json",
                 root / ".parallel/parallel.json",
                 root / "parallel.json"):
        if cand.is_file():
            return cand
    return None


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
