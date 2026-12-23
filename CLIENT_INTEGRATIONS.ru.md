# Интеграции Клиентов

Другие языки: [English](CLIENT_INTEGRATIONS.md) | [Ukrainian](CLIENT_INTEGRATIONS.uk.md)

## Цель

Использовать один локальный stdio MCP-сервер везде, а затем адаптировать его к каждому клиенту через максимально тонкий конфиг.

Общий runtime-контракт:

- идентификатор сервера: `tqmemory`
- команда запуска: `turbo-memory-mcp serve`
- запись по умолчанию: `project`
- режим чтения по умолчанию: `hybrid`

## Матрица Интеграций

| Клиент | Статус | Быстрое подключение | Готовый файл | Примечание |
|---|---|---|---|---|
| Claude Code | production-ready | `claude mcp add --scope project tqmemory -- turbo-memory-mcp serve` | [examples/clients/claude.project.mcp.json](examples/clients/claude.project.mcp.json) | поддерживает project и user MCP scopes |
| Codex | production-ready | `codex mcp add tqmemory -- turbo-memory-mcp serve` | [examples/clients/codex.config.toml](examples/clients/codex.config.toml) | Codex лучше запускать из целевого репозитория |
| Gemini CLI | production-ready | `gemini mcp add tqmemory turbo-memory-mcp serve` | [examples/clients/gemini.settings.json](examples/clients/gemini.settings.json) | поддерживает `settings.json`, `gemini mcp add` и проверку MCP status |
| Cursor | production-ready | используйте готовый файл | [examples/clients/cursor.project.mcp.json](examples/clients/cursor.project.mcp.json) | project config является самым надёжным вариантом по умолчанию |
| OpenCode | production-ready | используйте готовый файл | [examples/clients/opencode.config.json](examples/clients/opencode.config.json) | локальный MCP-конфиг под ключом `mcp` |
| Antigravity | compatibility target | используйте готовый файл | [examples/clients/antigravity.mcp.json](examples/clients/antigravity.mcp.json) | архитектурно совместим, но требует smoke-теста в реальном приложении |

## Примечания По Клиентам

### Claude Code

- Поддерживает `claude mcp add ...`, `.mcp.json` и project либо user scopes.
- Project scope лучше, когда память должна оставаться привязанной к конкретному репозиторию.
- Используйте общий runtime-контракт без лишних обёрток.
- Опционально: после каждой компакции возвращать свежую память в контекст
  хуком `SessionStart`. Claude Code запускает `mcp_tool`-хуки после `/clear` и
  компакции (не при старте). Модели он показывает только JSON-поле
  `additionalContext` такого хука, а не простой текст (проверено на 2.1.289),
  поэтому нужен `format: "hook"`. Добавьте блок в `~/.claude/settings.json` или
  `.claude/settings.json`; `server` должен совпадать с именем, под которым
  зарегистрирован сервер:

  ```json
  {
    "hooks": {
      "SessionStart": [
        {
          "matcher": "compact",
          "hooks": [
            {
              "type": "mcp_tool",
              "server": "tqmemory",
              "tool": "recent_context",
              "input": { "format": "hook", "limit": 5 }
            }
          ]
        }
      ]
    }
  }
  ```

- По желанию, для [модели мира](docs/world-model.ru.md): ещё два хука. Первый
  открывает задачу с каждым запросом и вкладывает бриф в контекст без
  дополнительного обращения к модели; второй один раз, перед остановкой агента,
  просит консолидировать то, что ещё ждёт (проверено на 2.1.357):

  ```json
  {
    "hooks": {
      "UserPromptSubmit": [
        {
          "hooks": [
            {
              "type": "mcp_tool",
              "server": "tqmemory",
              "tool": "start_task",
              "input": { "goal": "${prompt}", "format": "hook" }
            }
          ]
        }
      ],
      "Stop": [
        {
          "hooks": [
            {
              "type": "mcp_tool",
              "server": "tqmemory",
              "tool": "consolidation_queue",
              "input": { "format": "hook" }
            }
          ]
        }
      ]
    }
  }
  ```

### Codex

- Поддерживает MCP-конфигурацию и `codex mcp add ...`.
- Codex нужно запускать из целевого репозитория или явно задавать `TQMEMORY_PROJECT_ROOT`.
- Не нужно передавать путь репозитория в MCP `args`; сервер сам определяет проект из process working directory.

### Gemini CLI

- Поддерживает `~/.gemini/settings.json`, `gemini mcp add ...` и `gemini mcp list`.
- Gemini CLI стоит запускать в целевом репозитории или явно задавать `TQMEMORY_PROJECT_ROOT`, если MCP запускается в другом месте.
- Если Gemini показывает сервер как настроенный, но не подключённый, нужно доверить текущую папку для stdio MCP-подключения.
- Подхватывает project-промпты из `AGENTS.md` и `GEMINI.md`, когда при merge сохранён блок `context.fileName` из фикстуры; готовая фикстура уже перечисляет оба имени, поэтому multi-agent контракты из `AGENTS.md` доходят до Gemini CLI без дубликата `GEMINI.md`.

### Cursor

- Поддерживает project `.cursor/mcp.json` и user `~/.cursor/mcp.json`.
- Project config стоит использовать, когда память должна оставаться repo-specific.
- User config имеет смысл только тогда, когда межпроектный сценарий действительно нужен.

### OpenCode

- Поддерживает локальные MCP-описания под ключом `mcp`.
- В репозитории уже есть готовый к merge конфиг.
- Команду стоит держать локальной и простой: `["turbo-memory-mcp", "serve"]`.

### Antigravity

- Текущие гайды и integration-сигналы показывают совместимый custom MCP flow.
- Репозиторий содержит raw config пример.
- Antigravity стоит считать архитектурно совместимым, но production-proven его можно называть только после реального smoke test.

## Общая Project Memory Между Клиентами

В стандартной локальной установке общая project memory работает из коробки.

- Не нужен отдельный sync-сервис.
- Не нужен export/import handoff.
- Не нужен отдельный memory-backend под конкретного клиента.

Codex, Gemini CLI и другие MCP-клиенты могут продолжать одну и ту же project memory, когда они:

1. используют один и тот же серверный контракт `tqmemory`
2. работают на одной машине с одним и тем же локальным storage root
3. открывают один и тот же репозиторий или определяют один и тот же `TQMEMORY_PROJECT_ROOT`

Это общая локальная память, а не удалённая облачная синхронизация.

## Правила Стандартизации

Во всех клиентах должен действовать один и тот же контракт:

| Элемент | Стандарт |
|---|---|
| Имя MCP-сервера | `tqmemory` |
| Команда запуска | `turbo-memory-mcp serve` |
| Словарь scope | `project`, `global`, `hybrid` |
| Install guidance | сначала release install, потом source install |

Эта одинаковость важна, потому что docs, prompts, smoke-тесты и поведение агентов не расходятся между клиентами.

## Рекомендуемый Набор Для Поставки

Вместе должны поставляться:

1. по одному готовому файлу для каждого поддерживаемого клиента
2. один smoke checklist для всех клиентов
3. один install contract, привязанный к текущему release
4. один server id и одна launch-команда везде

## Итог

Стратегия интеграции намеренно простая:

- один сервер
- одна команда запуска
- один словарь scope
- только тонкие client-specific обёртки там, где они действительно нужны
