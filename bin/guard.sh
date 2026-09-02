#!/usr/bin/env bash
# 归属闸入口。判定逻辑在 ownership.py，这里负责失败开放、钩子安装与自检。
#
#   guard.sh review          体检共用暂存区（默认；只报不拦）
#   guard.sh verify          review + 跑 parallel.json 里的 verifyCommand（提交前手动跑这条）
#   guard.sh hook            按「本次提交」判并拦截（.git/hooks/pre-commit 用这一档）
#   guard.sh map             普查全仓：每个车道占多少文件、有没有源文件掉在归属表外
#   guard.sh lint            体检归属表与授权文件：报出没有唯一 canonical owner 的文件
#   guard.sh grant           签发 §3.1 临时归属（仲裁车道用；写工作区，提交后才生效）
#   guard.sh commit-msg <f>  commit-msg 钩子：补 Lane: 与 Parallel-Grant: trailer
#   guard.sh install-hook    装 pre-commit 与 commit-msg 两个钩子（共用目录只有一份，装一次全体生效）
#   guard.sh selftest        在临时仓库里自检闸本身（不碰真实索引与工作区）
#
# 为什么要它：全部窗口共用一个工作目录，因此也共用一个 git index。乙方 `git add 自己一个文件`
# 再 `git commit`，提交的是整个 index——甲方几秒前 stage 的东西会一起走。协作规则 §8 要求
# `git commit -- <显式路径>`，那只约束提交方不多拿，挡不住忘了写路径的那一次；钩子挡得住。
#
# 逃生口 PARALLEL_GUARD=off——一道会把人锁在门外又没人能开门的闸比没有闸更糟。
set -euo pipefail

# 不用 readlink -f：macOS 自带的 BSD readlink 没有 -f，失败被内层 $(...) 吞掉后 dirname 得到 "."，
# HERE 就成了当前目录，python3 "$HERE/ownership.py" 找不到文件，闸按「闸判不了」放行——静默失效。
# dirname + cd + pwd 对 copy 和 link（bin 目录本身是符号链接）两种模式都能找到兄弟文件。
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

main() {
    local mode="${1:-review}"
    case "$mode" in
        review|hook|map|lint) ownership_gate "$mode" ;;
        grant)           shift; exec python3 "$HERE/grant.py" "$@" ;;
        commit-msg)      shift; exec python3 "$HERE/commitmsg.py" "$@" ;;
        verify)          ownership_gate review && run_verify ;;
        install-hook)    install_hook ;;
        selftest)        exec bash "$HERE/selftest.sh" ;;
        -h|--help|help)  sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' ;;
        *) echo "guard.sh: 未知模式 $mode（review|verify|hook|map|lint|grant|commit-msg|install-hook|selftest）" >&2; return 2 ;;
    esac
}

# 失败开放：闸自己崩了（解析异常、python 缺失、归属表被重排）绝不能把全体窗口锁在门外。
#
# 只有 ownership.py 明确判定为不合规时才拦，而那有且只有一个退出码：10。
# 1 **不是**判定结果——它是 Python 未捕获异常的默认码（配置 JSON 写坏、正则非法、
# ownership.py 被改出语法错误都返回 1）。这里曾经把 1 当成「拦截」，于是仲裁车道改坏
# 一个字符，全体窗口的每次提交都被拦，而输出是一段 traceback：设计原理 §8 里那条
# 不可动摇的「失败开放」实际上从未成立。同类的还有 127（python3 不在 PATH）、
# 141（128+SIGPIPE，输出被 `| head` 提前关掉）。全部归入「闸判不了」这一档。
ownership_gate() {
    local mode="$1" code
    if [ "${PARALLEL_GUARD:-on}" = "off" ]; then
        echo "==> ownership-gate：已被 PARALLEL_GUARD=off 关闭"
        return 0
    fi
    [ "$mode" = hook ] && warn_missing_commit_msg_hook
    set +e
    python3 "$HERE/ownership.py" "$mode" "${PARALLEL_LANE:-}"
    code=$?
    set -e
    case "$code" in
        0)  return 0 ;;
        10) return 1 ;;
        141) return 0 ;;
        *)
            echo "==> ownership-gate：闸判不了（退出码 $code），本次放行。" >&2
            echo "    这不是「你越界了」，是闸自身出错——多半是 parallel.json 或归属表被改坏、" >&2
            echo "    或者 python3 不可用。别去改提交路径，把这段报给归属闸的维护车道。" >&2
            return 0
            ;;
    esac
}

# 只装了 pre-commit 的仓库（0.1.1 之前装的）：`Parallel-Grant:` trailer 不会写入，
# 于是临时归属授权用完也不收回，发出去一张就是永久授权。靠 CHANGELOG 通知等于没通知，
# 让每一次提交都把它说出来。不拦——没用授权的提交只是少一行 Lane:，
# 真正在用授权的那一次由归属闸拦（它知道这次用没用）。
warn_missing_commit_msg_hook() {
    local hook
    hook="$(git rev-parse --git-dir 2>/dev/null)/hooks/commit-msg" || return 0
    if [ ! -f "$hook" ] || ! grep -q ParallelA2A "$hook" 2>/dev/null; then
        echo "==> ownership-gate：commit-msg 钩子没装。Lane: 与 Parallel-Grant: trailer 不会写入，" >&2
        echo "    临时归属授权用完也不会收回。补装：bash \"$HERE/guard.sh\" install-hook" >&2
    fi
}

run_verify() {
    local root cmd
    root="$(git rev-parse --show-toplevel)"
    cmd="$(python3 - "$HERE" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import pa_config
print(pa_config.load().data.get("verifyCommand") or "")
PY
)"
    if [ -z "$cmd" ]; then
        echo "==> verify：parallel.json 未配置 verifyCommand，跳过项目校验"
        return 0
    fi
    echo "==> verify：$cmd"
    (cd "$root" && bash -c "$cmd")
}

install_hook() {
    local root rel hookdir
    root="$(git rev-parse --show-toplevel)"
    hookdir="$(git rev-parse --git-dir)/hooks"
    # 钩子里写相对仓库根的路径：闸随仓库一起被 clone / 搬家时不用重装。
    # HERE 不在仓库里（例如直接用 ParallelA2A 库目录）时退回绝对路径。
    case "$HERE" in
        "$root"/*) rel="\$(git rev-parse --show-toplevel)/${HERE#"$root"/}" ;;
        *)         rel="$HERE" ;;
    esac
    mkdir -p "$hookdir"

    write_hook pre-commit "$hookdir/pre-commit" "$rel" \
        '# 只跑归属闸：钩子要快，项目校验用 guard.sh verify 手动跑。' \
        "exec bash \"$rel/guard.sh\" hook" || return 1
    # commit-msg 不是可选的：`Parallel-Grant:` trailer 是 §3.1 临时归属的消费凭据，
    # 而 pre-commit 看不到最终提交信息。少了它，用掉的授权永远不会自动收回。
    write_hook commit-msg "$hookdir/commit-msg" "$rel" \
        '# 补 Lane: 与 Parallel-Grant: trailer。它永不失败——补元数据不该挡住提交。' \
        "exec bash \"$rel/guard.sh\" commit-msg \"\$1\"" || return 1

    pin_config "$root"

    echo "钩子在共用工作目录里只有一份，装一次全体窗口生效。"
    echo "生效前提：提交时的 shell 里 export PARALLEL_LANE=<车道号>（a2a 用的是同一个变量）。"
}

# 把当前发现的 parallel.json 路径钉进 .git/config，门禁档从 HEAD 读它。
# 不钉的话闸只能靠固定位置和「自证」规则找配置，而自证的文件任何车道都能在自己地盘里提交一份。
pin_config() {
    local root="$1" rel
    rel="$(python3 - "$HERE" "$root" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import pa_config
cfg = pa_config.load(Path(sys.argv[2]))
if cfg.path is not None:
    try:
        print(cfg.path.resolve().relative_to(Path(sys.argv[2]).resolve()).as_posix())
    except ValueError:
        pass
PY
)"
    if [ -n "$rel" ]; then
        git -C "$root" config parallel.config "$rel"
        echo "已把配置路径钉进 git config parallel.config = $rel（门禁档从 HEAD 读这一份）"
    else
        echo "未找到 parallel.json，没有钉配置路径；先接入再重跑 install-hook。" >&2
    fi
}

# write_hook <名字> <路径> <rel> <说明行> <执行行>
write_hook() {
    local name="$1" path="$2" rel="$3" note="$4" body="$5"
    if [ -f "$path" ] && ! grep -q "ParallelA2A" "$path"; then
        echo "已有一个不是 ParallelA2A 装的 $name 钩子：$path" >&2
        echo "请手动在其中加入一行：  $body" >&2
        return 1
    fi
    cat > "$path" <<HOOKEOF
#!/usr/bin/env bash
# 由 ParallelA2A guard.sh install-hook 生成。
$note
$body
HOOKEOF
    chmod +x "$path"
    echo "已安装 $path"
}

main "$@"
