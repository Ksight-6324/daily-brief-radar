"""Routine upkeep: backup rotation, log trimming and a health check for an external monitor."""

import os
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .delivery import brief_paused
from .store import BEIJING, EDITIONS, edition_for, stamp

BACKUP_NAME = re.compile(r"^brief-(\d{8}-\d{6})\.db(?:\.key)?$")
TEMP_BACKUP_NAME = re.compile(r"^\.backup-[0-9a-f]{32}\.(?:tmp|key)$")


def verify_backup(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Backup integrity check failed")
        conn.execute("SELECT id FROM subscribers LIMIT 1").fetchall()


def backup_store(store, directory, keep_days, now):
    """Publish a verified online backup, then rotate older copies."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = directory / f"brief-{now:%Y%m%d-%H%M%S}.db"
    temporary = directory / f".backup-{uuid4().hex}.tmp"
    temporary_key = temporary.with_suffix(".key")
    try:
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        with store.connect() as source, closing(sqlite3.connect(temporary)) as copy:
            source.backup(copy)
        verify_backup(temporary)
        key = store.path.with_suffix(store.path.suffix + ".key")
        if key.exists():
            descriptor = os.open(temporary_key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            shutil.copyfile(key, temporary_key)
            os.replace(temporary_key, destination.with_suffix(".db.key"))
        # The final database name is visible to health checks only after verification succeeds.
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
        temporary_key.unlink(missing_ok=True)
    return {"backup": str(destination), "removed": prune_backups(directory, keep_days, now)}


def prune_backups(directory, keep_days, now):
    """Delete backup files older than keep_days. Names carry their own UTC timestamp, so copies and
    restores that change file times cannot keep old data alive. Returns the deleted file names."""
    removed = []
    if keep_days <= 0:
        return removed
    cutoff = now - timedelta(days=keep_days)
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        match = BACKUP_NAME.match(path.name)
        if match:
            made = datetime.strptime(match.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
        elif TEMP_BACKUP_NAME.match(path.name):
            # A killed process cannot clean its temporary files. Keep recent backups in progress.
            made = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        else:
            continue
        if made < cutoff:
            path.unlink()
            removed.append(path.name)
    return removed


def prune_logs(store, days, now):
    """Drop stored mail bodies once they have no further use. Rows stay, because their business key is
    what prevents an issue from being queued twice. Failed and needs_review rows are kept for a person."""
    cutoff = stamp(now - timedelta(days=days))
    with store.transaction() as conn:
        blanked = conn.execute("""UPDATE delivery_log SET payload='{}' WHERE status IN ('success','skipped')
                                  AND created_at<? AND payload!='{}'""", (cutoff,)).rowcount
        limits = conn.execute("DELETE FROM request_limits WHERE window_start<?", (stamp(now - timedelta(days=1)),)).rowcount
    with store.connect() as conn:
        # Fold the write-ahead log back into the main file so it does not grow without bound.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return {"payloads_cleared": blanked, "rate_limit_rows_deleted": limits}


def health(store, now, lag=timedelta(minutes=15), backup_dir=None):
    """Return [(level, message)]. Any 'error' means someone should look now."""
    problems = []
    if backup_dir is not None:
        newest = None
        newest_path = None
        for path in (backup_dir.iterdir() if backup_dir.is_dir() else ()):
            match = BACKUP_NAME.match(path.name)
            if match and path.name.endswith(".db") and path.is_file():
                made = datetime.strptime(match.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
                if newest is None or made > newest:
                    newest, newest_path = made, path
        if newest is None:
            problems.append(("error", "备份目录里没有任何备份"))
        elif now - newest > timedelta(hours=36):
            problems.append(("error", f"最近一次备份已超过 36 小时（{newest:%Y-%m-%d %H:%M} UTC），备份任务可能没有运行"))
        else:
            try:
                verify_backup(newest_path)
                if not os.environ.get("BRIEF_TOKEN_SECRET"):
                    saved_key = newest_path.with_suffix(".db.key")
                    if saved_key.read_text(encoding="ascii").encode() != store.secret:
                        raise ValueError("Backup token key does not match")
            except (OSError, sqlite3.Error, ValueError):
                problems.append(("error", "最新备份或令牌密钥无法通过完整性检查，请立即重新备份并验证恢复"))
    late = stamp(now - lag)
    with store.connect() as conn:
        waiting = conn.execute("""SELECT count(*) FROM delivery_log WHERE status IN ('pending','failed')
                                  AND attempts<6 AND next_attempt_at<?""", (late,)).fetchone()[0]
        if waiting:
            problems.append(("error", f"{waiting} 封邮件超过 15 分钟仍未发出，worker 可能没有运行"))
        stuck = conn.execute("SELECT count(*) FROM delivery_log WHERE status='sending' AND lease_until<?", (late,)).fetchone()[0]
        if stuck:
            problems.append(("error", f"{stuck} 封邮件卡在发送中，worker 可能在发送途中退出"))
        review = conn.execute("SELECT count(*) FROM delivery_log WHERE status='needs_review'").fetchone()[0]
        if review:
            problems.append(("error", f"{review} 封邮件需要人工核对服务商记录"))
        dead = conn.execute("SELECT count(*) FROM delivery_log WHERE status='failed' AND attempts>=6").fetchone()[0]
        if dead:
            problems.append(("error", f"{dead} 封邮件重试 6 次后仍失败"))
        unmatched = conn.execute("SELECT count(*) FROM orders WHERE status='unmatched'").fetchone()[0]
        if unmatched:
            problems.append(("error", f"{unmatched} 笔已验签的付款没有匹配订单，需要人工处理"))
        local = now.astimezone(BEIJING)
        edition = edition_for(now)
        hour, label = EDITIONS[edition]
        release = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        # A paused brief makes no snapshots on purpose; the mail and backup checks above still apply.
        if not brief_paused(store) and local >= release + timedelta(minutes=30):
            exists = conn.execute("SELECT 1 FROM daily_issue WHERE issue_date=? AND edition=?",
                                  (local.date().isoformat(), edition)).fetchone()
            if not exists:
                problems.append(("error", f"今天的{label}在 {hour:02d}:30 后仍没有快照，scheduler 可能没有运行或生成失败"))
    return problems
