# Discord Voice Bot (MVP)

Бот для Discord: мониторинг голосовых каналов, правила, кик по таймауту, pair stacking, дашборд и API.

---

## Быстрый старт (Docker)

1. **Скопируйте конфиг и заполните переменные:**
   ```bash
   copy .env.example .env
   ```
   В `.env` обязательно укажите:
   - `DISCORD_TOKEN` — токен бота из [Discord Developer Portal](https://discord.com/developers/applications)
   - `DISCORD_GUILD_ID` — ID вашего сервера (включите режим разработчика в Discord: Настройки → Расширенные → Режим разработчика)
   - `API_SECRET_KEY` — любой длинный случайный ключ для JWT (дашборд/API)

2. **Запуск:**
   ```bash
   docker-compose up -d
   ```
   Поднимется PostgreSQL и бот. Миграции БД выполняются автоматически при старте контейнера.

3. **Проверка:**
   - Бот должен появиться на сервере (Online).
   - API: `http://localhost:8000` (документация: `http://localhost:8000/docs`).

4. **Остановка:**
   ```bash
   docker-compose down
   ```

---

## Музыка в Discord

Музыкальный модуль включается через `MUSIC_ENABLED=true`. Задайте одинаковый
`LAVALINK_PASSWORD` для бота и Lavalink в `.env`. Поднимите профиль командой ниже.

```bash
docker compose --profile music up -d --build bot-api lavalink
```

Из сети Compose бот обращается к `http://lavalink:2333`. Lavalink не публикует
порт хоста. В тестовой гильдии боту нужны права на просмотр голосового канала,
подключение, воспроизведение звука и отправку сообщений в текстовый канал.

В голосовой комнате доступны `/play`, `/search`, `/queue`, `/join`, `/pause`,
`/resume`, `/skip`, `/stop`, `/volume` и `/seek`. Параметр `next` команды
`/play` ставит трек следующим. На гильдию создаётся одна общая очередь.
Участники текущей комнаты могут управлять ею без отдельной роли.

Владелец приложения может в голосовом канале включить личную диагностику
командой `/play debug:True` и выключить её через `/play debug:False`.
Режим действует для владельца на текущем сервере 15 минут или до перезапуска.
Можно указать трек сразу. Для немедленного запуска бот до 12 секунд ждёт
первого продвижения позиции или ошибки и обновляет личный ответ. Для очереди
показывает результат добавления. Движение позиции не доказывает слышимость
у слушателей. Для приёмки проверьте звук со второго клиента Discord.

Поиск по названию обращается к YouTube и SoundCloud. `/search` показывает до
пяти вариантов. Прямые ссылки YouTube, SoundCloud и Bandcamp сохраняют выбор
записи. Плейлисты YouTube и SoundCloud загружаются в исходном порядке.
Отчёт о плейлисте учитывает записи, возвращённые источником. YouTube может
скрывать удалённые видео и ограничивать размер выдачи.
Для Spotify, Apple Music, Tidal, VK Музыки и Яндекс Музыки используйте поиск
по названию и исполнителю.

`/play` также принимает вложение Discord или прямую публичную HTTPS-ссылку
на MP3, WAV, FLAC либо Ogg через стандартный порт 443. Для радио подходит прямая аудиотрансляция без
перемотки. HLS, DASH, M3U и PLS отклоняются. Предел для файла составляет 25 МиБ.
Сессия хранит до 100 МиБ одновременно и очищает временные файлы при завершении.
Lavalink читает их по внутреннему адресу `MUSIC_MEDIA_URL`, доступному только
в сети Compose. При запуске бота вне Compose задайте адрес, который доступен
контейнеру Lavalink, и соответствующий `MUSIC_MEDIA_PORT`.

Для проверки собственного аудиофайла положите разрешённый файл в `./sounds`,
задайте `MUSIC_SAMPLE_PATH=/opt/Lavalink/samples/<имя файла>` и вызовите
`/play sample`. На целевом VPS отдельно проверьте SoundCloud, прямой ролик и
плейлист YouTube, поиск, перенос между комнатами и восстановление после
краткого перезапуска Lavalink.

В [обзоре музыкальных сервисов](docs/music-providers.md) описаны варианты
подключения дополнительных источников, требования к токенам и ограничения по регионам.

### Новый VPS без публичной панели

Для автоматического деплоя через GitHub Actions используйте
[установку службы и проверку CI на VPS](docs/vps-production.md).
Следующие команды предназначены для отдельного ручного запуска.

В отдельной копии репозитория на Linux нужны Python 3.10+ и Docker Compose v2
с поддержкой `up --wait`. В Discord Developer Portal включите Server Members
Intent. Пригласите бота с областями `bot` и `applications.commands` и правами
на просмотр канала, отправку сообщений, встраивание ссылок, подключение и речь.

```bash
python3 scripts/music_vps.py init
read -rp 'BOT_DIGEST (64 hex): ' BOT_DIGEST
export BOT_DIGEST
python3 scripts/music_vps.py up
docker compose -f compose.vps.yaml ps
docker compose -f compose.vps.yaml logs --tail=80 bot-api
```

Для `up` и последующих команд Compose экспортируйте `BOT_DIGEST` в той же оболочке.
Возьмите 64 символа после `@sha256:` из поля `bot_image` файла `digests.json`
в артефакте `production-image-digests` успешного CI для проверенного push владельца
в текущую вершину `main`. Проверьте соответствие SHA конфигурации и запуска CI.
Скрипт проверяет формат digest, происхождение артефакта он не проверяет.
Нужен доступ на чтение образа в GHCR. Сборка на VPS не выполняется.
Начальный предел кучи JVM составляет 192 МиБ. Полное потребление контейнера
проверьте через `docker stats --no-stream` во время воспроизведения.

Команда `init` спрашивает ID гильдии и токен бота в терминале, создаёт
`.env` с правами 0600 и случайными паролями. Существующий файл сохраняется.
Храните резервную копию отдельно от Git. Сценарий рассчитан на новую БД
в томе `vibe-music_pgdata`. Повторный запуск `up` после обновления кода
сохраняет этот том. Не запускайте две копии бота с одним токеном.
Это обычный Vibe с его правилами и музыкой. Веб-панель и Uptime Kuma
не запускаются, порты на хосте не публикуются.

Перед запуском бота `up` проверяет версию Lavalink, авторизацию, плагин
YouTube и регистрацию источников. После миграций проверяет соединения с
БД и Discord и регистрацию /play в указанной гильдии. Проверьте в логах `slash_commands_synced` с нужным ID.
Для проверки поиска с адреса VPS выполните

```bash
docker compose -f compose.vps.yaml exec -T bot-api python -m src.bot.music.check --youtube-search "Beethoven Moonlight Sonata"
```

Можно добавить `--youtube-video URL`, `--youtube-playlist URL`,
`--soundcloud-track URL`, `--bandcamp-track URL` и `--sample` (если задан
`MUSIC_SAMPLE_PATH`). В кавычках передавайте публичные ссылки.
Проверка получает сведения о записях. Чтобы подтвердить звук, в Discord
выполните `/play` с той же ссылкой, добавьте второй трек, проверьте `/queue`,
`/pause`, `/resume`, `/skip` и `/stop`. Убедитесь, что слышны обе записи.

## Локальный запуск (без Docker бота)

Удобно для разработки: БД в Docker, бот и API — локально.

1. **Запустите только PostgreSQL:**
   ```bash
   docker-compose up -d db
   ```

2. **Создайте виртуальное окружение и установите зависимости:**
   ```bash
   python -m venv .venv
   .venv\Scripts\activate   # Windows
   # source .venv/bin/activate  # Linux/macOS
   pip install -r requirements-dev.lock
   ```

3. **Файл `.env`** — для локального запуска укажите подключение к локальной БД:
   ```env
   DATABASE_URL=postgresql+asyncpg://bot:password@localhost:5432/voice_bot
   ```
   Остальные переменные — как в `.env.example`.

4. **Миграции (один раз или после изменений схемы):**
   ```bash
   alembic upgrade head
   ```

5. **Запуск бота и API:**
   ```bash
   python -m src.main
   ```

---

## Хостинг (VPS / облако)

Подойдёт любой сервер с Docker (Linux): VPS (Hetzner, DigitalOcean, Timeweb и т.п.), облако (Yandex Cloud, Selectel).

### Шаги

1. **Сервер:** Ubuntu 22.04 (или аналог). Установите Docker и Docker Compose:
   ```bash
   sudo apt update && sudo apt install -y docker.io docker-compose-plugin
   sudo usermod -aG docker $USER
   # выйти и зайти снова в SSH
   ```

2. **Клонируйте проект на сервер** (или залейте файлы через git/scp):
   ```bash
   git clone <ваш-репозиторий> mvp_ds_bot && cd mvp_ds_bot
   ```

3. **Создайте `.env` на сервере** (как в «Быстрый старт»). Для одного сервера оставьте:
   - `DATABASE_URL=postgresql+asyncpg://bot:password@db:5432/voice_bot` (для docker-compose)
   - На проде смените `POSTGRES_PASSWORD` в `docker-compose.yml` и в `DATABASE_URL`.

4. **Запуск:**
   ```bash
   docker compose up -d --build
   ```

5. **Логи и перезапуск:**
   ```bash
   docker compose logs -f bot
   docker compose restart bot
   ```

### Важно для продакшена

- **Секреты:** сильный `API_SECRET_KEY`, надёжный пароль PostgreSQL в `docker-compose.yml` и в `DATABASE_URL`.
- **Файрвол:** откройте только нужные порты (например, 22 для SSH). API (8000) можно не открывать наружу, если дашбордом пользуетесь только вы через SSH-туннель.
- **Обновления:** после `git pull` пересоберите и перезапустите:
  ```bash
  docker compose up -d --build
  ```

---

## Переменные окружения (.env)

| Переменная | Описание |
|------------|----------|
| `DISCORD_TOKEN` | Токен бота (Discord Developer Portal) |
| `DISCORD_GUILD_ID` | ID сервера Discord |
| `DATABASE_URL` | Подключение к PostgreSQL (`postgresql+asyncpg://user:pass@host:port/db`) |
| `API_HOST` | Хост API (по умолчанию `0.0.0.0`) |
| `API_PORT` | Порт API (по умолчанию `8000`) |
| `API_SECRET_KEY` | Секрет для JWT (дашборд/API) |
| `SCHEDULER_CHECK_INTERVAL` | Интервал проверки планировщика в секундах |
| `DEFAULT_TIMEZONE` | Часовой пояс (например `Europe/Moscow`) |
| `RATE_LIMIT_ACTIONS_PER_MINUTE` | Лимит действий в минуту |

---

## Конфиг бота (config.yaml)

- `bot.command_prefix` — префикс команд (по умолчанию `!`).
- `channels.monitored` — список ID голосовых каналов для мониторинга.
- `pair_stacking`, `kick_timeout` и др. — настраиваются также через дашборд (API).

При монтировании в Docker конфиг берётся с хоста: `./config.yaml:/app/config.yaml`.

---

## Дашборд и API

- **API:** после запуска доступен на `http://localhost:8000` (или ваш хост/порт).
- **Документация:** `http://localhost:8000/docs`.
- **Фронтенд-дашборд** в папке `frontend/` — отдельный проект (Vite/React), подключается к этому API; запуск см. в `frontend/README.md`.

Если нужна помощь с настройкой Discord-приложения (Intents, OAuth2, права бота) — напишите, опишу по шагам.
