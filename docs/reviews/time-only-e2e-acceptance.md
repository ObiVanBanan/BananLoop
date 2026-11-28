# BL-054 · Итоговая E2E-приёмка Time Only

**Дата:** 2026-11-29 · **Результат:** частичная приёмка; 7/12 PASS, 5/12 NOT_PROVEN.  
**Код live-кампании:** `42d3f3b14238af83d28e209d12909847c86dc780`.  
**Итоговый код с исправлениями recovery:** `26ec6ecf4a43148a569c1b272ee91a19107b2940`.  
**Задача:** `sketched-newton-cov-estimator`; Harbor `0.25.0`; Docker Engine `29.8.2`.

Прогон использовал production ARE Full arm, реальные модели `gpt-6-luna`, production Core и закреплённый public DEV evaluator без подменённых ответов. 600 секунд обоснованы измеренным baseline 21.734s на 300k шагов Sketched Newton и лимитом задачи 90s на один запуск кандидата; протокол имел timeout 120s и один DEV repeat. Shortest CI не подходил для этого короткого цикла: при 768 последовательных вызовах и верхней оценке 2s на вызов только evaluator мог занять 1536s.

## AC-01–AC-12

| ID | Статус | Фактическое доказательство |
|---|---|---|
| AC-01 Полный цикл | PASS | Run 4 прошёл Exploration, независимое Protocol Verifier APPROVE, automatic pivot и Optimization; три кандидата дошли до DEV evaluator и Integration Verifier. Четвёртая Optimizer операция завершилась ошибочным JSON, поэтому это доказательство прохождения фаз, а не успешного терминального завершения кампании. |
| AC-02 Автономность | PASS | После запуска не было ручных изменений кампании: pivot и все три проверенных кандидата созданы автоматически. Запуск был явно разрешён флагом `--approve-live`; HIL для обычного Supervised профиля не менялся и не обходился. |
| AC-03 Наследование дедлайна | PASS | Родительский deadline-файл, `arm/worker-input.json`, `arm/worker-result.json` и Harbor metadata дочернего campaign записывают один epoch `1795898284.599757`; разница — 0s. |
| AC-04 Не менее двух проверенных кандидатов | PASS | Три завершённых candidate commit: `ba994926325e743e1c8f9a63aac5bd287ada3172`, `f80f4191096c39369074444fd39b995ccb1ade05`, `b6a430e2421d99c57fb4a323b89d68acecc04ada`. Для каждого сохранены DEV receipt, Core Integration evidence и независимый Integration Verifier PASS. |
| AC-05 Подтверждённое улучшение Champion | NOT_PROVEN | Все три кандидата получили `task_score=-1.0` против baseline `-1.0`; ни один не улучшил Champion. Promotion history пуста, Champion остался на baseline revision 0. Отсутствие улучшения не классифицировалось как сбой инфраструктуры. |
| AC-06 Остановка по общему дедлайну | NOT_PROVEN | Run завершился примерно через 311s из-за непригодного JSON в следующем реальном Optimizer ответе, а не по дедлайну или ресурсному лимиту. Worker report — `CHAMPION_RECOVERY_FAILED`; дочерний Harbor arm — `RUN_FAILED`. |
| AC-07 Ноль исследовательских действий после deadline | NOT_PROVEN | Кампания не достигла своего deadline; критерий после deadline не запускался. Неизвестную Optimizer задачу не повторяли. |
| AC-08 Ноль процессов/контейнеров через 5s после deadline | NOT_PROVEN | Кампания завершилась до deadline, поэтому это временное условие для её собственных процессов не наблюдалось. Отдельный BL-053 harness на том же коде прошёл watchdog-проверку deadline+5s. |
| AC-09 Итоговый проект равен лучшему подтверждённому Champion | PASS | После исправления recovery проверен сохранённый run DB без provider/evaluator вызовов: resolver вернул `NO_IMPROVEMENT`, SHA `79152269d07656272bd4318dabd83307f04a6342`; materialized `recovered-best-champion` имеет тот же detached HEAD и чистый Git status. Это baseline, поскольку подтверждённых улучшений не было. |
| AC-10 Docker cleanup | PASS | В live Full arm launcher сообщил `cleanup_status=CLEANED`, `creator_quiescence=PROVEN`, пустые `found/stopped/removed`, process group отсутствовал. Отдельный live BL-053 receipt также PASS, 0 LLM calls. |
| AC-11 Архив кандидатов | PASS | Все три завершённых кандидата доступны в SQLite: по каждому есть candidate SHA, DEV evaluation receipt, Core evidence с обоими метриками и Integration Verifier receipt PASS. Четвёртая Optimizer задача осталась `UNKNOWN` без candidate; она явно записана, не переигрывалась и не выдана за завершённую. |
| AC-12 Ноль вызовов после deadline | NOT_PROVEN | Deadline не наступил, поэтому правило «после deadline» этим Full run не подтверждено. Последующая read-only recovery не запускала модель или evaluator. |

## Причина и исправления

Run 2 обнаружил, что Optimization передавал `None` role quotas в durable queue вместо её sentinel `0`. Исправление `38a5e936c6b5c64585d6be0a0ea344634b86d1ab` нормализует только границу queue; regression test выполняет реальный Optimization enqueue/claim с unlimited Time Only quotas и с finite Supervised quotas.

Следующий live run дошёл до настоящего DEV evaluator и кандидатной Integration evidence, затем выявил аналогичное деление на `None` в Integration Verifier enqueue. Commit `42d3f3b14238af83d28e209d12909847c86dc780` исправил эту границу и добавил integration test для Unlimited и Supervised finite allocations. Ни одна из этих правок не ослабляет пользовательское разрешение.

В успешном по фазам run 4 модель создала и проверила три кандидата. Следующий Optimizer ответ после реального HTTP dispatch не был строгим JSON (`ChatGPTPlanResponseError: model did not produce strict JSON`); provider usage зафиксирован, но durable job перешёл в `UNKNOWN`. Повторного вызова не было. Метрики подтверждают tie baseline, а не улучшение.

Внешняя recovery сначала отказала, потому что child DB хранит одобренный protocol как parent-owned receipt, а resolver искал receipt только под child campaign ID. Дополнительно baseline Git snapshot не был скопирован в private candidate snapshot store. Commit `26ec6ecf4a43148a569c1b272ee91a19107b2940` валидирует parent/child protocol handoff по digest, approval и spec hash; если baseline отсутствует в private store, он materializes baseline только из чистого source repo внутри arm artifact root, после подтверждения того же Champion pointer и точного Git SHA. Тест охватывает handoff и materialization. Затем тот же алгоритм был выполнен read-only на сохранённой БД run 4 и вернул точный baseline commit.

## Разрешение и независимость evaluator

Run 4 получил настоящий независимый Protocol Verifier `APPROVE` (receipt `4aa553d587fb59d739794b39c05779641cdd24b09e43f2f770416ca328533632`, approval digest `b0d0be7c09adfbf613adaf7065cbd11d2dbdc861b2948769cbae6755f4db4a0d`). Его rationale ограничивает вывод одним публичным DEV кейсом и не утверждает сравнительное превосходство или holdout. Предыдущий отказ по незакреплённому evaluator bundle не обходился: после сборки digest-верифицированного 19-файлового bundle независимый verifier принял именно этот протокол.

Manifest раскрывает отдельный источник exposure: `are-grader-ctx` snippets были прочитаны при контрактном исследовании трёх других задач (`budgeted-imputation-mcar50`, `public CARPS`, `hicard-latent-encoder`); `sketched-newton-cov-estimator` отсутствует в `source_access_affected_task_ids`. Этот Newton run всё равно остаётся публичным DEV diagnostic без независимого holdout claim. В bundle явно есть публичный `public_grader.py`, DEV instance/data и evaluator runner; `are-grader-ctx` отсутствует, validation исключён arm scope, holdout не запускался. Метрика и все три решения сохранены в evidence; это не доказательство blind evaluation.

## Артефакты

- Live run 4, source SHA, базы, snapshots, модели и Harbor logs: `/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-600s-sketched-newton-rerun4-20261129/`.
- Run manifest SHA-256: `41d3f04c2831fd7ca79902706fd8451158af6c8f4089f6ff2d6be91bf88f0011`.
- `live-e2e-report.json` SHA-256: `5cf10aaa175535fffba9a6c38dc376c59969228b0c4bf97c05fb6e8612a89434`.
- `arm/result.json` SHA-256: `aac15dead33c9176a71b7a376ceab02ede4af359597b9aacceae9476f5a7a1b9`.
- Baseline project recovery: `recovered-best-champion/`, HEAD `79152269d07656272bd4318dabd83307f04a6342`, clean status.
- Model usage in run 4: 56,766 input + 4,879 output = 61,645 tokens; all observed usage fields known. One dispatched durable Optimizer job is `UNKNOWN` despite known response usage; it was not retried.
- Docker live receipt on implementation HEAD `26ec6ecf4a43148a569c1b272ee91a19107b2940`: `bl053-live-receipt.json`, SHA-256 `cf0760cf6109d6904b9afd3d214c023630429d33c2b2cafa6744ce5c080052c7`, Harbor 0.25.0, Docker 29.8.2, `llm_calls=0`, status PASS.

## Проверки

```sh
uv run --offline pytest tests/test_champion_promotion.py tests/test_champion_recovery.py tests/test_evaluator_verification.py tests/test_optimization_lifecycle.py tests/test_v2_optimization_runtime.py tests/test_v2_optimization_cli.py tests/test_v2_pivot_saga.py tests/test_v2_campaign_cli.py tests/test_budget_ledger.py tests/test_worker_queue.py
uv run --offline ruff check benchmarks/autonomous_v01/champion_recovery.py src/bananloop/v2_optimization_runtime.py src/bananloop/evaluator_verification.py tests/test_champion_recovery.py tests/test_v2_optimization_runtime.py tests/test_evaluator_verification.py tests/test_worker_queue.py
git diff --check
```

Результат: `299 passed in 10.37s`, Ruff `All checks passed!`, `git diff --check` passed. Docker harness ran without LLM using a separate receipt path so the prior BL-053 receipt remained intact; result PASS, включая 0 running containers at deadline+5s.

**Итог:** BL-054 не принимается как 12/12. Подтверждены переход фаз, автономность, общий deadline в parent/child, три завершённых проверенных кандидата, архив, baseline recovery и cleanup. Улучшение Champion и поведение непосредственно по общему deadline остались NOT_PROVEN; финальный Optimizer запрос сохранил UNKNOWN и не повторялся.
