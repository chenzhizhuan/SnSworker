#!/usr/bin/env bash
# SnSworker Django 容器入口：按角色分发（web / worker / beat）。
# 仅 web 角色跑迁移（避免多容器并发 migrate），worker/beat 经 depends_on 等 web healthy。
set -euo pipefail

role="${1:-web}"

initialize_community_database() {
  echo "[entrypoint] initializing persistent Community installation secrets"
  python -m tabtin.community_secrets init

  echo "[entrypoint] synchronizing Community PostgreSQL roles and extensions"
  python -m tabtin.community_database sync

  echo "[entrypoint] restoring the Community database baseline when the database is empty"
  python -m tabtin.community_database restore-baseline

  echo "[entrypoint] applying PostgreSQL migrations after the committed baseline"
  PG_DB_USER=snsworker_migrator \
    PG_DB_PASSWORD_FILE="${PG_MIGRATOR_PASSWORD_FILE:?PG_MIGRATOR_PASSWORD_FILE is required}" \
    python manage.py safe_migrate --noinput

  echo "[entrypoint] finalizing narrow Community database capabilities"
  python -m tabtin.community_database finalize

  echo "[entrypoint] applying idempotent Community bootstrap"
  gosu snsworker python manage.py tabtin_bootstrap --edition community
}

case "${role}" in
  community-dev-web)
    if [ "$(id -u)" -ne 0 ]; then
      echo "[entrypoint] community-dev-web requires root for one-shot initialization" >&2
      exit 1
    fi
    initialize_community_database
    mkdir -p /var/lib/snsworker/objects /ms-playwright
    chown -R 10001:10001 /var/lib/snsworker/objects /ms-playwright
    unset PG_INIT_PASSWORD_FILE PG_MIGRATOR_PASSWORD_FILE TABTIN_COMMUNITY_DATABASE_SQL_ROOT
    echo "[entrypoint] starting Community Daphne from bind-mounted source"
    exec gosu snsworker python -m daphne \
      --ping-interval 45 \
      --ping-timeout 60 \
      --websocket_timeout 3600 \
      --application-close-timeout 120 \
      -b 0.0.0.0 -p 6060 \
      tabtin.asgi:application
    ;;
  community-web)
    if [ "$(id -u)" -ne 0 ]; then
      echo "[entrypoint] community-web requires its one-shot installer to start as root" >&2
      exit 1
    fi
    initialize_community_database

    mkdir -p /var/lib/snsworker/objects
    chown -R 10001:10001 /var/lib/snsworker/objects

    # The long-running web process receives only the runtime role and cannot
    # read the root/postgres-owned one-shot password files.
    unset PG_INIT_PASSWORD_FILE PG_MIGRATOR_PASSWORD_FILE TABTIN_COMMUNITY_DATABASE_SQL_ROOT
    echo "[entrypoint] pre-warming Django URL resolver (cold-start ~20s → 0 for first user request)"
    gosu snsworker python -c "
import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'tabtin.settings')
django.setup()
from django.urls import resolve
# 触发 URL 路由懒加载完成 Pydantic 模型构造
try:
    resolve('/api/skills/visible')
    resolve('/api/agents')
    resolve('/api/auth/profile')
    print('[entrypoint] URL resolver warmed')
except Exception as e:
    print(f'[entrypoint] URL warm-up warning (non-fatal): {e}')
"
    echo "[entrypoint] starting Community daphne on 0.0.0.0:6060"
    exec gosu snsworker python -m daphne \
      --ping-interval 45 \
      --ping-timeout 60 \
      --websocket_timeout 3600 \
      --application-close-timeout 120 \
      -b 0.0.0.0 -p 6060 \
      tabtin.asgi:application
    ;;
  web)
    if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
      echo "[entrypoint] running safe_migrate (single_pg)…"
      python manage.py safe_migrate --noinput
    fi
    # 基线数据初始化：默认关闭（数据 init 与 migrate 同档，应显式可控）。
    # dev 想 `docker compose up` 一把梭可设 RUN_BOOTSTRAP=true 选择性 opt-in；
    # 生产默认不自动跑，由编排者显式 `manage.py bootstrap_fresh_db` 一次。
    if [ "${RUN_BOOTSTRAP:-false}" = "true" ]; then
      echo "[entrypoint] RUN_BOOTSTRAP=true → bootstrap_fresh_db（基线 seed，幂等）…"
      python manage.py bootstrap_fresh_db || echo "[entrypoint] bootstrap_fresh_db 有失败项，见上（不阻断起服务）"
    fi
    echo "[entrypoint] starting daphne on 0.0.0.0:6060"
    exec python -m daphne \
      --ping-interval 45 \
      --ping-timeout 60 \
      --websocket_timeout 3600 \
      --application-close-timeout 120 \
      -b 0.0.0.0 -p 6060 \
      tabtin.asgi:application
    ;;
  worker)
    echo "[entrypoint] starting celery worker"
    worker_args=(
      -A tabtin worker -l info
      -Q "${CELERY_QUEUES:-default}"
      -c "${CELERY_CONCURRENCY:-4}"
      --prefetch-multiplier="${CELERY_PREFETCH_MULTIPLIER:-4}"
    )
    if [ -n "${CELERY_MAX_MEMORY:-}" ]; then
      worker_args+=(--max-memory-per-child="${CELERY_MAX_MEMORY}")
    fi
    if [ -n "${CELERY_MAX_TASKS_PER_CHILD:-}" ]; then
      worker_args+=(--max-tasks-per-child="${CELERY_MAX_TASKS_PER_CHILD}")
    fi
    if [ -n "${CELERY_SOFT_TIME_LIMIT:-}" ]; then
      worker_args+=(--soft-time-limit="${CELERY_SOFT_TIME_LIMIT}")
    fi
    if [ -n "${CELERY_TIME_LIMIT:-}" ]; then
      worker_args+=(--time-limit="${CELERY_TIME_LIMIT}")
    fi
    exec celery "${worker_args[@]}"
    ;;
  beat)
    echo "[entrypoint] starting celery beat"
    # 刻意不传 --pidfile：容器内 beat 是唯一进程（PID 恒为 1），非正常退出会残留
    # pidfile，而 restart 不清理可写层 → 下次启动读到 pid=1 判定「已有实例在跑」
    # 立即退出，再留下 pidfile，形成自锁死循环（2026-11-02 线上停摆 8 周）。
    # 单实例由编排器保证（compose.web.yaml: beat.deploy.replicas=1）。
    # 回归测试：tests/infra/test_beat_entrypoint.py
    exec celery -A tabtin beat -l info \
      --scheduler django_celery_beat.schedulers:DatabaseScheduler
    ;;
  *)
    # 透传任意命令（调试用：bash / manage.py shell 等）
    exec "$@"
    ;;
esac
