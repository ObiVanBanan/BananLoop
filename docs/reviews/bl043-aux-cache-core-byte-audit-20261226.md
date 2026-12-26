# BL-043 · независимый локальный Core-аудит aux-cache

**Дата:** 26 декабря 2026 г.

**Ревизия:** `0b57daca6615060a8fe8728f874eaadc0a4e0b44`

**Аудит:** `2fe77b17763ea4776dce6fb79bc501290732ab564ebd0a5aabba85a908b3d173`

## Результат проверки байтов

Добавлена отдельная воспроизводимая команда `python -m benchmarks.autoresearchexam.carps_aux_cache_core_audit`. Она независимо читает docker-save tar, связывает config с config SHA из аудита, проверяет DiffID каждого распакованного layer tar и применяет whiteout для эффективного пути `var/cache/ldconfig/aux-cache`. Из слоёв без записи на диск извлечены и разобраны эффективные файлы обоих локальных образов.

| Образ | Docker image ID | Эффективный слой | Размер | SHA-256 файла |
| --- | --- | ---: | --- |
| pinned | `sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2` | 5 | 6869 | `6067b836e62aab1b234d0aabfb7bb2b94950a4a8d3400704c6efd1c215306ddd` |
| clean | `sha256:a7ac0393deb25edcd7a96f2d6ed7f505ed140e2baf0dcb217f1f76c9f156b05e` | 5 | 6869 | `99c16bb475a377a964831097b136f27209840c7557989becb2083c429f4ad9e8` |

Наборы из 108 SONAME-записей совпали. Поля `flags`, `isa_level` и `size` равны. Различия: `dev` в 108 записях, `ino` и `ctime` в 24, четыре байта `struct_padding_hex` в 89. JSON-отчёт содержит полную таблицу этих 89 пар hex-значений, digest каждого эффективного файла, blob и DiffID для слоёв с версиями файла. Повторный полный image audit совпал по audit SHA с ранее закреплённым audit.

Новая проверка выдаёт отдельный статус `CORE_BYTES_VERIFIED_LOCAL_ONLY`. Исходный audit сохранён без правок: его классификация остаётся `LDCONFIG_AUX_CACHE_SEMANTIC_OR_PADDING_DIFFERENCE_REQUIRES_REVIEW`, `review_required_content_difference_count=1`. Байтовая проверка подтверждает локальные извлечённые данные и совпадение проверенной узкой области; она не удостоверяет издателя или registry, не принимает решение verifier и не утверждает безопасность за пределами проверенных образов и полей.

## Передача в Core и предел результата

Проверен реальный путь контекста в исходниках. `_validate_public_image_rebuild_evidence` строит `public_image_evidence.aux_cache_review_material` из валидированного audit; оно содержит audit digest, 108 записей и точные 89 padding отличий. `_build_protocol_review_material` помещает этот объект в context, доступный независимому verifier. Отдельный локальный review файл проходит проверку digest и binding и добавляется как `local_content_review_evidence` с ролью `additional_local_evidence_only_verifier_decision_required`.

Путь дополнительно воспроизведён офлайн на фактических `proposal_json`, `EXPLORATION_COMPLETED` artifact allowlist и `rpdi05/published` bytes этой Full попытки через production `_build_protocol_review_material`. Собранный public context: 187622 символа (187628 UTF-8 bytes), SHA-256 `ee81d195dfbf272f17ea7e32049a0fbf06dcc002b8f44ea463e6347ffdf8c621` (предел 220000); внутри один `public_image_evidence`, aux projection SHA `5e70c6f33e6e0ebebc44d41dbc6a00c6b681903995435b64e8ed561284f6bb0e` с 89 строками, один local review evidence, `review_required=1`, `image_contents_verified=false`, `reviewer_decision=NOT_MADE_BY_INTEGRATION_CHECK`, evaluator bundle archive SHA проверен с 23 entries. Это тот же production builder, который вызывается при `enqueue_verifier`; никакой provider запрос не делался.

Этот путь передаёт вывод и его ограничения, но не закрывает gate: `public_image_pin_checks.image_contents_verified` остаётся false при ненулевом review-required count. В фактическом отчёте Full от 26 декабря независимый verifier явно отклонил протокол: локальное заключение operator-generated и не подтверждает издателя. Поэтому текущая независимая локальная проверка не меняет историческое решение REJECT и не является основанием снять stop-on-UNKNOWN или запустить новый Full. Для снятия ограничения нужен допустимый источник авторитета/решение verifier, которое разрешит этот audit status; локальный code path не может заменить его.

## Воспроизведение

Локальные `docker save` файлы были сохранены вне репозитория в `/tmp/bl043-core-offline-recheck-20261226/`:

- pinned tar SHA-256: `5124548dcc10e327eaed33589b1520c28fc5bc2cfa120b31ba6649e8cd274a80`;
- clean tar SHA-256: `80b368f5b15067d2d11cb416d5a29d3ef5a6a3727324cdb68a56e77e1faa7da0`;
- повторно построенный audit SHA-256: `2fe77b17763ea4776dce6fb79bc501290732ab564ebd0a5aabba85a908b3d173`.

Команда проверки подстановки image ID с заведомо неверным ID завершилась отказом `requested image IDs do not match both audit bindings`.

Подробный машиночитаемый результат: [JSON отчёт](bl043-aux-cache-core-byte-audit-20261226.json), SHA-256 `a36b3dc053d2449714e9b06c85adee2125b6495e345454c1f784f101177c66c3`.

## Проверка передачи аудита в Full, 26 декабря

Для новых запусков подготовлен [пакет с результатом проверки слоёв](evidence/bl043-aux-cache-local-content-review-20261226.json). До старта Direct и перед Full проверяется SHA-256 пакета. При сборке материалов Full дополнительно сверяются идентификатор пересборки, конфигурация исходного образа и список всех 89 отличий. Старый пакет сохранён для проверки истории.

На копии опубликованных материалов task_1a42fce5ac85 исходный контекст совпал с сохранённым решением по SHA-256 `ee81d195dfbf272f17ea7e32049a0fbf06dcc002b8f44ea463e6347ffdf8c621`. После подключения нового пакета сборка дала `a4f5e54407a1944498de1602a7a811423e1950896ce58fe9eec4543516e7d20f` (189245 символов при лимите 220000). Проверки образа не изменились. Старое решение REJECT остаётся в силе. Сборка контекста не подтверждает получение его моделью или одобрение. Подлинность образа от имени издателя не установлена.
