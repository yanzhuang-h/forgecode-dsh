#!/usr/bin/env bash
# Local convenience entry point. Invoke via Bash in the installed Linux checkout.
set +x
set -euo pipefail
umask 077
unset DEEPSEEK_API_KEY PYTHONPATH PYTHONHOME
cd -- "$(dirname -- "$0")/.."
cli="$PWD/.venv/bin/forgecode-dsh"
if [[ ! -t 0 || ! -t 1 ]]; then echo '请使用交互式 Linux 终端。' >&2; exit 2; fi
if [[ ! -x "$cli" ]]; then echo '请先在项目 .venv 中安装 ForgeCode。' >&2; exit 2; fi
if [[ "$("$cli" --version)" != "forgecode-dsh 1.0.0" ]]; then
    echo '请先在项目 .venv 中安装 ForgeCode 1.0.0。' >&2
    exit 2
fi
"$cli" eval list >/dev/null
printf '%s\n' 'ForgeCode v1.0.0 | DeepSeek 官方 API | 真实调用会计费' \
  '仅发送合成项目、测试信息和修复对话。每个试次最多尝试修复一次，可能产生多个请求。' \
  '请逐次检查 edit 和 write，输入 y 仅允许当前操作。pytest 会在本机执行已批准的代码，失败的新测试可能在合成参考实现上再执行一次。'
if (( $# )); then
    if (( $# != 1 )) || [[ ! "$1" =~ ^live-v100-[0-9]{8}-[0-9]{6}-[0-9]+$ ]]; then
        echo '续跑时仅提供运行目录的末级名称。' >&2
        exit 2
    fi
    out="$PWD/runs/$1"
    "$cli" eval report "$out"
    read -r -p '继续未记录的试次，已中断的请求可能重复计费。继续吗 [y/N] ' answer
    [[ "$answer" == y ]] || exit 0
    args=(resume "$out")
else
    printf '%s\n' '新版按 75% 的完整回读概率假设选择返回量，实际回读与计时见报告。' \
      '1  4 次 · Flash，中等文件，原生与新版各 2 次，第二轮反序' \
      '2 12 次 · Flash，短中长三档，原生与新版各 2 次，第二轮反序' \
      '3  1 次 · Flash，中等文件，仅原生，单独排查首步等待' \
      '4  6 次 · Flash，中等文件，原生与新旧自适应各 2 次' \
      '5 16 次 · Flash，原四题，原生与新版各 2 次' \
      '6  4 次 · Flash，超时换算，原生与测试自检各 2 次，第二轮反序' \
      '7  1 次 · Flash，超时换算，仅测试自检（单次冒烟）' \
      '测试自检使用独立提示词。静态检查拦截的草稿无需审批，重新提议仍要审批。'
    read -r -p '选择方案，直接回车取消 > ' choice
    out="$PWD/runs/live-v100-$(date +%Y%m%d-%H%M%S)-$$"
    args=(run --out "$out" --model deepseek-flash --policy native --max-attempts 1 --timeout 300)
    case "$choice" in
        1) args+=(--case timeout-units --policy adaptive-v2 --repeats 2) ;;
        2) args+=(--length-sweep --policy adaptive-v2 --repeats 2) ;;
        3) args+=(--case timeout-units --repeats 1) ;;
        4) args+=(--case timeout-units --policy adaptive --policy adaptive-v2 --repeats 2) ;;
        5) args+=(--policy adaptive-v2 --repeats 2) ;;
        6) args+=(--case timeout-units --policy self-check --repeats 2) ;;
        7) args=(run --out "$out" --model deepseek-flash --policy self-check --case timeout-units --max-attempts 1 --timeout 300 --repeats 1) ;;
        *) echo '未发送请求。'; exit 0 ;;
    esac
fi
trap 'unset DEEPSEEK_API_KEY' EXIT
IFS= read -r -s -p '输入本次 DeepSeek API Key 并回车（不回显，直接回车退出）> ' DEEPSEEK_API_KEY
printf '\n'
if [[ -z "$DEEPSEEK_API_KEY" ]]; then echo '未发送请求。'; exit 0; fi
if [[ "$DEEPSEEK_API_KEY" =~ [[:space:]] ]]; then echo '密钥中含有空白字符，已取消。' >&2; exit 2; fi
printf '运行目录 %s\n中断后续跑命令（PowerShell）\nwsl.exe -d Ubuntu -- bash "%s/scripts/eval_live.sh" %s\n' "$out" "$PWD" "$(basename -- "$out")"
rc=0
export DEEPSEEK_API_KEY
"$cli" eval "${args[@]}" --send-to-deepseek --trust-tests || rc=$?
unset DEEPSEEK_API_KEY
if [[ -f "$out/index.html" ]]; then printf '报告 %s/index.html\n' "$out"; fi
exit "$rc"
