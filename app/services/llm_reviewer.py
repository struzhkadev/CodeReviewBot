import asyncio
import logging
from typing import Any

import httpx

from app.services.scanners import ScanReport

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

EXCLUDED_MODEL_KEYWORDS = ("embedding", "tts", "imagen", "image", "audio", "aqa", "veo", "bisheng")


def _clean_model_id(raw: str) -> str:
    return raw.strip().removeprefix("models/")


class GeminiReviewer:
    def __init__(self, api_key: str, model: str = "gemini-flash-latest") -> None:
        self._api_key = api_key.strip()
        self._model = _clean_model_id(model) or "gemini-flash-latest"
        self._working_model: str | None = None
        self._client = httpx.AsyncClient(
            base_url=GEMINI_API_BASE,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self._api_key,
            },
            timeout=90.0,
        )

    @property
    def active_model(self) -> str:
        return self._working_model or self._model

    async def close(self) -> None:
        await self._client.aclose()

    async def _discover_available_models(self) -> list[str]:
        """Query Gemini API /v1beta/models to auto-discover active text/code models for this API key."""
        try:
            resp = await self._client.get("/models", params={"pageSize": 100})
            resp.raise_for_status()
            models_data = resp.json().get("models") or []
        except Exception as exc:
            logger.warning("Failed to list Gemini models for auto-discovery: %s", exc)
            return []

        candidates: list[str] = []
        for m in models_data:
            methods = m.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = _clean_model_id(str(m.get("name", "")))
            lower = name.lower()
            if not name or any(kw in lower for kw in EXCLUDED_MODEL_KEYWORDS):
                continue
            candidates.append(name)

        def _rank(name: str) -> tuple[int, str]:
            low = name.lower()
            if low == "gemini-flash-latest":
                return (0, name)
            if "helium" in low:
                return (1, name)
            if "flash" in low and "lite" not in low:
                return (2, name)
            if "flash" in low:
                return (3, name)
            return (4, name)

        candidates.sort(key=_rank)
        logger.info("Auto-discovered Gemini models for key: %s", candidates[:6])
        return candidates[:5]

    async def _generate(self, system_instruction: str, user_prompt: str, temperature: float = 0.2) -> str:
        seed_models: list[str] = []
        for m in (self._working_model, self._model, "gemini-flash-latest", "gemini-helium"):
            if m and m not in seed_models:
                seed_models.append(m)

        payload = {
            "system_instruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": 4096,
            },
        }

        last_err = ""
        discovered_added = False
        idx = 0

        while idx < len(seed_models):
            model_name = seed_models[idx]
            idx += 1

            for attempt in range(1, 3):
                try:
                    resp = await self._client.post(
                        f"/models/{model_name}:generateContent",
                        json=payload,
                    )
                    if resp.status_code in (429, 503) and attempt == 1:
                        await asyncio.sleep(3.0)
                        continue
                    if resp.status_code == 404:
                        last_err = f"HTTP 404 (model={model_name})"
                        logger.warning("Gemini model %s returned 404; trying fallback.", model_name)
                        if not discovered_added:
                            discovered_added = True
                            for dm in await self._discover_available_models():
                                if dm not in seed_models:
                                    seed_models.append(dm)
                        break
                    resp.raise_for_status()
                    data = resp.json()
                    candidates = data.get("candidates") or []
                    if not candidates:
                        return "⚠️ Gemini не вернул ответ (пустой список кандидатов)."
                    parts = (candidates[0].get("content") or {}).get("parts") or []
                    text = "".join(p.get("text", "") for p in parts).strip()
                    if text:
                        if self._working_model != model_name:
                            logger.info("Locked active Gemini model: %s", model_name)
                            self._working_model = model_name
                        return text
                    return "⚠️ Пустой текстовый ответ от модели."
                except httpx.HTTPStatusError as exc:
                    body_preview = exc.response.text[:180]
                    last_err = f"HTTP {exc.response.status_code} ({model_name}): {body_preview}"
                    logger.warning("Gemini request failed: %s", last_err)
                    break
                except Exception as exc:
                    last_err = str(exc)
                    logger.warning("Gemini request error (model=%s): %s", model_name, exc)
                    break

        return f"⚠️ Не удалось получить ответ от Gemini API ({last_err}). Проверь `GEMINI_API_KEY` и лимиты."

    async def review_pull_request(
        self,
        repo_full_name: str,
        pr_number: int,
        pr_title: str,
        pr_body: str,
        pr_files: list[dict[str, Any]],
        scan_report: ScanReport,
    ) -> str:
        system_prompt = (
            "Ты — Senior Software & DevOps Engineer, проводящий практичное code review Pull Request'а. "
            "Отвечай на русском языке в чистом GitHub Markdown. Не пиши воду и общие фразы. "
            "Структура ответа:\n"
            "1. **Суть изменений** (1-3 предложения).\n"
            "2. **Найденные баги и риски** (логические ошибки, race conditions, обработка ошибок, безопасность, утечки ресурсов — указывай конкретные файлы).\n"
            "3. **Советы по оптимизации и DevOps** (производительность, чистота кода, Docker/CI/конфиги, если затронуты).\n"
            "4. **Итоговая рекомендация** (краткий вердикт). "
            "Если в диффе всё отлично — так и напиши, не выдумывай несуществующие проблемы."
        )

        diff_chunks: list[str] = []
        total_chars = 0
        for f in pr_files[:25]:
            fname = f.get("filename", "")
            status = f.get("status", "modified")
            patch = f.get("patch") or "(бинарный файл или слишком большой diff)"
            snippet = f"### File: `{fname}` ({status})\n```diff\n{patch[:3500]}\n```\n"
            if total_chars + len(snippet) > 45_000:
                diff_chunks.append("\n...(часть файлов опущена из-за размера PR)...")
                break
            diff_chunks.append(snippet)
            total_chars += len(snippet)

        lint_summary = (
            "\n".join(f"- `{i.file}:{i.line}` [{i.code}] {i.message}" for i in scan_report.lint_issues[:15])
            or "Ошибок линтера не обнаружено."
        )
        secrets_summary = (
            "\n".join(f"- `{s.file}:{s.line}` ({s.rule})" for s in scan_report.secrets)
            or "Утечек секретов не обнаружено."
        )

        user_prompt = (
            f"Репозиторий: `{repo_full_name}` | PR #{pr_number}\n"
            f"Заголовок: {pr_title}\n"
            f"Описание автора:\n{pr_body or '(не указано)'}\n\n"
            f"Результаты автосканера секретов:\n{secrets_summary}\n\n"
            f"Результаты статического анализа/линтера:\n{lint_summary}\n\n"
            f"Изменения (git diff):\n{''.join(diff_chunks)}"
        )
        return await self._generate(system_prompt, user_prompt, temperature=0.2)

    async def analyze_repository(self, snapshot: dict[str, Any]) -> str:
        system_prompt = (
            "Ты — Principal Software Architect и DevOps-инженер. Проведи глубокий технический аудит GitHub-репозитория. "
            "Отвечай на русском языке, чётко, структурированно (используй эмодзи-заголовки и списки, без лишней воды). "
            "Обязательно раскрой 4 блока:\n"
            "1. 📦 **Оценка проекта и архитектуры**: что это за репозиторий, какую задачу решает, какой стек технологий и как устроена структура файлов.\n"
            "2. 🐛 **Ошибки и уязвимости в коде (крупные и мелкие)**: укажи КОНКРЕТНЫЕ файлы и проблемы (баги, отсутствие обработки ошибок, хардкод, антипаттерны, проблемы безопасности).\n"
            "3. ⚙️ **DevOps и инфраструктура**: оцени Dockerfile, docker-compose, CI/CD, зависимости, управление секретами, `.gitignore`, готовность к проду.\n"
            "4. 🚀 **Топ советов по оптимизации и развитию**: приоритизированный чеклист, что улучшить в первую очередь."
        )

        tree_preview = "\n".join(f"- {p}" for p in snapshot.get("file_tree", [])[:150])
        files_text_parts: list[str] = []
        for item in snapshot.get("sampled_files", []):
            files_text_parts.append(f"=== FILE: {item['path']} ===\n{item['content']}\n")

        langs = snapshot.get("languages") or {}
        langs_str = ", ".join(f"{k} ({v} B)" for k, v in langs.items()) or "не определены"

        user_prompt = (
            f"Репозиторий: {snapshot['full_name']}\n"
            f"Описание: {snapshot['description']}\n"
            f"Ветка: {snapshot['default_branch']} | Всего файлов: {snapshot['total_files_count']}\n"
            f"Языки: {langs_str}\n\n"
            f"Дерево файлов (до 150 путей):\n{tree_preview}\n\n"
            f"Содержимое ключевых файлов проекта:\n{''.join(files_text_parts)}"
        )
        return await self._generate(system_prompt, user_prompt, temperature=0.25)

    async def summarize_digest(self, period_label: str, raw_digest_text: str) -> str:
        system_prompt = (
            "Ты — тимлид-ассистент. По готовой статистике репозиториев напиши короткий живой вывод для команды "
            "на 2-3 предложения на русском языке: на что обратить внимание (зависшие PR, активность коммитов или затишье). "
            "Без приветствий и лишнего форматирования."
        )
        user_prompt = f"Период: {period_label}\nДанные дайджеста:\n{raw_digest_text[:12000]}"
        return await self._generate(system_prompt, user_prompt, temperature=0.3)
