# Технічна Специфікація

Інші мови: [English](TECHNICAL_SPEC.md) | [Russian](TECHNICAL_SPEC.ru.md)

## Мета Продукту

Побудувати local-first MCP-сервер, який працює як практична довготривала пам'ять для AI coding-агентів.

Сервер має зменшувати повторні витрати токенів за рахунок того, що:

- виносить "холодний" контекст з активного prompt
- спочатку повертає компактний контекст з посиланням на джерело
- відкриває повніші деталі тільки через явний hydration-запит

## Межі Продукту

| Що проєкт робить | Чого проєкт не робить |
|---|---|
| тримає знання проєкту доступними для пошуку на боці MCP | не керує KV-cache хостованих моделей |
| локально зберігає нотатки та проіндексований Markdown | не замінює внутрішню пам'ять моделі |
| повертає компактні картки retrieval з provenance | не обіцяє однакову економію для будь-якого репозиторію |
| підтримує project і cross-project recall | не намагається вирішити всі задачі лише стисканням |

## Цільові Користувачі

- Інженери, які працюють у реальних репозиторіях через Claude Code, Codex, Cursor, OpenCode та подібні MCP-клієнти.
- Команди, яким потрібне локальне розгортання з низьким операційним оверхедом.
- Agent-heavy workflow-и, які багаторазово повертаються до docs, notes, ADR та Markdown knowledge base.

## Базові Принципи

| Принцип | Значення |
|---|---|
| Local-first | Базовий memory loop має працювати на машині розробника |
| Markdown-first | Human-readable Markdown лишається джерелом істини |
| Compact-first retrieval | Спочатку повертається найменша корисна відповідь |
| Hydration on demand | Більші payload-и потрібно запитувати явно |
| Traceability always | Кожен результат має вказувати на джерело |
| Easy setup | Інсталяція і підключення мають займати хвилини, а не години |

## Технічний Стек

| Напрям | Вибір |
|---|---|
| Мова | Python 3.11+ |
| MCP-фреймворк | офіційний MCP Python SDK |
| Сховище | локальна файлова система плюс embedded LanceDB |
| Embeddings | Sentence Transformers з легкою локальною моделлю |
| Конфіг | environment variables плюс typed settings |
| Пакування | `uv` як основний шлях, `pip` як fallback |

## Функціональний Обсяг

### 1. Завантаження Джерел

- Індексувати один або кілька Markdown-root.
- Ділити контент за heading-структурою з детермінованими fallback-правилами.
- Зберігати source metadata: шлях, heading path, timestamps, tags, checksum і block identity.
- Підтримувати incremental re-index тільки для зміненого контенту.

### 2. Пошук

- Приймати довільні текстові запити через `semantic_search(...)`.
- Повертати компактні картки результатів замість сирих дампів повних файлів.
- Тримати видимими provenance, релевантність, confidence і key points.
- Явно попереджати про low-confidence або ambiguous retrieval.

### 3. Hydration

- Відкривати повніший excerpt тільки тоді, коли компактного retrieval вже недостатньо.
- Підтримувати обмежене локальне оточення навколо обраного hit.
- Зберігати передбачуваний token budget завдяки явним hydration-викликам.

### 4. Запис Пам'яті

- Зберігати рішення, уроки, handoff-и та reusable patterns.
- Писати нотатки з типом, тегами, timestamps і source refs.
- Дозволяти явну промоцію з `project` у `global`.
- Дозволяти deprecate-ити застарілі нотатки без втрати історії.

### 5. Експлуатація

- Показувати health і runtime metadata.
- Показувати лічильники сховища й freshness індексу.
- Давати швидкий self-test контракт.
- Тримати smoke-test інструкції для підтримуваних клієнтів.

### 6. Гігієна Бази Знань

- Запускати структурні lint-перевірки Markdown-корпусу.
- Виявляти биті внутрішні Markdown-посилання.
- Виявляти orphan candidates без вхідних і вихідних internal links.
- Виявляти дублікати нормалізованих заголовків, які підвищують неоднозначність retrieval.

### 7. Зв'язки графа знань (Knowledge Graph Relations)

- Зв'язувати нотатки, файли, завдання чи баги за допомогою кастомних типів зв'язків.
- Запитувати зв'язки для навігації по мережі знань.
- Автоматично збагачувати результати семантичного пошуку пов'язаними сутностями для кращого контексту.

## Набір MCP-Інструментів

| Інструмент | Для чого |
|---|---|
| `health()` | базова перевірка стану |
| `server_info()` | runtime, project, storage та install contract |
| `list_scopes()` | доступні scopes і режими за замовчуванням |
| `list_projects()` | збережені проєкти з мітками та прив'язаними папками |
| `select_project(project_id)` | використати наявний проєкт у цьому підключенні; без ідентифікатора скидає вибір |
| `set_project_labels(...)` | задати мітки лише для відображення |
| `bind_project(...)` / `unbind_project(...)` | прив'язати папку до наявного проєкту або відв'язати її |
| `self_test()` | швидка перевірка контракту та read-only перевірка вибірки рядків індексу (`read_probe`; статус `degraded`, якщо пошук не зміг їх прочитати) |
| `remember_note(...)` | зберегти типізовану нотатку |
| `promote_note(note_id)` | скопіювати project-note в reusable global memory |
| `deprecate_note(...)` | вивести застаріле знання з активного обігу |
| `semantic_search(...)` | дістати компактний контекст |
| `hydrate(...)` | відкрити обмежений повніший контекст |
| `index_paths(...)` | індексувати або оновити Markdown-root |
| `lint_knowledge_base(...)` | запускати структурну перевірку цілісності посилань і узгодженості wiki |
| `link_entities(...)` | створити зв'язок між двома сутностями знань у графі |
| `unlink_entities(...)` | видалити зв'язок між двома сутностями знань у графі |
| `get_related_entities(...)` | отримати зв'язки для конкретної сутності за її URI |
| `set_secret(name, value)` | зберегти зашифрований секрет у vault'і активного проєкту |
| `get_secret(name)` | дістати секрет за точним іменем; значення повертається у виділеному полі `secret_value` |
| `list_secrets()` | список імен секретів активного проєкту; значення ніколи не повертаються |
| `delete_secret(name)` | видалити секрет за точним іменем |
| `recent_context(...)` | запит без аргументів для старту: останні нотатки, зокрема передання між сесіями |
| `announce_work(feature, areas)` | фіксує, над чим працює ця сесія, з перетинами з оголошеною роботою інших активних сесій |
| `finish_work()` | знімає оголошену роботу цієї сесії |
| `workspace_status()` | активні сесії, нещодавні зміни файлів і стан журналу для цього робочого дерева |
| `file_history(path, limit)` | перелічує записані версії файлу |
| `restore_file(path, version)` | відновлює записану версію; поточний вміст зберігається першим, тож відновлення можна скасувати |
| `start_task(goal, task_type, budget_tokens)` | модель світу: відкрити епізод і повернути бриф |
| `record_observation(...)` | модель світу: очікування проти факту для елемента, який його передбачив |
| `finish_task(outcome, outcome_source, ...)` | модель світу: закрити епізод з оцінкою |
| `consolidation_queue(limit)` | модель світу: завершені задачі, з яких ще не зроблено висновків |
| `update_world_model(ops, episode_ids)` | модель світу: застосувати пакет змін повністю або ніяк |
| `save_procedure(manifest, code, tests, edits, add_tests)` | модель світу: зберегти чернетку процедури |
| `get_world_element(id, version, full)` | модель світу: один елемент із доказами та історією |
| `world_model_status(task_type)` | модель світу: метрики, застарілі та суперечливі елементи |

## Модель Даних

### Markdown-блок

| Поле | Значення |
|---|---|
| `block_id` | стабільний ідентифікатор блока |
| `file_path` | шлях до вихідного Markdown |
| `heading_path` | ієрархія heading-ів |
| `content_raw` | повний вихідний текст |
| `content_compressed` | компактне представлення для retrieval |
| `embedding` | вектор для пошуку |
| `checksum` | виявлення змін |
| `created_at` / `updated_at` | часові metadata |
| `tags` | необов'язкові ярлики |
| `source_kind` | `markdown` |

### Нотатка Пам'яті

| Поле | Значення |
|---|---|
| `note_id` | ідентифікатор нотатки |
| `title` | назва |
| `content` | повний текст |
| `note_kind` | `decision`, `lesson`, `handoff` або `pattern` |
| `summary` | коротке представлення для retrieval |
| `tags` | необов'язкові ярлики |
| `session_id` | прив'язка до сесії, коли це релевантно |
| `project_id` | власник-проєкт |
| `created_at` | час створення |
| `source_refs` | provenance-посилання |

### Модель світу (у межах проєкту)

Канонічне сховище – JSON у `<storage_root>/projects/<project_id>/world/`; рядки LanceDB є похідними. Види, поля, статуси, переходи, ліміти й коди помилок визначено в одному місці, `world/schema.py`. Опис для користувача: [docs/world-model.uk.md](docs/world-model.uk.md).

| Файл | Значення |
|---|---|
| `manifest.json` | `format_version` підсистеми міграцій `world` (1) |
| `index.json` | стан кожного елемента: вид, ключ, версія, статус, докази, лічильники, історія. Єдина точка фіксації: пакет спершу пише файли версій, а потім один раз замінює цей файл |
| `elements/<id>/v<N>.json` | вміст однієї версії, на місці не редагується |
| `code/<id>/v<N>.py`, `v<N>.tests.json` | код і тести версії процедури |
| `episodes/<id>.json` | одна задача: мета, використані елементи, спостереження, результат, `outcome_source`, відгук, витрати. Це доказ, а не знання; зберігається 90 днів, а доки на нього посилаються – довше |
| `note_offers.json` | скільки разів кожну давнішу нотатку пропонували для стиснення |
| `runs/<id>.json` | замаскований вивід останнього запуску процедури |
| `sessions/<id>.json`, `queue.json` | частота нагадувань; перелік відкритих і необроблених епізодів. Похідні від епізодів |

Записи з різних процесів (служба, автономний сервер, CLI) впорядковує `world/.lock`; `ScopeLocks` діє лише в межах одного процесу. Старіша версія tqmemory ігнорує каталог і прибирає похідні рядки з індексу, не перебудовуючи решту, бо ні схема індексу, ні `RETRIEVAL_FORMAT_VERSION` не змінилися.

Блок `learning` додає диспетчер після завершення обробника, лише для клієнтів, які оголосили модель світу. Збій блоку ніколи не позбавляє клієнта самого результату.

### Сховище секретів (project-scope, зашифроване)

Per-project зашифроване сховище, тримається повністю окремо від нотаток і markdown. Живе під `<storage_root>/projects/<project_id>/secrets/`; ніколи не читається `semantic_search`, `hydrate` або `lint_knowledge_base`.

| Файл | Значення |
|---|---|
| `vault.tqv` | AES-256-GCM blob із JSON `{version, entries: {name: {value, created_at, updated_at}}}`. 12-байтний random nonce на запис, 16-байтний GCM tag. Mode `0o600`. |
| `meta.json` | `{version, kdf, kdf_params, key_mode, vault_initialized, created_at, updated_at}`. KDF-параметри і key-resolution mode для діагностики; жодного key-матеріалу. Mode `0o600`. |
| `audit.jsonl` | Append-only audit-log. Один JSON-рядок на доступ: `{ts, action ∈ {set,get,list,delete}, name}`. `project_id` неявний з шляху; значення не логуються. Mode `0o600`. |

Subsystem-marker `<storage_root>/secrets-manifest.json` відстежує SECRETS migration chain (`format_version`); жодного секретного вмісту.

Майстер-ключ per project: 32 байти, розв'язується at call-time у пріоритеті
(1) env `TQMEMORY_SECRETS_PASSPHRASE` (Argon2id, project-specific salt
`sha256("tqv-salt-v1:" + project_id)`); (2) існуючий keyring entry
`service=turbo-quant-memory, account=secrets-master-<project_id>`;
(3) keyring auto-bootstrap (генерувати + покласти), якщо backend writable;
(4) hard fail зі setup-hint. Інтерактивного prompt-fallback немає — він
тихо вмирав би на reboot.

## Цільові Показники Продуктивності

- локальний старт має бути комфортним на ноутбуці розробника
- перша індексація має вкладатися в нормальний інтерактивний setup
- latency пошуку має залишатися інтерактивною для малих і середніх corpus
- recall-heavy workflow-и мають зазвичай економити значну частину контексту відносно naive full-file opening

## Безпека І Довіра

- Індексувати тільки явно вибрані шляхи.
- За замовчуванням обмежувати розмір output.
- Зберігати межі джерела й provenance.
- Сприймати notes і retrieval як tool data, а не як абсолютний авторитет.
- Уникати прихованих зовнішніх мережевих залежностей для core local flow — `src/` містить **нуль outbound-HTTP коду** (жодних `requests` / `httpx` / `aiohttp` / `urllib.request` / `urlopen` / raw `socket`).

### Threat-модель сховища секретів

У скоупі (від чого секретний vault зобов'язаний захистити):
- Випадкові бекапи з plaintext credentials (Time Machine, rsync, iCloud-sync home-директорії).
- Share-screen / скриншот-витоки збереженої credential на екрані.
- Випадковий `git add` файла з credentials під `~/`.

Поза скоупом (vault НЕ захищає; для ширшої threat-моделі — дедікований secret-manager):
- Компрометований root-користувач на локальній машині.
- Live-атакер, який вже захопив запущений daemon-процес.
- Same-user IPC-канал демона. `multiprocessing`-сокет демона — `0600`, захищений 32-байтним authkey у `0600`-lockfile, а `TQMEMORY_SECRETS_PASSPHRASE` форвардиться в primary на кожному RPC через цей pickle-канал. Same-user атакер, здатний прочитати authkey з lockfile, може впровадити pickle-payload (RCE) у primary і спостерігати passphrase. Прийнято в межах same-user моделі: передбачає атакера, що вже працює під тим самим користувачем, — сильніша позиція, яку поглинає рядок про захоплення daemon вище.
- Hardware-атаки (cold-boot, evil-maid, hardware key extraction).
- Будь-що, що вимагає multi-tenant ізоляції або compliance-сертифікацій.

Точки enforcement:
- AES-256-GCM at-rest з per-project майстер-ключами; nonce на кожен запис; MAC-failure піднімає `cryptography.exceptions.InvalidTag`.
- Indexer (`ingestion._resolve_roots`) і linter (`knowledge_lint._resolve_roots`) відмовляють у реєстрації будь-якого шляху всередині `<storage_root>/projects/<project_id>/secrets/`. Обидва `_iter_markdown_files` walkers пропускають файли під цим піддеревом як defense-in-depth.
- MCP-відповіді `set_secret` / `get_secret` / `list_secrets` / `delete_secret` тримають значення секретів виключно у виділеному полі `secret_value` на `get_secret` — ніколи не вшиваючи у описові `summary` / `message` поля.
- Audit-log пише доступ як `(timestamp, action, name)`, ніколи значення; sentinel-grep regression-тест перевіряє цей інваріант.

## Контракт Розгортання

| Крок | Очікуваний контракт |
|---|---|
| Рекомендоване встановлення | `uv tool install git+https://github.com/Lexus2016/turbo_quant_memory@v0.2.4` |
| Fallback-встановлення | `python -m pip install git+https://github.com/Lexus2016/turbo_quant_memory@v0.2.4` |
| Команда запуску | `turbo-memory-mcp serve` |
| Приклад для Claude Code | `claude mcp add --scope project tqmemory -- turbo-memory-mcp serve` |
| Еквівалентні приклади | у репозиторії є готові конфіги для Codex, Cursor, OpenCode та Antigravity |

## Стратегія Тестування

| Рівень | Покриття |
|---|---|
| Unit-тести | chunking, IDs, payload contracts, provenance mapping |
| Integration-тести | flow index -> search -> hydrate, note write-back і knowledge-base lint |
| Smoke-тести | чиста інсталяція, підключення клієнта, індексація, retrieval, hydration |
| Benchmarking | repository-level звіт про економію контексту з реальними вимірюваннями |

## Критерії Приймання

1. Новий користувач може встановити пакет і підключити його до підтримуваного клієнта за кілька хвилин.
2. Сервер може індексувати Markdown-файли і шукати їх семантично.
3. Дефолтний retrieval повертає компактний контекст із джерелом, а не сирі дампи.
4. Агенти можуть явно hydrate-ити повніший контекст за потреби.
5. Нотатки можна зберігати, промотувати, deprecate-ити і знаходити пізніше.
6. Оператор може швидко перевірити health, freshness і стан storage.
7. Оператор може lint-ити Markdown knowledge base на биті посилання, orphan candidates і duplicate titles.

## Нецілі

- замінити внутрішні механізми пам'яті самої моделі
- заявляти прямий контроль над токен-квантуванням чи hosted KV-cache
- будувати enterprise multi-tenant governance у поточному scope
- вирішувати всі задачі reasoning лише через стискання

## Структура модулів сервера

| Модуль | За що відповідає |
|---|---|
| `server.py` | життєвий цикл процесу: роль служби, міграція при старті, перехоплення ролі, завершення, обробник `health`; повторно експортує імена зі свого `__all__`, тож наявні імпорти працюють |
| `mcp_app.py` | каталог MCP-інструментів: сигнатури, описи, інструкції сервера |
| `dispatcher.py` | таблиця обробників, блокування на кожен виклик, визначення каталогу й середовища, передавання головному процесу |
| `dispatch_common.py` | спільні допоміжні функції диспетчера та сімейств інструментів |
| `index_sync.py` | оновлення в межах бюджету, ремонт і перебудова похідного індексу |
| `tools/*.py` | реалізації та обробники одного сімейства інструментів на модуль |
| `tools/workspace.py` | тіла інструментів спільної роботи; вони виконуються в процесі клієнта й обходять диспетчер |
| `world/`, `tools/world.py`, `mcp_world.py`, `procedure_cli.py`, `world_cli.py` | модель світу: її правила й сховище, тіла інструментів, сесія клієнта та каталог, команди запуску процедур і перегляду моделі власником |

Тест, який підміняє ім'я, має робити це в модулі, що це ім'я шукає, а не у фасаді `server`: підміна повторного експорту нічого не змінює.

## Підсумок

Turbo Quant Memory - це практичний MCP memory layer:

- local-first
- компактний за замовчуванням
- простежуваний у кожному retrieval
- явний у момент відкриття повнішого контексту
- простий в інсталяції та експлуатації у звичайному workflow розробника
