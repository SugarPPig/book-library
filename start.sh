#!/bin/zsh
# 藏书楼启动脚本：后台运行，日志写 server.log，Ctrl+C 停止
cd "$(dirname "$0")"
echo "启动藏书楼 … http://127.0.0.1:${PORT:-8765}"
exec python3 server.py
