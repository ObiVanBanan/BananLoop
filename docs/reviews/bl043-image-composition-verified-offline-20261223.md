# BL-043: полная офлайн-проверка образов CARPS — 2026-12-23

## Результат

Аудит версии v2 восстановлен по полным `docker save` архивам и отдельному выводу `docker image inspect` для исходного локального pin и нового чистого кандидата. Для каждого из 24 слоёв gzip blob декомпрессирован, проверены gzip magic и `ustar` header, SHA-256 распакованного tar-потока совпал с config `rootfs.diff_ids` и с соответствующим `inspect.RootFS.Layers`. Не осталось ни одного неразобранного отличия или content-level различия, требующего review; полный состав слоёв, включая whiteouts и скрытые пути, сохранён.

Аудит SHA-256: `2fe77b17763ea4776dce6fb79bc501290732ab564ebd0a5aabba85a908b3d173`. Файл доказательств SHA-256: `6854b760684e1d783f02f44e5b02331b471418b4f4176720d1ca3e25080ba773`. Сравнение SHA-256: обновлено в `carps-public-image-comparison.json`; JSON attestation привязан к audit hash файла. Build receipt SHA-256: `e1903fac12bf04808d074ac07a9735edfd95a3329d9b14154e302d6fcd12e2d3`.

## Три структурированных отличия

Аудитор не исключает ни один из этих файлов целиком. Он сохраняет их полные layer entry hashes и отдельно фиксирует поля, по которым прошла классификация:

| Файл | Структурированное сравнение | Допустимые отличия |
|---|---|---|
| `var/cache/ldconfig/aux-cache` | 108 записей, ключ SONAME; набор записей, SONAME, `flags`, ISA и размер совпадают | Только идентификаторы объекта файловой системы: `dev` у 108 записей, `ino` и `ctime` у 24; `semantic_fields_equal=true`; сырые пары `struct_padding_hex` различаются у 89 из 108 записей и приложены в audit evidence по SONAME |
| `var/log/apt/history.log` | 4 записи; ключи и порядок полей совпадают | Только `Start-Date` и `End-Date` последней записи; `Commandline`, пакетные действия, версии и остальные поля равны |
| `var/log/apt/term.log` | 1,100 строк | Только строки `Log started` и `Log ended` на индексах 877 и 1099; остальные 1,098 строк равны |

Изменение любого другого поля, числа или состава записей, команды apt, списка пакетов, payload строки terminal log, размера aux-cache, `flags`, SONAME или ISA переводит соответствующий файл в review-required; для выравнивания правило исключения не вводится. Для aux-cache используется структура glibc `aux_cache_file` / `aux_cache_file_entry`; в публичном Debian glibc 2.36 исходнике запись выделяется через `xmalloc`, поля записываются отдельно, а 4 байта выравнивания не очищаются и не читаются как поля ([исходник `elf/cache.c`](https://sources.debian.org/src/glibc/2.36-9%2Bdeb12u10/elf/cache.c)). Это объясняет природу различия, но не доказывает происхождение содержимого байтов, поэтому они учтены как поле и блокируют preflight. Для OCI media types и descriptor links использован [OCI Image Manifest Specification](https://github.com/opencontainers/image-spec/blob/main/manifest.md).

## Идентичность и цепочка форматов

| Образ | Docker image ID из inspect | SHA-256 config bytes из docker-save | Локально построенный OCI platform manifest | Локально построенный OCI index |
|---|---|---|---|---|
| Старый pinned `bananloop-are-carps-public-dev:1.1.0` | `sha256:59f83ddb37abcc1a284c673a02a8b811aea94e06e99ffc40f745921a13b5e2e2` | `sha256:1c894a7d5ae504610537c691f3b9c2bf2da1dcc593b7b9c52a4c8a523ec1dbbd` | `sha256:c93a33f657b8ab543baeba88d506b5ac3fdf8fddaeefb75eb814f336d80e8ed4` | `sha256:31a021da1756c797afe1fecd06da005c6fa108dfc44c80dd4c2ba66c2165c04c` |
| Новый чистый кандидат `bananloop-are-carps-public-dev-evidence:2026-12-23-task_89702ac947a1-clean-v2` | `sha256:a7ac0393deb25edcd7a96f2d6ed7f505ed140e2baf0dcb217f1f76c9f156b05e` | `sha256:176333e61f85c924921d39e8e6e1a977ca8623b88cdc697468a4146d034c4247` | `sha256:5b0c134d1cfcb3499b6e2210805d5df237fa9a0f6b2aecbf4603e792a95e105d` | `sha256:cdf9b62b93a469172783bc39354b9b70eab1455c4561212068a0dfe1b446793e` |

Docker image ID, exported config digest, manifest digest и index digest записаны отдельно. В обоих `docker save` архивах `manifest.json` — Docker-save v1 без поля `mediaType`; слойный gzip blob имеет отдельный compressed SHA-256. OCI manifest и index в аудите — явно помеченная **локально сгенерированная OCI projection** из этих же config/layer bytes, с descriptor media types, размерами, платформой `linux/amd64` и проверенными digest links. Это не утверждение об исходном registry manifest и не требование registry.

Проверены 12 ordered DiffID на образ; 5 DiffID совпали между образами. Всего найдено 5,930 различий записей по слоям и 5,922 изменённых effective paths из 15,214 на каждом образе. После точных полевых правил остаётся 1 review-required content difference и 0 unclassified: неинициализированные 4-byte alignment-поля в 89 записях `aux-cache`. Классы остальных изменений: 4,522 metadata-only, 1,395 только timestamp header Python bytecode, один `dpkg.log` только с timestamp, одна запись locked agent account только с last-change field, плюс три field-level результата выше.

## Чистая сборка и новый кандидат

Новый локальный кандидат собран из публичного `bespokelabsai/AutoResearchExam` commit `23c0d92e11af1dea821f972b5f0a739060958002` отдельным тегом; старый pinned tag не перемещался. Dockerfile SHA-256 — `db4287837f939b925e9ded958953713889f16044efb71ddc853e86aa802f3714`, `.dockerignore` SHA-256 — `172c9772dd4171f99e71b3648c2da214e5e24c74d8b8166159cddfca1acb64bb`. Dockerfile base закреплён как `public.ecr.aws/docker/library/python:3.13-slim-bookworm@sha256:01f42367a0a94ad4bc17111776fd66e3500c1d87c15bbd6055b7371d39c124fb`; apt sources привязаны к Debian и Debian security snapshot `20260801T000000Z`; `.dockerignore` исключает `are-grader-ctx`.

Воспроизводящая команда из каталога `carps-star-discrepancy-subset-select/environment`:

```sh
docker buildx build --pull --no-cache --platform linux/amd64 --load \
  --tag bananloop-are-carps-public-dev-evidence:2026-12-23-task_89702ac947a1-clean-v2 \
  --file Dockerfile .
```

`docker image inspect` и `docker save` кандидата сохранены в локальном build audit до вычисления доказательств. Вывод Buildx также сообщил platform manifest и manifest-list digests; архив не хранит эти исходные manifest bytes. Поэтому точные manifest/index digest в таблице выше пересчитаны только для отдельно помеченной OCI projection, а buildx console values в receipt оставлены как отдельная ограниченная запись.

## Передача и проверки

Публичный evaluator fixture builder принял v2 comparison, receipt и audit без изменения pinned image ID. Ранее созданный fixture SHA-256 `bb122d511e042ac2868032b99786d2a72a657178e6344b514453361572c61161` предшествует финальной классификации padding и не используется как итоговое подтверждение; fixture пересобран после классификации; SHA-256 `6ad90ccf21b5f0851c62c25a3cc006bfeb549b777053830b370eb0dc1974ab9a`. Runtime bundle reader подтвердил bound audit `2fe77b17...`, 12 слоёв, 13 hidden entries, один whiteout, 1 review-required и 0 unclassified; offline preflight блокируется по `aux-cache` padding; реальные evidence files проходят до этой проверки, но `READY` не создаётся.

Негативные тесты отклоняют подмену platform, config descriptor, OCI layer mediaType, DiffID и inspect RootFS.Layers; field-level regression тесты разрешают только точные timestamp/identity поля, а любое отличие padding либо соседних полей блокируют. Повторяемые проверки:

```sh
.venv/bin/python -m pytest -q \
  tests/test_are_image_layer_audit.py \
  tests/test_autonomous_v01_pair_diagnostic_runner.py \
  tests/test_carps_harbor_public_scorer_e2e.py \
  tests/test_are_carps_metric_contract.py
```

Ни live evaluator/model dispatch, ни новые grants, ни изменение исторических UNKNOWN состояний не выполнялись. Локальные байты доказывают содержимое проверенных образов и согласованность digest links в созданной projection; подпись издателя не утверждается, а решение verifier не подменяется.
