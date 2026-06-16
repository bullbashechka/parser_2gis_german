# Parser2GIS Bot

Telegram-бот для парсинга [2GIS](https://2gis.ru/) с выгрузкой результатов в CSV и
интеграцией с Bitrix24. Под капотом — CLI-скрапер `parser_2gis`, который управляет
Google Chrome через Chrome DevTools Protocol (CDP). Графический интерфейс (GUI) из
проекта удалён — единственный пользовательский интерфейс это Telegram-бот, парсер
работает в фоне.

```
Пользователь ─▶ Telegram-бот (bot/) ─▶ CLI-парсер (parser_2gis/) ─▶ Chrome ─▶ 2GIS
                      │
                      └─▶ CSV / Bitrix24
```

## Возможности

- Пошаговый диалог `/parse`: список URL → лимит записей → подтверждение → результат.
- Последовательный парсинг нескольких URL, каждый в своём Chrome-процессе.
- Дедупликация результатов по `2GIS URL`.
- Персональные наборы колонок CSV для каждого пользователя.
- Многопользовательский доступ по белому списку (`ALLOWED_USERS`).
- Интеграция с Bitrix24: создание лидов с дедупликацией по 2GIS URL.
- Опциональная админ-команда отката лидов (`/admin_rollback`).

## Требования

- Python **3.10+** (бот). Ядро парсера работает и на 3.7+.
- Установленный **Google Chrome** — без него реальный парсинг не запустится.
- ОС: Windows / macOS / Linux.

## Установка

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -U pip
pip install -e .                     # ядро парсера
pip install -r bot/requirements.txt  # зависимости бота
```

### macOS / Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -U pip
pip install -e .
pip install -r bot/requirements.txt
```

## Настройка (`.env`)

Скопируй шаблон и заполни значениями:

```bash
cp .env.example .env
chmod 600 .env      # обязательно на Unix — бот проверяет права при старте
```

Минимальный рабочий `.env`:

```dotenv
# Токен от @BotFather → /newbot
BOT_TOKEN=1234567890:AAFxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# chat_id'ы через запятую. Пусто = заблокированы все (fail-closed).
# Узнать свой id: @userinfobot → /start
ALLOWED_USERS=123456789

# Для каждого chat_id из ALLOWED_USERS — объект с колонками CSV и (опц.) Bitrix-вебхуком
CLIENT_FIELDS_JSON={"123456789": {"fields": "all", "bitrix_webhook": "https://your.bitrix24.ru/rest/1/xxxxxx/"}}

BOT_DRY_RUN=0                 # 1 = без Chrome, фейковый CSV (отладка диалога)
BOT_HEADLESS=0               # 0 = окно Chrome видно; 1 = фон (для сервера без дисплея)
ALLOW_INSECURE_NO_SANDBOX=0  # 1 (--no-sandbox) только если иначе Chrome не стартует
```

Подробнее по каждой переменной — в [`.env.example`](.env.example).

### Контроль доступа

| Переменная           | Назначение                                                                                                                                                        |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ALLOWED_USERS`      | Кто **вообще** может пользоваться ботом. Пусто = блокирует всех.                                                                                                  |
| `CLIENT_FIELDS_JSON` | Какие **колонки CSV** видит каждый `chat_id` и в какой **Bitrix24** уходят его лиды. Для каждого id из `ALLOWED_USERS` нужен явный объект, иначе бот не стартует. |

`fields` принимает либо `"all"` (все 16 колонок), либо явный список. Опции «всё кроме»
нет — нужные колонки перечисляются вручную. Пример «все колонки, кроме рейтинга и
количества отзывов»:

```dotenv
CLIENT_FIELDS_JSON={"123456789": {"fields": ["Наименование", "Описание", "Рубрики", "Адрес", "Микрорайон", "Город", "Часы работы", "Телефон 1", "Телефон 2", "Телефон 3", "E-mail 1", "Веб-сайт 1", "Веб-сайт 2", "2GIS URL"], "bitrix_webhook": "https://your.bitrix24.ru/rest/1/xxxxxx/"}}
```

Порядок колонок в списке = порядок столбцов в итоговом CSV.

#### Доступные колонки

`Наименование`, `Описание`, `Рубрики`, `Адрес`, `Микрорайон`, `Город`, `Часы работы`,
`Рейтинг`, `Количество отзывов`, `Телефон 1`, `Телефон 2`, `Телефон 3`, `E-mail 1`,
`Веб-сайт 1`, `Веб-сайт 2`, `2GIS URL`.

## Запуск

### Бот

```powershell
# Windows
.\.venv\Scripts\Activate.ps1
python -m bot.bot
```

```bash
# macOS / Linux
source .venv/bin/activate
python -m bot.bot
```

В консоли появится `INFO bot: Бот запущен. DRY_RUN=False`. Остановка — `Ctrl+C`.

### Smoke-тест без Telegram (без Chrome)

```bash
BOT_DRY_RUN=1 python -m bot.test_runner_smoke   # macOS/Linux
```

```powershell
$env:BOT_DRY_RUN="1"; python -m bot.test_runner_smoke   # Windows
```

### CLI-парсер напрямую (без бота)

```bash
parser-2gis -i https://2gis.ru/moscow/search/Аптеки -o output.csv -f csv \
  --parser.max-records 10 --chrome.headless yes
```

Аргументы `-i` (URL), `-o` (файл) и `-f` (`csv|xlsx|json`) обязательны.

## Команды бота

| Команда   | Действие                      |
| --------- | ----------------------------- |
| `/start`  | Приветствие и краткая справка |
| `/parse`  | Пошаговый диалог парсинга     |
| `/status` | Сколько задач сейчас в работе |
| `/cancel` | Отменить все активные задачи  |
| `/errors` | Последние 5 твоих ошибок      |

Rate limit: 5 команд за 60 секунд на `chat_id`.

## Bitrix24

Если в `CLIENT_FIELDS_JSON` у пользователя задан `bitrix_webhook` (HTTPS, домен
`*.bitrix24.{ru,com,kz,ua,by,kg}`), после парсинга появляется кнопка отправки лидов.
Перед отправкой бот загружает существующие лиды и пропускает дубли по 2GIS URL.

> **Важно:** код пользовательского поля «2GIS URL» захардкожен в
> [`bot/bitrix.py`](bot/bitrix.py) (`_PARSER_URL_FIELD`). Bitrix генерирует код вида
> `UF_CRM_<timestamp>` свой для каждого портала — при смене портала это значение нужно
> заменить, иначе дедупликация по URL и запись в поле работать не будут (сам URL при
> этом дублируется в `COMMENTS`).

## Запуск на сервере

Боту не нужен входящий трафик — он опрашивает Telegram через long polling.
На сервере без графического дисплея выставь `BOT_HEADLESS=1` (Chrome в фоне) и при
необходимости `ALLOW_INSECURE_NO_SANDBOX=1` (если Chrome иначе не стартует под
пользователем без user-namespace). Запуск держи под процесс-менеджером (systemd,
`pm2`, `supervisor` и т.п.), команда запуска — `python -m bot.bot`.

## Структура проекта

```
parser-2gis/
├── bot/                  Telegram-бот (вся бизнес-логика, пост-обработка)
│   ├── bot.py            Диалог /parse, прогресс, отдача CSV
│   ├── config.py         Чтение .env, контроль доступа
│   ├── parser_runner.py  Обёртка над CLIRunner парсера
│   ├── result_merger.py  Слияние CSV: dedup → фильтр колонок → итог
│   ├── bitrix.py         Клиент Bitrix24
│   └── admin.py          /admin_rollback
├── parser_2gis/          Ядро-скрапер (CLI), под капотом у бота
│   ├── parser/           Парсеры страниц 2GIS
│   ├── chrome/           Управление Chrome через CDP
│   └── writer/           Запись CSV/XLSX/JSON
└── .env.example          Шаблон конфигурации
```

## Логи

| ОС      | Путь к логу ошибок                                         |
| ------- | ---------------------------------------------------------- |
| Windows | `%LOCALAPPDATA%\parser-2gis\bot_errors.log`                |
| macOS   | `~/Library/Application Support/parser-2gis/bot_errors.log` |
| Linux   | `~/.config/parser-2gis/bot_errors.log`                     |
