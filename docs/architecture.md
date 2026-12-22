# Xteink X4C CrossPoint RPi Hub — System Architecture Specification

This document defines the exact software architecture, file boundaries, C++20 and Python interfaces, hardware/memory safety rules, and emulator/QA strategy for the Xteink X4C (`env:x4c`) + Raspberry Pi 4B Hub system.

---

## 1. Ownership & Zero-Overlap Module Boundaries

| Agent | Exclusive Ownership | Must NOT Edit |
|---|---|---|
| `@architect` | `docs/protocol.md`, `docs/architecture.md` | `firmware/`, `rpi-hub/` |
| `@fw-transport` | `firmware/lib/RpiHub/**` (library + host C++20 tests in `firmware/lib/RpiHub/test/**`) | `firmware/src/`, `firmware/platformio.ini`, `rpi-hub/`, `docs/` |
| `@fw-dev` | `firmware/src/**`, `firmware/lib/I18n/translations/**`, `firmware/platformio.ini`, `.venv-pio/` | `firmware/lib/RpiHub/`, `rpi-hub/`, `docs/` |
| `@rpi-dev` | `rpi-hub/pyproject.toml`, `rpi-hub/config.example.yaml`, `rpi-hub/README.md`, `rpi-hub/rpi_hub/{__init__,config,main,tg_login}.py`, `rpi-hub/rpi_hub/api/**`, `rpi-hub/rpi_hub/services/**`, `rpi-hub/tests/{conftest,test_api_*,test_tg_*,test_sites_*,test_files_*}.py` | `rpi-hub/rpi_hub/ble/`, `rpi-hub/rpi_hub/net/`, `rpi-hub/scripts/`, `rpi-hub/systemd/`, `firmware/`, `docs/` |
| `@rpi-ble-net` | `rpi-hub/rpi_hub/ble/**`, `rpi-hub/rpi_hub/net/**`, `rpi-hub/scripts/install_rpi.sh`, `rpi-hub/systemd/rpi-hub.service`, `rpi-hub/tests/{test_ble_*,test_net_*}.py` | `rpi-hub/rpi_hub/{api,services}/`, `rpi-hub/rpi_hub/{config,main}.py`, `rpi-hub/pyproject.toml`, `firmware/`, `docs/` |
| `@reviewer` | Read-only review + host/E2E verification scripts & framebuffer dumps in own scratch/brain folder | All production files in `firmware/`, `rpi-hub/`, `docs/` |

---

## 2. Firmware Transport Library (`firmware/lib/RpiHub/` — Owned by `@fw-transport`)

### 2.1 Build & Host-Testability Contract
- PlatformIO automatically discovers `firmware/lib/RpiHub/` via `library.json` (just like `firmware/lib/BlePageTurner/`), exposing `firmware/lib/RpiHub/include` to `firmware/src/`. **No `platformio.ini` changes are required** unless an extra flag is needed.
- **Strict `-fno-exceptions -fno-rtti` C++20**: CrossPoint compiles with `-std=gnu++2a -fno-exceptions` (`platformio.ini:55,131`). Never use `try`/`catch`, `throw`, `dynamic_cast`, `typeid`, or unchecked `new` (use `new (std::nothrow)` / `makeUniqueNoThrow` or bounded `reserve()`).
- **Zero Arduino/NimBLE/ESP-IDF Headers in Core Files**:
  - Core headers and `.cpp` files (`BleFrameCodec.*`, `RpiJson.*`, `RpiHubConfig.*`, `RpiProtocol.h`, `IRpiTransport.h`, `RpiClient.*`, `DualRpiTransport.*`) MUST use **only** standard C++20 headers (`<cstdint>`, `<cstddef>`, `<cstring>`, `<cstdio>`, `<cstdlib>`, `<string>`, `<string_view>`, `<vector>`, `<span>`, `<optional>`) so `@fw-transport` and `@reviewer` can compile the exact production `.cpp` files on Linux host with:
    ```bash
    g++ -std=c++20 -O2 -Wall -Wextra -fno-exceptions -fno-rtti \
      -I firmware/lib/RpiHub/include \
      firmware/lib/RpiHub/src/BleFrameCodec.cpp \
      firmware/lib/RpiHub/src/RpiJson.cpp \
      firmware/lib/RpiHub/src/RpiHubConfig.cpp \
      firmware/lib/RpiHub/src/RpiClient.cpp \
      firmware/lib/RpiHub/src/DualRpiTransport.cpp \
      firmware/lib/RpiHub/test/test_rpihub.cpp -o /tmp/test_rpihub && /tmp/test_rpihub
    ```
  - ESP32-S3 hardware transports (`WifiHttpTransport.*`, `BleGattTransport.*`) wrap their entire contents in `#if defined(ARDUINO) || defined(ESP_PLATFORM)`.
  - Why a self-contained `RpiJson.h/.cpp` inside `lib/RpiHub/`? Because host `g++` runs without `.pio/libdeps` pre-installed, and a clean ~250-line RFC 8259 UTF-8 DOM/builder + base64 decoder (`RpiJson`) eliminates external host dependencies while guaranteeing zero-exception, bounded-depth (`maxDepth = 16`), UTF-8/unicode-escape (`\uXXXX` -> UTF-8, including Cyrillic `\u0410..\u044F` AND raw UTF-8 bytes) fidelity on both host and ESP32-S3! (On ESP32, `BOARD_HAS_PSRAM` automatically routes `std::string`/`std::vector` allocations `> 4096 B` to 8 MB OPI PSRAM via prebuilt `CONFIG_SPIRAM_USE_MALLOC=1`.)

### 2.2 Exact File Layout (`firmware/lib/RpiHub/`)
```text
firmware/lib/RpiHub/
├── library.json
├── include/
│   ├── RpiHub.h                 # Umbrella header included by firmware/src/
│   ├── BleFrameCodec.h          # CRC-16/CCITT-FALSE, chunk splitter, stateful reassembler
│   ├── RpiJson.h                # Zero-exception UTF-8 JSON parser/writer + Base64 decode
│   ├── RpiHubConfig.h           # RpiHubSettings struct + /rpi_hub.cfg INI/KV parser & serializer
│   ├── RpiProtocol.h            # UUIDs, constants, error enums, and all C++ DTO structs
│   ├── IRpiTransport.h          # Abstract transport interface (host-mockable)
│   ├── DualRpiTransport.h       # Auto (Wi-Fi -> BLE fallback), WiFi-only, BLE-only router
│   ├── RpiClient.h              # Typed API client for /health, /status, /net, /tg, /sites, /files
│   ├── WifiHttpTransport.h      # ESP32 Wi-Fi HTTP client (guarded by #if defined(ARDUINO) || defined(ESP_PLATFORM))
│   └── BleGattTransport.h       # ESP32 NimBLE GATT client (guarded by #if defined(ARDUINO) || defined(ESP_PLATFORM))
├── src/
│   ├── BleFrameCodec.cpp
│   ├── RpiJson.cpp
│   ├── RpiHubConfig.cpp
│   ├── DualRpiTransport.cpp
│   ├── RpiClient.cpp
│   ├── WifiHttpTransport.cpp    # Uses freeink::SecureHttpClient (<SecureHttpClient.h>)
│   └── BleGattTransport.cpp     # Uses NimBLE-Arduino@2.5.1 (<NimBLEDevice.h>) + <BlePageTurner.h>
└── test/
    ├── run.sh                   # Compiles & runs all host unit tests via g++ -std=c++20
    └── test_rpihub.cpp          # CRC vectors, Cyrillic MTU=23..247 chunk splits, DTOs, cfg, fallback
```

### 2.3 Public C++20 Interfaces (`namespace rpihub`)

#### `RpiHubConfig.h` & `/rpi_hub.cfg` Format
Allows users to configure RPi Hub simply by placing `/rpi_hub.cfg` on the microSD root (or via RPi Hub Settings UI, persisted to `/.crosspoint/rpi_hub.cfg`).
```ini
# /rpi_hub.cfg — Xteink X4C RPi Hub configuration
host = 192.168.1.42
port = 8765
token = my-secret-token
ble_name = X4C-RPi-Hub
# transport: auto | wifi | ble
transport = auto
page_chars = 1800
download_dir = /rpi_downloads
```
Exact C++ struct:
```cpp
namespace rpihub {

enum class TransportPreference : uint8_t { Auto = 0, WifiOnly = 1, BleOnly = 2 };
enum class TransportKind : uint8_t { None = 0, WifiHttp = 1, BleGatt = 2 };

struct RpiHubSettings {
  std::string host = "rpi-hub.local";
  uint16_t port = 8765;
  std::string token = "";
  std::string bleName = "X4C-RPi-Hub";
  TransportPreference transport = TransportPreference::Auto;
  uint16_t pageChars = 1800;
  std::string downloadDir = "/rpi_downloads";
};

bool parseHubConfig(std::string_view text, RpiHubSettings& out);
std::string serializeHubConfig(const RpiHubSettings& cfg);

}  // namespace rpihub
```

#### `BleFrameCodec.h`
```cpp
namespace rpihub {

inline constexpr const char* kBleServiceUuid = "8f4e0001-6b7a-4c3e-9a1d-587465696e6b";
inline constexpr const char* kBleRxCharUuid  = "8f4e0002-6b7a-4c3e-9a1d-587465696e6b";
inline constexpr const char* kBleTxCharUuid  = "8f4e0003-6b7a-4c3e-9a1d-587465696e6b";

inline constexpr uint8_t kFlagFirst = 0x01;
inline constexpr uint8_t kFlagLast  = 0x02;
inline constexpr uint8_t kFlagAbort = 0x04;

uint16_t crc16Ccitt(const uint8_t* data, size_t len);
size_t clampChunkLimit(uint16_t negotiatedMtu);  // clamp(mtu - 3, 20, 244)

// Splits `payload` into binary GATT chunks matching docs/protocol.md §1.2.3.
bool encodeBleFrames(uint16_t msgId, std::string_view payload, uint16_t negotiatedMtu,
                     std::vector<std::vector<uint8_t>>& outChunks);
std::vector<uint8_t> encodeBleAbort(uint16_t msgId);

class BleFrameReassembler {
 public:
  enum class FeedStatus : uint8_t { NeedMore, Complete, Aborted, Error };
  explicit BleFrameReassembler(size_t maxPayloadBytes = 49152);
  void reset();
  FeedStatus feedChunk(const uint8_t* data, size_t len);
  uint16_t messageId() const { return activeMsgId_; }
  const std::string& payload() const { return buffer_; }
  const char* errorReason() const { return error_; }
 private:
  // tracks activeMsgId_, expectedSeq_, expectedLen_, expectedCrc_, inProgress_, buffer_
};

}  // namespace rpihub
```

#### `IRpiTransport.h` & `RpiClient.h`
```cpp
namespace rpihub {

// Stream writer callback used for binary downloads so lib/RpiHub never depends on UI classes
using WriteChunkFn = bool (*)(void* ctx, const uint8_t* data, size_t len);
using ProgressFn   = bool (*)(void* ctx, size_t downloaded, size_t total);  // return false to cancel
using CancelFn     = bool (*)(void* ctx);                                    // return true to abort

struct RawTransportResponse {
  bool transportOk = false;
  int statusCode = 0;          // HTTP status or BLE "s"
  TransportKind via = TransportKind::None;
  std::string body;            // UTF-8 JSON body (or serialized "d" object on BLE)
  std::string suggestedFilename;
  std::string transportError;
};

class IRpiTransport {
 public:
  virtual ~IRpiTransport() = default;
  virtual TransportKind activeKind() const = 0;
  virtual bool isReady() const = 0;
  virtual void configure(const RpiHubSettings& settings) = 0;
  virtual void disconnect() = 0;

  // Executes a JSON API request (GET or POST).
  // `queryParams` are unescaped key/value pairs: HTTP URL-encodes them; BLE places them in `"q"`.
  virtual RawTransportResponse requestJson(
      std::string_view method,
      std::string_view path,
      const std::vector<std::pair<std::string, std::string>>& queryParams,
      std::string_view jsonBody = {},
      uint32_t timeoutMs = 15000,
      CancelFn shouldCancel = nullptr,
      void* cancelCtx = nullptr) = 0;

  // Streams a file download (`downloadPath` for HTTP binary stream, `chunkPath` for BLE base64 chunks)
  // directly into `onWrite(writeCtx, bytes, len)`.
  virtual bool downloadStream(
      std::string_view downloadPath,
      std::string_view chunkPath,
      const std::vector<std::pair<std::string, std::string>>& queryParams,
      WriteChunkFn onWrite,
      void* writeCtx,
      ProgressFn onProgress = nullptr,
      void* progressCtx = nullptr,
      CancelFn shouldCancel = nullptr,
      void* cancelCtx = nullptr,
      std::string* outSuggestedFilename = nullptr,
      ApiError* outError = nullptr) = 0;
};

}  // namespace rpihub
```
`RpiClient` wraps `IRpiTransport&` and provides strongly-typed methods for every endpoint in `docs/protocol.md`:
- `checkHealth(HealthInfo&)`, `getHubStatus(HubStatus&)`
- `getNetStatus(NetStatus&)`, `scanWifi(bool rescan, std::vector<WifiScanItem>&)`, `connectWifiProfile(std::string_view profile, WifiConnectResult&)`, `connectWifiCredentials(std::string_view ssid, std::string_view password, bool save, WifiConnectResult&)`, `setHotspot(bool enable, HotspotResult&)`
- `listTgDialogs(int offset, int limit, TgDialogPage&)`, `listTgMessages(std::string_view chatId, std::string_view beforeId, int limit, bool markRead, TgMessageList&)`, `getTgMessagePage(std::string_view chatId, std::string_view msgId, int page, int pageChars, TextPage&)`, `listTgTemplates(std::vector<TgTemplate>&)`, `sendTgReply(std::string_view chatId, int templateId, std::string_view replyToMsgId, TgReplyResult&)`
- `listSites(std::vector<SiteInfo>&)`, `listSiteItems(std::string_view siteId, int offset, int limit, bool refresh, SiteItemPage&)`, `getSiteArticlePage(std::string_view siteId, std::string_view itemId, int page, int pageChars, SiteArticlePage&)`, `downloadSiteArticle(std::string_view siteId, std::string_view itemId, std::string_view format, WriteChunkFn, void*, ProgressFn, void*, CancelFn, void*, std::string* outFilename)`
- `listFileRoots(std::vector<FileRoot>&)`, `listFiles(std::string_view root, std::string_view path, int offset, int limit, FileListPage&)`, `readFilePage(std::string_view root, std::string_view path, int page, int pageChars, TextPage&)`, `downloadFile(std::string_view root, std::string_view path, std::string_view format, WriteChunkFn, void*, ProgressFn, void*, CancelFn, void*, std::string* outFilename)`
- `activeTransport()` (`TransportKind` of last successful call: `WifiHttp`, `BleGatt`, or `None`).

### 2.4 Critical ESP32-S3 Radio & NimBLE Coexistence Rules (`WifiHttpTransport` & `BleGattTransport`)
1. **`BlePageTurner` Non-Regression**:
   - Before `BleGattTransport` initializes NimBLE, call `bleturner::stopNow(2000)` (`<BlePageTurner.h>`). (Normally `ActivityManager::loop()` already calls `bleturner::beforeScreenChange(0, false)` when leaving `Home`/`Reader`, tearing down `BleKeyboardHost`; `bleturner::stopNow(2000)` guarantees `BleKeyboardHost` is 100% stopped even in edge cases.)
   - Before calling `NimBLEDevice::init("X4C-Hub")`, check `if (NimBLEDevice::isInitialized()) { NimBLEDevice::deinit(true); vTaskDelay(pdMS_TO_TICKS(20)); }`, then call `NimBLEDevice::init("X4C-Hub")` and `NimBLEDevice::setMTU(247)`.
   - **Client Slot Leak Prevention** (mirroring `BleKeyboardHost.cpp:781-806`): In `BleGattTransport::disconnect()`, **NEVER** call `NimBLEDevice::deinit(true)` while a `NimBLEClient` is still connected/disconnecting! First call `client->cancelConnect(); if (client->isConnected()) client->disconnect();`, wait (up to `1500 ms` in `10 ms` slices) until `!client->isConnected()`, call `NimBLEDevice::deleteClient(client); client = nullptr;`, stop any active `NimBLEScan`, and **then** call `NimBLEDevice::deinit(true)`. This returns ~46 KB of internal SRAM + PSRAM pools and ensures `BlePageTurner` starts cleanly when the user returns to `Home` or `Reader`!
2. **Wi-Fi + NimBLE Power-Save Coexistence on ESP32-S3 (`dio_opi` core)**:
   - ESP32-S3 shares one 2.4 GHz radio/antenna between Wi-Fi and BLE via ESP-IDF's software coexistence arbiter, which **requires `WIFI_PS_MIN_MODEM`** whenever BLE is initialized alongside Wi-Fi (`esp_wifi_set_ps(WIFI_PS_NONE)` fails or starves BLE if NimBLE is initialized).
   - Therefore:
     - In `WifiHttpTransport`: Only disable Wi-Fi modem sleep (`esp_wifi_set_ps(WIFI_PS_NONE)`) when `!NimBLEDevice::isInitialized()`, restoring the previous mode after the transfer.
     - In `DualRpiTransport`: When `Auto` selects `WifiHttpTransport` (i.e. `WiFi.status() == WL_CONNECTED` and `/api/v1/health` succeeds within `2500 ms`), keep `BleGattTransport` **disconnected/uninitialized** so Wi-Fi gets full throughput and maximum heap. Only initialize `BleGattTransport` when `transport == BleOnly`, or in `Auto` when Wi-Fi is not connected or HTTP fails to reach RPi! Conversely, if the user joins RPi's Wi-Fi Hotspot after toggling it over BLE, disconnect `BleGattTransport` (`NimBLEDevice::deinit(true)`) once Wi-Fi HTTP connects so bulk downloads run at full `WIFI_PS_NONE` speed!
3. **CPU Clock & Watchdog Safety**:
   - Hold `HalPowerManager::Lock` (`<HalPowerManager.h>`) while `BleGattTransport` connects/transfers or `WifiHttpTransport` transfers so CPU frequency is not scaled down during radio work.
   - Inside blocking wait loops (HTTP socket reads or waiting on BLE TX notify completion semaphore), pump `vTaskDelay(pdMS_TO_TICKS(10))` and invoke `shouldCancel(cancelCtx)` so the FreeRTOS IDLE watchdog never trips and the physical `Back` button cancels responsive within `< 50 ms`.

---

## 3. Firmware UI & CrossPoint Integration (`firmware/src/` — Owned by `@fw-dev`)

### 3.1 Exact File List to Add / Modify
**New Files (`firmware/src/`)**:
- `src/RpiHubStore.h` / `src/RpiHubStore.cpp`: Singleton settings/transport holder:
  - Loads defaults -> merges `/.crosspoint/rpi_hub.cfg` -> if `/rpi_hub.cfg` exists on SD root, merges it and saves to `/.crosspoint/rpi_hub.cfg` (so user can drop `/rpi_hub.cfg` onto SD root without typing!).
  - Owns shared `rpihub::WifiHttpTransport`, `rpihub::BleGattTransport`, `rpihub::DualRpiTransport`, and `rpihub::RpiClient` lifecycle for the active RPi Hub session (`shutdownSession()` tears down BLE & closes keep-alive sockets on exit/sleep/reader launch).
- `src/activities/rpihub/RpiHubHomeActivity.h` / `.cpp` (`UiListActivity`):
  - Header: `"RPi Hub"` (`STR_RPI_HUB`), right subtitle showing active transport badge (`"[Wi-Fi]"` / `"[BLE]"` / `"[--]"`)!
  - Top status row + action entries:
    1. **Status / Refresh** (`subtitle` shows RPi hostname, SSID/Hotspot, IP, Internet OK/Offline, CPU temp, TG unread count; `Confirm` refreshes `/api/v1/status`)
    2. **Telegram** (`STR_RPI_TELEGRAM`, subtitle shows unread badge if available -> pushes `RpiTelegramActivity`)
    3. **Сайты и RSS / Websites** (`STR_RPI_SITES` -> pushes `RpiSitesActivity`)
    4. **Файлы на RPi / RPi Files** (`STR_RPI_FILES` -> pushes `RpiFilesActivity`)
    5. **Сеть RPi / RPi Network** (`STR_RPI_NETWORK` -> pushes `RpiNetworkActivity`)
    6. **Настройки Хаба / Hub Settings** (`STR_RPI_SETTINGS` -> pushes `RpiSettingsActivity`)
  - Note on Activity Stack Memory: Keep sub-activities lean, or push max 1-2 deep (`RpiHubHomeActivity` -> `RpiTelegramActivity` -> `RpiPagedReaderActivity`). Release temporary row/page buffers in `onExit()`. When `RpiHubHomeActivity` itself exits (`onBackButton()` -> `onGoHome(HomeMenuItem::RPI_HUB)`), call `RPI_HUB_STORE.shutdownSession()` so all BLE/HTTP memory is freed back to stock CrossPoint!
- `src/activities/rpihub/RpiPagedReaderActivity.h` / `.cpp` (`Activity`):
  - Shared e-ink paginated UTF-8 text viewer used by **Telegram long messages**, **Preset Website articles**, and **RPi Files ("Read online")**!
  - Modeled directly on `DictionaryDefinitionActivity` (`src/activities/reader/DictionaryDefinitionActivity.cpp:253-372, 677-743`):
    - Fetches one remote text chunk (`page = 0..total_pages-1`, `~1800` chars) via `PageProvider` callback, word-wraps it into local screen sub-pages (`std::vector<LineSpan>` byte offsets into `currentChunkText` using `SETTINGS.getReaderFontId()`, `SETTINGS.getReaderLineCompression()`, and `FontCacheManager::PrewarmScope` so both built-in NotoSans Cyrillic and SD/TTF fonts render crisply!).
    - Stepping forward past the last local sub-page of remote chunk `P` automatically fetches remote chunk `P + 1`; stepping backward past sub-page `0` of remote chunk `P > 0` fetches remote chunk `P - 1` and lands on its last sub-page!
    - Header shows title + `"Стр. X/Y"` (`"p. X/Y"`).
    - Physical Buttons on X4C:
      - `PageForward` / `Down` / `Right`: Next page
      - `PageBack` / `Up` / `Left`: Previous page
      - `Confirm`: Opens contextual `OptionPopup` action menu!
        - In **Telegram mode**: `"Ответить шаблоном..."` (if `canReply`), `"Обновить"`, `"Закрыть"`
        - In **Sites Article mode**: `"Сохранить EPUB на SD"`, `"Сохранить TXT на SD"`, `"Перейти к началу"`, `"Закрыть"`
        - In **RPi Files Online mode**: `"Скачать EPUB на SD"` (if supported), `"Скачать TXT на SD"`, `"Скачать оригинал на SD"`, `"Закрыть"`
      - `Back`: Returns to list (`finish()`).
- `src/activities/rpihub/RpiTelegramActivity.h` / `.cpp` (`UiListActivity`):
  - Two internal view levels (`View::DIALOGS` and `View::MESSAGES`, so `Back` pops `MESSAGES -> DIALOGS -> finish()` without extra stacked activities!):
    - `DIALOGS`: Lists chats with unread count (`"[3]"` in `item.value`), last message preview in `item.subtitle`, + `"[Загрузить ещё...]"` row when `hasMore`. `Confirm` opens `MESSAGES` for that chat.
    - `MESSAGES`: Top row `"[Ответить шаблоном]"` (when `canReply == true`) + `"[Обновить]"`, followed by messages (`sender + date` in `label`, `media + text` wrapped 2 lines in `subtitle`), + `"[Старые сообщения...]"` when `hasOlder`.
    - Pressing `Confirm` on `"[Ответить шаблоном]"` fetches `/api/v1/tg/templates` (cached for session) and opens `OptionPopup` listing templates -> sends `POST /api/v1/tg/reply` (no character keyboard!).
    - Pressing `Confirm` on any message opens `OptionPopup`: `"Читать полностью"` (launches `RpiPagedReaderActivity` via `/api/v1/tg/message_page`), `"Ответить на это сообщение"` (if `canReply`, opens templates `OptionPopup` with `reply_to_msg_id`), `"Отмена"`.
- `src/activities/rpihub/RpiSitesActivity.h` / `.cpp` (`UiListActivity`):
  - Two internal levels (`View::SITES` -> `View::ITEMS`):
    - `SITES`: Lists configured RPi sites (`name`, `url` subtitle).
    - `ITEMS`: Top row `"[Обновить ленту]"` (`refresh=1`), followed by feed articles (`title`, `date + summary` subtitle), + `"[Далее...]"` pagination row.
    - `Confirm` on an article opens `RpiPagedReaderActivity` (or long-press / inside reader `Confirm` saves `.epub` or `.txt` to `/rpi_downloads/` and prompts `"Открыть в читалке?"` -> `RPI_HUB_STORE.shutdownSession(); activityManager.goToReader(savedPath);`!).
- `src/activities/rpihub/RpiFilesActivity.h` / `.cpp` (`UiListActivity`):
  - Directory browser across `/api/v1/files/roots` -> `/api/v1/files/list` (`root`, `currentPath` stack; `Back` steps up to `parent_path`, then roots, then `finish()`).
  - `Confirm` on a directory enters it; `Confirm` on a file opens `OptionPopup` tailored to `item.canReadOnline` & `item.convertFormats`:
    - `"Читать онлайн (RPi)"` -> pushes `RpiPagedReaderActivity` (`/api/v1/files/read`)
    - `"Скачать как EPUB на SD"` -> streams `/api/v1/files/download?format=epub` (or `/chunk` over BLE) to `/rpi_downloads/<stem>.epub`
    - `"Скачать как TXT на SD"` -> streams `format=txt` to `/rpi_downloads/<stem>.txt`
    - `"Скачать оригинал на SD"` -> streams `format=raw` to `/rpi_downloads/<name>`
  - After any SD download completes: if `FsHelpers` / CrossPoint supports reading the saved file (`.epub`, `.txt`, `.md`, `.xtc`, `.xtch`, `.bmp`), `OptionPopup` asks `"Файл сохранён: <filename>. Открыть?"` -> `["Открыть в читалке", "Остаться в списке"]`. Choosing `"Открыть в читалке"` calls `RPI_HUB_STORE.shutdownSession()` and `activityManager.goToReader(savedSdPath)`!
- `src/activities/rpihub/RpiNetworkActivity.h` / `.cpp` (`UiListActivity`):
  - Works identically over **BLE** and **Wi-Fi**!
  - Rows:
    1. **Статус RPi** (`label`: SSID / Hotspot / Offline, `subtitle`: IP, Internet `Да/Нет`, CPU °C, RAM; `Confirm` refreshes `/api/v1/net/status`)
    2. **Поделиться Wi-Fi с Xteink -> RPi** (**CRITICAL FEATURE**):
       - Calls `WIFI_STORE.loadFromFile()` and `WIFI_STORE.getCredentialSummaries()` (`src/WifiCredentialStore.h:56`) — does **NOT** need X4C's Wi-Fi radio turned on!
       - Opens `OptionPopup` listing all saved Wi-Fi SSIDs on X4C (marking `lastConnectedSsid` first).
       - On selection, retrieves plaintext credentials via `WIFI_STORE.findCredential(ssid)` (`src/WifiCredentialStore.h:51`) and sends `POST /api/v1/net/wifi/connect` (`{ssid, password, save: true}`) to RPi (over BLE or HTTP)!
    3. **Сканировать Wi-Fi на RPi**:
       - Calls `GET /api/v1/net/wifi/scan?rescan=1`.
       - Displays discovered RPi networks (`SSID`, `signal% + security + [Сохр.]`).
       - Selecting a network:
         - If `saved == true` on RPi or `security == "OPEN"`, connects RPi directly (`POST /api/v1/net/wifi/connect`).
         - If X4C's `WIFI_STORE.findCredential(ssid)` has a saved password for that SSID, offers `"Подключить (пароль с X4C)"`!
         - Also offers `"Ввести пароль..."` (`KeyboardEntryActivity`) as optional fallback.
    4. **Сохранённые сети RPi**:
       - Lists `saved_profiles` from RPi; `Confirm` switches RPi to that saved profile.
    5. **Точка доступа RPi (Hotspot)**:
       - Toggles `POST /api/v1/net/hotspot` (`{"enable": !hotspotActive}`).
       - When Hotspot is ON (showing `SSID`, `password`, `10.42.0.1`), an extra convenience row **"Подключить X4C к точке доступа RPi"** joins X4C's `WiFi.begin(hotspotSsid, hotspotPassword)`, sets session HTTP host override to `10.42.0.1`, disconnects BLE once connected, and switches active transport to fast Wi-Fi HTTP for multi-megabyte book transfers!
    6. **Подключить Wi-Fi самой читалки (X4C)**:
       - Launches CrossPoint's existing `WifiSelectionActivity` via `startActivityForResult` so the user can connect X4C to a router without leaving RPi Hub.
- `src/activities/rpihub/RpiSettingsActivity.h` / `.cpp` (`UiListActivity`):
  - Transport mode cycle (`Auto (Wi-Fi / BLE)` / `Только Wi-Fi` / `Только BLE`) via `OptionPopup`.
  - Reload `/rpi_hub.cfg` from SD card (`Confirm` re-imports `/rpi_hub.cfg` and displays status popup).
  - Write template `/rpi_hub.cfg` to SD root (creates `/rpi_hub.cfg` if missing so user can edit it easily over USB Drive).
  - Edit `Host / IP` (`KeyboardEntryActivity` with `InputType::Url`), `Port`, `Auth Token`, `BLE Name`.

### 3.2 Exact Existing CrossPoint Integration Hooks (`firmware/src/`)
1. **`src/activities/ActivityManager.h` & `ActivityManager.cpp`**:
   - Add `RPI_HUB` to `enum class HomeMenuItem`:
     `enum class HomeMenuItem { NONE, FILE_BROWSER, LIBRARY, RPI_HUB, PLUGINS, OPDS_BROWSER, FILE_TRANSFER, SETTINGS_MENU };`
   - Add `void goToRpiHub();` to `ActivityManager` (`replaceActivity(makeUniqueNoThrow<RpiHubHomeActivity>(renderer, mappedInput))`).
   - In `ActivityManager::goHome(...)` (`ActivityManager.cpp:395`), map `activityName == "RpiHubHome"` -> `initialMenuItem = HomeMenuItem::RPI_HUB;`.
2. **`src/activities/home/HomeActivity.h` & `HomeActivity.cpp` + Theme Safety**:
   - Add `"RPi Hub"` (`tr(STR_RPI_HUB)`, icon `UIIcon::Hotspot` or `UIIcon::Wifi`) to `HomeActivity` menu right after `LIBRARY` (index 2).
   - **CRITICAL THEME BOUNDS FIXES** (verified from source inspection):
     - In `src/components/CoverGridHomeUi.h:66`: bump `std::array<freeink::ui::TabItem, 5> tabItems;` -> `std::array<freeink::ui::TabItem, 6> tabItems;` and update `CoverGridHomeUi.cpp:291` `ICONS[]` & tab loop (`6` slots) so Cover Grid theme never writes out-of-bounds when `slotTab != NONE`!
     - In `src/components/themes/BaseTheme.cpp:779` (`BaseTheme::drawButtonMenu`): Classic theme has `460..760` (`300 px`) menu height and `53 px` row step (fits 5 rows; 6 rows when `Plugins`/`OPDS` is also visible = `318 px`, overlapping `buttonHints` by `18 px`). Add simple page-windowing (`const int rowStep = BaseMetrics::values.menuRowHeight + BaseMetrics::values.menuSpacing; const int pageItems = std::max(1, (rect.height - BaseMetrics::values.verticalSpacing) / rowStep); const int pageStart = (std::max(0, selectedIndex) / pageItems) * pageItems;`) — identical to `RoundedRaffTheme::drawButtonMenu` (`RoundedRaffTheme.cpp:151-158`) — and update `HomeActivity.cpp:494` touch row offset if paged. (Note: default `LyraTheme` has `446 px` menu space and `6 * 72 - 8 = 424 px`, so all 6 items fit on one screen in Lyra!)
3. **`src/main.cpp` Sleep Hook**:
   - In `setup()` after `OPDS_STORE.loadFromFile()`: call `RPI_HUB_STORE.loadConfig();` (reads `/.crosspoint/rpi_hub.cfg` / `/rpi_hub.cfg` if present — zero heap if absent, zero radio activity at boot!).
   - In `enterDeepSleep()` (`src/main.cpp:607`, right next to `bleturner::beforeSleep(2000)`): call `RPI_HUB_STORE.shutdownSession();` so if the user presses Power to sleep while inside RPi Hub over BLE, `BleGattTransport` tears down `NimBLEDevice` cleanly before sleep!
4. **I18n Strings (`lib/I18n/translations/english.yaml` & `russian.yaml`)**:
   - Add `STR_RPI_*` keys to `english.yaml` AND `russian.yaml`, then run:
     ```bash
     python3 scripts/gen_i18n.py lib/I18n/translations lib/I18n/
     ```
   - Built-in CrossPoint fonts (`notosans_12/14/16/18` and `ubuntu_8/10/12`) already contain full Cyrillic glyphs (`russian.yaml` is built-in via `custom_i18n_builtin_langs = all`), so Russian UI and Russian Telegram/Sites/Book content work out-of-the-box with zero extra font flash bloat!
5. **SD Download Staging Safety**:
   - All downloads MUST use `HalStorage` (`Storage.ensureDirectoryExists(downloadDir.c_str())`, `HalFile` via `Storage.openFileForWrite("RPI", tmpPartPath, file)` writing to `<dest>.part`, `file.flush(); file.close();`, then `Storage.replaceFile(tmpPartPath.c_str(), destPath.c_str())`; on cancel/error, `file.close(); Storage.remove(tmpPartPath.c_str());`). Never touch SdFat directly (`architecture-hal.md:42`).

---

## 4. Raspberry Pi 4B Daemon (`rpi-hub/` — Owned by `@rpi-dev` & `@rpi-ble-net`)

### 4.1 Directory Layout & Exact Ownership
```text
rpi-hub/
├── pyproject.toml                  # [@rpi-dev] Dependencies & scripts entrypoints
├── config.example.yaml             # [@rpi-dev] Complete Russian+English commented config
├── README.md                       # [@rpi-dev] Setup, Telethon login, BLE/Hotspot, X4C /rpi_hub.cfg guide (RU + EN)
├── scripts/
│   └── install_rpi.sh              # [@rpi-ble-net] RPi OS apt packages (bluez, network-manager), venv, Bluetooth experimental/permissions, systemd enable
├── systemd/
│   └── rpi-hub.service             # [@rpi-ble-net] Systemd unit with AmbientCapabilities / D-Bus & NetworkManager access
├── rpi_hub/
│   ├── __init__.py                 # [@rpi-dev]
│   ├── config.py                   # [@rpi-dev] Pydantic / YAML typed config loader
│   ├── main.py                     # [@rpi-dev] FastAPI app factory, lifespan (starts Telethon, BleGattServer, optional mDNS), uvicorn runner
│   ├── tg_login.py                 # [@rpi-dev] Interactive CLI (`python -m rpi_hub.tg_login`) creating Telethon `.session` file
│   ├── api/                        # [@rpi-dev] FastAPI routers matching docs/protocol.md 100%
│   │   ├── __init__.py
│   │   ├── deps.py                 # Auth bearer/X-Hub-Token dependency + standard ApiError exception handler
│   │   ├── routes_system.py        # GET /api/v1/health, POST /api/v1/auth/hello, GET /api/v1/status, POST /api/v1/rpc
│   │   ├── routes_net.py           # /api/v1/net/* -> delegates to rpi_hub.net.NetworkManager
│   │   ├── routes_tg.py            # /api/v1/tg/* -> delegates to TelegramService
│   │   ├── routes_sites.py         # /api/v1/sites/* -> delegates to SitesService
│   │   └── routes_files.py         # /api/v1/files/* -> delegates to FilesService
│   ├── services/                   # [@rpi-dev] Domain logic
│   │   ├── __init__.py
│   │   ├── paginator.py            # Paragraph/word-aware UTF-8 text paginator (page_chars)
│   │   ├── epub_builder.py         # Clean valid EPUB 2/3 generator (UTF-8 XHTML, mimetype first uncompressed, container.xml, content.opf, toc.ncx)
│   │   ├── telegram_service.py     # Telethon client wrapper + graceful offline/unconfigured handling
│   │   ├── sites_service.py        # httpx + feedparser + trafilatura / BeautifulSoup4 + TTL cache
│   │   └── files_service.py        # Sandboxed path resolver + txt/md/epub/fb2/pdf/docx parsers & converters (encoding detection: utf-8, cp1251, koi8-r)
│   ├── ble/                        # [@rpi-ble-net] BlueZ GATT Peripheral + Framing
│   │   ├── __init__.py             # Exports BleFrameCodec, BleApiBridge, BleGattServer
│   │   ├── framing.py              # Exact CRC-16/CCITT-FALSE, encode_frames(), FrameReassembler matching docs/protocol.md §1.2.3
│   │   ├── bridge.py               # BleApiBridge dispatching BLE JSON envelopes into FastAPI ASGI app in-process
│   │   └── gatt_server.py          # BlueZ D-Bus GattManager1 + LEAdvertisingManager1 peripheral (`dbus-fast`)
│   └── net/                        # [@rpi-ble-net] NetworkManager (`nmcli`) + System Telemetry
│       ├── __init__.py             # Exports NetworkManager, NetCommandError
│       └── manager.py              # Safe async subprocess_exec nmcli wrapper (status, scan, profiles, connect, hotspot, CPU temp/RAM)
└── tests/
    ├── conftest.py                 # [@rpi-dev] Shared fixtures
    ├── test_api_protocol.py        # [@rpi-dev] All HTTP endpoints, auth, /rpc, chunk & binary downloads
    ├── test_tg_service.py          # [@rpi-dev] Mocked Telethon dialogs, messages, templates-only reply, offline errors
    ├── test_sites_service.py       # [@rpi-dev] RSS + Russian HTML extraction, pagination, EPUB/TXT export
    ├── test_files_service.py       # [@rpi-dev] Path traversal defense, utf-8/cp1251 txt/md/fb2/epub/pdf/docx read & EPUB conversion
    ├── test_ble_framing.py         # [@rpi-ble-net] CRC vectors, MTU=23..517, multi-byte Cyrillic split at every byte boundary, BleApiBridge
    └── test_net_manager.py         # [@rpi-ble-net] Mocked nmcli outputs, Wi-Fi scan dedupe, credential connect (no shell injection!), hotspot toggle
```

### 4.2 Exact Python Dependencies (`rpi-hub/pyproject.toml` — Owned by `@rpi-dev`)
`@rpi-dev` MUST include all dependencies needed by BOTH `@rpi-dev` and `@rpi-ble-net` in `pyproject.toml`:
- Runtime:
  - `fastapi>=0.115.0`
  - `uvicorn[standard]>=0.30.0`
  - `pydantic>=2.8.0`
  - `pyyaml>=6.0.1`
  - `httpx>=0.27.0`
  - `telethon>=1.36.0`
  - `feedparser>=6.0.11`
  - `trafilatura>=1.12.0`
  - `beautifulsoup4>=4.12.3`
  - `lxml>=5.2.0`
  - `ebooklib>=0.18`
  - `pypdf>=4.3.0`
  - `python-docx>=1.1.2`
  - `dbus-fast>=2.24.0` *(pure Python + optional Cython wheel on Linux for async BlueZ D-Bus GATT server by `@rpi-ble-net`)*
  - `zeroconf>=0.132.0` *(optional/graceful mDNS advertisement)*
- Dev / Test:
  - `pytest>=8.2.0`
  - `pytest-asyncio>=0.23.8`

### 4.3 Exact Seam Contracts Between `@rpi-dev` and `@rpi-ble-net`

#### Seam 1: `rpi_hub.net.NetworkManager` (`@rpi-ble-net` implements, `@rpi-dev` calls)
```python
# Exported from rpi_hub/net/__init__.py:
class NetCommandError(Exception):
    def __init__(self, message: str, code: str = "NET_ERROR"):
        super().__init__(message)
        self.code = code
        self.message = message

class NetworkManager:
    def __init__(
        self,
        *,
        wifi_iface: str = "wlan0",
        hotspot_con_name: str = "x4c-hotspot",
        hotspot_ssid: str = "X4C-RPi-Hotspot",
        hotspot_password: str = "xteink1234",
        hotspot_ip: str = "10.42.0.1",
        http_port: int = 8765,
        connectivity_check_url: str = "http://connectivitycheck.gstatic.com/generate_204",
        runner: Any = None,  # Optional injectable async command runner for pytest
    ) -> None: ...

    # Returns dict for GET /api/v1/status:
    # {"hostname": str, "uptime_sec": int, "cpu_temp_c": float, "mem_used_pct": int,
    #  "net": {"wifi_state": str, "ssid": str|None, "ip": str|None, "signal_pct": int,
    #          "internet": bool, "hotspot_active": bool, "hotspot_ssid": str, "hotspot_ip": str}}
    async def get_system_summary(self) -> dict[str, Any]: ...

    # Returns full dict matching GET /api/v1/net/status (without "ok", or with "ok": True — route ensures "ok": True)
    async def get_status(self) -> dict[str, Any]: ...

    # Returns list of dicts matching GET /api/v1/net/wifi/scan `items`
    async def scan_wifi(self, rescan: bool = True) -> list[dict[str, Any]]: ...

    # Returns list of dicts matching GET /api/v1/net/wifi/profiles `profiles`
    async def list_saved_profiles(self) -> list[dict[str, Any]]: ...

    # Connects to saved `profile` OR `(ssid, password, save)`.
    # If `defer_sec > 0` (used by HTTP route when X-Transport != "ble"), validates inputs immediately,
    # schedules the actual nmcli switch via `asyncio.create_task` after `defer_sec`, and returns `"switching": True`.
    # If `defer_sec == 0` (used over BLE), awaits nmcli completion and returns updated state with `"switching": False`.
    async def connect_wifi(
        self,
        *,
        profile: str | None = None,
        ssid: str | None = None,
        password: str | None = None,
        save: bool = True,
        defer_sec: float = 0.0,
    ) -> dict[str, Any]: ...

    # Enables or disables local Wi-Fi Hotspot (`x4c-hotspot`, `ipv4.method shared`, `ipv4.addresses 10.42.0.1/24`).
    # Honors `defer_sec` identically to `connect_wifi`.
    async def set_hotspot(self, enable: bool, *, defer_sec: float = 0.0) -> dict[str, Any]: ...
```
- **`nmcli` Security Rules**:
  - ALWAYS execute `asyncio.create_subprocess_exec("nmcli", *args, stdout=PIPE, stderr=PIPE)` — **NEVER** `shell=True` or shell string interpolation.
  - Validate SSID (`1 <= len(ssid.encode("utf-8")) <= 64`, no `\x00` or control chars `< 0x20`) and password (`0` or `8..64` chars for WPA-PSK; reject leading `-` flag injection by passing `--` or explicit property key/value pairs like `nmcli device wifi connect <ssid> password <pw> ifname <iface>` where `<ssid>` is validated, or creating/modifying connection profile via `nmcli connection add type wifi con-name <name> ifname <iface> ssid <ssid> wifi-sec.key-mgmt wpa-psk wifi-sec.psk <pw>`!). Using `nmcli connection add/modify` with explicit `ssid` and `wifi-sec.psk` properties prevents `nmcli` from misinterpreting an SSID starting with `-` as a flag AND works even if the AP isn't currently in the scan cache!
  - Redact passwords (`"***"`) in all log output.
  - Use `nmcli --terse --escape yes` and unescape `\:` when parsing terse colon-delimited output so SSIDs containing `:` parse accurately.
  - When `nmcli` binary is missing on a dev/test machine (and no mock `runner` is injected), degrade gracefully (`wifi_state: "unavailable"`, raise `NetCommandError("nmcli unavailable on this host", code="NET_ERROR")` on write actions).

#### Seam 2: `rpi_hub.ble.BleApiBridge` & `BleGattServer` (`@rpi-ble-net` implements, `@rpi-dev` wires in `main.py`)
```python
# Exported from rpi_hub/ble/__init__.py:
class BleApiBridge:
    def __init__(self, app: Any, auth_token: str = "", max_req_bytes: int = 32768) -> None: ...

    # Takes a reassembled UTF-8 request JSON bytes (or str) for `session_id` (e.g. BlueZ device object path),
    # parses {"m", "p", "t", "q", "b"}, enforces session/envelope auth_token, dispatches in-process via
    # httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://ble.local")
    # with header `X-Transport: ble` and `Authorization: Bearer <token>`,
    # and returns serialized UTF-8 JSON bytes of `{"s": status_code, "d": json_data}`.
    async def handle_json_message(self, raw_request: bytes, session_id: str = "default") -> bytes: ...

    def clear_session(self, session_id: str) -> None: ...

class BleGattServer:
    def __init__(
        self,
        bridge: BleApiBridge,
        *,
        local_name: str = "X4C-RPi-Hub",
        adapter: str = "hci0",
        enabled: bool = True,
    ) -> None: ...

    # Connects to system D-Bus (`dbus_fast.aio.MessageBus(bus_type=BusType.SYSTEM)`), exports
    # org.freedesktop.DBus.ObjectManager + GattService1 + RX/TX GattCharacteristic1 + LEAdvertisement1,
    # and registers with org.bluez.GattManager1 and org.bluez.LEAdvertisingManager1 on /org/bluez/<adapter>.
    # Returns True if active; catches FileNotFoundError / DBusError cleanly, logs a warning, and returns False
    # when BlueZ / system D-Bus is unavailable (dev environment / CI).
    async def start(self) -> bool: ...
    async def stop(self) -> None: ...
    @property
    def is_running(self) -> bool: ...
```

### 4.4 `config.example.yaml` Schema (`rpi-hub/config.example.yaml`)
```yaml
server:
  host: "0.0.0.0"
  port: 8765
  auth_token: "change-me-x4c-secret"   # Empty "" disables auth requirement
  mdns_enabled: true
  mdns_hostname: "rpi-hub"             # Advertises rpi-hub.local:8765
  cache_dir: "~/.cache/x4c-rpi-hub"

ble:
  enabled: true
  adapter: "hci0"
  local_name: "X4C-RPi-Hub"
  max_download_bytes: 524288           # 512 KiB max for /chunk over BLE

network:
  wifi_iface: "wlan0"
  hotspot_con_name: "x4c-hotspot"
  hotspot_ssid: "X4C-RPi-Hotspot"
  hotspot_password: "xteink1234"       # >= 8 chars (WPA2)
  hotspot_ip: "10.42.0.1"
  connectivity_check_url: "http://connectivitycheck.gstatic.com/generate_204"

telegram:
  enabled: true
  api_id: 0                            # From https://my.telegram.org
  api_hash: ""
  session_path: "~/.local/share/x4c-rpi-hub/telegram"
  quick_replies:
    - "Ок, понял!"
    - "Скоро буду."
    - "Сейчас читаю, отвечу чуть позже."
    - "Спасибо!"
    - "Да"
    - "Нет"
    - "Перезвоню позже."

sites:
  cache_ttl_sec: 600
  presets:
    - id: "habr"
      name: "Хабр — Лучшее"
      kind: "rss"
      url: "https://habr.com/ru/rss/articles/top/daily/?fl=ru"
    - id: "opennet"
      name: "OpenNET — Новости"
      kind: "rss"
      url: "https://www.opennet.ru/opennews/opennews_all_utf.rss"
    - id: "elementy"
      name: "Элементы — Наука"
      kind: "rss"
      url: "https://elementy.ru/rss/news"

files:
  show_hidden: false
  roots:
    - id: "books"
      name: "Книги на RPi"
      path: "~/Books"
    - id: "docs"
      name: "Документы"
      path: "~/Documents"
```

---

## 5. Emulator & QA Verification Strategy (For `@reviewer`)

Because `qemu-system-xtensa` is not installed on this host while `g++` (C++20), `python3`, and `FreeInkUI`'s display target headers ARE present, verification proceeds in three thorough layers:

1. **Layer 1 — Production Firmware Build & Static/Memory Audit**:
   - Full PlatformIO build `pio run -e x4c` (`firmware/.pio/build/x4c/firmware.bin`) with zero errors.
   - Verify flash & internal SRAM footprint, `-fno-exceptions` safety (`makeUniqueNoThrow` / checked allocations, `< 256 B` stack locals, `.reserve()`), `HalFile` exclusive usage (no direct SdFat), `CoverGridHomeUi` `tabItems` size, `BlePageTurner` teardown symmetry (`NimBLEDevice::deleteClient` before `NimBLEDevice::deinit(true)`), and `enterDeepSleep()` BLE shutdown hook.
2. **Layer 2 — Live Cross-Language C++20 <-> Python E2E Integration Test**:
   - Compile `@fw-transport`'s exact production C++20 files (`BleFrameCodec.cpp`, `RpiJson.cpp`, `RpiHubConfig.cpp`, `RpiClient.cpp`, `DualRpiTransport.cpp`) on Linux host `g++ -std=c++20`.
   - Attach two host test transports to `rpihub::RpiClient`:
     1. A POSIX TCP `HostHttpTransport` talking over real localhost HTTP to a live running `uvicorn` `rpi-hub` server (with mocked Telethon & `nmcli`, real `FilesService`, real `SitesService`, real `EpubBuilder`, real auth token enforcement).
     2. A `BleChunkBridgeTransport` that encodes C++ requests through `rpihub::encodeBleFrames` at adversarial MTUs (`MTU = 23` [20-byte packets!], `MTU = 64`, `MTU = 247`), feeds raw chunk bytes into Python's `rpi_hub.ble.framing.FrameReassembler` -> `BleApiBridge` -> Python `encode_frames`, and feeds raw notification chunks back into C++'s `rpihub::BleFrameReassembler`! This proves **100% byte-for-byte C++ <-> Python BLE GATT framing, CRC-16, auth, and multi-byte Russian UTF-8 Cyrillic compatibility**!
3. **Layer 3 — Virtual 800×480 E-Ink Framebuffer Rendering & Button-Flow Verification**:
   - Using `GfxRenderer` + built-in CrossPoint Cyrillic fonts (`lib/EpdFont/builtinFonts/all.h`) or `FreeInkUIDisplayTarget.h` on an 800×480 monochrome framebuffer (48,000 bytes, matching `freeink-sdk/libs/ui/FreeInkUI/tools/render_gallery.cpp`), render the RPi Hub screens with Russian Cyrillic text (Hub Home, Telegram chat & quick-reply popup, Sites reader, RPi Files action popup, RPi Network Share-Wi-Fi screen) and export PNG/BMP screenshots to verify crisp UTF-8 Cyrillic rendering, margins, and zero dead-end button flows.
   - Note: Real hardware (`env:x4c`) also retains `CROSSPOINT_SERIAL_TEST_HOOKS` (`src/main.cpp:1080-1100`), supporting `CMD:KEY CONFIRM|BACK|HOME|NEXT|PREV` and `CMD:SCREENSHOT` over USB CDC.
