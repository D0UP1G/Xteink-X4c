# Xteink X4C — Raspberry Pi 4B Hub (`rpi-hub`)

Компаньон-сервер для **Xteink X4 Classic (CrossPoint firmware)** на базе Raspberry Pi 4B (8 GB).
Обслуживает **один и тот же JSON API (`/api/v1/*`)** одновременно по двум транспортам:

1. **Wi-Fi (HTTP/1.1)** — быстрый доступ и потоковая загрузка файлов на microSD читалки (`0.0.0.0:8765`, mDNS `rpi-hub.local`).
2. **Bluetooth Low Energy (BLE GATT)** — работа без Wi-Fi и настройка сети RPi прямо с Xteink (локальное имя `X4C-RPi-Hub`).

Companion backend daemon for **Xteink X4 Classic (CrossPoint firmware)** on Raspberry Pi 4B.
Serves the exact same `/api/v1/*` JSON API over **both Wi-Fi (HTTP/1.1)** and **BLE GATT (BlueZ)**.

---

## Возможности / Features

- **Telegram (MTProto / Telethon)**: список чатов и каналов с числом непрочитанных, чтение сообщений и длинных постов постранично, отправка ответов только через настроенные шаблоны (`quick_replies`) — без экранной клавиатуры на X4C.
- **Сайты и RSS**: загрузка настроенных RSS/Atom-лент и HTML-страниц, извлечение чистого русского/английского текста (`trafilatura` + `BeautifulSoup`), постраничное чтение и экспорт в `.epub` / `.txt`.
- **Файлы на RPi**: безопасный просмотр только разрешённых папок (защита от path traversal), онлайн-чтение и конвертация на лету в `.epub`/`.txt` для `.txt`, `.md`, `.epub`, `.fb2`, `.pdf`, `.docx` (с автоопределением UTF-8 / Windows-1251 / KOI8-R).
- **Управление сетью RPi (работает и по BLE!)**: статус IP/SSID/интернет/температура/RAM, сканирование Wi-Fi, подключение к сохранённым профилям или передача SSID+пароля с Xteink на RPi, включение/выключение локальной точки доступа (Hotspot `X4C-RPi-Hotspot`).

---

## Установка на Raspberry Pi 4B / Installation

```bash
cd rpi-hub
chmod +x scripts/install_rpi.sh
./scripts/install_rpi.sh
```

Скрипт установит системные пакеты (`bluez`, `network-manager`, `python3-venv`), создаст `.venv`, установит зависимости и настроит `systemd/rpi-hub.service`.

---

## Настройка / Configuration

```bash
cp config.example.yaml config.yaml
nano config.yaml
```

Основные разделы `config.yaml`:
- `server.auth_token` — общий секретный токен (оставьте `""` чтобы отключить проверку).
- `ble.local_name` — имя BLE-периферии (`X4C-RPi-Hub`).
- `network.hotspot_ssid` / `hotspot_password` — параметры локальной точки доступа RPi.
- `telegram.api_id` / `api_hash` / `quick_replies` — доступ к [my.telegram.org](https://my.telegram.org) и список быстрых ответов.
- `sites.presets` — список RSS-лент и сайтов.
- `files.roots` — разрешённые корневые папки с книгами и документами.

### Авторизация в Telegram (один раз) / Telegram Login

```bash
.venv/bin/python -m rpi_hub.tg_login --config config.yaml
```

Если Telegram не настроен или нет интернета, сервер продолжает работать в обычном режиме и корректно возвращает `TG_UNCONFIGURED` / `TG_UNAUTHORIZED` / `TG_OFFLINE` для эндпоинтов `/api/v1/tg/*`.

---

## Запуск / Running

Вручную / Manually:
```bash
.venv/bin/python -m rpi_hub.main --config config.yaml
```

Через systemd:
```bash
sudo systemctl enable --now rpi-hub
sudo systemctl status rpi-hub
journalctl -u rpi-hub -f
```

---

## Настройка читалки Xteink X4C (`/rpi_hub.cfg`)

Положите файл `/rpi_hub.cfg` в корень microSD-карты (или измените параметры в меню `RPi Hub -> Настройки`):

```ini
host = 192.168.1.42
port = 8765
token = change-me-x4c-secret
ble_name = X4C-RPi-Hub
transport = auto
page_chars = 1800
download_dir = /rpi_downloads
```

---

## Тестирование / Testing

```bash
.venv/bin/pytest -v
```
