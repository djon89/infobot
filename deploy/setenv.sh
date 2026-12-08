#!/usr/bin/env bash
# Изменить настройку бота на сервере и перезапустить его одной командой:
#   cd /opt/infobot && bash deploy/setenv.sh ANTHROPIC_API_KEY
# Значение спросит отдельно и не покажет на экране (секреты не попадут в историю команд).
# Можно и сразу со значением:  bash deploy/setenv.sh ANTHROPIC_MODEL_FREE claude-haiku-5-5
set -euo pipefail
cd "$(dirname "$0")/.."
[ $# -ge 1 ] || { echo "Использование: bash deploy/setenv.sh ИМЯ_НАСТРОЙКИ [значение]"; exit 1; }
key="$1"
if ! [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
  case "$key" in
    sk-or-*) guess="OPENROUTER_API_KEY" ;;
    sk-ant-*) guess="ANTHROPIC_API_KEY" ;;
    *) guess="ИМЯ_НАСТРОЙКИ" ;;
  esac
  echo "Похоже, вы вставили само значение вместо имени настройки — ничего не сохранено."
  echo "Сначала команда с ИМЕНЕМ, ключ скрипт спросит следующим шагом:"
  echo "  bash deploy/setenv.sh $guess"
  [ "$guess" != "ИМЯ_НАСТРОЙКИ" ] && echo "Ключ остался в истории команд — удалить её: history -c"
  exit 1
fi
if [ $# -ge 2 ]; then
  val="$2"
else
  read -r -s -p "Значение для $key (ввод не отображается): " val < /dev/tty; echo
fi
[ -f .env ] || { echo "Нет файла .env — сначала установите бота (install.sh)"; exit 1; }
KEY="$key" VAL="$val" python3 - <<'PY'
import os
key, val = os.environ["KEY"], os.environ["VAL"].strip()
lines = open(".env").read().splitlines()
out, done = [], False
for line in lines:
    if line.split("=", 1)[0] == key:
        out.append(f"{key}={val}")
        done = True
    else:
        out.append(line)
if not done:
    out.append(f"{key}={val}")
open(".env", "w").write("\n".join(out) + "\n")
PY
chmod 600 .env
echo "Сохранено: $key. Перезапускаю бота…"
docker compose up -d
echo "Готово. Проверьте в боте: /admin"
