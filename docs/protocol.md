# Xteink X4C <-> Raspberry Pi Hub Protocol Specification (`v1`)

This document is the single source of truth for the wire protocol and JSON API shared between:
- **Client**: Xteink X4 Classic (`env:x4c`, ESP32-S3 CrossPoint firmware — `firmware/lib/RpiHub/` and `firmware/src/activities/rpihub/`)
- **Server**: Raspberry Pi 4B Companion Daemon (`rpi-hub/`)

Both **Wi-Fi (HTTP/1.1)** and **Bluetooth Low Energy (BLE GATT)** serve the **exact same logical endpoints, query parameters, JSON request bodies, status codes, and JSON response schemas**.

---

## 1. Transport Layer

### 1.1 Wi-Fi Transport (HTTP/1.1 + JSON / Binary Stream)
- **Default Bind / Port**: `0.0.0.0:8765` (configurable; optional mDNS advertisement as `rpi-hub.local` `_x4chub._tcp.local.`).
- **Encoding**: UTF-8 JSON (`Content-Type: application/json; charset=utf-8`) for all control/data endpoints; raw binary streams for `/api/v1/files/download` and `/api/v1/sites/article/download`.
- **Keep-Alive**: HTTP/1.1 persistent connections supported (`freeink::SecureHttpClient` reuses open sockets).
- **Authentication Headers**:
  - Primary: `Authorization: Bearer <token>`
  - Alias (also accepted): `X-Hub-Token: <token>`
  - When `server.auth_token` in RPi `config.yaml` is empty (`""`), authentication is disabled and requests without a token succeed.
  - When `server.auth_token` is non-empty, every endpoint **except** `GET /api/v1/health` requires a matching token (constant-time comparison `hmac.compare_digest`); missing/invalid tokens return HTTP `401` with error code `"UNAUTHORIZED"`.
- **Optional Unified RPC Endpoint**:
  - `POST /api/v1/rpc` accepts the exact BLE request envelope JSON (Section 1.2.4) over HTTP and returns the BLE response envelope JSON (`200 OK` HTTP wrapper carrying `{"s": <status>, "d": <body_obj>}`). Useful for cross-transport E2E testing.

---

### 1.2 BLE GATT Transport (NimBLE Central <-> BlueZ Peripheral)

#### 1.2.1 BLE GAP & GATT Identifiers
- **Role**:
  - Xteink X4C (`ESP32-S3`): **GATT Client / GAP Central** (`NimBLEClient`)
  - Raspberry Pi 4B (`BlueZ`): **GATT Server / GAP Peripheral**
- **Default Advertised Local Name**: `"X4C-RPi-Hub"` (configurable in `config.yaml` and `/rpi_hub.cfg`).
- **Custom 128-bit UUIDs** (ASCII suffix `"Xteink"` = `587465696e6b`):
  - **Primary Service UUID**: `8f4e0001-6b7a-4c3e-9a1d-587465696e6b`
  - **RX Characteristic UUID** *(Client X4C writes -> Server RPi receives)*: `8f4e0002-6b7a-4c3e-9a1d-587465696e6b`
    - Properties: `write`, `write-without-response`
  - **TX Characteristic UUID** *(Server RPi notifies -> Client X4C receives)*: `8f4e0003-6b7a-4c3e-9a1d-587465696e6b`
    - Properties: `notify`, `read` (with standard CCCD `0x2902`)

#### 1.2.2 MTU Negotiation & Chunk Sizing
- On connect, X4C requests preferred ATT MTU `247` (`NimBLEDevice::setMTU(247)` / `client->exchangeMTU()`).
- Actual ATT value limit per write/notify PDU is `max_att_payload = negotiated_mtu - 3`.
- Because some stacks or fallback paths may negotiate any MTU from `23` (`max_att_payload = 20`) up to `517` (`max_att_payload = 514`), both sides **MUST** compute:
  ```text
  chunk_limit = clamp(negotiated_mtu - 3, 20, 244)
  ```
  (Capping at `244` bytes ensures compatibility with BlueZ D-Bus notify buffers and single BLE 4.2/5.0 LL Data Length Extension PDUs, while `20` bytes works even at un-negotiated `MTU = 23`.)

#### 1.2.3 Binary Chunked Framing Format
Every BLE message (request on RX or response on TX) is a **complete UTF-8 JSON byte buffer** `payload[0 .. total_len - 1]` (`1 <= total_len <= 65535`) sliced across one or more binary GATT chunks.

**CRITICAL UTF-8 RULE**: Serialize JSON to a raw UTF-8 byte array **first**, compute `total_len` (in bytes, NOT codepoints!) and `crc16` over those raw UTF-8 bytes, slice raw bytes across chunks, and decode UTF-8/JSON **only after** reassembling all `total_len` bytes and verifying `crc16`. Multi-byte UTF-8 Cyrillic sequences (`0xD0 0x90`, etc.) may legally split across chunk boundaries and reassemble without loss.

**Chunk Wire Layout (Little-Endian)**:

1. **Base Header (5 bytes, present on EVERY chunk)**:
   | Byte Offset | Type | Field | Description |
   |---|---|---|---|
   | `0` | `uint8` | `flags` | Bitmask: `0x01` = `FLAG_FIRST`, `0x02` = `FLAG_LAST`, `0x04` = `FLAG_ABORT` (bits 3..7 MUST be `0`) |
   | `1..2` | `uint16_le` | `msg_id` | Request correlation ID (`1..65535`, wraps `65535 -> 1`). Server response echoes the exact request `msg_id`. |
   | `3..4` | `uint16_le` | `seq` | `0`-based chunk sequence index within `msg_id` (`0, 1, 2, ...`). |

2. **First-Chunk Envelope Prefix (6 additional bytes, present ONLY when `flags & FLAG_FIRST` is set, i.e., `seq == 0`)**:
   | Byte Offset | Type | Field | Description |
   |---|---|---|---|
   | `5..8` | `uint32_le` | `total_len` | Total byte length of the complete UTF-8 JSON payload (`1 .. 65535`). |
   | `9..10` | `uint16_le` | `crc16` | CRC-16/CCITT-FALSE over the entire `total_len` UTF-8 JSON bytes. |
   | `11..N-1` | `uint8[]` | `data` | First slice of UTF-8 JSON bytes (`min(total_len, chunk_limit - 11)` bytes). |

3. **Continuation Chunks (`!(flags & FLAG_FIRST)`, `seq >= 1`)**:
   | Byte Offset | Type | Field | Description |
   |---|---|---|---|
   | `5..N-1` | `uint8[]` | `data` | Next slice of UTF-8 JSON bytes (`min(remaining_bytes, chunk_limit - 5)` bytes). |

- **Single-Chunk Message**: When `total_len <= chunk_limit - 11`, only 1 chunk is sent with `flags = 0x03` (`FLAG_FIRST | FLAG_LAST`) and `seq = 0`.
- **Abort Frame**: Either side may cancel an in-flight transfer by sending a 5-byte header `[0x04, msg_id_lo, msg_id_hi, 0x00, 0x00]` (`flags = FLAG_ABORT`, no payload).
- **CRC-16/CCITT-FALSE Exact Specification**:
  - Polynomial: `0x1021`
  - Initial value: `0xFFFF`
  - Input reflection: `false`, Output reflection: `false`, Final XOR: `0x0000`
  - Reference algorithm (identical in C++ and Python):
    ```python
    def crc16_ccitt(data: bytes) -> int:
        crc = 0xFFFF
        for b in data:
            crc ^= (b << 8)
            for _ in range(8):
                if crc & 0x8000:
                    crc = ((crc << 1) ^ 0x1021) & 0xFFFF
                else:
                    crc = (crc << 1) & 0xFFFF
        return crc
    ```
  - **Mandatory Test Vectors** (both `@fw-transport` and `@rpi-ble-net` MUST assert these in unit tests):
    1. ASCII `"123456789"` (9 bytes: `31 32 33 34 35 36 37 38 39`) -> `crc16 = 0x29B1`
    2. UTF-8 Cyrillic `"Привет"` (12 bytes: `d0 9f d1 80 d0 b8 d0 b2 d0 b5 d1 82`) -> computed by exact function above (assert C++ == Python byte-for-byte!).
- **Reassembly Rules & Limits**:
  - Max `total_len`: `32768` bytes (`32 KiB`) for requests; `49152` bytes (`48 KiB`) for responses. Reject larger `total_len` immediately.
  - Starting a new `FLAG_FIRST` chunk resets any incomplete reassembly buffer on that link.
  - Every continuation chunk MUST match the active `msg_id` and `seq == expected_seq`, and accumulated bytes MUST NOT exceed `total_len`.
  - When `FLAG_LAST` arrives, `accumulated_len` MUST equal `total_len` and `crc16_ccitt(buffer)` MUST equal `crc16`.
  - If framing or CRC validation fails on the server, the server responds with `msg_id` carrying status `400` and error code `"FRAME_ERROR"`.
  - Inter-chunk notify pacing on RPi BlueZ TX: yield to event loop (`await asyncio.sleep(0.002)`) between notifications when sending multi-chunk responses so BlueZ/controller TX queues do not drop notifications.
  - Request timeout on X4C BLE client: `15000 ms` (`25000 ms` for `/api/v1/net/wifi/scan`, `/api/v1/net/wifi/connect`, and `/api/v1/sites/article` initial fetch).

#### 1.2.4 BLE JSON Request & Response Envelope
Once reassembled, the UTF-8 payload on RX (Request) and TX (Response) is compact JSON:

- **BLE Request Envelope (X4C -> RPi)**:
  ```json
  {
    "m": "GET",
    "p": "/api/v1/tg/dialogs",
    "t": "my-secret-token",
    "q": {
      "offset": 0,
      "limit": 15
    },
    "b": null
  }
  ```
  - `"m"` (`string`, required): `"GET"` or `"POST"`.
  - `"p"` (`string`, required): Exact API path starting with `"/api/v1/"` (identical to HTTP path, without query string).
  - `"t"` (`string`, optional): Auth token. Once a BLE central connection has authenticated via `POST /api/v1/auth/hello` (or passed a valid `"t"`), the server marks that BLE connection session authenticated; clients MAY also pass `"t"` on every request for stateless resilience across RPi restarts.
  - `"q"` (`object | null`, optional): Key-value query parameters (string/integer/boolean values, mapped 1:1 to HTTP URL query params).
  - `"b"` (`object | null`, optional): JSON request body for `"POST"` endpoints (`null` or omitted for `"GET"`).

- **BLE Response Envelope (RPi -> X4C)**:
  ```json
  {
    "s": 200,
    "d": {
      "ok": true,
      "...": "..."
    }
  }
  ```
  - `"s"` (`int`, required): Exact HTTP status code (`200`, `202`, `400`, `401`, `403`, `404`, `413`, `500`, `503`).
  - `"d"` (`object`, required): Exact JSON response object returned by the HTTP endpoint.

---

## 2. Common JSON Conventions & Error Contract

### 2.1 Success vs Error Body
Every JSON API response object (`HTTP body` or BLE `"d"` field) contains `"ok": true` or `"ok": false`:

- **Success (`200` / `202`)**:
  ```json
  {
    "ok": true,
    "...endpoint fields..."
  }
  ```
- **Error (`4xx` / `5xx`)**:
  ```json
  {
    "ok": false,
    "error": {
      "code": "TG_UNCONFIGURED",
      "message": "Telegram не настроен на RPi (запустите tg_login)"
    }
  }
  ```

### 2.2 Standard Error Codes
| HTTP Status | `error.code` | Meaning |
|---|---|---|
| `400` | `BAD_REQUEST` | Missing/invalid query parameter or JSON field |
| `400` | `FRAME_ERROR` | BLE chunk sequence, length, CRC-16, or JSON syntax failure |
| `401` | `UNAUTHORIZED` | Missing or invalid auth token |
| `403` | `PATH_DENIED` | Attempted path traversal or access outside configured root |
| `404` | `NOT_FOUND` | Unknown endpoint, site ID, item ID, root ID, file, or chat |
| `413` | `FILE_TOO_LARGE_FOR_BLE` | File exceeds BLE chunk download cap; enable RPi Hotspot / Wi-Fi |
| `415` | `UNSUPPORTED_FORMAT` | Unsupported file extension or requested conversion format |
| `502` | `NET_ERROR` | Upstream website/RSS fetch failure or `nmcli` command error |
| `503` | `TG_UNCONFIGURED` | `api_id` / `api_hash` not configured in `config.yaml` |
| `503` | `TG_UNAUTHORIZED` | Telethon session not logged in yet (`python -m rpi_hub.tg_login`) |
| `503` | `TG_OFFLINE` | RPi has no internet connection to reach Telegram MTProto servers |
| `500` | `PARSE_ERROR` | Failed to extract/convert document or article |
| `500` | `INTERNAL_ERROR` | Unexpected server exception |

---

## 3. Endpoint Reference & Exact Schemas

### 3.1 System & Authentication

#### `GET /api/v1/health` *(No auth required)*
Lightweight liveness probe used by Auto transport selection (`WifiHttpTransport` probes `/api/v1/health` with a `2500 ms` timeout).
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "service": "x4c-rpi-hub",
    "version": "1.0.0",
    "proto": 1,
    "auth_required": true
  }
  ```

#### `POST /api/v1/auth/hello` *(Validates token & authenticates BLE session)*
- **Request Body**:
  ```json
  {
    "token": "my-secret-token",
    "client": "x4c",
    "fw_version": "2.1.0",
    "lang": "ru"
  }
  ```
- **Response (`200`)** (or `401 UNAUTHORIZED` if token invalid):
  ```json
  {
    "ok": true,
    "authenticated": true,
    "hostname": "raspberrypi",
    "proto": 1,
    "ble_max_json": 32768
  }
  ```

#### `GET /api/v1/status`
Aggregated dashboard state displayed in the X4C RPi Hub Home banner.
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "hostname": "raspberrypi",
    "uptime_sec": 14230,
    "cpu_temp_c": 45.8,
    "mem_used_pct": 22,
    "net": {
      "wifi_state": "connected",
      "ssid": "HomeWiFi",
      "ip": "192.168.1.42",
      "signal_pct": 84,
      "internet": true,
      "hotspot_active": false,
      "hotspot_ssid": "X4C-RPi-Hotspot",
      "hotspot_ip": "10.42.0.1"
    },
    "tg": {
      "configured": true,
      "authorized": true,
      "online": true,
      "unread_total": 4
    },
    "counts": {
      "sites": 4,
      "file_roots": 2
    }
  }
  ```
  *Note*: `net.wifi_state` enum: `"connected" | "hotspot" | "connecting" | "disconnected" | "unavailable"`.

---

### 3.2 RPi Network Management (`/api/v1/net/*`)
Designed to operate reliably over **both BLE and Wi-Fi** so the user can configure RPi's internet or enable RPi's local Wi-Fi Hotspot directly from Xteink X4C even when neither device has Wi-Fi connectivity yet.

#### `GET /api/v1/net/status`
Detailed RPi network and system status, including saved Wi-Fi connection profiles.
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "hostname": "raspberrypi",
    "wifi_enabled": true,
    "wifi_state": "connected",
    "active_ssid": "HomeWiFi",
    "active_profile": "HomeWiFi",
    "ip": "192.168.1.42",
    "ips": ["192.168.1.42"],
    "gateway": "192.168.1.1",
    "signal_pct": 84,
    "internet": true,
    "hotspot_active": false,
    "hotspot_ssid": "X4C-RPi-Hotspot",
    "hotspot_password": "xteink1234",
    "hotspot_ip": "10.42.0.1",
    "port": 8765,
    "cpu_temp_c": 45.8,
    "ram_used_mb": 1420,
    "ram_total_mb": 7812,
    "saved_profiles": [
      {
        "name": "HomeWiFi",
        "ssid": "HomeWiFi",
        "autoconnect": true,
        "active": true
      },
      {
        "name": "PhoneHotspot",
        "ssid": "iPhone-DPG",
        "autoconnect": true,
        "active": false
      }
    ]
  }
  ```

#### `GET /api/v1/net/wifi/scan`
Scans nearby 2.4/5 GHz Wi-Fi networks visible to the Raspberry Pi (`nmcli`).
- **Query Params**:
  - `rescan` (`int`, optional, default `1`): `1` requests fresh active scan (`--rescan yes`), `0` uses cached scan table.
- **Response (`200`)** (deduplicated by SSID keeping max `signal_pct`, sorted descending by `signal_pct`, capped at 25 entries):
  ```json
  {
    "ok": true,
    "items": [
      {
        "ssid": "HomeWiFi",
        "signal_pct": 86,
        "security": "WPA2",
        "in_use": true,
        "saved": true
      },
      {
        "ssid": "Cafe_Guest",
        "signal_pct": 61,
        "security": "OPEN",
        "in_use": false,
        "saved": false
      }
    ]
  }
  ```

#### `GET /api/v1/net/wifi/profiles`
Lists saved NetworkManager `802-11-wireless` profiles on the RPi (excluding the internal hotspot profile `x4c-hotspot`).
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "profiles": [
      {
        "name": "HomeWiFi",
        "ssid": "HomeWiFi",
        "autoconnect": true,
        "active": true
      }
    ]
  }
  ```

#### `POST /api/v1/net/wifi/connect`
Connects the Raspberry Pi to either:
1. An existing saved NetworkManager profile (`{"profile": "HomeWiFi"}`), OR
2. A scanned/shared Wi-Fi network using **SSID + password shared directly from Xteink X4C's `WifiCredentialStore`** over BLE (`{"ssid": "MyWiFi", "password": "secret", "save": true}`), OR an open network (`{"ssid": "Cafe_Guest", "password": ""}`).

- **Request Body**:
  ```json
  {
    "profile": null,
    "ssid": "MyPhoneHotspot",
    "password": "plaintext-from-x4c-wifi-store",
    "save": true
  }
  ```
  *Validation*: Either `profile` (non-empty string) OR `ssid` (non-empty string, 1..64 UTF-8 bytes) MUST be provided. `password` is optional (`""` or `null` for open/saved networks, up to 64 bytes for WPA/WPA2/WPA3). If `hotspot_active` was true, RPi brings down the hotspot first before connecting STA.
- **Transport-Aware Execution Rule**:
  - **Over BLE** (internal ASGI request header `X-Transport: ble`): RPi executes `nmcli` synchronously/awaitably (up to `15 s`), verifies IPv4 assignment and internet status, and returns HTTP `200` with `"switching": false` and updated status fields.
  - **Over Wi-Fi HTTP** (no `X-Transport: ble`): Switching `wlan0` drops the active HTTP TCP socket! RPi validates arguments immediately, schedules the `nmcli` switch `300 ms` later on the asyncio background loop, and immediately returns HTTP `202` with `"switching": true`.
- **Response (`200` on BLE / `202` on HTTP)**:
  ```json
  {
    "ok": true,
    "switching": false,
    "wifi_state": "connected",
    "active_ssid": "MyPhoneHotspot",
    "ip": "172.20.10.4",
    "internet": true,
    "message": "Подключено к MyPhoneHotspot (172.20.10.4)"
  }
  ```

#### `POST /api/v1/net/hotspot`
Enables or disables the Raspberry Pi's local Wi-Fi Access Point (Hotspot mode) so Xteink X4C can connect directly to RPi over Wi-Fi for fast offline file downloads when no external router exists.
- **Request Body**:
  ```json
  {
    "enable": true
  }
  ```
- **Transport-Aware Execution Rule**: Same as `/api/v1/net/wifi/connect` — synchronous (`200`, `"switching": false`) over BLE; `300 ms` deferred (`202`, `"switching": true`) when invoked over Wi-Fi HTTP.
- **Response (`200` / `202`)**:
  ```json
  {
    "ok": true,
    "switching": false,
    "hotspot_active": true,
    "ssid": "X4C-RPi-Hotspot",
    "password": "xteink1234",
    "ip": "10.42.0.1",
    "port": 8765,
    "message": "Точка доступа X4C-RPi-Hotspot включена (10.42.0.1)"
  }
  ```

---

### 3.3 Telegram Integration (`/api/v1/tg/*`)
Backed by `Telethon` (MTProto personal account) on RPi. No character keyboard is used on X4C; outgoing replies strictly reference pre-configured RPi quick-reply template IDs.

#### `GET /api/v1/tg/dialogs`
Lists recent Telegram dialogs (private users, groups, supergroups, channels).
- **Query Params**:
  - `offset` (`int`, default `0`, `>= 0`)
  - `limit` (`int`, default `15`, `1..30`)
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "offset": 0,
    "limit": 15,
    "has_more": true,
    "items": [
      {
        "chat_id": "123456789",
        "title": "Анна Смирнова",
        "type": "user",
        "unread": 2,
        "date": "19:15",
        "preview": "Будешь дома к восьми?",
        "can_reply": true
      },
      {
        "chat_id": "-1001456789012",
        "title": "Tech News RU",
        "type": "channel",
        "unread": 11,
        "date": "18:40",
        "preview": "Вышло обновление ядра Linux 6.18...",
        "can_reply": false
      }
    ]
  }
  ```
  *Note*: `chat_id` and `msg_id` are **always JSON strings** encoding signed 64-bit Telethon peer/message IDs (`"-100..."`, `"4521"`) so no 32-bit/float truncation ever occurs. `type` is `"user" | "group" | "channel"`. `preview` is single-line UTF-8 truncated to `<= 100` codepoints.

#### `GET /api/v1/tg/messages`
Fetches paginated messages in a dialog, ordered **newest-first** (`items[0]` is most recent; UI can display chronological or newest-first list, and pass `next_before_id` to load older messages).
- **Query Params**:
  - `chat_id` (`string`, required): Signed 64-bit dialog ID string.
  - `before_id` (`string`, optional, default `"0"`): Fetch messages with `id < int(before_id)` (`"0"` = latest messages).
  - `limit` (`int`, optional, default `8`, `1..20`).
  - `mark_read` (`int`, optional, default `1`): `1` marks fetched messages as read on Telegram.
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "chat_id": "123456789",
    "chat_title": "Анна Смирнова",
    "can_reply": true,
    "has_older": true,
    "next_before_id": "4514",
    "items": [
      {
        "msg_id": "4521",
        "sender": "Анна",
        "out": false,
        "date": "22.12 19:15",
        "reply_to": "4520",
        "media": "",
        "text": "Будешь дома к восьми?",
        "truncated": false,
        "total_pages": 1
      }
    ]
  }
  ```
  *Notes*:
  - `media`: Localized tag if message carries non-text media, e.g. `"[Фото]"`, `"[Видео]"`, `"[Голосовое]"`, `"[Файл: report.pdf]"`, `"[Стикер]"`, or `""` for plain text.
  - `text`: Clean UTF-8 text up to `900` codepoints inline. If the full message exceeds `900` codepoints (common in Telegram news channels), `truncated` is `true` and `total_pages` (> 1) indicates full pages retrievable via `GET /api/v1/tg/message_page`.

#### `GET /api/v1/tg/message_page`
Reads a full multi-page Telegram message/post cleanly paginated by RPi (`~page_chars` codepoints per page).
- **Query Params**:
  - `chat_id` (`string`, required)
  - `msg_id` (`string`, required)
  - `page` (`int`, default `0`, `>= 0`)
  - `page_chars` (`int`, default `1600`, `400..4000`)
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "chat_id": "-1001456789012",
    "msg_id": "88912",
    "title": "Tech News RU — 22.12 18:40",
    "sender": "Tech News RU",
    "date": "22.12 18:40",
    "can_reply": false,
    "page": 0,
    "total_pages": 3,
    "page_chars": 1600,
    "text": "Полный текст длинного поста канала..."
  }
  ```

#### `GET /api/v1/tg/templates`
Returns the quick-reply templates configured on RPi (`config.yaml` -> `telegram.quick_replies`).
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "templates": [
      { "id": 0, "label": "Ок, понял!", "text": "Ок, понял!" },
      { "id": 1, "label": "Скоро буду", "text": "Скоро буду." },
      { "id": 2, "label": "Читаю, отвечу позже", "text": "Сейчас занят, отвечу чуть позже." },
      { "id": 3, "label": "Спасибо!", "text": "Спасибо!" },
      { "id": 4, "label": "Да", "text": "Да" },
      { "id": 5, "label": "Нет", "text": "Нет" },
      { "id": 6, "label": "Перезвоню", "text": "Перезвоню позже." }
    ]
  }
  ```

#### `POST /api/v1/tg/reply`
Sends a quick-reply template to a Telegram dialog (optionally replying to a specific `reply_to_msg_id`). Server resolves `template_id` against configured `telegram.quick_replies` (rejects unknown `template_id` with `400 BAD_REQUEST`).
- **Request Body**:
  ```json
  {
    "chat_id": "123456789",
    "template_id": 0,
    "reply_to_msg_id": "4521"
  }
  ```
  (`reply_to_msg_id` may be `null` or `""` to send to chat without quoting a message.)
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "chat_id": "123456789",
    "sent_msg_id": "4522",
    "text": "Ок, понял!",
    "date": "22.12 19:16"
  }
  ```

---

### 3.4 Preset Websites & RSS (`/api/v1/sites/*`)

#### `GET /api/v1/sites/list`
Lists preset websites/RSS feeds configured in `config.yaml` (`sites`).
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "sites": [
      {
        "id": "habr",
        "name": "Хабр — Лучшее за сутки",
        "kind": "rss",
        "url": "https://habr.com/ru/rss/articles/top/daily/?fl=ru"
      },
      {
        "id": "opennet",
        "name": "OpenNET — Новости",
        "kind": "rss",
        "url": "https://www.opennet.ru/opennews/opennews_all_utf.rss"
      }
    ]
  }
  ```
  *Note*: `kind` is `"rss"` (RSS/Atom feed) or `"html"` (index page scraped for article links + single-page article).

#### `GET /api/v1/sites/items`
Fetches and caches the feed/article list for a configured site.
- **Query Params**:
  - `site_id` (`string`, required)
  - `offset` (`int`, default `0`, `>= 0`)
  - `limit` (`int`, default `15`, `1..30`)
  - `refresh` (`int`, default `0`): `1` bypasses RPi's TTL cache and re-fetches upstream.
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "site_id": "habr",
    "site_name": "Хабр — Лучшее за сутки",
    "offset": 0,
    "limit": 15,
    "total": 25,
    "has_more": true,
    "items": [
      {
        "item_id": "9f82c1a40b3e",
        "title": "Как устроен ESP32-S3 и e-ink экраны",
    "author": "ivan_dev",
        "date": "22.12 14:20",
        "summary": "Разбираем работу контроллеров SSD1677 и UC8179..."
      }
    ]
  }
  ```
  *Security Note*: `item_id` is a server-cached 12-hex SHA-256 digest of `f"{site_id}:{article_url}"`. Clients reference `site_id` + `item_id` rather than arbitrary URLs, keeping BLE requests tiny and preventing SSRF.

#### `GET /api/v1/sites/article`
Fetches (and caches) the article's clean extracted plain text (`trafilatura` + `BeautifulSoup` fallback) and returns page `page`.
- **Query Params**:
  - `site_id` (`string`, required)
  - `item_id` (`string`, required)
  - `page` (`int`, default `0`, `>= 0`)
  - `page_chars` (`int`, default `1800`, `400..4000`)
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "site_id": "habr",
    "item_id": "9f82c1a40b3e",
    "title": "Как устроен ESP32-S3 и e-ink экраны",
    "author": "ivan_dev",
    "date": "22.12 14:20",
    "page": 0,
    "total_pages": 5,
    "page_chars": 1800,
    "save_formats": ["epub", "txt"],
    "text": "Чистый извлечённый текст статьи с сохранением абзацев (\n\n)..."
  }
  ```

#### `GET /api/v1/sites/article/download` *(HTTP Binary Stream)*
Exports the extracted article as a valid UTF-8 `.epub` or `.txt` file for saving to X4C's microSD card (`/rpi_downloads/`).
- **Query Params**:
  - `site_id` (`string`, required)
  - `item_id` (`string`, required)
  - `format` (`string`, default `"epub"`): `"epub"` or `"txt"`.
- **HTTP Response (`200`)**:
  - `Content-Type`: `application/epub+zip` (for `epub`) or `text/plain; charset=utf-8` (for `txt`)
  - `Content-Length`: `<exact byte length>`
  - `X-Suggested-Filename`: ASCII/URL-encoded safe basename (e.g. `habr_9f82c1a40b3e.epub`)
  - `Content-Disposition`: `attachment; filename="habr_9f82c1a40b3e.epub"; filename*=UTF-8''...`
  - Body: raw binary bytes.

#### `GET /api/v1/sites/article/chunk` *(JSON Base64 Chunk — BLE Offline Save Support)*
Allows saving an article as `.epub` or `.txt` over **BLE** when Wi-Fi is unavailable.
- **Query Params**:
  - `site_id` (`string`, required)
  - `item_id` (`string`, required)
  - `format` (`string`, default `"epub"`): `"epub"` or `"txt"`
  - `offset` (`int`, default `0`, `>= 0`)
  - `length` (`int`, default `4096`, `512..8192`)
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "filename": "habr_9f82c1a40b3e.epub",
    "total_bytes": 12840,
    "offset": 0,
    "length": 4096,
    "eof": false,
    "data_b64": "UEsDBBQAAAAIA..."
  }
  ```

---

### 3.5 RPi Files Browser, Online Reader & Converter (`/api/v1/files/*`)

All file operations are strictly confined to named root directories configured in `config.yaml` (`files.roots`). Server resolves `real_root = Path(root_cfg.path).resolve(strict=True)` and `target = (real_root / rel_path).resolve()` and verifies `target.is_relative_to(real_root)`. Any violation (`..`, leading `/`, null byte, or escaping symlink) returns `403 PATH_DENIED`.

#### `GET /api/v1/files/roots`
Lists configured root folders on the Raspberry Pi.
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "roots": [
      {
        "id": "books",
        "name": "Книги (RPi)",
        "free_mb": 24512
      },
      {
        "id": "docs",
        "name": "Документы",
        "free_mb": 24512
      }
    ]
  }
  ```

#### `GET /api/v1/files/list`
Lists subdirectories and files inside a root's relative `path` (directories first, then files, sorted case-insensitively by name). Hidden dotfiles (`.name`) are omitted unless `files.show_hidden: true`.
- **Query Params**:
  - `root` (`string`, required): Root `id` from `/api/v1/files/roots`.
  - `path` (`string`, default `""`): Relative path inside `root` using `/` separators (no leading `/`).
  - `offset` (`int`, default `0`, `>= 0`)
  - `limit` (`int`, default `25`, `1..50`)
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "root": "books",
    "path": "Фантастика",
    "parent_path": "",
    "offset": 0,
    "limit": 25,
    "total": 3,
    "has_more": false,
    "items": [
      {
        "name": "Стругацкие",
        "rel_path": "Фантастика/Стругацкие",
        "is_dir": true,
        "size": 0,
        "ext": "",
        "can_read_online": false,
        "native_x4c": false,
        "convert_formats": []
      },
      {
        "name": "Пикник на обочине.fb2",
        "rel_path": "Фантастика/Пикник на обочине.fb2",
        "is_dir": false,
        "size": 412800,
        "ext": "fb2",
        "can_read_online": true,
        "native_x4c": false,
        "convert_formats": ["epub", "txt", "raw"]
      },
      {
        "name": "Солярис.epub",
        "rel_path": "Фантастика/Солярис.epub",
        "is_dir": false,
        "size": 289100,
        "ext": "epub",
        "can_read_online": true,
        "native_x4c": true,
        "convert_formats": ["raw", "txt"]
      }
    ]
  }
  ```
  **Format Capability Matrix**:
  | Source Extension (`ext`, lowercase) | `can_read_online` | `native_x4c` (opens in CrossPoint `ReaderActivity` / `BmpViewerActivity`) | `convert_formats` |
  |---|---|---|---|
  | `epub` | `true` | `true` | `["raw", "txt"]` |
  | `txt`, `md` | `true` | `true` | `["raw", "epub", "txt"]` |
  | `fb2`, `pdf`, `docx` | `true` | `false` | `["epub", "txt", "raw"]` |
  | `xtc`, `xtch`, `bmp` | `false` | `true` | `["raw"]` |
  | other files | `false` | `false` | `["raw"]` |

#### `GET /api/v1/files/read`
Parses `.txt`, `.md`, `.epub`, `.fb2`, `.pdf`, or `.docx` on RPi (auto-detecting UTF-8 / Windows-1251 / KOI8-R encodings for `.txt` and `.fb2`), caches the paginated plain text keyed by `(realpath, size, mtime_ns, page_chars)`, and returns the requested page.
- **Query Params**:
  - `root` (`string`, required)
  - `path` (`string`, required): Relative file path inside `root`.
  - `page` (`int`, default `0`, `>= 0`)
  - `page_chars` (`int`, default `1800`, `400..4000`)
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "root": "books",
    "path": "Фантастика/Пикник на обочине.fb2",
    "title": "Пикник на обочине",
    "ext": "fb2",
    "page": 0,
    "total_pages": 142,
    "page_chars": 1800,
    "text": "Глава 1.\n\nРэдрик Шухарт стоял у окна..."
  }
  ```

#### `GET /api/v1/files/download` *(HTTP Binary Stream)*
Streams either the raw source file (`format=raw`) or an RPi-converted `.epub` (`format=epub`) / UTF-8 `.txt` (`format=txt`) directly to X4C's microSD card.
- **Query Params**:
  - `root` (`string`, required)
  - `path` (`string`, required)
  - `format` (`string`, default `"raw"`): `"raw" | "epub" | "txt"` (note: if `format=epub` on an already-`.epub` file, streams raw `.epub`; if `format=txt` on `.txt`, normalizes encoding to UTF-8 `.txt`).
- **HTTP Response (`200`)**:
  - `Content-Type`: `application/epub+zip`, `text/plain; charset=utf-8`, or `application/octet-stream`
  - `Content-Length`: `<exact byte length>`
  - `X-Suggested-Filename`: Safe UTF-8 percent-encoded or ASCII filename with target extension (e.g. `Piknik_na_obochine.epub` or URL-encoded UTF-8; client prefers `Content-Disposition` UTF-8 filename or constructs `<original_stem>.<target_ext>` locally on SD since CrossPoint SdFat builds with `-DUSE_UTF8_LONG_NAMES=1`!).
  - Body: raw binary stream.

#### `GET /api/v1/files/chunk` *(JSON Base64 Chunk — BLE Offline Save Support)*
Chunked base64 download for small files (`<= ble.max_download_bytes`, default `524288` bytes = `512 KiB`) over BLE when Wi-Fi is off. If the target file exceeds `ble.max_download_bytes`, returns HTTP/BLE status `413` with `error.code = "FILE_TOO_LARGE_FOR_BLE"` so X4C prompts the user to enable RPi Hotspot for fast Wi-Fi transfer.
- **Query Params**:
  - `root` (`string`, required)
  - `path` (`string`, required)
  - `format` (`string`, default `"epub"`): `"raw" | "epub" | "txt"`
  - `offset` (`int`, default `0`, `>= 0`)
  - `length` (`int`, default `4096`, `512..8192`)
- **Response (`200`)**:
  ```json
  {
    "ok": true,
    "filename": "Пикник на обочине.epub",
    "total_bytes": 198420,
    "offset": 0,
    "length": 4096,
    "eof": false,
    "data_b64": "UEsDBBQAAAAIA..."
  }
  ```
