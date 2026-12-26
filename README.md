# 🤖 AI Code Review & DevOps Assistant Bot

[![Telegram Bot](https://img.shields.io/badge/Telegram-@struzhkacodereview__bot-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/struzhkacodereview_bot)
[![CI Pipeline](https://img.shields.io/github/actions/workflow/status/struzhkadev/CodeReviewBot/ci.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI%20Build)](https://github.com/struzhkadev/CodeReviewBot/actions)
[![Docker](https://img.shields.io/badge/Docker-Multi--Stage-2496ED?style=for-the-badge&logo=docker&logoColor=white)](#)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)](#)

> 🚀 **Живое демо (Production на Render):** протестировать бота вживую можно прямо сейчас в Telegram — **[@struzhkacodereview_bot](https://t.me/struzhkacodereview_bot)** (отправь `/start` или `/analyze owner/repo` для ИИ-аудита любого публичного репозитория).

Автономный бот-помощник для автоматического ревью Pull Request'ов, поиска утечек секретов, глубокого аудита GitHub-репозиториев и рассылки командных дайджестов в Telegram.

Проект спроектирован по принципам **12-Factor App** (идентичное PostgreSQL-окружение локально и в проде, конфигурация через ENV, stateless-контейнер) и упакован в защищённый **Multi-Stage Docker-образ**.

---

## ✨ Возможности

1. **Автоматическое Code Review по GitHub Webhooks (`POST /webhook/github`)**:
   - Проверка криптографической подписи `X-Hub-Signature-256` (HMAC-SHA256) и мгновенный ответ `202 Accepted` с обработкой в фоне.
   - **Поиск секретов**: встроенный в образ бинарник **`gitleaks`** + регулярные анализаторы `git diff` (с безопасным маскированием найденных ключей).
   - **Статический анализ и DevOps-линтеры**: **`ruff`** для Python-кода, проверка best practices в `Dockerfile` (`non-root USER`, теги `:latest`, `ADD` vs `COPY`), валидация синтаксиса `YAML`/`JSON` и маркеров merge-конфликтов.
   - **LLM Code Review (Google Gemini)**: разбор логики изменений, поиск багов и советы по оптимизации с автоматической публикацией структурированного комментария прямо в PR на GitHub и алертом в Telegram.
2. **Глубокий ИИ-аудит любого репозитория (`/analyze owner/repo`)**:
   - Сканирует дерево файлов и ключевые исходники проекта через GitHub API.
   - Определяет архитектуру и стек, находит мелкие и критические ошибки в конкретных файлах кода, проверяет инфраструктурные конфиги (`Dockerfile`, CI/CD, `.gitignore`) и строит приоритизированный план улучшений.
3. **Умные дайджесты команды в Telegram (`раз в день` / `раз в неделю`)**:
   - Настраиваемое расписание прямо из кнопок Telegram-бота с сохранением состояния в **PostgreSQL** (устойчиво к рестартам и редеплоям контейнера).
   - Сводка по открытым, влитым и зависшим (`>3 дней`) Pull Request'ам.
   - **Режим для небольших команд**: если за период новых PR не было («по PR всё чисто»), бот автоматически выводит расширенную статистику активности репозитория — количество новых коммитов, топ авторов, последние коммиты, активные ветки и открытые Issues.

---

## 🏗️ Архитектура

```mermaid
flowchart LR
    GH["GitHub Repo\n(PR Webhooks & REST API)"] -- "POST /webhook/github\n(HMAC-SHA256)" --> API["FastAPI Server\n(/health, BackgroundTasks)"]
    TG["Telegram Chat / Team"] <--> BOT["Aiogram 3 Bot\n& Digest Scheduler"]

    subgraph Docker["Multi-Stage Docker Container (Non-Root)"]
        API
        BOT
        SCAN["Scanners:\nGitleaks + Ruff + Dockerfile/YAML Lint"]
    end

    API --> SCAN
    SCAN --> LLM["Google Gemini API"]
    BOT --> LLM
    API -- "PR Review Comment" --> GH
    BOT -- "Tree / Commits / PRs" --> GH
    API <--> DB[("PostgreSQL 16")]
    BOT <--> DB
```

---

## 🛠️ Стек и DevOps-составляющая

- **Backend**: Python 3.12, FastAPI, Uvicorn, Aiogram 3, HTTPX, AsyncPG, APScheduler
- **База данных**: PostgreSQL 16 (и локально в `docker-compose`, и в продакшене)
- **Code Quality & Security**: `gitleaks` (вшит в контейнер), `ruff`, кастомный DevOps-линтер для `Dockerfile` и `YAML`/`JSON`
- **Контейнеризация**:
  - Multi-stage `Dockerfile` на базе `python:3.12-slim`
  - Запуск от непривилегированного пользователя `appuser` (`UID 10001`)
  - Встроенный `HEALTHCHECK` на эндпоинт `/health` (проверяет live-соединение с PostgreSQL и наличие бинарников)
  - Корректная обработка `SIGTERM` (`exec uvicorn` как PID 1) для graceful shutdown пула БД и поллинга бота
- **CI/CD & IaC**:
  - `.github/workflows/ci.yml` — автозапуск линтера, `pytest` и проверочная сборка Docker-образа с тестом бинарников внутри контейнера
  - `render.yaml` — Infrastructure-as-Code Blueprint для деплоя на Render.com

---

## 🚀 Быстрый запуск локально (Docker Compose)

1. Склонируй репозиторий и создай `.env` из шаблона:
   ```bash
   cp .env.example .env
   ```
2. Заполни в `.env` свои ключи (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GITHUB_TOKEN`, `GITHUB_WEBHOOK_SECRET`, `GEMINI_API_KEY`).
3. Подними стек (`PostgreSQL 16` + `bot`) одной командой:
   ```bash
   docker compose up -d --build
   ```
4. Проверь readiness-пробу контейнера:
   ```bash
   curl http://localhost:8000/health
   ```

---

## 💬 Команды Telegram-бота

| Команда | Описание |
|---|---|
| `/start` | Открыть интерактивную панель управления ботом |
| `/add owner/repo` | Добавить GitHub-репозиторий в отслеживание |
| `/remove owner/repo` | Удалить репозиторий из списка |
| `/repos` | Список отслеживаемых репозиториев + быстрые кнопки аудита |
| `/analyze owner/repo` | Полный ИИ-аудит проекта: стек, баги в файлах, DevOps-ошибки и оптимизация |
| `/review owner/repo 12` | Запустить полное ревью конкретного PR вручную и опубликовать комментарий |
| `/digest` | Сформировать дайджест по всем репо прямо сейчас |
| `/schedule` | Переключить частоту автодайджеста: **Раз в день** / **Раз в неделю** / **Выкл** |
| `/status` | DevOps-статус контейнера, PostgreSQL, сканеров и последних проверенных PR |
