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
    *:TEST:*|*:LIVE:*) guess="PAYMENT_TOKEN" ;;
    *) guess="ИМЯ_НАСТРОЙКИ" ;;
  esac
  echo "Похоже, вы вставили само значение вместо имени настройки — ничего не сохранено."
  echo "Сначала команда с ИМЕНЕМ, ключ скрипт спросит следующим шагом:"
  echo "  bash deploy/setenv.sh $guess"
  [ "$guess" != "ИМЯ_НАСТРОЙКИ" ] && echo "Ключ остался в истории команд — удалить её: history -c"
  exit 1
fi
lower=$(echo "$key" | tr 'A-Z' 'a-z')
if ! grep -Eq "^    ${lower}: " app/config.py; then
  echo "Бот не знает настройку $key — возможно, опечатка. Ничего не сохранено."
  echo "Пример правильной команды: bash deploy/setenv.sh OPENROUTER_API_KEY"
  exit 1
fi
if [ $# -ge 2 ]; then
  val="$2"
else
  read -r -s -p "Значение для $key (ввод не отображается): " val < /dev/tty; echo
fi
val="${val#"${val%%[![:space:]]*}"}"; val="${val%"${val##*[![:space:]]}"}"   # пробелы по краям
if [ -z "$val" ] && [ $# -lt 2 ]; then
  echo "Пусто — ключ не вставился. Ничего не сохранено, запустите команду ещё раз и вставьте ключ"
  echo "(в окне сервера вставка — правой кнопкой мыши или Ctrl+Shift+V)."
  exit 1
fi
case "$key:$val" in
  OPENROUTER_API_KEY:sk-or-*|ANTHROPIC_API_KEY:sk-ant-*) ;;
  OPENROUTER_API_KEY:*) echo "Ключ OpenRouter должен начинаться с sk-or- — проверьте, что скопировали его целиком. Ничего не сохранено."; exit 1 ;;
  ANTHROPIC_API_KEY:*) echo "Ключ Claude API должен начинаться с sk-ant- — проверьте, что скопировали его целиком. Ничего не сохранено."; exit 1 ;;
  PAYMENT_TOKEN:live_*|PAYMENT_TOKEN:test_*) echo "Это секретный ключ из кабинета ЮKassa, а нужен токен от @BotFather (Payments → ЮKassa), вида 123456:TEST:… или 123456:LIVE:… Ничего не сохранено."; exit 1 ;;
  PAYMENT_TOKEN:|PAYMENT_TOKEN:[0-9]*:TEST:?*|PAYMENT_TOKEN:[0-9]*:LIVE:?*) ;;
  PAYMENT_TOKEN:*) echo "Токен оплаты выглядит как 123456:TEST:… или 123456:LIVE:… — проверьте, что скопировали его из @BotFather (Payments → ЮKassa) целиком. Ничего не сохранено."; exit 1 ;;
esac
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
if [ ${#val} -gt 12 ]; then shown="${val:0:9}…${val: -4} (${#val} символов)"; else shown="${val:-пусто}"; fi
echo "Сохранено: $key = $shown. Перезапускаю бота…"
# --force-recreate: Docker не всегда замечает, что изменился .env, и оставляет бота со старыми настройками
docker compose up -d --no-deps --force-recreate bot worker worker-dl
echo "Готово. Проверьте в боте: /admin"
