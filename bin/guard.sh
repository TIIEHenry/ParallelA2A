#!/usr/bin/env bash
# 归属闸入口。判定逻辑在 ownership.py，这里负责失败开放、钩子安装与自检。
#
#   guard.sh review          体检共用暂存区（默认；只报不拦）
#   guard.sh verify          review + 跑 parallel.json 里的 verifyCommand（提交前手动跑这条）
#   guard.sh hook            按「本次提交」判并拦截（.git/hooks/pre-commit 用这一档）
#   guard.sh map             普查全仓：每个车道占多少文件、有没有源文件掉在归属表外
#   guard.sh lint            体检归属表与授权文件：报出没有唯一 canonical owner 的文件
#   guard.sh roster          点名：应到 vs 实到，谁没起来、谁停了、谁卡在哪（仲裁车道每轮跑）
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
        # 点名不是闸：它的退出码回答「要不要打扰用户」（0 不用 / 1 要 / 3 broker 不可用），
        # 所以不能走 ownership_gate 那套「非 10 即放行」的失败开放映射。
        roster)          shift; exec python3 "$HERE/roster.py" "$@" ;;
        grant)           shift; exec python3 "$HERE/grant.py" "$@" ;;
        commit-msg)      shift; exec python3 "$HERE/commitmsg.py" "$@" ;;
        verify)          ownership_gate review && run_verify ;;
        install-hook)    install_hook ;;
        selftest)        exec bash "$HERE/selftest.sh" ;;
        -h|--help|help)  sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' ;;
        *) echo "guard.sh: 未知模式 $mode（review|verify|hook|map|lint|roster|grant|commit-msg|install-hook|selftest）" >&2; return 2 ;;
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
    hook="$(hooks_dir 2>/dev/null)/commit-msg" || return 0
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

# git 实际执行钩子的目录（绝对路径）。不能写死 .git/hooks：设了 core.hooksPath（husky、公司统一钩子、
# 全局 ~/.gitconfig 都会设）时 git 只看那个目录，.git/hooks/ 里的文件一个都不会跑。
# `git rev-parse --git-path hooks` 会替我们解析 hooksPath 的相对、绝对与 ~ 三种写法。
hooks_dir() {
    local root p
    root="$(git rev-parse --show-toplevel)" || return 1
    p="$(git -C "$root" rev-parse --git-path hooks)" || return 1
    case "$p" in
        /*) printf '%s\n' "$p" ;;
        *)  printf '%s/%s\n' "$root" "$p" ;;
    esac
}

# core.hooksPath 是在哪一级设的：local / worktree / global / system / command。
# git ≥ 2.26 有 --show-scope；更老的版本从 --show-origin 的文件路径推。
hooks_path_scope() {
    local root="$1" scope origin gitdir
    scope="$( { git -C "$root" config --show-scope --get core.hooksPath 2>/dev/null || true; } | cut -f1)"
    if [ -n "$scope" ]; then
        printf '%s\n' "$scope"
        return
    fi
    origin="$( { git -C "$root" config --show-origin --get core.hooksPath 2>/dev/null || true; } | cut -f1)"
    gitdir="$(git -C "$root" rev-parse --absolute-git-dir 2>/dev/null || true)"
    case "$origin" in
        "command line"*)                       echo command ;;
        file:"$gitdir"/*|file:.git/*)          echo local ;;
        file:/etc/*)                           echo system ;;
        file:*)                                echo global ;;
        *)                                     echo unknown ;;
    esac
}

install_hook() {
    local root rel hookdir hooks_path scope origin anchor gitdir
    root="$(git rev-parse --show-toplevel)"
    hookdir="$(hooks_dir)"
    anchor="$(config_rel "$root")"
    hooks_path="$(git -C "$root" config --get core.hooksPath 2>/dev/null || true)"
    if [ -n "$hooks_path" ]; then
        scope="$(hooks_path_scope "$root")"
        origin="$( { git -C "$root" config --show-origin --get core.hooksPath 2>/dev/null || true; } | cut -f1)"
        # 判据是**作用域**，不是目录在不在仓库里：
        # - local / worktree 是这个仓库自己的决定，指到哪都只影响它，装进去；
        # - global / system 若是相对路径，git 会按每个仓库各自解析（.husky 那种），解析出来的目录只属于
        #   本仓库，装进去也只影响它；
        # - global / system 且是绝对路径，那个目录被本机所有仓库共用：装进 .git/hooks 等于没装（git 不看），
        #   装进那个目录又会让每个仓库的提交都跑这道闸——不在接入仓库里的 guard.sh hook 只会「闸判不了、
        #   放行」并吵一遍。两条路都不对，拒绝并把选择摆给人。
        case "$scope:$hooks_path" in
            local:*|worktree:*)
                echo "==> core.hooksPath=$hooks_path（$scope，$origin）：git 只执行 $hookdir 里的钩子，装进那里。"
                ;;
            global:/*|system:/*|global:~*|system:~*|unknown:/*|unknown:~*|command:/*|command:~*)
                gitdir="$(git -C "$root" rev-parse --absolute-git-dir)"
                echo "install-hook：core.hooksPath=$hooks_path 是 $scope 级设置（$origin），本机所有仓库共用 $hookdir。" >&2
                echo "  git 只执行那个目录里的钩子，装进 .git/hooks/ 的归属闸永远不会跑——装完显示成功、门禁从未生效。" >&2
                echo "  二选一：" >&2
                echo "  1. 让本仓库单独用默认钩子目录（代价：那套全局钩子对本仓库不再生效），然后重跑本命令：" >&2
                echo "       git -C \"$root\" config core.hooksPath \"$gitdir/hooks\"" >&2
                echo "  2. 保留全局钩子，自己在 $hookdir/pre-commit 与 commit-msg 里各加一段（有策略锚点的仓库才执行，别的仓库不受影响；" >&2
                echo "     要写成 if，不能写 [ … ] && …——那样在没有锚点的仓库里钩子会以非零退出、拦住所有提交）：" >&2
                echo "       if [ -f \"\$(git rev-parse --show-toplevel)/${anchor:-dev/parallel/parallel.json}\" ]; then bash \"$HERE/guard.sh\" hook || exit 1; fi              # pre-commit" >&2
                echo "       if [ -f \"\$(git rev-parse --show-toplevel)/${anchor:-dev/parallel/parallel.json}\" ]; then bash \"$HERE/guard.sh\" commit-msg \"\$1\"; fi   # commit-msg" >&2
                return 1
                ;;
            *)
                echo "==> core.hooksPath=$hooks_path 是 $scope 级设置（$origin），但是相对路径、按仓库各自解析：本仓库对应 $hookdir，装进那里。"
                ;;
        esac
    fi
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
    rel="$(config_rel "$root")"
    if [ -n "$rel" ]; then
        git -C "$root" config parallel.config "$rel"
        echo "已把配置路径钉进 git config parallel.config = $rel（门禁档从 HEAD 读这一份）"
    else
        echo "未找到 parallel.json，没有钉配置路径；先接入再重跑 install-hook。" >&2
    fi
}

# 当前发现的 parallel.json 相对仓库根的路径；找不到或不在仓库内则输出空串。
config_rel() {
    python3 - "$HERE" "$1" <<'PY'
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
