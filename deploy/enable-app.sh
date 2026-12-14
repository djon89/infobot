#!/usr/bin/env bash
# Включить приложение внутри Telegram (Mini App) одной командой:
#   cd /opt/infobot && bash deploy/enable-app.sh
# Своего домена нет — адрес будет вида 1-2-3-4.sslip.io (бесплатно, сертификат https — тоже).
# Есть домен — передайте его:  bash deploy/enable-app.sh app.mydomain.ru  (в DNS нужна запись A на IP сервера).
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "Нет файла .env — сначала установите бота"; exit 1; }

say() { echo "▶ $*"; }
set_env() {  # set_env КЛЮЧ ЗНАЧЕНИЕ — заменить или добавить строку в .env
  KEY="$1" VAL="$2" python3 - <<'PY'
import os
key, val = os.environ["KEY"], os.environ["VAL"]
lines = open(".env").read().splitlines()
out, done = [], False
for line in lines:
    if line.split("=", 1)[0] == key:
        out.append(f"{key}={val}"); done = True
    else:
        out.append(line)
if not done:
    out.append(f"{key}={val}")
open(".env", "w").write("\n".join(out) + "\n")
PY
}

# 1. Порты 80 и 443 должны быть свободны: через них Caddy получает сертификат и отдаёт приложение
for port in 80 443; do
  if ss -ltnH "( sport = :$port )" 2>/dev/null | grep -q . && ! docker compose ps caddy 2>/dev/null | grep -q caddy; then
    echo "❌ Порт $port уже занят другой программой. Освободите его или напишите разработчику."; exit 1
  fi
done
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
  say "Открываю порты 80 и 443 в firewall (ufw)"
  ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null
fi

# 2. Адрес
HOST="${1:-}"
if [ -z "$HOST" ]; then
  IP=$(curl -fsS4 --max-time 10 https://api.ipify.org || curl -fsS4 --max-time 10 https://ifconfig.me)
  HOST="$(echo "$IP" | tr . -).sslip.io"
fi
say "Адрес приложения: https://$HOST/"

# 3. Настройки: адрес и профиль «app» (не трогая другие профили, например localapi)
PROFILES=$(grep -E '^COMPOSE_PROFILES=' .env | tail -1 | cut -d= -f2- || true)
case ",$PROFILES," in *,app,*) ;; *) PROFILES="${PROFILES:+$PROFILES,}app" ;; esac
set_env COMPOSE_PROFILES "$PROFILES"
set_env WEBAPP_HOST "$HOST"
set_env WEBAPP_URL "https://$HOST/"
chmod 600 .env

# 4. Запуск приложения и перезапуск бота (чтобы появилась кнопка «Приложение»)
say "Запускаю приложение…"
docker compose up -d --build web caddy
docker compose up -d --no-deps --force-recreate bot

# 5. Проверка: открывается ли адрес снаружи (сертификат получается за 10–60 секунд)
say "Проверяю https (до 2 минут)…"
for _ in $(seq 1 24); do
  if curl -fsS --max-time 8 "https://$HOST/api/health" >/dev/null 2>&1; then
    echo "✅ Готово: https://$HOST/ — в боте появилась кнопка «Приложение» (слева от поля ввода) и в /menu."
    exit 0
  fi
  sleep 5
done
echo "⚠️ Адрес пока не открывается. Чаще всего у хостера закрыты порты 80 и 443 —"
echo "   откройте их в панели хостера (Firewall / Security group) и запустите команду ещё раз."
echo "   Подробности: docker compose logs --tail 50 caddy"
exit 1
