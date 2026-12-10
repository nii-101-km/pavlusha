# Экспериментальная последовательная оркестрация

Упоминаемые ниже материалы `diagnostics/` относятся к локальным экспериментам
и хранятся вне репозитория, в каталоге разработчика `pavlusha-dev`.

Профиль `examples/arishka-pavlusha.config.json` использует Perplexity для
главного агента и подключает локального Qwen как дочернего. Для него нужны
API-ключ в переменной окружения `PAVLUSHA_API_KEY`, работающий локальный сервер
Qwen, графический дисплей и `gnome-terminal`.

`delegate_agent` принимает `task` и список `inputs` — пути относительно /work.
Путь `.` копирует содержимое рабочей папки целиком. У каждого дочернего запуска
отдельные рабочая папка и сессия, вложенные в каталог сессии родителя. Инструмент
открывает консоль младшего и ждёт его завершения. В отдельном режиме, когда
родитель тоже работает через локальный llama-server, дополнительно сохраняется
и восстанавливается KV родителя.
Результат содержит идентификатор, статус и краткий итог младшего. В профиле
Аришки набор модулей младшего задаётся отдельно, через настройки оркестрации.

Для конфигурации с отдельным сервером дочерней модели доступны также
`start_agent` и `agent_status`. Первый запускает дочернюю сессию в отдельной
рабочей папке и сразу возвращает `child_id`. Родитель может продолжать работу и
проверять состояние через `agent_status`. После подтверждённого завершения
результат переносится через `collect_agent` с обычной проверкой конфликтов.
Серверы моделей запускаются и распределяются по видеокартам отдельно. Если
подтверждение завершения отсутствует, статус будет `unconfirmed` и перенос
заблокирован. Дочерняя сессия не останавливается автоматически при завершении
родительской сессии.

`collect_agent` transfers selected file changes, including deletions, when the
parent files match the child’s original copies. Conflicts block the transfer.
A nonzero task exit code is distinct from an unconfirmed process stop. KV
restoration is blocked when process termination cannot be confirmed.

Эта сборка экспериментальная: автопроверки используют имитацию сервера и
терминала. Отдельно 28 октября 2026 выполнены два догфуда на Qwen3.8-27B:

- В трёхуровневом запуске третий агент создал файл, второй и первый последовательно
  забрали и проверили его; восстановление KV подтвердилось на обоих уровнях.
  Сессия и сценарий находятся в `diagnostics/orchestration-live/`.
- В двухуровневом запуске младший через `shell_released` выполнил EmbeddingGemma 2
  на RTX 5060 Ti. Сервер языковой модели остановился и запустился заново с MTP,
  после чего восстановились KV младшего и родителя. Файлы сессии удалены после
  эксперимента.

Эти прогоны не подтверждают надёжность всех аварийных сценариев и поведения при
принудительном закрытии дочернего терминала. Контроллер не повторяет действие с
неизвестным результатом автоматически. Сами модель и GPU-окружение в манифест
не входят; необходимые файлы нужно передать в рабочую папку младшего.

## Implementation details

`delegate_agent` runs a child in a separate workspace initialized from the
selected inputs. A later child can review previously collected results. The exit
marker confirms process termination independently of the task exit code; without
it the parent does not restore shared KV state or collect results.

`collect_agent` compares selected child files to their initial copies. It applies
creations, modifications and deletions only when the corresponding parent files
still match that initial state. Conflicts reject the whole selection. Symbolic
links and paths outside the workspace are rejected. Changes are staged and an
in-process failure triggers rollback. If rollback fails, the error names the
staging directory containing `before` backups. A crash or power loss during
application can leave partial changes; the adjacent `.pavlusha-transfer-*`
directory holds the staged `before` copies for manual recovery. Avoid concurrent
workspace writers during collection.

The module receives a narrow shared snapshot capability; the llama.cpp adapter
owns the slot implementation. The loader preserves this capability when copying
module contexts, so it still acts on the live parent backend.

The parent retains its dialog history independently of KV state. `kv_status`
distinguishes a confirmed restore from unsupported snapshots, failed saves and
failed restores, which use history on the next model request. A llama.cpp
snapshot is removed after a confirmed restore, but kept after a failed restore;
`snapshot_file` identifies it when available. A retained snapshot represents the
old parent prefix and becomes stale after subsequent parent generation; it must
not be restored over newer state. Its storage lifetime is that of the configured
KV directory, which can be temporary and removed when the server exits. NInfer supports explicitly enabled server-side snapshots; see `ninfer.md`.
