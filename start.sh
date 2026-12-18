#!/usr/bin/env bash
# 启动网页版 (macOS / Linux)。参数会传给 server.py, 例如 ./start.sh --port 9000
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "还没安装运行环境, 请先运行 ./install.sh" >&2
  exit 1
fi
exec .venv/bin/python server.py "$@"
