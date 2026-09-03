#!/usr/bin/env bash
# 归属闸自检：在一个临时仓库里造一份合成的归属表与配置，逐条验证判定。
#
# 这道闸守着全体窗口的每一次提交。它在 RedWar 里已经出过三个缺陷（反查把设计车道的提案判给
# 仲裁车道、普查因哨兵值写错而永远报绿、目录继承把根 INDEX.md 变成 docs/INDEX.md）。一道没有
# 自检的闸迟早会在某次重构里悄悄失效，而失效的样子恰恰是「一直放行」。
#
# 全程在 mktemp 出来的仓库里进行，真实仓库零改动。
#
# 写新用例前必读两条：
#
# 1. **用例之间靠 fresh() 隔离，不靠自觉收尾。** run_case 自带 fresh（HEAD、索引、工作区
#    一起回到夹具基线，并清掉未跟踪物）。需要自己先布置工作区或 HEAD 的用例，改用
#    run_case_dirty，并在布置前手动 fresh 一次。
#
# 2. **门禁档读 HEAD，所以「验证已发布状态」的用例必须自己管 HEAD。** 归属表、
#    parallel.json、grants.json 都只有提交进 HEAD 才对 hook / review 生效——在工作区改完
#    直接跑 hook，验证的是「未发布不生效」而不是你想验的那条规则。这两件事是耦合的：
#    先 fresh、再改、再 commit、再 run_case_dirty。grants 的用例全部属于这一类。
#
# 夹具的**真实度**同样是要求：合成索引造不出重命名，配置永远良构就试不出闸崩溃时的行为。
# 已经有四个缺陷是靠真 git mv、真坏配置、真并发客户端才暴露出来的。
set -euo pipefail

# 不用 readlink -f：macOS 自带的 BSD readlink 没有 -f，失败被内层 $(...) 吞掉后 dirname 得到 "."，
# HERE 就成了当前目录，python3 "$HERE/ownership.py" 找不到文件，闸按「闸判不了」放行——静默失效。
# dirname + cd + pwd 对 copy 和 link（bin 目录本身是符号链接）两种模式都能找到兄弟文件。
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GUARD="$HERE/guard.sh"

TMP=""
cleanup() { [ -n "$TMP" ] && rm -rf "$TMP"; }
trap cleanup EXIT

main() {
    local tmp scratch failures=0
    # 自检不依赖运行者的 shell：开发者自己窗口里 export 的车道号会让夹具的 commit-msg 钩子
    # 往布置用的提交里写 Lane: trailer，GUARD=off 会让每个用例都放行。用例需要的值自己显式给。
    unset PARALLEL_LANE PARALLEL_GUARD PARALLEL_CONFIG PARALLEL_BROKER
    TMP="$(mktemp -d -t parallel-guard-selftest-XXXXXX)"
    # 仓库与临时物分开放：备份文件、改坏的闸副本、接入器的目标仓库都不能落在被测仓库里，
    # 否则它们会以未跟踪文件的身份进入 lint / map 的枚举范围。
    tmp="$TMP/repo"
    scratch="$TMP/scratch"
    mkdir -p "$tmp" "$scratch"
    build_fixture "$tmp"
    cd "$tmp"

    local blob base
    blob="$(git hash-object -w --stdin </dev/null)"
    base="$(git rev-parse HEAD)"

    # 用例之间必须互不影响。这套夹具已经三次因为状态泄漏给出假结果：上一个用例暂存的路径
    # 被下一个用例的 commit 一起带走、造出「本次提交为空」的假绿。而这正是多提交序列用例
    # （发布归属表、将来的 grants 三态）最常见的形状，所以隔离要做在框架层，不能靠每个用例
    # 自己记得收尾。fresh 把 HEAD、索引、工作区一起拉回夹具基线，未跟踪物一并清掉；
    # $scratch 在仓库外，不受影响。
    fresh() {
        git reset -q --hard "$base"
        git clean -qfd
        # 钩子在 .git/hooks 里，reset/clean 都碰不到；有用例会故意删掉 commit-msg 来验证
        # 「缺钩子时动用授权被拦」，删完得还回来，否则后面每个动用授权的用例都被那条规则拦。
        [ -f "$(git rev-parse --git-dir)/hooks/commit-msg" ] || install_fixture_hooks
    }

    # check <名字> <期望退出码> <字串；前缀 ! 表示必须不出现> <实际退出码> <输出>
    check() {
        local name="$1" want="$2" needle="$3" code="$4" out="$5"
        if [ "$code" != "$want" ]; then
            echo "  失败 $name：期望退出码 $want，实际 $code"
            printf '%s\n' "$out" | sed 's/^/        /'
            failures=$((failures + 1))
            return
        fi
        if [ -n "$needle" ]; then
            case "$needle" in
                "!"*)
                    if printf '%s' "$out" | grep -qF -- "${needle#!}"; then
                        echo "  失败 $name：输出里不该出现「${needle#!}」"
                        printf '%s\n' "$out" | sed 's/^/        /'
                        failures=$((failures + 1))
                        return
                    fi
                    ;;
                *)
                    if ! printf '%s' "$out" | grep -qF -- "$needle"; then
                        echo "  失败 $name：输出里没有「$needle」"
                        printf '%s\n' "$out" | sed 's/^/        /'
                        failures=$((failures + 1))
                        return
                    fi
                    ;;
            esac
        fi
        echo "  OK   $name"
    }

    # run_case       —— 自带 fresh，适用于不需要预先改工作区的用例（绝大多数）
    # run_case_dirty —— 调用方已经 fresh 过并布置了工作区（改归属表、改配置），不要再重置
    #
    # <名字> <车道号|-|off> <期望退出码> <字串；前缀 ! 表示禁止出现> <路径...>
    run_case() {
        fresh
        run_case_dirty "$@"
    }
    run_case_dirty() {
        local name="$1" lane="$2" want="$3" needle="$4"; shift 4
        local p
        for p in "$@"; do
            git update-index --add --cacheinfo "100644,$blob,$p"
        done
        local out code
        if [ "$lane" = "-" ]; then
            out="$(PARALLEL_LANE= bash "$GUARD" hook 2>&1)" && code=0 || code=$?
        elif [ "$lane" = "off" ]; then
            out="$(PARALLEL_GUARD=off PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
        else
            out="$(PARALLEL_LANE="$lane" bash "$GUARD" hook 2>&1)" && code=0 || code=$?
        fi
        check "$name" "$want" "$needle" "$code" "$out"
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

    # —— canonical owner：通配主人不许静默写走别人精确点名的文件 ——
    # 判定曾经用「命中过我的任何一条通配」，于是保护只在一个方向有效：`Core/Math/**` 的
    # 主人可以提交精确属于别人的 `Core/Math/Fixed64.cs`，而反向会被拦。
    run_case "通配主人不许提交别人精确点名的文件" I-CORE 1 "属于 I-WEAPON" \
        Src/Code/Core/Math/Fixed64.cs
    run_case "精确主人自己提交得了" I-WEAPON 0 "全部在 \`I-WEAPON\` 的归属内" \
        Src/Code/Core/Math/Fixed64.cs
    run_case "同一目录下没被别人点名的文件仍归通配主人" I-CORE 0 "全部在 \`I-CORE\` 的归属内" \
        Src/Code/Core/Math/Vector2.cs

    # —— 无主路径：是违规，但不是一个车道 ——
    run_case "无主路径单独报，不混进车道归属" I-CI 1 "不在归属表任何一行内" \
        Tools/check.sh Src/Code/Orphan/Lost.cs
    run_case "无主路径不把横跨度推高到阈值" I-CI 1 "!横跨 3 个车道" \
        Tools/check.sh docs/design.md Src/Code/Orphan/Lost.cs

    # —— 歧义路径同样不是一个车道：不能让归属表自己的毛病去推高最硬的那条判据 ——
    # 歧义要被闸看见就必须先发布（hook 读 HEAD），所以这两例自己布置 HEAD，
    # 用 run_case_dirty——run_case 会 fresh 回基线，把这次发布重置掉。
    fresh
    printf '| `I-DUP` | `Core/Math/**` |\n' >> dev/parallel/协作规则.md
    git add dev/parallel/协作规则.md
    git commit -q -m "fixture: ambiguous ownership for spread"
    run_case_dirty "歧义路径单独报，不混进车道归属" I-CI 1 "归属有歧义" \
        Tools/check.sh Src/Code/Core/Math/Vector2.cs
    git read-tree HEAD
    run_case_dirty "歧义路径不把横跨度推高到阈值" I-CI 1 "!横跨 3 个车道" \
        Tools/check.sh docs/design.md Src/Code/Core/Math/Vector2.cs

    local out code

    # —— 重命名：git 默认只显示目标路径，会把「搬走别人的文件」伪装成自己地盘的新增 ——
    fresh
    mkdir -p Tools
    git mv docs/README.md Tools/README.md
    out="$(PARALLEL_LANE=I-CI bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "重命名搬走别人的文件会被拦" 1 "属于 G" "$code" "$out"

    # —— hook 的权限输入取 HEAD：工作区改配置/归属表不能给自己授权 ——
    fresh
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    printf '{ "project": "T", 这不是 JSON\n' > dev/parallel/parallel.json
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "工作区配置损坏不影响 hook 的已发布权限" 1 "属于 G" "$code" "$out"

    fresh
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    printf '| `I-CORE` | `docs/design.md` |\n' >> dev/parallel/协作规则.md
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "工作区归属表不能给车道自授权" 1 "属于 G" "$code" "$out"

    # 已发布配置本身损坏时仍必须失败开放：1 是 Python 未捕获异常的码，不能表示「拦截」。
    local good_head
    good_head="$(git rev-parse HEAD)"
    printf '{ "project": "T", 这不是 JSON\n' > dev/parallel/parallel.json
    git add dev/parallel/parallel.json
    git commit -q -m "fixture: broken committed config"
    git read-tree HEAD
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "已发布配置损坏时放行并报警" 0 "闸判不了" "$code" "$out"
    git reset -q --hard "$good_head"

    # 闸本身被改坏（同样返回 1）。改副本，不碰真实的 bin/。
    mkdir -p "$scratch/brokengate"
    cp "$HERE"/guard.sh "$HERE"/ownership.py "$HERE"/pa_config.py "$scratch/brokengate/"
    printf '\nthis is not python(\n' >> "$scratch/brokengate/ownership.py"
    out="$(PARALLEL_LANE=I-CORE bash "$scratch/brokengate/guard.sh" hook 2>&1)" && code=0 || code=$?
    check "闸被改出语法错误时放行并报警" 0 "闸判不了" "$code" "$out"

    # 退出码映射表本身：拦截只认 10，其余一律放行
    mkdir -p "$scratch/stubgate"
    cp "$HERE/guard.sh" "$scratch/stubgate/"
    stub() { printf '#!/usr/bin/env python3\nimport sys\nsys.exit(%s)\n' "$1" > "$scratch/stubgate/ownership.py"; }
    stub 10
    out="$(bash "$scratch/stubgate/guard.sh" hook 2>&1)" && code=0 || code=$?
    check "退出码 10 → 拦截" 1 "" "$code" "$out"
    stub 0
    out="$(bash "$scratch/stubgate/guard.sh" hook 2>&1)" && code=0 || code=$?
    check "退出码 0 → 放行" 0 "" "$code" "$out"
    stub 1
    out="$(bash "$scratch/stubgate/guard.sh" hook 2>&1)" && code=0 || code=$?
    check "退出码 1（Python 异常）→ 放行并报警" 0 "闸判不了" "$code" "$out"
    stub 127
    out="$(bash "$scratch/stubgate/guard.sh" hook 2>&1)" && code=0 || code=$?
    check "退出码 127（python3 不在 PATH）→ 放行并报警" 0 "闸判不了" "$code" "$out"

    # —— 输出管道被提前关掉不能把拦截翻成放行：暂存 400 个越界路径让拦截文案远超管道缓冲，
    #     读端只取一行就关。曾经 python 被 SIGPIPE 杀死、退出码 141、guard.sh 按「闸判不了」放行。
    fresh
    # 2500 个越界路径，每个打两行 ~80 字节 → 约 400KB 文案，远超 64KB 管道缓冲，写端必然撞 EPIPE
    for i in $(seq 1 2500); do
        git update-index --add --cacheinfo "100644,$blob,docs/big/some-long-directory-name/another-level/file-$i.md"
    done
    set +o pipefail
    PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>/dev/null | head -1 >/dev/null; rc="${PIPESTATUS[0]}"
    set -o pipefail
    check "拦截文案被 | head 截断时退出码仍是拦截" 1 "" "$rc" "(见退出码)"

    # —— review 档恒返 0：拦不拦只由 hook 决定，否则 verify 会被短路掉 ——
    fresh
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    git update-index --add --cacheinfo "100644,$blob,Tools/check.sh"
    out="$(PARALLEL_LANE= bash "$GUARD" review 2>&1)" && code=0 || code=$?
    check "review 档未设车道跨车道也返 0" 0 "横跨" "$code" "$out"
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" review 2>&1)" && code=0 || code=$?
    check "review 档越界也返 0" 0 "不属于" "$code" "$out"

    # —— lint：只报同等具体度的多命中，不报「精确压过通配」这种刻意允许的重叠 ——
    fresh
    out="$(bash "$GUARD" lint 2>&1)" && code=0 || code=$?
    check "lint：无歧义时通过" 0 "不存在 canonical owner 歧义" "$code" "$out"
    check "lint：不把精确压过通配当歧义" 0 "判定无歧义" "$code" "$out"
    check "lint：无主文件不被说成已有唯一主人" 0 "尚无 canonical owner" "$code" "$out"
    fresh
    printf '| `I-DUP` | `Core/Math/**` |\n' >> dev/parallel/协作规则.md
    out="$(bash "$GUARD" lint 2>&1)" && code=0 || code=$?
    check "lint：同等具体度多命中被报出" 1 "同时命中 I-CORE、I-DUP" "$code" "$out"

    # lint 是全表体检，但 hook 自己也必须阻断本次提交里已经识别出的歧义，不能让并列双方都写。
    printf '| `I-DUP` | `Core/Math/**` |\n' >> dev/parallel/协作规则.md
    git add dev/parallel/协作规则.md
    git commit -q -m "fixture: ambiguous ownership"
    echo "// changed" > Src/Code/Core/Math/Vector2.cs
    git add Src/Code/Core/Math/Vector2.cs
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "hook：歧义路径对原车道也拦截" 1 "归属有歧义" "$code" "$out"
    out="$(PARALLEL_LANE=I-DUP bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "hook：歧义路径对新增车道也拦截" 1 "归属有歧义" "$code" "$out"
    git reset -q --hard "$good_head"

    # 没有归属表时不能把「零个歧义」说成「每个文件都有唯一主人」。
    mkdir -p "$scratch/unconfigured"
    (
        cd "$scratch/unconfigured"
        git init -q
        git config user.email selftest@parallel-a2a
        git config user.name selftest
        echo x > x.txt
        git add x.txt
        git commit -q -m fixture
    )
    out="$(cd "$scratch/unconfigured" && bash "$GUARD" lint 2>&1)" && code=0 || code=$?
    check "lint：没有归属表时明确失败而非假绿" 1 "没解析出任何车道" "$code" "$out"

    # —— 权限输入从 HEAD 读：工作区里的归属表与配置不能用来给自己授权 ——
    fresh
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    printf '| `I-CORE` | `docs/**` |\n' >> dev/parallel/协作规则.md
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "工作区改归属表不能自授权" 1 "属于 G" "$code" "$out"

    fresh
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    python3 - <<'PY'
import json, pathlib
p = pathlib.Path("dev/parallel/parallel.json")
d = json.loads(p.read_text(encoding="utf-8"))
d["arbiterLane"] = "I-CORE"          # 把自己改成仲裁车道，试图拿到逐文件软拦
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "工作区改 arbiterLane 不能自授权" 1 "属于 G" "$code" "$out"

    # 本地把 wideThreshold 改成 99 想让横跨判据失效——配置同样只认 HEAD
    fresh
    python3 - <<'PY'
import json, pathlib
p = pathlib.Path("dev/parallel/parallel.json")
d = json.loads(p.read_text(encoding="utf-8"))
d["ownership"]["wideThreshold"] = 99
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    run_case_dirty "工作区改 wideThreshold 不能解除横跨拦截" I-CI 1 "横跨 3 个车道" \
        Tools/check.sh docs/design.md Src/Code/Core/Sim/Combat/DirectFire.cs
    git read-tree HEAD
    run_case_dirty "配置有未提交改动时明确提示" I-CI 1 "parallel.json 有未提交改动" \
        Tools/check.sh docs/design.md Src/Code/Core/Sim/Combat/DirectFire.cs

    # PARALLEL_CONFIG 在门禁档被忽略：车道能把它指向自己有权提交的文件（台账），里面写上
    # "arbiterLane": "<自己>"，提交后每次带上这个变量就成了仲裁车道。曾经这条是「仍然生效」。
    fresh
    mkdir -p dev/parallel/车道
    printf '{"project":"Fixture","laneDir":"dev/parallel","arbiterLane":"I-CORE","rulesFile":"车道/I-CORE.md"}\n' \
        > dev/parallel/车道/I-CORE.md
    git add dev/parallel/车道/I-CORE.md
    git commit -q -m "台账里藏了一份配置"
    git read-tree HEAD
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    out="$(PARALLEL_CONFIG=dev/parallel/车道/I-CORE.md PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" \
        && code=0 || code=$?
    check "PARALLEL_CONFIG 指向自己的文件不能自封仲裁车道" 1 "属于 G" "$code" "$out"
    check "门禁档明确说明忽略 PARALLEL_CONFIG" 1 "忽略 PARALLEL_CONFIG" "$code" "$out"

    # 钉住的配置路径生效：git config parallel.config 指向一份 HEAD 里的配置
    fresh
    mkdir -p coord2
    python3 - <<'EOF'
import json
d = json.load(open("dev/parallel/parallel.json")); d["arbiterLane"] = "I-CI"
json.dump(d, open("coord2/parallel.json", "w"), ensure_ascii=False)
EOF
    git add coord2/parallel.json
    git commit -q -m "另一份配置：仲裁车道是 I-CI"
    git config parallel.config coord2/parallel.json
    git read-tree HEAD
    run_case_dirty "git config 钉住的配置路径优先于固定位置" I-CI 0 "是仲裁车道" docs/design.md
    git config --unset parallel.config
    git read-tree HEAD
    run_case_dirty "解除钉住后回到固定位置的配置" I-CI 1 "属于 G" docs/design.md

    # 多份自证配置：把固定位置的挪走，再让两个目录各自证一份 → 拦下并指路，不能失败开放
    fresh
    git mv dev/parallel/parallel.json dev/parallel/parallel.json.bak
    mkdir -p coordA coordB
    printf '{"project":"Fixture","laneDir":"coordA"}\n' > coordA/parallel.json
    printf '{"project":"Fixture","laneDir":"coordB"}\n' > coordB/parallel.json
    git add -A
    git commit -q -m "两份自证配置"
    git read-tree HEAD
    run_case_dirty "多份自证配置时拦下并指路" I-CI 1 "install-hook" Tools/check.sh
    run_case_dirty "多份自证配置不走失败开放" I-CI 1 "!闸判不了" Tools/check.sh

    # 仲裁车道改表：提交前新行不生效并提示，提交后立即生效
    fresh
    printf '| `I-NEW2` | `Src/Code/NewArea/**` |\n' >> dev/parallel/协作规则.md
    git update-index --add --cacheinfo "100644,$blob,Src/Code/NewArea/x.cs"
    out="$(PARALLEL_LANE=I-NEW2 bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "归属表未提交时新行不生效" 1 "不属于 \`I-NEW2\`" "$code" "$out"
    check "归属表未提交时给出提示" 1 "归属表有未提交改动" "$code" "$out"
    # 只提交归属表本身：上面暂存的 NewArea/x.cs 不能被这次「发布」带走，
    # 否则下一步的索引与 HEAD 相同，判出来是「本次提交为空」。
    git read-tree HEAD
    git add dev/parallel/协作规则.md
    git commit -q -m "发布 I-NEW2 的归属"
    git read-tree HEAD
    git update-index --add --cacheinfo "100644,$blob,Src/Code/NewArea/x.cs"
    out="$(PARALLEL_LANE=I-NEW2 bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "归属表提交后新行立即生效" 0 "全部在 \`I-NEW2\` 的归属内" "$code" "$out"

    # review 是 hook 的预演，必须和它用同一个权威源，否则两者会给出互相矛盾的结论
    fresh
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    printf '| `I-CORE` | `docs/**` |\n' >> dev/parallel/协作规则.md
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" review 2>&1)" && code=0 || code=$?
    check "review 与 hook 同源：工作区改表对它也无效" 0 "属于 G" "$code" "$out"

    # lint 与 map 不做门禁，读工作区——仲裁车道要在提交前看改完之后的表
    fresh
    printf '| `I-DUP2` | `Core/Math/**` |\n' >> dev/parallel/协作规则.md
    out="$(bash "$GUARD" lint 2>&1)" && code=0 || code=$?
    check "lint 读工作区，未提交的改动也能体检" 1 "I-DUP2" "$code" "$out"

    # HEAD 里还没有归属表时要优雅退化，而不是抛 traceback 走失败开放。
    fresh
    git rm -q --cached dev/parallel/协作规则.md
    git commit -q -m "临时移除归属表"
    git read-tree HEAD
    git update-index --add --cacheinfo "100644,$blob,docs/design.md"
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "HEAD 尚无归属表时优雅退化而非 traceback" 1 "只按台账与消息文件判定" "$code" "$out"
    check "HEAD 尚无归属表时不走失败开放" 1 "!闸判不了" "$code" "$out"
    # 且不能退回工作区的表——那是唯一没有可信版本的时刻
    check "HEAD 尚无归属表时不回落工作区" 1 "!属于 G" "$code" "$out"

    grant_cases
    hooks_path_cases "$scratch"
    schema_cases
    roster_cases "$scratch"

    # 普查：初始提交里埋了一个表外源文件，必须被报出来
    fresh
    out="$(bash "$GUARD" map 2>&1)"
    if printf '%s' "$out" | grep -qF "Src/Code/Orphan/Lost.cs"; then
        echo "  OK   普查报出表外源文件"
    else
        echo "  失败 普查没报出 Src/Code/Orphan/Lost.cs"
        printf '%s\n' "$out" | sed 's/^/        /'
        failures=$((failures + 1))
    fi

    installer_cases "$scratch"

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
| `I-WEAPON` | `Core/Sim/Combat/**`、`Tests/{A,B}.cs`、`Core/Math/Fixed64.cs` |
| `I-CI` | `Tools/**`、`.github/workflows/ci.yml` |

## 5 令牌

| 令牌 | 覆盖 |
| --- | --- |
| `结构令牌` | 不该被当成车道 |
MD
        echo "// 表外" > Src/Code/Orphan/Lost.cs
        echo "# docs" > docs/README.md
        # Core/Math/ 下两个真实文件：Fixed64 被 I-WEAPON 精确点名、落在 I-CORE 的通配里，
        # 用来验证「通配主人不能静默写走别人精确点名的文件」；Vector2 只被通配覆盖，
        # 用来验证这条修正没把通配主人本来的地盘也收走。lint 需要它们真实存在。
        mkdir -p Src/Code/Core/Math
        echo "// 精确点名给 I-WEAPON" > Src/Code/Core/Math/Fixed64.cs
        echo "// 只被 I-CORE 的通配覆盖" > Src/Code/Core/Math/Vector2.cs
        git add -A
        git commit -q -m "fixture"
        install_fixture_hooks
    )
}

# 夹具只装 commit-msg，不装 pre-commit。用例都是显式调 `guard.sh hook` 的，而夹具自己的
# `git commit`（发布归属表、故意提交坏的 grants.json）不能被闸拦下。commit-msg 必须是
# install-hook 装的真那份：「动用授权时 commit-msg 钩子必须在」这条规则靠它的存在判定，
# trailer 的写入也只有让真钩子跑一次 `git commit` 才验得到。曾经夹具从没装过钩子，于是
# 「缺钩子时被拦」那几例删的是一个不存在的文件——假绿；真动用授权的用例则全部被拦。
install_fixture_hooks() {
    bash "$GUARD" install-hook >/dev/null
    rm -f "$(git rev-parse --git-dir)/hooks/pre-commit"
}

# —— core.hooksPath：门禁必须装在 git 真正执行钩子的目录里 ——
# 设了 core.hooksPath（husky、公司统一钩子、全局 ~/.gitconfig）之后 git 只看那个目录，
# .git/hooks/ 里的文件一个都不跑。install-hook 曾经写死 .git/hooks：装完显示成功、门禁从未生效，
# 和 macOS 上 readlink -f 那次是同一形状的静默失效。
hooks_path_cases() {
    local scratch="$1" out code gitdir root gcfg
    gitdir="$(git rev-parse --git-dir)"
    root="$(git rev-parse --show-toplevel)"
    # 全局作用域用 GIT_CONFIG_GLOBAL 指到 scratch 里的文件来模拟：真的 ~/.gitconfig 一个字不碰。
    gcfg="$scratch/gitconfig"

    # 判据是作用域不是目录位置。四种组合：
    # global + 绝对路径 → 本机所有仓库共用那个目录 → 拒绝
    fresh
    rm -f "$gitdir/hooks/pre-commit" "$gitdir/hooks/commit-msg"
    mkdir -p "$scratch/globalhooks"
    : > "$gcfg"
    GIT_CONFIG_GLOBAL="$gcfg" git config --global core.hooksPath "$scratch/globalhooks"
    out="$(GIT_CONFIG_GLOBAL="$gcfg" bash "$GUARD" install-hook 2>&1)" && code=0 || code=$?
    check "hooksPath：global 级绝对路径时 install-hook 拒绝" 1 "永远不会跑" "$code" "$out"
    check "hooksPath：拒绝时说出作用域" 1 "是 global 级设置" "$code" "$out"
    check "hooksPath：拒绝时给出两条出路" 1 "二选一" "$code" "$out"
    check "hooksPath：出路 1 的命令带 -C 仓库根与绝对 git-dir" 1 "git -C \"$root\" config core.hooksPath \"$(git rev-parse --absolute-git-dir)/hooks\"" "$code" "$out"
    check "hooksPath：出路 2 的钩子片段写成 if 而不是 &&" 1 "if [ -f" "$code" "$out"
    if [ -f "$gitdir/hooks/pre-commit" ] || [ -f "$scratch/globalhooks/pre-commit" ]; then
        echo "  失败 拒绝之后不该在任何一边留下钩子文件"; failures=$((failures + 1))
    else
        echo "  OK   hooksPath：拒绝之后两边都没有写钩子"
    fi

    # global + 相对路径 → git 按每个仓库各自解析，目录只属于本仓库 → 装进去，且真提交被它拦
    GIT_CONFIG_GLOBAL="$gcfg" git config --global core.hooksPath .husky
    out="$(GIT_CONFIG_GLOBAL="$gcfg" bash "$GUARD" install-hook 2>&1)" && code=0 || code=$?
    check "hooksPath：global 级相对路径时装进本仓库对应的目录" 0 "已安装 $root/.husky/pre-commit" "$code" "$out"
    check "hooksPath：说明相对路径按仓库各自解析" 0 "按仓库各自解析" "$code" "$out"
    printf '越界\n' >> docs/README.md
    out="$(GIT_CONFIG_GLOBAL="$gcfg" PARALLEL_LANE=I-CORE git commit -q -m "越界" -- docs/README.md 2>&1)" && code=0 || code=$?
    check "hooksPath：global 相对路径下装的闸在真提交时生效" 1 "属于 G" "$code" "$out"
    git checkout -q -- docs/README.md
    rm -rf .husky
    rm -f "$gcfg"

    # local + 绝对路径（仓库外）→ 这个仓库自己的决定，只影响它 → 装进去（此前按「在仓库外」被误拒）
    rm -f "$gitdir/hooks/pre-commit" "$gitdir/hooks/commit-msg"
    mkdir -p "$scratch/localhooks"
    git config core.hooksPath "$scratch/localhooks"
    out="$(bash "$GUARD" install-hook 2>&1)" && code=0 || code=$?
    check "hooksPath：local 级绝对路径（仓库外）照样装进去" 0 "已安装 $scratch/localhooks/pre-commit" "$code" "$out"
    check "hooksPath：说出是 local 级" 0 "（local，" "$code" "$out"
    printf '越界\n' >> docs/README.md
    out="$(PARALLEL_LANE=I-CORE git commit -q -m "越界" -- docs/README.md 2>&1)" && code=0 || code=$?
    check "hooksPath：local 仓库外目录里装的闸在真提交时生效" 1 "属于 G" "$code" "$out"
    git checkout -q -- docs/README.md
    rm -rf "$scratch/localhooks"

    # local + 相对路径（.husky 那种）→ 装进去
    git config core.hooksPath .husky
    out="$(bash "$GUARD" install-hook 2>&1)" && code=0 || code=$?
    check "hooksPath：local 级相对路径时装进该目录" 0 "已安装 $root/.husky/pre-commit" "$code" "$out"
    printf '越界\n' >> docs/README.md
    out="$(PARALLEL_LANE=I-CORE git commit -q -m "越界" -- docs/README.md 2>&1)" && code=0 || code=$?
    check "hooksPath：local 相对路径下装的闸在真提交时生效" 1 "属于 G" "$code" "$out"
    git checkout -q -- docs/README.md

    git config --unset core.hooksPath
    rm -rf .husky
    install_fixture_hooks
}

# —— 锚点形状：v1 平铺继续接受；v2 分 policy / runtime 两节并带 schemaVersion ——
# 夹具本身是 v1，上面全部用例就是 v1 的覆盖。这里把它转成 v2 提交，验证门禁 / 读者行为不变，
# 以及三种「策略无效」（版本比工具新、权限字段写在顶层、分节却没版本号）被拦而不是失败开放。
schema_cases() {
    local out code
    fresh
    python3 - "$HERE" <<'PY'
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
import pa_config
p = pathlib.Path("dev/parallel/parallel.json")
flat = json.loads(p.read_text(encoding="utf-8"))
p.write_text(json.dumps(pa_config.split_schema(flat), ensure_ascii=False, indent=2), encoding="utf-8")
PY
    git add dev/parallel/parallel.json && git commit -q -m "锚点改成 v2"
    git read-tree HEAD
    run_case_dirty "v2 锚点：自己的文件放行" I-CI 0 "全部在 \`I-CI\` 的归属内" Tools/check.sh
    git read-tree HEAD
    run_case_dirty "v2 锚点：越界仍拦并点名主人" I-CORE 1 "属于 G" docs/design.md
    git read-tree HEAD
    run_case_dirty "v2 锚点：硬规则仍生效" I-CORE 1 "只有 \`I-CI\` 能改" .github/workflows/ci.yml
    out="$(bash "$GUARD" lint 2>&1)" && code=0 || code=$?
    check "v2 锚点：lint 能读" 0 "不存在 canonical owner 歧义" "$code" "$out"
    out="$(PARALLEL_LANE=I-CORE bash "$HERE/a2a" brief 2>&1)" && code=0 || code=$?
    check "v2 锚点：brief 能读且硬规则来自 policy" 0 ".github/ 只有 I-CI 能改" "$code" "$out"

    # 运行参数（端口）在工作区改了不提交：门禁不该说「有未提交改动」——那不是它的事
    python3 - <<'PY'
import json, pathlib
p = pathlib.Path("dev/parallel/parallel.json")
d = json.loads(p.read_text(encoding="utf-8"))
d["runtime"].setdefault("broker", {})["port"] = 18998
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    git read-tree HEAD
    run_case_dirty "v2 锚点：只改 runtime 不提交时门禁不提示未提交" I-CI 0 "!有未提交改动" Tools/check.sh
    # 权限字段改了不提交：提示，且按 HEAD 判
    python3 - <<'PY'
import json, pathlib
p = pathlib.Path("dev/parallel/parallel.json")
d = json.loads(p.read_text(encoding="utf-8"))
d["policy"]["ownership"]["wideThreshold"] = 99
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    git read-tree HEAD
    run_case_dirty "v2 锚点：改 policy 不提交时提示且按 HEAD 判" I-CI 1 "parallel.json 有未提交改动" \
        Tools/check.sh docs/design.md Src/Code/Core/Sim/Combat/DirectFire.cs
    git checkout -q -- dev/parallel/parallel.json

    # 权限字段写在 v2 顶层：会被整个忽略、门禁静默按默认值判——所以是策略无效，拦
    python3 - <<'PY'
import json, pathlib
p = pathlib.Path("dev/parallel/parallel.json")
d = json.loads(p.read_text(encoding="utf-8"))
d["arbiterLane"] = "I-CORE"
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    git add dev/parallel/parallel.json && git commit -q -m "权限字段写错位置"
    git read-tree HEAD
    run_case_dirty "v2 锚点：权限字段写在顶层被拦而非失败开放" I-CI 1 "放进 policy" Tools/check.sh
    git read-tree HEAD
    run_case_dirty "v2 锚点：写错位置时说明这是不被接受而不是闸崩了" I-CI 1 "!闸判不了" Tools/check.sh
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "v2 锚点：写错位置时 roster 说清读不出配置" 2 "v2 的顶层只能有" "$code" "$out"

    # 锚点比工具新：拦，并要求升级工具而不是降级锚点
    fresh
    python3 - "$HERE" <<'PY'
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
import pa_config
p = pathlib.Path("dev/parallel/parallel.json")
d = pa_config.split_schema(json.loads(p.read_text(encoding="utf-8")))
d["schemaVersion"] = 99
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    git add dev/parallel/parallel.json && git commit -q -m "未来版本的锚点"
    git read-tree HEAD
    run_case_dirty "锚点 schemaVersion 比工具新时拦" I-CI 1 "比本工具支持的 2 新" Tools/check.sh
    git read-tree HEAD
    run_case_dirty "锚点比工具新时不走失败开放" I-CI 1 "!闸判不了" Tools/check.sh

    # 有分节却没版本号：两种形状不能混用
    fresh
    python3 - <<'PY'
import json, pathlib
p = pathlib.Path("dev/parallel/parallel.json")
d = json.loads(p.read_text(encoding="utf-8"))
d["runtime"] = {"tokens": ["结构令牌"]}
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    git add dev/parallel/parallel.json && git commit -q -m "混用"
    git read-tree HEAD
    run_case_dirty "有 policy / runtime 分节却没有 schemaVersion 时拦" I-CI 1 "两种形状不能混用" Tools/check.sh
    fresh
}

# —— §3.1 临时归属：授权只有提交进 HEAD 才生效，用一次就自动收回 ——
# 全部是「验证已发布状态」的用例，所以每例自己 fresh + commit + run_case_dirty（见顶部注释）。
grant_cases() {
    local out code
    # Src/Code/Orphan/Lost.cs 在夹具里是表外文件，正是 §3.1 说的那种「有缺陷却没人有权修」
    local target="Src/Code/Orphan/Lost.cs"

    fresh
    run_case_dirty "授权前：表外文件仍然拦" I-CORE 1 "不在归属表任何一行内" "$target"

    # 签发但不提交
    fresh
    bash "$GUARD" grant I-CORE "$target" --reason "I-CORE 是该机制的写者" --ref msg.md >/dev/null
    run_case_dirty "授权未提交时不生效" I-CORE 1 "不在归属表任何一行内" "$target"

    # 提交授权后放行，且不再落进「无主路径」那一段
    fresh
    bash "$GUARD" grant I-CORE "$target" --reason "I-CORE 是该机制的写者" --ref msg.md >/dev/null
    git add dev/parallel/grants.json
    git commit -q -m "批准 I-CORE 临时修改"
    git read-tree HEAD
    run_case_dirty "授权提交后放行" I-CORE 0 "全部在 \`I-CORE\` 的归属内" "$target"
    git read-tree HEAD
    run_case_dirty "被授权文件不再被当成无主路径" I-CORE 0 "!不在归属表任何一行内" "$target"

    # 消费：让真的 commit-msg 钩子补 trailer（不手写），落地之后同一张授权失效。
    # 这一步同时是 commitmsg.py 的唯一端到端验证：部分提交下它读的是 git 给 commit-msg
    # 设的那份临时索引，判「本车道 + 路径在本次提交里 + 未消费」三条同时成立才写。
    local gid msg
    gid="$(python3 -c "
import json;print(json.load(open('dev/parallel/grants.json'))['grants'][0]['id'])")"
    git read-tree HEAD
    # `git commit -- <路径>` 取的是工作区里该文件的内容，不是索引里的 blob：要真改文件。
    printf '// 修一处缺陷\n' > "$target"
    PARALLEL_LANE=I-CORE git commit -q -m "修缺陷" -- "$target" >/dev/null 2>&1   # 钩子输出走 stderr
    msg="$(git log -1 --format=%B)"
    check "commit-msg 钩子补上 Parallel-Grant trailer" 0 "Parallel-Grant: $gid" 0 "$msg"
    check "commit-msg 钩子补上 Lane trailer" 0 "Lane: I-CORE" 0 "$msg"
    git read-tree HEAD
    # 换一个内容不同的 blob：消费那次提交已经把空 blob 写进 HEAD，再暂存同一个等于没有改动
    local blob2
    blob2="$(printf '再改一次\n' | git hash-object -w --stdin)"
    git update-index --add --cacheinfo "100644,$blob2,$target"
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "用掉一次后授权自动收回" 1 "不在归属表任何一行内" "$code" "$out"

    # lint：已消费条目只提示，不影响退出码
    out="$(bash "$GUARD" lint 2>&1)" && code=0 || code=$?
    check "lint 列出已消费授权" 0 "可清理" "$code" "$out"
    check "lint 不因已消费授权而失败" 0 "" "$code" "$out"

    # 用完之后 `git commit --amend -m` 抹掉 Parallel-Grant trailer，授权不能复活：
    # 消费判据看的是「被授权车道的提交碰过该路径」（amend 时 commit-msg 仍补 Lane:），不只看那串 id。
    git read-tree HEAD    # 上一步暂存的 blob2 不能被 amend 一起带进去
    PARALLEL_LANE=I-CORE git commit --amend -q -m "改口，不带 trailer" >/dev/null 2>&1
    msg="$(git log -1 --format=%B)"
    check "amend 后 Parallel-Grant trailer 确实没了（前提）" 0 "!Parallel-Grant" 0 "$msg"
    git read-tree HEAD
    git update-index --add --cacheinfo "100644,$blob2,$target"
    out="$(PARALLEL_LANE=I-CORE bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "amend 抹掉 trailer 后授权仍算已消费" 1 "不在归属表任何一行内" "$code" "$out"

    # 别的车道在无关提交里伪造 Parallel-Grant trailer，不能把别人的授权用掉（拒绝服务）
    fresh
    bash "$GUARD" grant I-CORE "$target" --reason "给 I-CORE" --ref msg.md >/dev/null
    git add dev/parallel/grants.json
    git commit -q -m "批准"
    gid="$(python3 -c "
import json;print(json.load(open('dev/parallel/grants.json'))['grants'][0]['id'])")"
    git read-tree HEAD
    mkdir -p Tools && printf 'ci\n' > Tools/check.sh && git add Tools/check.sh
    PARALLEL_LANE=I-CI git commit -q -m "$(printf '无关提交\n\nParallel-Grant: %s\n' "$gid")" -- Tools/check.sh >/dev/null 2>&1
    check "伪造 trailer 的提交确实落地了（前提）" 0 "Parallel-Grant" 0 "$(git log -1 --format=%B)"
    git read-tree HEAD
    run_case_dirty "别的车道伪造 trailer 不能消费我的授权" I-CORE 0 "全部在 \`I-CORE\` 的归属内" "$target"

    # 共用索引留毒：I-CI 误 `git rm --cached` 了 G 的文件，再带路径提交自己的。本次提交没问题，
    # 但闸要提醒真索引里还躺着别人的暂存改动。只有真的 `git commit -- 路径` 才会设 GIT_INDEX_FILE，
    # 所以这例要装上 pre-commit 钩子跑一次真提交。
    fresh
    mkdir -p Tools && printf 'ci\n' > Tools/check.sh && git add Tools/check.sh && git commit -q -m "有 Tools/check.sh"
    git rm -q --cached docs/README.md
    printf 'ci2\n' > Tools/check.sh
    bash "$GUARD" install-hook >/dev/null
    out="$(PARALLEL_LANE=I-CI git commit -q -m "只提交自己的" -- Tools/check.sh 2>&1)" && code=0 || code=$?
    rm -f "$(git rev-parse --git-dir)/hooks/pre-commit"
    check "带路径提交放行但提醒共用索引里有别人的暂存改动" 0 "共用索引里还有 1 个不属于" "$code" "$out"
    check "提醒里点名了那个路径" 0 "docs/README.md" "$code" "$out"
    [ -f docs/README.md ] && git ls-tree HEAD docs/README.md | grep -q README \
        && echo "  OK   别人的文件没有被这次提交删掉" \
        || { echo "  失败 docs/README.md 被带走了"; failures=$((failures + 1)); }

    # 硬规则优先于授权：仲裁车道不能授出自己都没有的权限
    fresh
    bash "$GUARD" grant I-CORE ./.github/workflows/ci.yml --reason "试图越过硬规则" >/dev/null
    # 存进 JSON 的路径必须原样保留。曾经这里用 lstrip("./") 归一化，把 .github/ 吃成
    # github/，授权落在一个不存在的路径上，于是这条用例「通过」了却什么都没验证。
    out="$(python3 -c "
import json;print(json.load(open('dev/parallel/grants.json'))['grants'][0]['path'])")"
    check "授权路径不被规范化吃掉前导点" 0 ".github/workflows/ci.yml" 0 "$out"
    git add dev/parallel/grants.json
    git commit -q -m "批准（无效）"
    git read-tree HEAD
    run_case_dirty "硬规则路径上的授权无效" I-CORE 1 "只有 \`I-CI\` 能改" .github/workflows/ci.yml

    # 同一路径第二张未消费的授权：签发时就该被拒
    fresh
    bash "$GUARD" grant I-CORE "$target" --reason "先批给 I-CORE" >/dev/null
    out="$(bash "$GUARD" grant I-WEAPON "$target" --reason "抢同一个文件" 2>&1)" && code=0 || code=$?
    check "同一路径第二张授权被拒" 2 "已经有一张生效中的授权" "$code" "$out"

    # 手工塞进两张时闸要拦——签发端的检查挡不住直接编辑文件
    fresh
    bash "$GUARD" grant I-CORE "$target" --reason "第一张" >/dev/null
    python3 - "$target" <<'PY'
import json, pathlib, sys, uuid
p = pathlib.Path("dev/parallel/grants.json")
d = json.loads(p.read_text(encoding="utf-8"))
d["grants"].append({"id": str(uuid.uuid4()), "lane": "I-WEAPON",
                    "path": sys.argv[1], "reason": "手工塞的第二张", "ref": ""})
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    git add dev/parallel/grants.json
    git commit -q -m "两张授权"
    git read-tree HEAD
    run_case_dirty "同一路径多张生效授权被拦" I-CORE 1 "多张未消费的临时归属授权" "$target"
    out="$(bash "$GUARD" lint 2>&1)" && code=0 || code=$?
    check "lint 对重复授权返回失败" 1 "违反 §3.1" "$code" "$out"

    # 授权文件写坏：无效的范围只覆盖「依赖授权的提交」，不能拦所有人。
    # 这和第一批修掉的退出码缺陷同形——「G 改坏一个字符，13 个窗口停工」。
    fresh
    printf '{"version": 1, "grants": [{"lane": "I-CORE"}]}\n' > dev/parallel/grants.json
    git add dev/parallel/grants.json
    git commit -q -m "坏授权文件"
    git read-tree HEAD
    run_case_dirty "坏授权文件不影响无关车道" I-CI 0 "全部在 \`I-CI\` 的归属内" Tools/check.sh
    git read-tree HEAD
    run_case_dirty "坏授权文件下申请方被拦并被告知原因" I-CORE 1 "如果你持有" "$target"
    git read-tree HEAD
    run_case_dirty "坏授权文件不走失败开放" I-CORE 1 "!闸判不了" "$target"

    # 源头拦：谁正在把坏文件写进 HEAD 就拦谁
    fresh
    printf '{"version": 1, "grants": [{"lane": "I-CORE"}]}\n' > dev/parallel/grants.json
    git add dev/parallel/grants.json
    out="$(PARALLEL_LANE=G bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "提交坏的 grants.json 被拦" 1 "写进历史" "$code" "$out"

    # 未设车道时不套用授权：否则匿名提交能用授权，而 commit-msg 不写 trailer → 永不消费
    fresh
    bash "$GUARD" grant I-CORE "$target" --reason "给具名车道" >/dev/null
    git add dev/parallel/grants.json
    git commit -q -m "批准"
    git read-tree HEAD
    # 不套用 ⇒ 该路径仍是无主路径（未设车道时无主路径只报不拦，所以退出码是 0）
    run_case_dirty "未设车道时不套用授权" - 0 "不在归属表任何一行内" "$target"

    # 保护路径：不能把「谁能发授权」本身授出去
    fresh
    for protected in dev/parallel/grants.json dev/parallel/parallel.json dev/parallel/协作规则.md .git/config; do
        out="$(bash "$GUARD" grant I-CORE "$protected" --reason "试图夺权" 2>&1)" && code=0 || code=$?
        check "不能授权 $protected" 2 "不能授权" "$code" "$out"
    done

    # commit-msg 钩子缺失时，动用授权的那一次必须被拦
    fresh
    bash "$GUARD" grant I-CORE "$target" --reason "要用授权" >/dev/null
    git add dev/parallel/grants.json
    git commit -q -m "批准"
    git read-tree HEAD
    rm -f "$(git rev-parse --git-dir)/hooks/commit-msg"
    run_case_dirty "缺 commit-msg 钩子时动用授权被拦" I-CORE 1 "commit-msg 钩子没装" "$target"
    git read-tree HEAD
    run_case_dirty "缺 commit-msg 钩子不影响没用授权的提交" I-CI 0 "全部在 \`I-CI\` 的归属内" Tools/check.sh
    out="$(PARALLEL_LANE=I-CI bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "缺 commit-msg 钩子会被警告" 0 "commit-msg 钩子没装" "$code" "$out"

    # id 与车道号的形状校验
    fresh
    printf '{"version": 1, "grants": [{"id": "not-a-uuid", "lane": "I-CORE", "path": "x", "reason": "r"}]}\n' \
        > dev/parallel/grants.json
    git add dev/parallel/grants.json
    out="$(PARALLEL_LANE=G bash "$GUARD" hook 2>&1)" && code=0 || code=$?
    check "id 必须是 UUID" 1 "必须是 UUID" "$code" "$out"

    # 通配路径不是临时归属该干的事
    fresh
    out="$(bash "$GUARD" grant I-CORE 'Src/Code/**' --reason "整片目录" 2>&1)" && code=0 || code=$?
    check "授权路径必须精确到文件" 2 "必须精确到文件" "$code" "$out"
    out="$(bash "$GUARD" grant I-CORE "$target" 2>&1)" && code=0 || code=$?
    check "签发必须写明理由" 2 "--reason 是必填的" "$code" "$out"
    fresh
}

# —— 点名：应到 vs 实到 ——
# 这里**不起 broker**（broker 自己的行为由 broker.py --selftest 覆盖），验的是点名在
# 「实到名单拿不到」这一侧的行为：花名册怎么来、退出码怎么给、以及绝不假绿。
# 「broker 在线」那一侧靠退出码语义的对称性保证：连不上是 3，连得上才可能是 0 或 1。
roster_cases() {
    local scratch="$1" out code
    fresh

    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：broker 连不上时退出码 3" 3 "broker 不可用" "$code" "$out"
    # 花名册来自归属表，形状定义与闸共用 pa_config.ownership_rows。夹具 §5 令牌表的首列
    # 也是反引号包着的，它要是被当成车道，这里就会是 6。
    check "点名：令牌表首列不被当成车道" 3 "应到 5" "$code" "$out"
    # 最重要的一条：连不上时绝不能说「全员在岗」。一个永远报绿的检查比没有更糟，
    # 而这里报绿的代价是「没起来的窗口一直没人发现」。
    check "点名：broker 连不上时不报全员在岗" 3 "!全员在岗" "$code" "$out"
    check "点名：明说实到名单不可知" 3 "实到不可知" "$code" "$out"

    # 花名册是「归属表 ∪ 职责书」，两边不一致本身就是要报的异常。
    check "点名：归属表有行没职责书会被报出" 3 "职责/I-CORE.md" "$code" "$out"
    mkdir -p dev/parallel/职责
    : > "dev/parallel/职责/I-CORE.md"
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：补上职责书后不再报它" 3 "!职责/I-CORE.md" "$code" "$out"
    : > "dev/parallel/职责/I-GHOST.md"
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：有职责书没归属行会被报出" 3 "I-GHOST" "$code" "$out"
    check "点名：说清它提交会被闸拦" 3 "会被闸拦" "$code" "$out"
    # 职责目录里的总表与模板不是车道号，不能进花名册
    : > "dev/parallel/职责/总表.md"
    : > "dev/parallel/职责/_模板.md"
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：总表与模板不被当成车道" 3 "应到 6" "$code" "$out"

    # 应到名单必须和门禁读同一份归属表（HEAD）。曾经点名读工作区：仲裁车道加了行没提交，
    # 新车道被点成「没起来」，而真正的问题——表没提交、它提交什么都会被拦——没人说。
    # a2a brief 同一个洞：它告诉车道「能改」，门禁却拦——双重真相。
    printf '| `I-NEW` 新车道 | `Src/Code/New/**` |\n' >> dev/parallel/协作规则.md
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：工作区新加的归属行未提交时不进应到名单" 3 "应到 6" "$code" "$out"
    check "点名：说出归属表有未提交改动" 3 "表未提交" "$code" "$out"
    out="$(PARALLEL_LANE=I-NEW bash "$HERE/a2a" brief 2>&1)" && code=0 || code=$?
    check "brief：归属行未提交时不说「能改」" 0 "HEAD 里的归属表没有 I-NEW" "$code" "$out"
    check "brief：归属行未提交时不把工作区的行当成归属" 0 "!能改  \`Src/Code/New/**\`" "$code" "$out"
    check "brief：提示归属表有未提交改动" 0 "有未提交改动" "$code" "$out"
    git add dev/parallel/协作规则.md && git commit -q -m "加 I-NEW"
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：归属行提交后进入应到名单" 3 "应到 7" "$code" "$out"
    check "点名：提交后不再报表未提交" 3 "!表未提交" "$code" "$out"
    out="$(PARALLEL_LANE=I-NEW bash "$HERE/a2a" brief 2>&1)" && code=0 || code=$?
    check "brief：归属行提交后说能改" 0 "能改  \`Src/Code/New/**\`" "$code" "$out"
    check "brief：提交后不再提示未提交" 0 "!有未提交改动" "$code" "$out"

    # 只把归属表改成读 HEAD 不够：rulesFile 指向哪、laneIdPattern 认谁、arbiterLane 是谁都由
    # parallel.json 决定。工作区改了这几个权限字段没提交，brief / roster 必须仍按 HEAD。
    python3 - <<'PY'
import json, pathlib
p = pathlib.Path("dev/parallel/parallel.json")
d = json.loads(p.read_text(encoding="utf-8"))
d["arbiterLane"] = "I-NEW"                 # 车道把自己改成仲裁
d["laneIdPattern"] = r"^(G|I-NEW)$"       # 让应到名单只剩两个
d["rulesFile"] = "车道/I-NEW.md"           # 把归属表指向自己能写的文件
d.setdefault("broker", {})["port"] = 18999   # 运行参数：这个应该照工作区
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：工作区改 laneIdPattern / rulesFile 未提交时应到名单仍按 HEAD" 3 "应到 7" "$code" "$out"
    check "点名：工作区改 arbiterLane 未提交时仲裁车道仍是 HEAD 里的" 3 "G 自己处理" "$code" "$out"
    check "点名：说出配置的哪些权限字段未提交" 3 "权限字段 rulesFile、arbiterLane、laneIdPattern 有未提交改动" "$code" "$out"
    check "点名：运行参数（端口）照工作区" 3 ":18999" "$code" "$out"
    out="$(PARALLEL_LANE=I-NEW bash "$HERE/a2a" brief 2>&1)" && code=0 || code=$?
    check "brief：工作区改 arbiterLane 未提交时仍指向 HEAD 里的仲裁车道" 0 "发消息给 G 申请" "$code" "$out"
    check "brief：工作区改 rulesFile 未提交时仍按 HEAD 的归属表" 0 "能改  \`Src/Code/New/**\`" "$code" "$out"
    check "brief：提示配置权限字段未提交" 0 "权限字段" "$code" "$out"
    git checkout -q -- dev/parallel/parallel.json

    # 只比较工作区文本会漏两种情况：工作区把表删了；改动只 git add 了还没提交。
    rm dev/parallel/协作规则.md
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：工作区删掉归属表时仍按 HEAD 点名" 3 "应到 7" "$code" "$out"
    check "点名：说出工作区里已删除" 3 "工作区里已删除" "$code" "$out"
    out="$(PARALLEL_LANE=I-NEW bash "$HERE/a2a" brief 2>&1)" && code=0 || code=$?
    check "brief：工作区删掉归属表时仍按 HEAD 说能改" 0 "能改  \`Src/Code/New/**\`" "$code" "$out"
    check "brief：提示归属表在工作区已删除" 0 "工作区里已删除" "$code" "$out"
    git checkout -q -- dev/parallel/协作规则.md
    printf '| `I-STAGED` | `Src/Code/Staged/**` |\n' >> dev/parallel/协作规则.md
    git add dev/parallel/协作规则.md
    git show HEAD:dev/parallel/协作规则.md > dev/parallel/协作规则.md
    # 现在：暂存区有 I-STAGED 行，工作区与 HEAD 一致（checkout -- 会从暂存区还原，所以用 git show）
    out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
    check "点名：只暂存未提交的归属行不进应到名单" 3 "应到 7" "$code" "$out"
    check "点名：说出暂存区有未提交改动" 3 "暂存区有未提交改动" "$code" "$out"
    git reset -q -- dev/parallel/协作规则.md
    git checkout -q -- dev/parallel/协作规则.md

    # --write 写文件而不是打断回合：文件是仲裁车道「汇报但不结束回合」的唯一去处
    fresh
    bash "$GUARD" roster --write >/dev/null 2>&1 || true
    [ -f "dev/parallel/broker-state/点名.md" ] \
        && echo "  OK   点名 --write 默认写进 stateDir" \
        || { echo "  失败 点名 --write 没写出文件"; failures=$((failures + 1)); }
    grep -q "实到不可知" "dev/parallel/broker-state/点名.md" 2>/dev/null \
        && echo "  OK   写出的文件带着同一份判定" \
        || { echo "  失败 写出的文件内容不对"; failures=$((failures + 1)); }

    out="$(bash "$GUARD" roster --idle 0 2>&1)" && code=0 || code=$?
    check "点名：--idle 非正整数被拒" 2 "正整数" "$code" "$out"
    out="$(bash "$GUARD" roster --watch 0 2>&1)" && code=0 || code=$?
    check "点名：--watch 非正整数被拒" 2 "正整数" "$code" "$out"

    # —— status：给人用的入口。与 roster 必须是同一份判定，不能各判各的 ——
    fresh
    out="$(bash "$HERE/status" 2>&1)" && code=0 || code=$?
    check "status：与 roster 同一份判定、同一套退出码" 3 "实到不可知" "$code" "$out"
    check "status：连不上时说清 broker 由谁起" 3 "的窗口起" "$code" "$out"
    # 人多半不在仓库里。-C 不生效的话 pa_config 会从 cwd 找仓库根，找到的是别人的仓库
    # （或者干脆不是仓库），那时点名的结论与这个仓库无关却看不出来。
    out="$(cd / && bash "$HERE/status" -C "$tmp" 2>&1)" && code=0 || code=$?
    check "status：-C 能在仓库外指明仓库" 3 "实到不可知" "$code" "$out"
    # 站错目录是人最容易犯的错。套 DEFAULTS 往下走的话会点出「应到 0 · 实到不可知」，
    # 看起来像「这个项目没有车道」而不是「你站错地方了」。
    out="$(cd "$scratch/unconfigured" && bash "$HERE/status" 2>&1)" && code=0 || code=$?
    check "status：站在没接入的仓库里时说清楚而不是报应到 0" 2 "不是接入过 ParallelA2A 的仓库" "$code" "$out"
    out="$(bash "$HERE/status" -C "$scratch/不存在的目录" 2>&1)" && code=0 || code=$?
    check "status：-C 指向不存在的目录时报清楚" 2 "进不去" "$code" "$out"
    out="$(bash "$HERE/status" --help 2>&1)" && code=0 || code=$?
    check "status：--help 只打注释头，不漏出 set -uo" 0 "!set -uo" "$code" "$out"
    check "status：--help 讲清和点名.md 的区别" 0 "现问现答" "$code" "$out"

    # 同机另一个项目的 broker 占着这个端口。它会照常回一份 /status，拿它的车道表点名
    # 得出的是「全体没起来」——比连不上更难看出错在哪，所以必须按项目名认出来并说明白。
    # 用一个只回 /status 的桩，不起真 broker：验的是点名的判断，不是 broker 的行为。
    fresh
    local stub_port stub_pid
    python3 - "$scratch/stub.port" <<'PY' &
import http.server, json, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"project": "别人的项目", "lanes": {}, "tokens": {}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass
srv = http.server.HTTPServer(("127.0.0.1", 0), H)
open(sys.argv[1], "w").write(str(srv.server_address[1]))
srv.serve_forever()
PY
    stub_pid=$!
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        [ -s "$scratch/stub.port" ] && break
        sleep 0.3
    done
    stub_port="$(cat "$scratch/stub.port" 2>/dev/null || echo 0)"
    if [ "$stub_port" != 0 ]; then
        python3 - "$stub_port" <<'PY'
import json, pathlib, sys
p = pathlib.Path("dev/parallel/parallel.json")
d = json.loads(p.read_text(encoding="utf-8"))
d.setdefault("broker", {})["port"] = int(sys.argv[1])
p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
PY
        out="$(bash "$GUARD" roster 2>&1)" && code=0 || code=$?
        check "点名：端口上是别的项目的 broker 时认出来" 3 "另一个项目的 broker" "$code" "$out"
        check "点名：撞端口时不把别人的空车道表当成全体没起来" 3 "!没起来" "$code" "$out"
    else
        echo "  失败 点名：撞端口用例的桩没起来"
        failures=$((failures + 1))
    fi
    kill "$stub_pid" 2>/dev/null || true
    wait "$stub_pid" 2>/dev/null || true
    fresh
}

# —— 接入器：装到自定义车道目录后配置必须还能被发现，渲染出的 parallel.json 必须是合法 JSON ——
# init.py 刻意不进 TOOL_FILES，所以 copy 模式的目标仓库里没有它，那种情况下跳过。
installer_cases() {
    local scratch="$1" repo="$1/target" quoted="$1/quoted" out code
    if [ ! -f "$HERE/init.py" ]; then
        echo "  跳过 接入器用例（init.py 不在 $HERE，这是 copy 模式的目标仓库）"
        return
    fi

    mkdir -p "$repo"
    (cd "$repo" && git init -q && git config user.email selftest@parallel-a2a && git config user.name selftest)
    python3 "$HERE/init.py" "$repo" --project Demo --lane-dir coord >/dev/null 2>&1

    check "接入产物支持裸车道号启动" 0 "第一条消息只有一个已登记的车道号" 0 "$(cat "$repo/AGENTS.md")"
    check "接入产物要求会话标题使用车道号" 0 "会话标题精确设为车道号" 0 "$(cat "$repo/.cursor/rules/parallel-lane-bootstrap.mdc")"
    check "协作规则保留标题能力不可用时的降级" 0 "能力不可用或失败就静默跳过" 0 "$(cat "$repo/coord/协作规则.md")"

    out="$(cd "$repo" && python3 -c "
import sys
sys.path.insert(0, '$HERE')
import pa_config
c = pa_config.load()
print('config=%s' % (c.path.name if c.path else None))
print('laneDir=%s' % c['laneDir'])
print('rules=%s' % c.rules_file.is_file())
" 2>&1)" && code=0 || code=$?
    check "自定义 laneDir 的配置能被发现" 0 "laneDir=coord" "$code" "$out"
    check "自定义 laneDir 下归属表路径正确" 0 "rules=True" "$code" "$out"

    # 此前的表现：配置找不到 → 回落 dev/parallel → 归属表解析为空 → 每个车道每次提交都被误拦
    (cd "$repo" \
        && printf '| `I-A` | `src/**` |\n' >> coord/协作规则.md \
        && mkdir -p src && echo x > src/f.txt \
        && git add -A >/dev/null 2>&1 && git commit -q -m init >/dev/null 2>&1 \
        && echo y > src/f.txt && git add src/f.txt)
    out="$(cd "$repo" && PARALLEL_LANE=I-A bash coord/bin/guard.sh hook 2>&1)" && code=0 || code=$?
    check "自定义 laneDir 下车道提交自己的文件被放行" 0 "全部在 \`I-A\` 的归属内" "$code" "$out"

    [ -f "$repo/coord/bin/init.py" ] \
        && { echo "  失败 init.py 不该被拷进目标仓库"; failures=$((failures + 1)); } \
        || echo "  OK   init.py 没被拷进目标仓库"

    # 给人用的入口必须真的进了目标仓库，而且拷过去还是可执行的（shutil.copy2 保模式，
    # 但只有源文件本身有执行位才行——`status` 少了它，用户按文档敲就是 Permission denied）
    [ -x "$repo/coord/bin/status" ] \
        && echo "  OK   status 被拷进目标仓库且可执行" \
        || { echo "  失败 status 没进目标仓库或不可执行"; failures=$((failures + 1)); }
    out="$(cd "$repo" && bash coord/bin/status 2>&1)" && code=0 || code=$?
    check "status 在自定义 laneDir 的仓库里也能跑" 3 "实到不可知" "$code" "$out"

    mkdir -p "$quoted"
    (cd "$quoted" && git init -q)
    python3 "$HERE/init.py" "$quoted" --project 'A"B' >/dev/null 2>&1
    out="$(python3 -c "
import json, sys
sys.path.insert(0, '$HERE')
import pa_config
d = json.load(open('$quoted/dev/parallel/parallel.json'))
print('schemaVersion=%s' % d.get('schemaVersion'))
print('project=%s' % pa_config.normalize_schema(d, 'x')['project'])
print('top=%s' % ','.join(sorted(d)))
" 2>&1)" && code=0 || code=$?
    check "项目名含引号时 parallel.json 仍是合法 JSON" 0 'project=A"B' "$code" "$out"
    check "接入器渲染的是 v2 锚点（schemaVersion 2）" 0 'schemaVersion=2' "$code" "$out"
    check "v2 锚点顶层只有 schemaVersion / policy / runtime" 0 'top=policy,runtime,schemaVersion' "$code" "$out"

    out="$(python3 "$HERE/init.py" "$quoted" --arbiter 'G 主' 2>&1)" && code=0 || code=$?
    check "非法仲裁车道号被拒" 1 "不是合法车道号" "$code" "$out"
    out="$(python3 "$HERE/init.py" "$quoted" --lane-dir '../outside' 2>&1)" && code=0 || code=$?
    check "越出仓库的 lane-dir 被拒" 1 "必须是仓库内的相对路径" "$code" "$out"

    # 装在仓库子目录里 → 配置对工具不可见，必须拒绝而不是警告
    mkdir -p "$quoted/packages/foo"
    out="$(python3 "$HERE/init.py" "$quoted/packages/foo" 2>&1)" && code=0 || code=$?
    check "目标不是仓库根时拒绝并给出正确写法" 1 "--lane-dir packages/foo" "$code" "$out"

    # AGENTS.md 里出现过项目名子串不等于已接入：靠标记判断
    local mention="$1/mention"
    mkdir -p "$mention" && (cd "$mention" && git init -q)
    printf '# 须知\n\n我们评估过 ParallelA2A 并否决了它。\n' > "$mention/AGENTS.md"
    python3 "$HERE/init.py" "$mention" >/dev/null 2>&1
    out="$(cat "$mention/AGENTS.md")"
    check "AGENTS.md 只提到项目名时仍追加自举片段" 0 "ParallelA2A:bootstrap" 0 "$out"
    check "AGENTS.md 原有内容保留" 0 "并否决了它" 0 "$out"
    python3 "$HERE/init.py" "$mention" >/dev/null 2>&1
    [ "$(grep -c 'ParallelA2A:bootstrap' "$mention/AGENTS.md")" = 1 ] \
        && echo "  OK   重跑不重复追加片段" \
        || { echo "  失败 重跑后片段被追加了两次"; failures=$((failures + 1)); }

    # 无 --force 重跑不覆盖 Cursor 规则与车道 .gitignore；link → copy 需要 --force 且不再 SameFileError
    printf '\nUSER-LINE\n' >> "$mention/.cursor/rules/parallel-lane-bootstrap.mdc"
    printf 'USER-IGNORE\n' >> "$mention/dev/parallel/.gitignore"
    python3 "$HERE/init.py" "$mention" >/dev/null 2>&1
    check "无 --force 重跑保留用户改过的 Cursor 规则" 0 "USER-LINE" 0 "$(cat "$mention/.cursor/rules/parallel-lane-bootstrap.mdc")"
    check "无 --force 重跑保留用户改过的车道 .gitignore" 0 "USER-IGNORE" 0 "$(cat "$mention/dev/parallel/.gitignore")"
    local linked="$1/linked"
    mkdir -p "$linked" && (cd "$linked" && git init -q)
    python3 "$HERE/init.py" "$linked" --mode link >/dev/null 2>&1
    out="$(python3 "$HERE/init.py" "$linked" --mode copy 2>&1)" && code=0 || code=$?
    check "link 装过的仓库无 --force 改 copy 时保留链接" 0 "保留已有符号链接" "$code" "$out"
    out="$(python3 "$HERE/init.py" "$linked" --mode copy --force 2>&1)" && code=0 || code=$?
    check "link → copy 加 --force 不再 SameFileError" 0 "拆掉符号链接" "$code" "$out"
    [ -f "$linked/dev/parallel/bin/a2a" ] && [ ! -L "$linked/dev/parallel/bin" ] \
        && echo "  OK   改成 copy 后 bin 是真目录" \
        || { echo "  失败 改成 copy 后 bin 不是真目录"; failures=$((failures + 1)); }
}

main "$@"
