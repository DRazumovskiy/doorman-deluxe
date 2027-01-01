# Doorkeeper — AI-домофон Casa Verde

Форк [doorman-deluxe](https://github.com/ryang3d/doorman-deluxe). Голосовой агент на Gemini Live
отвечает через домофон Reolink (camera-04) у калитки: отказывает «странным личностям»,
курьерам открывает калитку, зовёт хозяина, когда нужна подпись.
План, этапы и проверенные факты — `~/house/notes/ai-doorbell.md`. Правила сервера — `~/CLAUDE.md`.

## Git
- `origin` — форк `DRazumovskiy/doorman-deluxe`, `upstream` — оригинал `ryang3d/doorman-deluxe`.
- **Коммиты и push в `origin` Claude делает сам, когда считает нужным** (решение Мити, 2026-12-10):
  законченный и проверенный тестами кусок работы — коммит и push, не спрашивая.
  Не пушить в `upstream`, не делать force-push, не переписывать опубликованную историю.
- Никогда не коммитить `.env` (секреты) и тестовые аудиофайлы (`sample-*.mp3` — в `.git/info/exclude`).

## Развёртывание (homeauto)
- Стек Portainer **doorkeeper** (id 31), compose — `deploy/casa-verde/docker-compose.yml`.
  Сети `frigate` (Frigate — `http://frigate:5000`, RTSP — `rtsp://frigate:8554/<камера>`) и `proxy`
  (веб-интерфейс через npm: `doorkeeper:8090`, Access List «Only LAN»).
- Образ собирается локально: `sudo docker build -t doorkeeper:local ~/doorkeeper`, затем redeploy стека
  через API Portainer (`PUT /api/stacks/31?endpointId=2`).
- Конфиг — `~/doorkeeper/.env` (600, смонтирован в `/app/.env` как отдельный файл, читается при старте; `env_file` в compose
  не используется — Portainer не видит `/home/dar`). Секреты из него не печатать.
- После правки `.env` нужен `docker restart doorkeeper`: redeploy стека без изменений compose/образа контейнер не пересоздаёт, а `sed -i` подменяет файл — в контейнере остаётся старый, пока его не перезапустить.
- Модель — `DOORMAN_GEMINI_MODEL` (с 2026-12-11 `gemini-4-live`), голос — `DOORMAN_VOICE` (пусто = голос модели по умолчанию).
- Голосовой движок — `DOORMAN_VOICE_ENGINE`: `gemini` | `openai` | `local`. `openai` (`src/openai_realtime.py`, с 2027-01-01) —
  адаптер OpenAI Realtime с интерфейсом сессии Gemini: остальной код о провайдере не знает. Ключ `OPENAI_API_KEY`, голос
  `DOORMAN_OPENAI_VOICE`. Проверено на записях с калитки: `noise_reduction` не включать (съедает слова), `eagerness=high`
  (`auto` ждёт до 5 с), преамбулы модели запрещены в `ENGINE_NOTES`, на чужие разговоры — функция `wait_for_user`.
- Промпт — `deploy/casa-verde/prompts.json` → копировать в `/mnt/nvme1/data/doorkeeper/data/prompts.json`
  (uid 1000). Промпт и код с новыми инструментами выкладывать одновременно.
- **Выкладка (пересоздание контейнера, замена промпта) — только с «да» Мити**: агент управляет калиткой.

## Разработка
- Тесты: `.venv/bin/python -m pytest -q --ignore=tests/verify_fix_full.py --ignore=tests/test_settings_search.py tests`
  (test_settings_search требует node). `tests/test_notify*.py` и др. из `conftest.py: collect_ignore` —
  живые скрипты, шлют реальные пуши; не запускать без надобности.
- Ограничения, влияющие на безопасность (калитка: часы, лимиты, только cover калитки), — в коде
  (`src/doorman_tools.py`), а не в промпте.
- Входную дверь отпирает только `open_with_password` (фраза в `input_text.doorbell_password_{ru,it}`, сверка и блокировка — в коде). Модель не должна узнавать фразу и намекать посетителю, что пароль существует.
- Штатные автоматизации HA «Open gate» отпирают ещё и входную дверь — из doorkeeper их не вызывать.
- Картинка пуша — `image.camera_04_person` (лучший кадр Frigate) через `/api/image_proxy/…` (`DOORMAN_NOTIFY_IMAGE_ENTITY`, с авторизацией, файлов не пишет; старше 10 мин — пуш без картинки). Все данные doorkeeper — только в `/mnt/nvme1/data/doorkeeper` (решение Мити): ничего не писать в папки HA (`/config/www` публичная, `/media` чужая).
- Перед проигрыванием звука в домофон (тесты talkback) — предупредить Митю.
- Ответ go2rtc `/api/streams` и `tools/talkback_consumer_diag.py` печатают URL с паролем RTSP — маскировать вывод.
