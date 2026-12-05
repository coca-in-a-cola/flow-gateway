# Flow Gateway: руководство оператора

## Статус и ограничения

Проверен внешний HTTPS MCP с одним аккаунтом Flow и реальной генерацией изображений. Видео, аудио и несколько аккаунтов не подтверждены и не поддерживаются этим путём. Стабильность не доказана: в серии из трёх новых запросов 5 декабря 2026 года получены один `FAILED` до отправки, один `SUCCEEDED` и один `UNKNOWN` после отправки. `UNKNOWN` не означает, что списания не было.

## Условия

На `webdock-agy` работают `flow-gateway-python.service`, `sw-chrome@default.service`, `sw-xvfb.service` и `caddy.service`; Chrome должен сохранять действующую авторизованную сессию Flow и правильный проект. Проверка состояния без изменения служб:

```bash
systemctl is-active flow-gateway-python.service sw-chrome@default.service sw-xvfb.service caddy.service
```

Сервер использует `/var/lib/flow-gateway-python/secrets/gateway-bearer-token.txt` с правами `0600`. Клиенту нужен тот же токен, полученный безопасным способом, в доступном только ему файле `0600` вне git. Не вставляйте токен в код, URL, командную строку, журналы или коммиты. Вызов ниже требует доступа к файлу токена; не ослабляйте права серверного файла ради клиента.

## Вызов через Python MCP SDK

В проверенном окружении установлен Python SDK `mcp` и `httpx2` из зависимостей репозитория. Пример ниже использует тот же SDK и внешний endpoint, что и реальные вызовы; как отдельный файл именно этот пример не запускался. Укажите существующий защищённый файл токена вместо плейсхолдера. При запуске будет выполнена **реальная платная операция**: один запрос — не более одного изображения, расходуется подписка Flow. Цена и успешный результат не гарантированы.

```python
import asyncio
import json
import uuid
from pathlib import Path

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

TOKEN_FILE = Path('/path/to/private/token')  # файл владельца, режим 0600
key = str(uuid.uuid4())
# Сохраните этот ключ в защищённом журнале ДО вызова для сверки при таймауте.
print('idempotency_key:', key, flush=True)
token = TOKEN_FILE.read_text().strip()
payload = {'kind': 'flow_image', 'prompt': 'Синяя керамическая птица', 'count': 1}

async def main():
    async with httpx2.AsyncClient(
        headers={'Authorization': 'Bearer ' + token},
        timeout=httpx2.Timeout(360.0),
    ) as http:
        async with streamable_http_client('https://flow.mice.zone/mcp', http_client=http) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=360.0) as session:
                await session.initialize()
                response = await session.call_tool('submit_billable_operation', {
                    'idempotency_key': key, 'payload': payload,
                })
                if response.is_error:
                    print('Ошибка инструмента: исход может быть UNKNOWN; не повторяйте ключ.')
                    return
                result = response.structured_content
                if result is None:
                    result = json.loads(next(block.text for block in response.content if hasattr(block, 'text')))
                # Результат может содержать чувствительные пути и идентификаторы.
                print('status:', result.get('status'))
                if result.get('status') == 'succeeded':
                    print('sha256:', result['result']['evidence_sha256'])
                    print('bytes:', result['result']['evidence_bytes'])

asyncio.run(main())
```

`prompt` — непустая строка, `count` должен быть `1` (по умолчанию также `1`). Отправляйте запросы последовательно. Серверный лимит ожидания результата Flow — 240 секунд; HTTP и MCP-клиенту нужен запас, в примере 360 секунд. Таймаут транспорта сам по себе не доказывает отсутствие отправки или списания.

Для каждой новой операции создавайте новый уникальный ключ и сохраняйте его до отправки. Тот же ключ с теми же данными возвращает сохранённый определённый результат без нового выполнения; другие данные вызывают конфликт, параллельный запрос с тем же ключом отклоняется. `UNKNOWN` — терминальное неопределённое состояние: **никогда не повторяйте этот ключ автоматически**; обратитесь к оператору для сверки. Ошибка MCP или потеря связи могут требовать проверки ledger, а не повторной отправки.

## Доказательства и диагностика

На сервере подтверждённые байты сохраняются в `/var/lib/flow-gateway-python/evidence/`, путь и SHA-256 возвращаются во вложенном `result`. Доступ к файлу на сервере не равен передаче изображения клиенту MCP. Скопируйте его только по защищённому каналу с правами `0600`; проверьте размер, MIME, сигнатуру и SHA-256 относительно ответа. Доказательство серии хранится в `/var/lib/flow-gateway-python/stability-proof-t-ca5fa629/` на `webdock-agy`.

Диагностика неоднозначных исходов находится в `evidence/diagnostics/`. **Не публикуйте её без дополнительной очистки:** обнаружены неотретушированные идентификатороподобные сегменты путей в сетевых записях. Для последнего `UNKNOWN` отдельно сохранена сводка без URL в каталоге серии. Диагностика не доказывает причину или статус списания.
