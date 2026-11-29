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

## Read-only diagnosis and follow-up · 2026-11-29

The saved child database was opened with SQLite `mode=ro`; `PRAGMA quick_check` returned `ok`. No row, reservation, event, or response was changed and the UNKNOWN job was not retried. The failed Optimization report records seven dispatched model requests with all usage known (5,036 input + 3,107 output = 8,143 tokens); the final request ID is `resp_0db9081da79b6d0c016b0b3a64e8e087d2a24ae99c1c20c339`, usage is 699 input + 815 output = 1,514 tokens, and the diagnostic is `model did not produce strict JSON`. The response passed the provider's terminal `response.completed` path and carried usage before local JSON parsing failed. Thus the provider result is known to be a completed but unusable response; the durable queue job became UNKNOWN because the generic post-dispatch exception handler treated every optimizer exception as an indeterminate provider outcome. Historical state remains UNKNOWN because its raw completed output was not retained as a settlement receipt; no retrospective queue mutation or replay was performed.

Source fix: a completed response with invalid JSON/object type now raises a typed `CompletedInvalidModelResponse` carrying its request ID, known usage, and response-text SHA-256, while its provider-call receipt records `COMPLETED_INVALID_OUTPUT`. If all reserved usage can be settled, the optimizer queue stores a terminal `v2-optimization-failure-v1` result, charges measured usage, and refuses to replay or publish it as a candidate. Missing/incomplete usage or an unrecognized resource still fails closed as UNKNOWN. Tests cover the terminal-response classification, measured queue settlement, and no-replay behavior. The saved run was not edited; this fix applies to subsequent runs only.

### Separate public DEV hypothesis check (not a campaign)

Read-only inspection of the three saved candidates found the same implementation error in all of them: they looked for `gradient`/`hessian`, while the pinned task contract supplies `g`/`H`. They therefore returned the all-zero baseline, consistent with all three verified `task_score=-1.0` results; this is a candidate/hypothesis failure, not evidence of an evaluator or queue failure. A temporary, uncommitted prototype reads the documented `g`/`H` keys, estimates tail gradient covariance and mean Hessian online over the final 20% of 300,000 steps, and forms the half-sandwich covariance estimate. It scored `-0.382543549852931` versus the measured baseline `-1.0` on the single fixed public DEV panel (41.386s, 300,000 steps, zero provider calls). This improves that one DEV measurement but proves neither Champion promotion nor performance on independent instances.

Prototype source and result were retained under the existing run root: `offline-proposal/estimator.py` SHA-256 `a2ad58c17a516a86bea3a4d94fdffa82fe84ad264da6660e4fff45446f654f1b` and `offline-proposal/result.json`. The estimate depends on an asymptotic half-sandwich approximation; the one-panel result is a feasibility signal only.

### Deterministic launcher and cleanup checks

The command `uv run --offline pytest -q tests/test_autonomous_v01_full_arm_launch.py tests/test_autonomous_v01_harbor_cleanup.py tests/test_v2_optimization_runtime.py -k 'deadline or watchdog or cleanup or launcher' --tb=short` passed 20 tests. The actual external launcher/watchdog test confirms hard-stop recovery from durable state without model/evaluator calls; these controlled tests do not prove a production campaign reaches its own deadline.

Integrated profile regression command over Champion promotion/recovery, evaluator verification, lifecycle, optimization runtime/CLI, pivot saga, campaign CLI, budget ledger, and worker queue passed `300 passed in 10.36s`; Ruff and `git diff --check` passed.

The live BL-053 Docker harness was also rerun without LLM calls. It returned `PASS` / `CLEANED`, with creator quiescence proven, zero running containers by deadline +5 seconds, no residual resources, idempotent second cleanup, and 2.8241s cleanup time. Receipt: `/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-600s-sketched-newton-rerun4-20261129/bl053-live-receipt-followup.json`, SHA-256 `0f5fd45ffa7a74ccb42af736a580719774967a1542d02f0b85982b269b5d0e5d`. This is standalone BL-053 evidence and does not satisfy BL-054's same-arm deadline conditions.

### Fresh bounded production attempt at `bd195558` · 2026-11-29

The owner reported that provider quota was probably restored and authorized the live route. Since only a real provider dispatch can establish availability, one fresh, 300-second Full arm was started; 300 seconds is BL-054's Level 1 acceptance duration and BL-051's prescribed initial live Optimization deadline. The source checkout was clean at `bd1955580a29e8e7bd548bda6e7f3f69d0bcea8e`; Harbor was `0.25.0`, Docker Engine was `29.8.2`, and production preflight returned `READY_NON_RPDI_DIAGNOSTIC`. This was campaign `c-96b8e9a9cfb97c61feb6a348348ba4e6`, distinct from all prior IDs. No replay or follow-up call was made.

Command:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run \
  --case full --task sketched-newton-cov-estimator --model gpt-6-luna \
  --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime \
  --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor \
  --out /home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-bd19555-20261129T060641Z \
  --seconds 300 --approve-live
```

The arm started at `2026-11-29T06:06:52.739573Z` with common deadline epoch `1795932712.7312143` (`2026-11-29T06:11:52.731214Z`). It terminated early at `06:07:42Z` after the live independent Protocol Verifier returned `REJECT`. The reason was specific and fail-closed: its verified evaluator archive had 18 entries and omitted `public_dev_cli.py`, which the registered Newton backend requires and which the protocol description claimed was included. Read-only bundle inspection reproduced the omission. The fixture itself existed and was hash-pinned, but this archive was not ready for independent approval; no DEV evaluation, pivot, Optimization, candidate verification, Champion promotion, or hard-deadline recovery followed. No fixtures or model/verifier decisions were substituted, and the rejected protocol was not changed or resubmitted.

The real provider route was available for these dispatched requests: Researcher `resp_023238fb4bcc0d70016b0bc10c6f4487d2bcfc369cef64bcf8` and independent Protocol Verifier `resp_083490ab5b0c6b27016b0bc1248ed887d2a0c1999a0ba0adf9` both completed. Usage is fully known: `49,116` input + `1,662` output = `50,778` tokens across the two requests; provider monetary cost is not exposed and remains `UNKNOWN`. There were 2 completed durable jobs, no `UNKNOWN` jobs, and no automatic retries. Because the campaign ended before its deadline, this establishes successful real dispatches at that time but does not establish a full campaign or deadline behavior.

Artifacts under `/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-bd19555-20261129T060641Z/` include campaign SQLite, raw exploration event, provider receipts, fixture, result and launcher reports. Key SHA-256: manifest `90a439c28ec88ac9dbb2a95bf8d9b773ce954f0ece914179ee3318f57cd874d9`; preflight `c518c5df2a3c1dfed13294aa67fc70d1b701b9c321abdfc44c0e1e25fdb383c0`; report `2c24cc7d06d95f87a60592410f457bacd7bebd193d76311b26c1191e78f250a0`; arm result `145956980b500d6603b9babd8cfee984bde64bb73f8c278dffd2df823edafd71`; worker result `517dda5bf125e9affee87481d09acbb8d6964b613775643e11552b5094f76156`; effective DEV fixture `7571c1e6f2a4b94ae19e499d9686558cb42d33c50ab75156830f1201094fc260`. Launcher recorded `CLEANED`, creator quiescence `PROVEN`, process group absent and empty Harbor inventory. At post-run inspection the process group was absent and `docker ps` returned no running containers. These are early-termination cleanup observations, not deadline+5 evidence.

| BL-054 criterion in this attempt | Result | Evidence |
|---|---|---|
| AC-01 Full cycle | NOT_PROVEN | Protocol rejected before pivot and Optimization. |
| AC-02 Autonomous execution | PASS | No manual campaign mutation/intervention after launch; the independent rejection was unmodified. |
| AC-03 Parent/child deadline equality | NOT_PROVEN | No child campaign was created. |
| AC-04 At least two verified candidates | NOT_PROVEN | No candidate reached evaluator. |
| AC-05 Verified Champion improvement | NOT_PROVEN | No candidate evaluation or promotion occurred. |
| AC-06 Stop on shared deadline | NOT_PROVEN | Arm ended on protocol rejection about 250 seconds before its deadline. |
| AC-07 Zero research actions after deadline | NOT_PROVEN | The campaign did not reach its deadline. |
| AC-08 Zero processes/containers at deadline+5 | NOT_PROVEN | Cleanup passed on early exit; the deadline observation window did not occur. |
| AC-09 Final project equals best verified Champion | NOT_PROVEN | No campaign Champion pointer or recovery was produced. |
| AC-10 Docker cleanup | PASS | Launcher reported `CLEANED`, quiescence proven, process group absent and empty Harbor inventory. |
| AC-11 Candidate history complete | NOT_PROVEN | No candidate completed; campaign stopped before archival path. |
| AC-12 No model/evaluator calls after deadline | NOT_PROVEN | The campaign did not reach its deadline; no evaluator was dispatched. |

This attempt also updates the earlier observation that no provider restoration probe had been made: two real requests now completed with known usage. The result remains `NOT_PASSED`; the missing evaluator bundle entry must be prepared and preflighted before any separately authorized fresh campaign. No further live request was made. Historical detailed AC-by-AC evidence for BL-050, BL-051, and BL-052 remains in [time-only-unlimited-acceptance.md](time-only-unlimited-acceptance.md), [champion-promotion-acceptance.md](champion-promotion-acceptance.md), and [champion-hard-timeout-recovery-acceptance.md](champion-hard-timeout-recovery-acceptance.md); none of those standalone deterministic checks changes the BL-054 same-arm `NOT_PROVEN` outcomes above.

### Proposed bounded live work (not started)

Keep the evidence streams separate. For AC-05, use a fresh campaign ID and explicitly approved `--approve-live` arm with a 300s hard deadline, one optimizer candidate maximum, one DEV evaluation and one independent Integration Verifier; preregister the `g`/`H`, final-20%-window hypothesis and require a strictly higher verified score than baseline `-1.0` for promotion. The public DEV feasibility run took 41.386s and the pinned task allows 90s for one candidate evaluation; run 4 completed in about 311s despite three completed candidates and nine model turns. A one-candidate four-turn arm is therefore estimated at 120–220s, with a 300s stop budget. Cap it at four dispatched model calls and 65,000 total tokens based on run 4's observed 61,645 total tokens (USD cost is not reported by this subscription provider); stop on invalid output or any UNKNOWN outcome and never retry that job. Do not call this a complete BL-054 acceptance run.

For AC-06/07/08/12, require a different fresh campaign ID and arm whose own hard deadline is deliberately reached; record parent/child deadline equality, dispatch count immediately before and after expiry, process-group state, Docker inventory at deadline +5, and cleanup receipt. The existing deterministic launcher tests and BL-053 harness provide useful separate coverage but cannot be combined with the AC-05 campaign as same-run evidence. After these isolated checks, decide whether a new full 600s campaign is worth its measured 61,645-token observed usage; absent that new full run, keep ACs not demonstrated by one complete campaign as NOT_PROVEN.

## Fresh bounded campaign attempt · 2026-11-29

Command:

```sh
env -u OPENAI_API_KEY PYTHONPATH=src:. /home/sonik/bananloop-benchmark-env/harbor-venv/bin/python -m benchmarks.autonomous_v01.live_e2e run \
  --case full --task sketched-newton-cov-estimator --model gpt-6-luna \
  --runtime-root /home/sonik/bananloop-benchmark-env/runs/bl044-safe-20261123/runtime \
  --harbor /home/sonik/bananloop-benchmark-env/harbor-venv/bin/harbor \
  --out /home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-newton-gh-tail-20261129 \
  --seconds 300 --approve-live
```

This is a fresh run root and campaign ID `c-5c9b315125d13869fff024b59f344101`, not a replay or mutation of the previous UNKNOWN campaign. Source SHA is `a46198af17213830f8a7588d52aa40ae589ce36b`; the manifest file SHA-256 is `cdd7ef53bcf51aae1eeff6424e196069f92400dffb97e8184e4aeee18f4e1f98` and its pinned manifest digest is `8f4eabcbeb293b3277c7b9ea495102b89a02fbbce788e0543996d38f39913ce3`. The campaign goal durably includes the prototype disclosure and explicitly requires an independent model-authored edit and campaign-local evaluator/verifier receipts.

The production preflight passed, then the sole dispatched Researcher request failed in Exploration before protocol review, automatic pivot, child Optimization, evaluator, or verifier. The provider diagnostic is safely redacted as `provider failure, details withheld`; request ID is null and usage is `UNKNOWN`, so the report does not prove the precise provider error code or that the model-limit window has reset. Local `codex login status` says `Logged in using ChatGPT`, which proves authentication state only, not provider quota availability. The state was inspected read-only: campaign and registry SQLite `PRAGMA quick_check` both returned `ok`; the exploration spec is Time Only with 299s remaining at creation and its goal contains the disclosed hypothesis. Durable job `explore-cd9c84fa592018340a6e87a24d91382c782ebeb` is UNKNOWN; it was not retried, reconciled, or otherwise modified. Observed token usage and monetary cost remain UNKNOWN for this one dispatched call.

The common parent deadline was set to epoch `1795901080.6167433`, and the launcher reported `cleanup_status=CLEANED`, `creator_quiescence=PROVEN`, with no residual process-group or Harbor resources. The arm ended well before the deadline and never created a child campaign, candidate, Champion pointer, or Harbor task; therefore same-arm deadline firing, child deadline equality, best-Champion recovery, Docker-at-deadline+5, and all score/promotion criteria are NOT_PROVEN. The full scenario result is `NOT_PASSED`, and this attempt is not evidence of a completed BL-054 cycle.

Artifacts are preserved at `/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-newton-gh-tail-20261129/`: `selection.json` SHA-256 `81ee7627ed06c0dd3c611c9b47a43c93718e080ca93324972700abc477859902`; `manifest.json` SHA-256 `cdd7ef53bcf51aae1eeff6424e196069f92400dffb97e8184e4aeee18f4e1f98`; `preflight.json` SHA-256 `8544e65dd52b85c6010aa821acffab0ddd1dc6de833cc1a8e5e97dd007231e22`; `live-e2e-report.json` SHA-256 `7b910544069000cd1b860758e7fb64855c7530ae5618fce6aca9fa5fe5ee1462`; `arm/result.json` SHA-256 `d5b9fc5fe3cc4d9816d3d846776d4156e9a1759f38a1951670b80e0a5f8be866`; `arm/worker-result.json` SHA-256 `1a42f011d1503362adcc332efe4d4ab1c3bfecb859075c9d6951a0e680e17e06`; `arm/bananloop-exploration.jsonl` SHA-256 `0b5dd75381339a199283446a35db353cd555b3448bcf2501d801c0c30db9dc53`. No quota-restoration probe was made after this failure; a new provider campaign remains gated on independent proof that the provider limit is available again.

## Revalidated bounded production campaign · 2026-11-29

### Preflight and provenance

The reference run root `bl054-timeonly-600s-sketched-newton-rerun4-20261129` retained the accepted 19-entry public fixture: source fixture SHA-256 `2fb071515272b91b3fd7384361e4d86133481d4495ab000f7cb18f72a20112bb`; effective DEV-only fixture SHA-256 `3dcd3055dfdda0435c08024565b160fd354635cbc2c40d78f300ad5429753df6`; archive SHA-256 `1e41c11bb97bba699dc0a1f9bb29554b5476e3121e18a762e5ac85ff19e3f641`. It has exactly the pinned 19-entry allowlist including `public_dev_cli.py`, all runtime files byte-identical to source at `bd1955580a29e8e7bd548bda6e7f3f69d0bcea8e`, and only the `dev` tier. A separate standard rebuild from checked public sources produced a complete 19-entry archive (SHA-256 `660aa1bbbb1cdeb4c1c81d6176cb5855607469a6def4b2546d7c7ef585845018`; fixture `74093292a4962240788ac25dd23bf5df4d50652e9d545e7255ce0b1de474b062`; tiers `dev, validation`) and was not used in the live campaign. The stale external runtime descriptor still references the broken 18-entry bundle; the isolated preflight runtime descriptor instead pins the retained valid DEV-only archive.

From a clean detached checkout at the requested source SHA, offline runtime preflight was `READY_NON_RPDI_DIAGNOSTIC`; live models and Harbor were not started during that check. The pinned public Newton DEV evaluator was then exercised using the same public CLI/helper route used by the launcher: receipt `preflight-evidence/baseline-dev-evaluator-receipt.json`, SHA-256 `410e6a880fb2559348734bf3e116ef12fb6bc27a194367543bd431af9d9ae00a`, result `GRADED`, score `-1.0`, one DEV cell, zero provider and holdout calls. Harbor/Codex versions were `0.25.0`/`0.172.0`; expected Docker image ID matched `sha256:50b2c2cf5ae3009161edcd000c6485d1f0c99445cb8de86d3c410552aab750c8`.

### Single fresh limited live campaign

One new campaign was launched from clean source SHA `bd1955580a29e8e7bd548bda6e7f3f69d0bcea8e`, with the preserved owner-approved public DEV scope, `sketched-newton-cov-estimator`, `gpt-6-luna`, and a 300-second shared hard deadline. No prior job was replayed, no holdout was contacted, and no authorization was repeated. Parent campaign ID was `c-017f5eab364c8223d8993a8618d2af89`; pivot child was `c-459ec4da2b00af04db2ac33588bef691`. Both persisted the common deadline `1795933374.0966008` (2026-11-29T06:22:54.096601Z). The live protocol verifier independently approved the public DEV-only protocol (`APPROVE`, receipt digest `b9ebb9b8d35e55d63accb76cf233511c0eb4ef59727c7948e32841c49f5286fb`). The run traversed Exploration → Protocol approval → Pivot → Optimization.

Two candidates received real public DEV scores and independent Integration Verifier PASS receipts. Candidate 1 commit `8d3e4bb177808e456624967288e2e872a178f274`, file SHA-256 `f8efe8c092f91bea64a3fb7d54c44a75229466de62c97741bd2ff038d05aaf0b`, scored `-1.0` against baseline `-1.0`; evaluator receipt `6a004738f8d79941de640eb1f3ca26d194ea7bc875c3c4bb552b848fbfad2532`, Integration receipt `9a31a719aa26dbf1d733a80709e6cbd0bb6411c0bd2d487de323fc6d2c4ea238`. Candidate 2 commit `558b7f6e5d85492251e229f0677195ed7cc0e134`, file SHA-256 `95620e8ae99cf866027028907079a960a467d8a680305802424aca427e32295a`, also scored `-1.0` against baseline `-1.0`; evaluator receipt `1d4442712a14855f395d5ad126f33aaf550fbae0f2e4c0309cdb1d887057aea5`, Integration receipt `211e55f7287319c76bfc4f2c850bad0105d36fcf808e80bb2b229fa58b569f83`. Thus the requirement for at least two verified candidates is met; strict improvement is not. Champion correctly remained baseline SHA `f1b4c6794c971f96ffbd682b1b3fae71a98098a0`, revision 0. A third candidate (`172236fe5a1426847a9bd42c0efcb6b3bcf4c1ef`) was not verified: evaluator job `eval-4e3c4fa01f0ae4c291a3ccedb1b3d4e2` remained `UNKNOWN` after the public DEV evaluation timed out; it was not replayed. This timeout is the blocker to proving improvement in this one bounded arm, not evidence of quota failure.

Seven provider requests completed with known usage: 55,631 input and 4,203 output (59,834 total tokens); USD cost was not exposed and remains UNKNOWN. No completed call had unknown token usage. Launcher ended at `2026-11-29T06:22:48.907068Z`, before the common deadline. It recovered exact durable `NO_IMPROVEMENT` Champion SHA `f1b4c6794c971f96ffbd682b1b3fae71a98098a0`, revision 0, as `VERIFIED_CHAMPION`; recovered checkout had the same Git HEAD and clean status. Cleanup reported `CLEANED`, creator quiescence proven, process group absent, Harbor inventory complete; post-run Docker inventory was empty. Because the arm ended before deadline, deadline-triggered stop and deadline+5 observations are not claimed.

Campaign root: `/home/sonik/bananloop-benchmark-env/runs/bl054-timeonly-300s-bd19555-validated-dev-20261129T061345Z/`. Evidence bundle: `/home/sonik/bananloop-benchmark-env/runs/bl054-evaluator-rebuild-bd19555-20261129T061345Z/`. Campaign analysis SHA-256 `b6d796ede058303fa23c952452d6ffa28eb941b8435b37187e8f130c40bab2f8`; campaign manifest file SHA-256 `90a439c28ec88ac9dbb2a95bf8d9b773ce954f0ece914179ee3318f57cd874d9` (embedded manifest digest `fc777557384d65aac1662f9f8f343a4131d0d5f65f057d58c0e1d1f727b72307`); report `49d9e6073cae8c63b0466e1a98d52eebd57a04083614f0b1b833fd25dbb98caf`; arm result `b5de12a043ff53d49a360fb065210e6b3c92146a49c0b311262964aed1b9c7ea`; worker result `a34b7a4cf6367ca37ac8c81ee3644e3dc8314699dbadd9e301e0559c5d596954`; selection `5aff2421338d3519022e1494bec62bb94a602f4b5706653d25ac47e6d366edfa`; campaign preflight `31ad77c7fc2757738380babe5815eb02487bd37f3690a9d6631477a4ac20e662`; effective campaign fixture `3dcd3055dfdda0435c08024565b160fd354635cbc2c40d78f300ad5429753df6`; evaluator scope `94f2ace2792ef9df7e973e60d77be40f17dd9b31629097f3b82b93a82bd2f5f1`. Process/container inspection is after early launcher cleanup, not deadline+5.

### BL-054 acceptance criteria for this campaign

| Criterion | Result | Evidence |
|---|---|---|
| AC-01 one Exploration/Pivot/Optimization cycle | PASS | Parent Exploration, independent protocol approval, pivot child and Optimization all occurred. |
| AC-02 autonomous execution | PASS | The approved protocol and automatic pivot proceeded without manual decision substitution. |
| AC-03 parent/child common deadline | PASS | Both persisted epoch `1795933374.0966008`. |
| AC-04 at least two verified candidates | PASS | Two candidates have real DEV evaluator receipts and independent Integration PASS receipts. |
| AC-05 strictly improved verified Champion | NOT_PROVEN | Both completed candidate scores tied baseline at `-1.0`; third candidate evaluation timed out UNKNOWN, no replay. |
| AC-06 stop on shared hard deadline | NOT_PROVEN | Launcher exited about 5.19 seconds before deadline. |
| AC-07 zero research actions after deadline | NOT_PROVEN | Deadline was not reached. |
| AC-08 zero processes/containers at deadline+5 | NOT_PROVEN | Early cleanup and empty post-run Docker inventory do not prove deadline+5. |
| AC-09 launcher returns exact durable Champion SHA | PASS | Returned `VERIFIED_CHAMPION` SHA `f1b4c6794c971f96ffbd682b1b3fae71a98098a0`; checkout clean at pinned source HEAD. |
| AC-10 cleanup and quiescence | PASS | Launcher cleanup `CLEANED`; creator quiescence proven; process group absent and Harbor inventory empty. |
| AC-11 preserve candidate history | PASS | Both completed candidate snapshots/receipts retained; third UNKNOWN dispatch is explicitly retained and unreplayed. |
| AC-12 no post-deadline model/evaluator dispatch | NOT_PROVEN | Run exited before deadline; no post-deadline window was observed. |

Outcome: `NOT_PROVEN` for full BL-054 because strict improvement and deadline behaviors were not demonstrated. No further live calls are authorized or justified by this run; the recorded UNKNOWN evaluator job remains unreplayed.
