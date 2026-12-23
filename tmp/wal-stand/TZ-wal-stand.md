# ТЗ: проверка защиты WAL на Docker-стенде

## 1. Цель

Подтвердить на настоящем Docker, что:

1. продакшн работает, пока недоступно хранилище бэкапов (S3);
2. `oduflow wal recover` и `release` из CLI не отменяются работающим сервером;
3. зависший или убитый CLI не отключает защиту диска.

Unit-тесты это уже проверяют, но Docker в них имитирован. Итог работы: отчёт (раздел 6) с решением «можно выпускать» или «нельзя». Код не править, в репозиторий ничего не отправлять.

## 2. Что проверяем

| | |
|---|---|
| Репозиторий | `https://github.com/oduflow/oduflow.git` |
| Ветка | `litnimax/wal-guard-holder` |
| Коммит | последний в ветке; указать его в отчёте |
| Версия для сравнения | тег `v1.95.0` |

Это повторная проверка. В первой (`fbbee29`) этап 2 не прошёл из-за прав и занятого порта, а `hang` упал в одном прогоне из двух: сервер останавливал PostgreSQL во время нового `recover`, запущенного сразу после зависшего. Ошибка исправлена, результаты первой проверки не засчитываются: **выполнить все этапы заново.**

Сценарии этапов 3–9 лежат в ветке: `scripts/wal_stand.py`. Сценарии `kill`, `hang` и `restart` переписаны и на реальном Docker ещё не запускались. Если ошибка в самом скрипте, а не в Oduflow, укажите это в отчёте отдельно.

## 3. Стенд

> **Внимание.** Проверки удаляют контейнеры, базы, тома и кэш сборки Docker. Нужен одноразовый сервер, на котором больше ничего нет. Рабочие серверы и компьютеры разработчиков использовать нельзя.

- Linux с собственным Docker Engine (сокет `/var/run/docker.sock`), Docker CLI и buildx.
- Git, SSH, rsync, fuse-overlayfs, `/dev/fuse`, Python 3.10 или новее.
- На диске с `/var/lib/docker` свободно не меньше 50 ГиБ. Во время этапов 3–9 ничего на него не копировать.
- Свободны порты 80, 443, 8000, 51000–51100, 52100–52399.
- Доступ к Docker Hub, GitHub, PyPI и репозиториям пакетов дистрибутива.
- Доступ `root`. Все этапы, кроме первого, выполнять от `root`: так Oduflow работает на серверах, а тестам нужны `chown` и удаление файлов, созданных контейнерами. Этап 1, наоборот, от обычного пользователя: `root` обходит права доступа, которые проверяют тесты.
- От прошлого прогона ничего не осталось. Надёжнее взять новый сервер, иначе сначала выполнить раздел 7.
- Боевые ключи и пароли не нужны: S3 поднимается на самом стенде.

## 4. Подготовка

Войти как `root` (`sudo -i`), чтобы `~` означал `/root`.

```bash
docker ps -a                                 # пусто
ss -ltn '( sport = :80 or sport = :443 or sport = :8000 )'   # пусто

# Пометить Docker как одноразовый. Без этого проверки не запустятся.
install -d -m 0755 /etc/oduflow-test
docker --host unix:///var/run/docker.sock info --format '{{.ID}}' | tee /etc/oduflow-test/engine-id

git clone --branch litnimax/wal-guard-holder https://github.com/oduflow/oduflow.git ~/oduflow
cd ~/oduflow
git rev-parse HEAD                           # записать в отчёт
git worktree add ~/oduflow-base v1.95.0      # версия без исправлений, этап 4
git worktree add ~/oduflow-hang 81125f6      # до исправления `hang`, этап 8

python3 -m venv ~/venv && . ~/venv/bin/activate
pip install -e ".[dev]" pytest
mkdir -p ~/wal-stand

# Отдельная копия того же коммита для этапа 1.
useradd --create-home --shell /bin/bash tester
git clone ~/oduflow /home/tester/oduflow && chown -R tester: /home/tester/oduflow
runuser -l tester -c 'python3 -m venv ~/venv && ~/venv/bin/pip install -e "$HOME/oduflow[dev]" pytest'
```

Все этапы выполнять на одном коммите. Если ветку обновили посреди проверки, начать заново.

## 5. Этапы

Выполнять строго по порядку и по одному, из каталога `~/oduflow` с активным `~/venv`. Этапы 3–9 занимают примерно 3 часа, самые долгие этапы 5 и 8: около часа каждый. Запускать в `tmux` или через `nohup`, чтобы обрыв сессии не прервал прогон.

| № | Команда | Что проверяем | Успех |
|---|---|---|---|
| 1 | `runuser -l tester -c 'cd ~/oduflow && . ~/venv/bin/activate && pytest -q' > ~/wal-stand/unit.log 2>&1` | Unit-тесты на Linux | 0 падений |
| 2 | `pytest --run-live-docker -m integration tests/test_live_production.py tests/test_live_system.py -v > ~/wal-stand/live.log 2>&1` | Продакшн, бэкапы, PITR и защита диска на Docker | 0 падений |
| 3 | `python scripts/wal_stand.py prepare` | Подготовка сервера и кластера | Выводит `ready` |
| 4 | `PYTHONPATH=~/oduflow-base/src python scripts/wal_stand.py race --runs 3 --slow 20` | Контроль: старая версия **должна** провалиться из-за гонки | `0/3 passed`, у каждого сбоя `stopped_by_server: true` |
| 5 | `python scripts/wal_stand.py race --runs 20` | `recover` и `release` при работающем сервере | `20/20 passed` |
| 6 | `python scripts/wal_stand.py race --runs 5 --slow 20` | То же, PostgreSQL готов только через 20 с | `5/5 passed` |
| 7 | `python scripts/wal_stand.py disk` | Диск действительно заполнен: защита включается, затем снимается из CLI | `1/1 passed` |
| 8 | `python scripts/wal_stand.py kill`<br>`PYTHONPATH=~/oduflow-hang/src python scripts/wal_stand.py hang` (контроль)<br>`python scripts/wal_stand.py hang --runs 5`<br>`python scripts/wal_stand.py restart` | CLI убит; CLI завис; сервер перезапущен во время `recover` | `1/1`, контроль `0/1`, затем `5/5` и `1/1 passed` |
| 9 | `python scripts/wal_stand.py s3` | S3 недоступен 6 минут | `1/1 passed` |

**Этап 2.** Ошибка `port is already allocated` означает, что упавший раньше тест оставил контейнер Traefik. Такие падения ничего не говорят о коде: найти первое падение, убрать только то, что оставили тесты, и повторить этап целиком. Раздел 7 здесь не подходит: он удаляет `~/wal-stand` с логами, а `destroy` из него требует конфигурации этапа 3. Все ресурсы live-тестов называются `oduflowtest-…`, метку `engine-id` не трогать:

```bash
mv ~/wal-stand/live.log ~/wal-stand/live-1.log      # лог первой попытки, для отчёта
docker ps -aq --filter name=oduflowtest- | xargs -r docker rm -fv
docker volume ls -q --filter name=oduflowtest- | xargs -r docker volume rm
docker network ls -q --filter name=oduflowtest- | xargs -r docker network rm
docker ps -a                                        # пусто, иначе остановиться и сообщить
ss -ltn '( sport = :80 or sport = :443 or sport = :8000 )'   # пусто
```

Затем снова выполнить команду этапа 2: она запишет вторую попытку в `~/wal-stand/live.log`. В отчёт внести обе. `Permission denied` означает запуск не от `root`.

Если упал тест, не связанный с WAL, бэкапами или продакшном, повторить его в `~/oduflow-base` с `PYTHONPATH=~/oduflow-base/src`. Если падает и там, записать в отчёт как старую проблему.

**Этап 4.** Контроль засчитывается, только если каждый из трёх прогонов упал из-за гонки: сервер остановил PostgreSQL, который запустил `recover`, до записи `recovering=True`. Сервер стенд запускает с отметкой в `server.log` перед каждым вызовом Docker, которым защита останавливает контейнер: `wal-stand: server stops <ID контейнера> at <время>`. Защитная остановка контейнера, который сервер видит остановленным, ничего не вызывает, и отметки не будет. Для каждого сбоя скрипт печатает строку `race evidence: {…}` и записывает то же поле `evidence` в `~/wal-stand/results.jsonl`. В нём:

- `pg_events` — события контейнера PostgreSQL от начала `recover` (`start`, `kill`, `die` с кодом выхода, `stop`, `oom`);
- `server_stops` — защитные остановки сервера за это время;
- `recovering_at` — время записи восстановления (или `null`, если её не было);
- `stopped_by_server` — итог.

Итог `true`, только если всё сразу:

- в одном запуске контейнера PostgreSQL (от `start` до первого `die`, без другого `start` или `die` между ними) сервер вызвал остановку именно этого контейнера;
- после вызова пришёл сигнал Docker (`kill`) и выход (`die`) того же запуска;
- в этом запуске не было `oom`;
- выход случился раньше `recovering_at`.

Все три строки `evidence` внести в отчёт.

- События Docker без отметки сервера не называют инициатора. Самостоятельное падение PostgreSQL, OOM, остановка кем-то другим и отметка между двумя запусками дают `stopped_by_server: false` и контроль не подтверждают.
- Не подтверждают его и ошибки запуска: `AttributeError`, `ImportError`, `ModuleNotFoundError`, ошибка запуска CLI или сервера, строка `wal-stand: cannot trace protective stops` в `server.log`. Одного счёта `0/3 passed` недостаточно. Остановиться и сообщить с текстом ошибки.
- Если старая версия прошла, стенд не воспроизводит гонку, и этапы 5–6 ничего не доказывают. Остановиться и сообщить.

**Этап 8, `hang`.** CLI зависает внутри `recover`, удерживая блокировку защиты. PostgreSQL должен работать минимум 2 минуты после этого и остановиться не позже 5 минут; скрипт выводит фактическое время. Затем зависший CLI убивают, и блокировку сразу получает новый `recover`. Пока он работает, сервер не должен вмешиваться: `protection acted under a recover` означает, что ошибка первой проверки вернулась.

Новый `recover` запускается заранее, но ждёт до любой блокировки: зависший CLI держит и общую блокировку CLI, которую второй не ждёт. Скрипт пускает его сразу после убийства зависшего, вслед за очередным замером сервера. Ошибка `the guard lock took … to change hands` означает, что передача не уложилась в половину интервала замеров и сервер мог перехватить блокировку. Это сбой стенда, а не Oduflow: повторить прогон и указать это в отчёте.

Контрольный прогон на версии без исправления **должен** упасть именно с `protection acted under a recover`. Если он прошёл или упал с другой ошибкой, `5/5` ничего не доказывает: сообщить об этом в отчёте.

**Этап 9.** Во время сбоя PostgreSQL и приложение работают, защита не включается. Алерт `wal_archive_degraded` появляется сразу и через 5 минут, после восстановления один раз `wal_archive_recovered`.

### Если этап не прошёл

1. Не перезапускать: сначала сохранить состояние.
   ```bash
   mkdir -p ~/wal-stand/fail
   docker ps -a > ~/wal-stand/fail/ps.txt
   docker logs oduflow-prod-db > ~/wal-stand/fail/pg.log 2>&1
   cp ~/wal-stand/data/wal_*.json ~/wal-stand/fail/
   ```
2. Повторить этап один раз. Оба результата внести в отчёт: падение, которое не повторилось, тоже считается падением.
3. Этапы 5–9 независимы, остальные выполнить.

После каждого сценария скрипт сам возвращает кластер в рабочее состояние. Если он пишет `reset recover` или `reset release`, вернуть не удалось: остановиться и сообщить.

## 6. Отчёт

1. **Решение.** «Можно выпускать», если успешны все этапы 1–9, а оба контроля (этапы 4 и 8) упали как описано (для этапа 2 допустимы старые проблемы). Иначе «нельзя» и номера этапов.
2. **Таблица:** этап, результат, длительность, комментарий.
3. **Стенд:** проверенный коммит, дистрибутив и ядро, `docker version`, `python --version`, файловая система `/var/lib/docker`.
4. **Ошибки:** сколько раз в `server.log` встречается `WAL monitor tick failed` и `Protection could not stop all`, с примерами. Этапы 5–9 могут пройти и при них, но причину нужно назвать.
5. **Архив:**
   ```bash
   cd ~ && tar czf wal-stand-report.tgz wal-stand/*.log wal-stand/results.jsonl \
     $(test -d wal-stand/fail && echo wal-stand/fail)
   ```
   Каталог `conf` и файл `s3.json` не включать: в них пароли стенда.

## 7. Уборка

После приёмки отчёта удалить сервер целиком. Если он нужен для повторного прогона:

```bash
python scripts/wal_stand.py cleanup     # в конце выведет команду destroy, выполнить её
docker ps -a                            # остались контейнеры: удалить (docker rm -fv ИМЯ)
rm -r ~/wal-stand                       # сначала забрать архив отчёта
rm /etc/oduflow-test/engine-id
```
