#!/usr/bin/env bash
# 归属闸入口。判定逻辑在 ownership.py，这里负责失败开放、钩子安装与自检。
#
#   guard.sh review          体检共用暂存区（默认；只报不拦）
#   guard.sh verify          review + 跑 parallel.json 里的 verifyCommand（提交前手动跑这条）
#   guard.sh hook            按「本次提交」判并拦截（.git/hooks/pre-commit 用这一档）
#   guard.sh map             普查全仓：每个车道占多少文件、有没有源文件掉在归属表外
#   guard.sh install-hook    把 hook 档装成 .git/hooks/pre-commit（共用目录只有一份，装一次全体生效）
#   guard.sh selftest        在临时仓库里自检闸本身（不碰真实索引与工作区）
#
# 为什么要它：全部窗口共用一个工作目录，因此也共用一个 git index。乙方 `git add 自己一个文件`
# 再 `git commit`，提交的是整个 index——甲方几秒前 stage 的东西会一起走。协作规则 §8 要求
# `git commit -- <显式路径>`，那只约束提交方不多拿，挡不住忘了写路径的那一次；钩子挡得住。
#
# 逃生口 PARALLEL_GUARD=off——一道会把人锁在门外又没人能开门的闸比没有闸更糟。
set -euo pipefail

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"

main() {
    local mode="${1:-review}"
    case "$mode" in
        review|hook|map) ownership_gate "$mode" ;;
        verify)          ownership_gate review && run_verify ;;
        install-hook)    install_hook ;;
        selftest)        exec bash "$HERE/selftest.sh" ;;
        -h|--help|help)  sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' ;;
        *) echo "guard.sh: 未知模式 $mode（review|verify|hook|map|install-hook|selftest）" >&2; return 2 ;;
    esac
}

# 失败开放：闸自己崩了（解析异常、python 缺失、归属表被重排）绝不能把全体窗口锁在门外。
# 只有「明确判定为越界」这一种情况才拦：退出码 0 放行、1 拦截、其余都放行并报警。
ownership_gate() {
    local mode="$1" code
    if [ "${PARALLEL_GUARD:-on}" = "off" ]; then
        echo "==> ownership-gate：已被 PARALLEL_GUARD=off 关闭"
        return 0
    fi
    set +e
    python3 "$HERE/ownership.py" "$mode" "${PARALLEL_LANE:-}"
    code=$?
    set -e
    case "$code" in
        0) return 0 ;;
        1) return 1 ;;
        141) return 0 ;;   # 128+SIGPIPE：输出被 `| head` 提前关掉，不是闸出问题
        *)
            echo "==> ownership-gate：闸自身出错（退出码 $code），本次放行。请报给归属闸的维护车道。" >&2
            return 0
            ;;
    esac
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
    local hook root rel
    root="$(git rev-parse --show-toplevel)"
    hook="$(git rev-parse --git-dir)/hooks/pre-commit"
    # 钩子里写相对仓库根的路径：闸随仓库一起被 clone / 搬家时不用重装。
    # HERE 不在仓库里（例如直接用 ParallelA2A 库目录）时退回绝对路径。
    case "$HERE" in
        "$root"/*) rel="\$(git rev-parse --show-toplevel)/${HERE#"$root"/}" ;;
        *)         rel="$HERE" ;;
    esac
    mkdir -p "$(dirname "$hook")"
    if [ -f "$hook" ] && ! grep -q "ParallelA2A" "$hook"; then
        echo "已有一个不是 ParallelA2A 装的 pre-commit 钩子：$hook" >&2
        echo "请手动在其中加入一行：  bash \"$rel/guard.sh\" hook || exit 1" >&2
        return 1
    fi
    cat > "$hook" <<HOOKEOF
#!/usr/bin/env bash
# 由 ParallelA2A guard.sh install-hook 生成。只跑归属闸：钩子要快，项目校验用 guard.sh verify 手动跑。
exec bash "$rel/guard.sh" hook
HOOKEOF
    chmod +x "$hook"
    echo "已安装 $hook"
    echo "钩子在共用工作目录里只有一份，装一次全体窗口生效。"
    echo "生效前提：提交时的 shell 里 export PARALLEL_LANE=<车道号>（a2a 用的是同一个变量）。"
}

main "$@"
