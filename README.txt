Bashya Telegram MQTT Bot

1) cd /root/telegram-bot/bashya_bot
2) python3 -m venv .venv
3) source .venv/bin/activate
4) pip install -U pip
5) pip install -r requirements.txt
6) Відредагуй config.ini (token + allowed_chat_id)
7) python bot.py

MQTT тести:
mosquitto_pub -h 192.168.70.242 -t pump/manual/on -m "ON"
mosquitto_pub -h 192.168.70.242 -t pump/manual/off -m "OFF"

Автозапуск (systemd):
- файл systemd/bashya-bot.service
- sudo cp systemd/bashya-bot.service /etc/systemd/system/bashya-bot.service
- sudo systemctl daemon-reload
- sudo systemctl enable bashya-bot
- sudo systemctl start bashya-bot
- journalctl -u bashya-bot -f
