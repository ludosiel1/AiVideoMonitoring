# Aegis AI Monitor — Unified Security Intelligence

AI-видеомониторинг MVP с фокусом на торговую розницу (гипермаркеты, супермаркеты, ТЦ).
Прототип демонстрирует контроль присутствия сотрудников, фиксацию событий-кандидатов
у полок и в зоне касс, а также интеграцию с операторским workflow.

## Стек

- **Backend**: FastAPI + SQLite, YOLOv8 (Ultralytics) для детекции людей,
  фоновый worker для захвата кадров с MJPEG/HTTP источников и из локальных
  retail-сцен (синтетические кадры с полками и силуэтами покупателей).
- **Frontend**: React + TypeScript + Vite + Tailwind v3, темная "Aegis AI"
  стилистика с cyan-акцентами, bento-grid лэйаут.

## Структура

```text
.
├── backend/
│   ├── app/
│   │   ├── main.py                 # FastAPI приложение и API
│   │   ├── stream_capture.py       # Захват кадров с MJPEG и retail-сцен
│   │   ├── analyzer.py             # YOLOv8 детекция людей
│   │   ├── background_worker.py    # Фоновые потоки capture+analysis
│   │   └── retail_scenes.py        # Синтетические супермаркет-кадры
│   ├── pyproject.toml
│   └── poetry.lock
└── frontend/
    ├── src/
    │   ├── App.tsx                 # Aegis AI dashboard
    │   ├── App.css
    │   ├── index.css
    │   └── main.tsx
    ├── package.json
    └── vite.config.ts
```

## Запуск

### Backend

```bash
cd backend
poetry install
poetry run fastapi dev app/main.py --host 0.0.0.0 --port 8000
```

При первом запуске Ultralytics автоматически скачает веса `yolov8n.pt` (~6 МБ)
в директорию backend/. Фоновые потоки начнут захват кадров с публичных MJPEG
камер и генерацию retail-сцен.

### Frontend

```bash
cd frontend
npm install
npm run dev -- --host 0.0.0.0 --port 5173
```

`frontend/.env`:

```env
VITE_API_URL=http://localhost:8000
```

### Production build

```bash
cd frontend
npm run lint
npm run build
```

После `npm run build` backend отдаёт собранный фронт из `frontend/dist` по
адресу `http://localhost:8000/`.

## Автоматическая проверка порталов и сервисов

Backend включает модуль ежедневной проверки портов, API и веб-порталов с
реальным headless-браузером. Он дополняет обычные HTTP-проверки тем, что
открывает страницу как пользователь, ждёт DOM-элементы, фиксирует JavaScript
errors и может выполнять простую авторизацию через CSS-селекторы.

### Конфигурация

Список целей хранится в `backend/monitoring_targets.json`.

Поддерживаемые типы:

- `browser` — Playwright/Chromium, проверка загрузки frontend и критичных DOM-селекторов;
- `http` — HTTP/HTTPS endpoint с ожидаемым статусом и текстом;
- `api` — API-запрос с теми же проверками, что `http`;
- `tcp` — проверка доступности TCP-порта;
- `ping` — ICMP ping.

Пример browser-цели:

```json
{
  "id": "partner-portal",
  "name": "Partner portal",
  "type": "browser",
  "enabled": true,
  "url": "https://portal.example.com",
  "critical_selectors": ["#root", "[data-testid='dashboard']"],
  "expected_text": "Dashboard",
  "timeout_seconds": 20,
  "interval_seconds": 86400
}
```

Для авторизации можно указать `auth` и хранить логин/пароль в environment
variables, не в JSON-файле:

```json
"auth": {
  "login_url": "https://portal.example.com/login",
  "username_env": "PORTAL_USERNAME",
  "password_env": "PORTAL_PASSWORD",
  "username_selector": "input[name='email']",
  "password_selector": "input[name='password']",
  "submit_selector": "button[type='submit']",
  "success_selector": "[data-testid='dashboard']"
}
```

### Ручной запуск

```bash
cd backend
poetry install
poetry run playwright install chromium
poetry run python app/run_service_monitor.py
```

Результаты сохраняются в SQLite (`backend/monitoring.db`) и JSONL-журнал
`backend/service_monitor_results.jsonl`. Dashboard показывает статусы в разделе
`Services`; API доступны по `/api/service-monitor/*`.

### Telegram

Для реальных уведомлений задайте переменные окружения:

```env
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

Уведомления отправляются при переходе цели в `failed` и при восстановлении из
`failed`/`warning` в `ok`. Если Telegram не настроен, backend возвращает mock
preview и продолжает сохранять результаты проверок.

### Запуск по расписанию

Вариант через cron:

```cron
0 9 * * * cd /opt/AiVideoMonitoring/backend && /usr/bin/env poetry run python app/run_service_monitor.py >> /var/log/aegis-service-monitor.log 2>&1
```

Вариант через systemd timer:

```bash
sudo cp backend/systemd/aegis-service-monitor.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aegis-service-monitor.timer
systemctl list-timers aegis-service-monitor.timer
```

Перед использованием systemd скорректируйте `WorkingDirectory` в service-файле
под фактический путь установки проекта.

## Камеры

Прототип включает два типа источников:

- **Live MJPEG** — публичные web-камеры (фабрика Buffalo Trace, кампус Purdue,
  и т.п.). Доступность зависит от сетевых условий и SLA внешних источников.
- **Retail scenes** — синтетические супермаркет-кадры, рендерящиеся локально:
  стеллажи, продукты, силуэты покупателей. Идут стабильно, демонстрируют
  YOLO-детекцию людей у полок.

Камеры объединены в bento-grid на главном экране, статус каждой определяется
наличием свежего кадра в кеше и активностью YOLO-анализа.

## Ограничения MVP

- Нет реальной обработки RTSP-потоков с приватных камер — используются
  публичные MJPEG источники и синтетические retail-сцены.
- ML/CV пайплайн ограничен детекцией класса `person` из COCO. Признаки
  типа "рука к телу" и "долгое нахождение у полки" реализованы как
  heuristic-кандидаты, требующие пилотных данных для production.
- SQLite подходит для MVP/демо, для промышленного пилота лучше PostgreSQL.
