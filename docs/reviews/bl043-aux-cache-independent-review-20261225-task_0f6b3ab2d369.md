# BL-043 · Независимая проверка aux-cache и границы передачи в Full

**Дата:** 25 декабря 2026 г.
**Scope:** закреплённый CARPS public-DEV image для source pin `63831889b5dd67e9da867fdfabcbda36c4f4bf36`; материалы run `bl043-short-integration-20261225-task_0f6b3ab2d369`.

## Решение

Для проверенных локальных байтов принимаю узкую техническую классификацию: единственное оставшееся review-required content difference — четыре байта `struct_padding_hex` в 89 из 108 записей `var/cache/ldconfig/aux-cache`; имена записей и разобранные семантические поля совпадают. Эти байты не являются полями `aux_cache_file_entry` glibc 2.36 и загрузчик их не читает. Это достаточное основание считать конкретное различие не меняющим поведение загрузчика в границах данной проверки.

Это решение не подтверждает издателя или registry provenance и не означает `image_contents_verified=true`. Проектный audit продолжает содержать `review_required_content_difference_count=1`, а pair preflight явно устанавливает `reviewer_decision=NOT_MADE_BY_PAIR_PREFLIGHT`. Проверенная Full попытка 25 декабря завершилась `REJECT` с причиной `evaluator_bundle_review not established`; scoring не запускался. Поэтому мой технический вывод не отменяет этот verifier result и не разрешает вручную менять доверенные флаги.

## Первичные байты и состав образа

Закреплённый образ — `bananloop-are-carps-public-dev:1.1.0`, локальный Docker image ID `sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2`, `linux/amd64`. Read-only `docker image inspect` подтвердил ID и 12 RootFS layers. Новый локальный `docker save` сохранён вне проекта во временный файл; проверка всех 12 blobs подтвердила их compressed SHA-256 по layer inventory, а gzip-декомпрессия — соответствие всех DiffID config и audit.

В pinned layer index 4 (пятый слой) compressed blob SHA-256 равен `bbb8e7c2fd5f82d6656cf09b37eb44288e2921f0ce080d719b53c5d2ee59d99b`, DiffID — `sha256:8acc8d01e834809156470336c0305a178916cad73b2628e3ae2567e08ba47914`. Из его tar извлечён `var/cache/ldconfig/aux-cache`: 6,869 байт, SHA-256 `6067b836e62aab1b234d0aabfb7bb2b94950a4a8d3400704c6efd1c215306ddd`, совпадает с записью pinned image в audit. Для контрольного локального clean image той же ревизии слой того же индекса содержит 6,869 байт с SHA-256 `99c16bb475a377a964831097b136f27209840c7557989becb2083c429f4ad9e8`.

Первичный audit сравнивает эффективный rootfs, слои, скрытые entries и whiteout; он сообщает 12 слоёв на образ, 5 совпадающих DiffID, 13 hidden entries, 1 whiteout, 1 review-required difference и 0 unclassified. Структурированное сравнение `aux-cache` сообщает 108 записей, равный набор SONAME/records и равные `flags`, ISA и размеры; `dev` различается в 108, `ino` и `ctime` — в 24 записях, padding — в 89. Два меньших layer-entry варианта файла в слоях 1 и 2 также перечислены в audit; рассматриваемый effective-rootfs файл находится в слое 4.

## Происхождение и границы доказательства

Audit связывает локальную чистую сборку с публичной ревизией `bespokelabsai/AutoResearchExam@23c0d92e11af1dea821f972b5f0a739060958002`, закреплённым Dockerfile digest `db4287837f939b925e9ded958953713889f16044efb71ddc853e86aa802f3714`, `.dockerignore` digest `172c9772dd4171f99e71b3648c2da214e5e24c74d8b8166159cddfca1acb64bb` и base-image digest из build receipt. Связи Docker-save config/layers проверены по байтам. `registry_manifest_digest` в audit равен `null`; OCI manifest и index в нём — локальная projection из docker-save bytes, а не сохранённые исходные registry manifest bytes. Docker inspect metadata также не является подписью издателя. Следовательно, происхождение pin подтверждено локальной инвентаризацией, но аутентичность издателя не подтверждена.

Интерпретация padding ограничена exact inspected bytes и используемой декодировкой. Гипотеза о неинициализированных alignment bytes согласуется с glibc 2.36 implementation и с формой различий; она не устанавливает, кем или каким процессом записаны конкретные байты, и не доказывает отсутствие иного риска за границами layer/audit scope. Любое изменение байтов, размера, набора records или семантических полей требует нового разбора.

## Привязка и путь в Full

В материалах run pair preflight привязал audit SHA-256 `2fe77b17763ea4776dce6fb79bc501290732ab564ebd0a5aabba85a908b3d173` и canonical `aux_cache_review_material` SHA-256 `5e70c6f33e6e0ebebc44d41dbc6a00c6b681903995435b64e8ed561284f6bb0e`. Full-контракт в `benchmarks/autonomous_v01/pair_diagnostic_runner.py` строит `bananloop-carps-pair-review-binding-v1` из точного SHA-256 bytes pair preflight, audit digest и canonical review-material digest, сохраняя authority `operator_generated_local_content_review_not_publisher_authenticated`. `single_full.py` помещает этот binding в frozen goal и требует Core независимо прочитать полный digest-bound material в `public_image_evidence`; затем verifier, а не binding или оператор, решает `evaluator_bundle_review`.

## Проверка передачи заключения · 26 декабря 2026

Восстановил исходный контекст из `evaluator_protocol_proposals.proposal_json` и файлов `rpdi05/published`. База кампании открывалась только для чтения. SHA-256 канонического контекста в UTF-8 совпал с `review_material_digest` в решении проверяющего — `10013d537b04a0cb9d201a8004b2988c73677e84e5dbb950f305ceaf18d396d5`. Значение `5e70…bb0e` относится только к вложенному разбору aux-cache.

На версии `0c9f7ef` короткая пара до Direct проверяет [заключение](evidence/bl043-aux-cache-local-content-review-20261225.json) из закреплённой рабочей копии. Перед Full выполняется повторная проверка. Команда Explore передаёт путь через `--local-content-review-evidence`. При использовании общего Full worker в описании среды нужны оба поля `local_content_review_evidence_path` и `local_content_review_evidence_sha256`.

На временной копии опубликованных материалов повторное открытие сохранило тот же файл. Новый контекст занял 187 586 символов из 220 000. Его SHA-256 — `a7a7d5e0d1a10b6b91b7102b3fc8ebd7179942d4b5d0d0be758313ff0eb1dd63`. Заключение доступно в `local_content_review_evidence`. Поле `public_image_pin_checks` осталось неизменным. Исторический SHA обозначает версию исследованной кампании. Перенос вывода на новый запуск допустим только при совпадении образа, аудита, проекции и байтов заключения.

Исходный отказ сохранён. Нового решения проверяющего, подтверждения издателя и сравнительной оценки нет. [Подробные результаты проверки слоёв](bl043-aux-cache-independent-review-20261225-task_0f6b3ab2d369.json).
