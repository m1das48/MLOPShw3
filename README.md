# NimbusDesk · ДЗ 3

[Отчёт](reports/REPORT.md) · [Результаты](results/summary.json) · [Условие](ASSIGNMENT.md) · [Описание исходных данных](FIXTURES.md)

## Запуск

Нужны Docker Compose v2 с поддержкой GPU, Linux-контейнеры amd64, Python 3.12 на хосте и uv. Для запуска модели нужна видеокарта NVIDIA, доступная из Docker. Стенд проверен на RTX 4080 SUPER с 16 ГиБ видеопамяти. В профиле `gpu` для vLLM выделено 55% видеопамяти. Понадобится место под образ vLLM и веса модели. Первый запуск требует доступа к Docker Hub, PyPI и Hugging Face. Для автоматических тестов достаточно запустить `python manage.py core` и затем `python manage.py test`. Эти проверки работают без модели и GPU.

### Запуск из корня репозитория в PowerShell

```powershell
$env:UV_CACHE_DIR = 'D:\uv-cache'
python manage.py up
python manage.py seed
python manage.py health
python manage.py test
```

При первом запуске создаётся локальный .env с произвольными ключами для четырёх пользователей, внутреннего API, просмотра трасс и PostgreSQL. До создания .env их можно задать переменными ALICE, ANTON, BORIS, OLGA, INTERNAL, ADMIN и POSTGRES_PASSWORD. Не публиковать .env и не менять пароль существующего тома без синхронизации с БД. Зависимости из requirements.txt устанавливаются через uv в .deps для Linux x86-64 и копируются в образ. Каталоги src и data подключаются только для чтения.

В чистом клоне up собирает приложение, запускает БД, domain, api и отдельную модель. Начальная загрузка включена. Пока загружаются веса, health может возвращать llm=False. Стенд готов к экспериментам, когда команда `health` показывает `llm=True`, `domain=True` и `chunks=22`. Доступны [служебное состояние](http://127.0.0.1:8133/health), [OpenAPI](http://127.0.0.1:8133/docs) и [просмотр трасс](http://127.0.0.1:8133/traces) с HTTP Basic, именем admin и паролем из ADMIN в .env. API доступен только с этого компьютера.

Для машины с уже запущенным vLLM поддерживается файл shared.local.yml, который не включается в Git. При наличии этого файла manage.py подключается к внешней сети и пропускает запуск второго экземпляра модели. Пример использованной конфигурации

```yaml
services:
  api:
    networks: [default, inference]
    environment:
      LLM_URL: http://vllm:8000/v1
networks:
  inference:
    external: true
    name: hw-realtime-inference_default
```

Провайдер должен обслуживать Qwen2.5-1.5B-Instruct, контекст 4096 токенов, /models и /chat/completions, SSE, stream_options.include_usage и structured_outputs.choice. При использовании этого варианта down и clean не управляют внешней моделью.

## Команды

Все цели Makefile вызывают manage.py. Эквивалент для Windows без make — заменить `make eval CONFIG=candidate` на `python manage.py eval --config candidate`, а `CONCURRENCY=4` на `--concurrency 4`. По умолчанию выбрана baseline.

| Команда | Действие |
|---|---|
| make up | Сборка и запуск с сохранением данных |
| make core | Сборка и запуск без GPU для make test |
| make health | Состояние приложения, хранилища, HTTP API и отдельно модели |
| make seed | Переиндексация, восстановление векторов памяти и загрузка исходных обращений без дублей |
| make test | Валидация данных, регрессии и сбои на запущенном core или up |
| make eval CONFIG=baseline | Два прогона исходных и дополнительных сценариев с реальной моделью |
| make load CONFIG=baseline CONCURRENCY=4 | Один прогрев и 30 измерений |
| make switch CONFIG=candidate | Пересоздание API без изменения БД |
| make rollout CONFIG=candidate | Проверка перехода и отката с возвратом к указанной версии |
| make release | Тесты и проверка сохранённых результатов для текущего кода |
| make down | Остановка с сохранением томов |
| make clean | Удаление контейнеров и томов проекта nimbus3, включая БД, историю, память, обращения и собственный кэш весов. Файлы results и .env сохраняются |

Полный повтор эксперимента перезаписывает одноимённые файлы в results. Порядок команд после up и проверки готовности модели

```powershell
foreach ($v in 'baseline','candidate') {
    python manage.py eval --config $v
    foreach ($n in 1,4,8) { python manage.py load --config $v --concurrency $n }
}
python -X utf8 score.py
python manage.py release
python manage.py rollout --config candidate
```

Оценки текста находятся в reports/review.csv. Для нового варианта ответа score.py останавливается с review required. Нужно сверить полную реплику в results/eval-*.jsonl с условиями и источниками и добавить строку с выведенными case и hash, двумя бинарными оценками и обоснованием по шкале отчёта. Неизвестные ответы автоматически не засчитываются. Прогон разработки выполняется через `docker compose exec -T api python src/bench.py dev candidate`.

## Живая демонстрация

Команды выполняются в PowerShell. Внутренний CLI получает токены из окружения контейнера. В запросе на подтверждение используется идентификатор из события end предыдущей команды. При повторной демонстрации нужен новый ключ записи.

```powershell
docker compose exec -T api python src/cli.py ask 'Можно загрузить файл 1200 МиБ на Team?'
docker compose exec -T api python src/cli.py ask 'Есть ли сейчас сбой загрузки?'
docker compose exec -T api python src/cli.py remember 'инструкции для Linux' --key answer_style
docker compose exec -T api python src/cli.py ask 'Какой формат инструкций я просил?' --session other
docker compose exec -T api python src/cli.py forget --key answer_style
docker compose exec -T api python src/cli.py ask 'Подготовь обращение: загрузка зависает'
$pidDraft = Read-Host 'proposal из end'
$key = [guid]::NewGuid().ToString()
docker compose exec -T api python src/cli.py confirm $pidDraft --key $key
docker compose exec -T api python src/cli.py confirm $pidDraft --key $key
docker compose exec -T api python src/cli.py ask 'Открой T200'
python manage.py test
python manage.py rollout --config candidate
python -X utf8 score.py --gate
```

Ожидаются ссылка upload_limits v2 и превышение 1024 МиБ, INC-17 в EU, Linux в другом диалоге, один номер обращения при повторе и отказ на T200 для alice. В test_actions сервис обрывает соединение после фиксации записи. В test_vector_acl_and_update на временной копии таблицы меняется версия probe с 1 на 2 и проверяется отсутствие старых фрагментов. Во всех записях `results/rollout.jsonl` поле `original` должно содержать один и тот же идентификатор первого запроса.

## Протокол

Клиент передаёт Bearer-токен в заголовке `Authorization`. POST /chat принимает session, idempotency_key и одно из полей text или proposal. Ответ text/event-stream содержит строки data с JSON событий start, text и end. Только text содержит ответ. Итоговое состояние проверяется по end или GET /requests/{id}. При ошибке частичный ответ отбрасывается. PUT /memory/{key} с JSON вида `{"value":"Linux"}` создаёт или заменяет факт, DELETE /memory/{key} удаляет. Изоляция тестов через ns с префиксом test-, выбор variant и имитация fault требуют дополнительного admin-key. В пользовательском режиме эти заголовки не задаются.

