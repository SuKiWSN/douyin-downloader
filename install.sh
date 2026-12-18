#!/usr/bin/env bash
# 一键安装运行环境 (macOS / Linux)
#   ./install.sh            # 正常安装
#   ./install.sh --mirror   # 国内网络: pip 用清华镜像, 浏览器从 npmmirror 下载
set -euo pipefail
cd "$(dirname "$0")"

MIRROR=0
for arg in "$@"; do
  case "$arg" in
    --mirror|-m) MIRROR=1 ;;
    -h|--help) sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  esac
done

say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- 1. 找 Python 3.9+ ----------
PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3.9 python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  if [ "$(uname)" = "Darwin" ]; then
    die "没找到 Python 3.9+。请先安装: brew install python  (或到 https://www.python.org/downloads/ 下载)"
  else
    die "没找到 Python 3.9+。请先安装, 例如 Ubuntu/Debian: sudo apt install python3 python3-venv"
  fi
fi
say "使用 $("$PY" --version 2>&1) ($PY)"

# ---------- 2. 建虚拟环境 ----------
if [ ! -x .venv/bin/python ]; then
  say "创建虚拟环境 .venv"
  "$PY" -m venv .venv || die "创建虚拟环境失败。Ubuntu/Debian 需要先: sudo apt install python3-venv"
fi
VPY=.venv/bin/python

# ---------- 3. 装依赖 ----------
PIP_ARGS=()
if [ "$MIRROR" = 1 ]; then
  PIP_ARGS=(-i https://pypi.tuna.tsinghua.edu.cn/simple)
  export PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright
  say "使用国内镜像"
fi
say "安装 Python 依赖 (playwright, pillow)"
"$VPY" -m pip install --upgrade pip "${PIP_ARGS[@]+"${PIP_ARGS[@]}"}" >/dev/null
"$VPY" -m pip install -r requirements.txt "${PIP_ARGS[@]+"${PIP_ARGS[@]}"}"

# ---------- 4. 浏览器 ----------
say "检查浏览器"
if "$VPY" check_env.py chrome >/dev/null 2>&1; then
  say "找到 Google Chrome, 直接用它"
else
  say "没找到 Google Chrome, 下载 Playwright 自带的 Chromium (约 150MB)"
  "$VPY" -m playwright install chromium
  if ! "$VPY" check_env.py >/dev/null; then
    if [ "$(uname)" = "Linux" ]; then
      warn "Chromium 启动失败, 通常是缺系统库。请运行下面这条 (需要 sudo), 然后重新执行 ./install.sh:"
      echo "    sudo $VPY -m playwright install-deps chromium"
      exit 1
    fi
    die "浏览器启动失败, 请安装 Google Chrome 后重试: https://www.google.com/chrome/"
  fi
fi

chmod +x start.sh 2>/dev/null || true
echo
say "安装完成! 运行 ./start.sh 启动网页版 (会自动打开 http://127.0.0.1:8765)"
