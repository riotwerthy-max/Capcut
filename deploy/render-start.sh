#!/bin/sh
mkdir -p /app/data/assets
cp -rn /app/assets/. /app/data/assets/ 2>/dev/null || true
exec python bot.py
