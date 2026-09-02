#!/usr/bin/env bash
# 归属闸自检：在一个临时仓库里造一份合成的归属表与配置，逐条验证判定。
#
# 这道闸守着全体窗口的每一次提交。它在 RedWar 里已经出过三个缺陷（反查把设计车道的提案判给
# 仲裁车道、普查因哨兵值写错而永远报绿、目录继承把根 INDEX.md 变成 docs/INDEX.md）。一道没有
# 自检的闸迟早会在某次重构里悄悄失效，而失效的样子恰恰是「一直放行」。
#
# 全程在 mktemp 出来的仓库里进行，真实仓库零改动。
set -euo pipefail

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
GUARD="$HERE/guard.sh"

TMP=""
cleanup() { [ -n "$TMP" ] && rm -rf "$TMP"; }
trap cleanup EXIT

main() {
    local tmp failures=0
    TMP="$(mktemp -d -t parallel-guard-selftest-XXXXXX)"
    tmp="$TMP"
    build_fixture "$tmp"
    cd "$tmp"

    local blob
    blob="$(git hash-object -w --stdin </dev/null)"

    # run_case <名字> <车道号|-|off> <期望退出码> <输出里必须出现的字串> <路径...>
    run_case() {
        local name="$1" lane="$2" want="$3" needle="$4"; shift 4
        git read-tree HEAD
        local p
        for p in "$@"; do
            git update-index --add --cacheinfo "100644,$blob,$p"
        done
        local out code
        if [ "$lane" = "-" ]; then
            out="$(env -u PARALLEL_LANE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
        elif [ "$lane" = "off" ]; then
            out="$(PARALLEL_GUARD=off PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
        else
            out="$(PARALLEL_LANE="$lane" bash "$GUARD" hook 2>&1)" && code=0 || code=$?
        fi
        if [ "$code" != "$want" ]; then
            echo "  失败 $name：期望退出码 $want，实际 $code"
            printf '%s\n' "$out" | sed 's/^/        /'
            failures=$((failures + 1))
            return
        fi
        if [ -n "$needle" ] && ! printf '%s' "$out" | grep -qF "$needle"; then
            echo "  失败 $name：输出里没有「$needle」"
            printf '%s\n' "$out" | sed 's/^/        /'
            failures=$((failures + 1))
            return
        fi
        echo "  OK   $name"
    }

    echo "==> ownership-gate 自检（临时仓库 $tmp）"

    run_case "自己的文件放行" I-CI 0 "全部在 \`I-CI\` 的归属内" \
        Tools/check.sh
    run_case "越界拦截并点名主人" I-CORE 1 "属于 G" \
        docs/design.md
    run_case "点名的是最具体的那个主人" I-CORE 1 "属于 I-WEAPON" \
        Src/Code/Core/Sim/Combat/DirectFire.cs
    run_case "通配不许盖住精确路径" I-CORE 1 "属于 P-W" \
        "dev/reviews/2026-09-02-武器提案.md"
    run_case "自己的提案自己提交得了" P-W 0 "全部在 \`P-W\` 的归属内" \
        "dev/reviews/2026-09-02-武器提案.md"
    run_case "根 INDEX.md 不被目录继承吃掉" G 0 "全部在 \`G\` 的归属内" \
        INDEX.md
    run_case "同目录连写省略目录能还原" I-CORE 0 "全部在 \`I-CORE\` 的归属内" \
        Src/Code/Core/Sim/Entities/SimEntityStore.cs
    run_case "花括号展开" I-WEAPON 0 "全部在 \`I-WEAPON\` 的归属内" \
        Src/Code/Tests/B.cs
    run_case "台账与自己发出的消息文件隐含归属" I-CORE 0 "全部在 \`I-CORE\` 的归属内" \
        "dev/parallel/车道/I-CORE.md" "dev/parallel/消息/2026-09-02-I-CORE-致-G-问题.md"
    run_case "回复段：被问方也能写发给自己的消息文件" I-CORE 0 "全部在 \`I-CORE\` 的归属内" \
        "dev/parallel/消息/2026-09-02-P-W-致-I-CORE-口径.md"
    run_case "未设车道 + 单车道：放行但念出主人" - 0 "如果你不是" \
        docs/design.md
    run_case "未设车道 + 跨车道：拦截" - 1 "横跨 2 个车道" \
        docs/design.md Tools/check.sh
    run_case "逃生口有效" off 0 "已被 PARALLEL_GUARD=off 关闭" \
        docs/design.md
    run_case "横跨三车道即拦（设了车道号也拦）" I-CI 1 "横跨 3 个车道" \
        Tools/check.sh docs/design.md Src/Code/Core/Sim/Combat/DirectFire.cs
    run_case "横跨三车道对仲裁车道也拦" G 1 "横跨 3 个车道" \
        Tools/check.sh docs/design.md Src/Code/Core/Sim/Combat/DirectFire.cs
    run_case "仲裁车道逐文件只警告不拦" G 0 "只提示不拦" \
        Src/Code/Core/Sim/Combat/DirectFire.cs
    run_case "硬规则：I-CI 可以改 workflow" I-CI 0 "全部在 \`I-CI\` 的归属内" \
        .github/workflows/ci.yml
    run_case "硬规则：非 I-CI 禁止改 workflow" I-CORE 1 "只有 \`I-CI\` 能改" \
        .github/workflows/ci.yml
    run_case "硬规则：仲裁车道也不许裹 workflow" G 1 "只有 \`I-CI\` 能改" \
        .github/workflows/ci.yml
    run_case "硬规则：未设车道也不许裹 workflow" - 1 "只有 \`I-CI\` 能改" \
        .github/workflows/ci.yml
    run_case "归属表里没有的车道只按台账判" I-NEW 0 "全部在 \`I-NEW\` 的归属内" \
        "dev/parallel/车道/I-NEW.md"

    # 普查：初始提交里埋了一个表外源文件，必须被报出来
    git read-tree HEAD
    local out
    out="$(bash "$GUARD" map 2>&1)"
    if printf '%s' "$out" | grep -qF "Src/Code/Orphan/Lost.cs"; then
        echo "  OK   普查报出表外源文件"
    else
        echo "  失败 普查没报出 Src/Code/Orphan/Lost.cs"
        printf '%s\n' "$out" | sed 's/^/        /'
        failures=$((failures + 1))
    fi

    if [ "$failures" -gt 0 ]; then
        echo "ownership-gate 自检：$failures 处不符"
        return 1
    fi
    echo "ownership-gate 自检：全部通过"
}

build_fixture() {
    local dir="$1"
    mkdir -p "$dir/dev/parallel" "$dir/Src/Code/Orphan" "$dir/docs"
    (
        cd "$dir"
        git init -q
        git config user.email selftest@parallel-a2a
        git config user.name selftest
        cat > dev/parallel/parallel.json <<'JSON'
{
  "project": "Fixture",
  "arbiterLane": "G",
  "tokens": ["结构令牌", "文档令牌"],
  "ownership": {
    "codePrefix": "Src/Code/",
    "topLevel": ["docs/", "dev/", "Tools/", "Src/", ".github/", "README.md", "INDEX.md"],
    "hardRules": [{"prefix": ".github/", "lane": "I-CI"}],
    "wideThreshold": 3
  }
}
JSON
        cat > dev/parallel/协作规则.md <<'MD'
# 协作规则（自检夹具）

## 3 文件归属表

| 车道 | 独占写入路径 |
| --- | --- |
| `G` | `docs/**`、根 `INDEX.md`、`dev/parallel/协作规则.md`、`dev/parallel/职责/**`、`README.md`、既有 `dev/reviews/*` 文件的状态划销 |
| `P-W` 武器设计 | `dev/reviews/2026-09-02-武器提案.md` |
| `I-CORE` | `Core/Sim/Entities/EntityComponents.cs`、`SimEntityStore.cs`、`Core/Math/**` |
| `I-WEAPON` | `Core/Sim/Combat/**`、`Tests/{A,B}.cs` |
| `I-CI` | `Tools/**`、`.github/workflows/ci.yml` |

## 5 令牌

| 令牌 | 覆盖 |
| --- | --- |
| `结构令牌` | 不该被当成车道 |
MD
        echo "// 表外" > Src/Code/Orphan/Lost.cs
        echo "# docs" > docs/README.md
        git add -A
        git commit -q -m "fixture"
    )
}

main "$@"
