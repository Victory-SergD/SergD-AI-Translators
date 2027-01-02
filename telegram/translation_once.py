"""One local claim per inbound message, separate from evidence of Telegram's reply."""
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

# Only this service's own private directory, provisioned once at a reconciled cutover.
ROOT = Path(__file__).resolve().parent / '.translation-receipts'
FILE = 'receipts.json'
HEAD = 'current.sha256'
# Only these completed routes identify a translation or summary. A generic
# receipt from an older writer remains valid for deduplication but unclassified.
ROUTES = ('text', 'emoji', 'voice', 'summary', 'both')
LIMIT = 32768
MAX_AGE = 2 * 86400
BOUND = 4 * 1024 * 1024


def _need(ok):
    if not ok:
        raise ValueError('input or ledger not verified')


def _tag(chat, mid, link):
    return hashlib.sha256(json.dumps([chat, mid, link], separators=(',', ':')).encode()).hexdigest()


def identity(message, business):
    # Telegram business chats can share a chat id with a regular bot chat.
    chat, mid = message.chat.id, message.message_id
    link = getattr(message, 'business_connection_id', None)
    _need(type(chat) is int and chat != 0 and type(mid) is int and mid > 0)
    _need(type(business) is bool and (isinstance(link, str) and bool(link.strip()) if business else link is None))
    _need(message.date.utcoffset() is not None)
    return _tag(chat, mid, link), int(message.date.timestamp())


def _encode(data):
    raw = json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest().encode() + b'\n' + raw


def _read(file):
    def image(attrs):
        _need(stat.S_ISREG(attrs.st_mode) and attrs.st_uid == os.geteuid() and attrs.st_nlink == 1
              and stat.S_IMODE(attrs.st_mode) == 0o600 and 0 < attrs.st_size <= BOUND)
        return attrs.st_dev, attrs.st_ino, attrs.st_size, attrs.st_mtime_ns, attrs.st_ctime_ns
    expected = image(file.lstat())
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        _need(image(os.fstat(f.fileno())) == expected)
        buf = f.read(expected[2] + 1)
        _need(len(buf) == expected[2] and image(os.fstat(f.fileno())) == expected == image(file.lstat()))
    return buf


def _load(file, now):
    buf = _read(file)
    _need(_read(file.parent / HEAD) == hashlib.sha256(buf).hexdigest().encode())
    data = json.loads(buf.partition(b'\n')[2])
    _need(_encode(data) == buf and set(data) == {'start', 'last', 'seen', 'version'})
    start, last, seen = data['start'], data['last'], data['seen']
    _need(type(data['version']) is int and data['version'] in (1, 2, 3) and type(start) is int
          and type(last) is int and 0 < start <= last <= now and isinstance(seen, dict) and len(seen) <= LIMIT)
    for key, row in seen.items():
        _need(re.fullmatch('[a-f0-9]{64}', key) and type(row) is list and len(row) in (2, 4)
              and type(row[0]) is int and start <= row[0] <= last)
        if len(row) == 2:
            _need(type(row[1]) is bool or (data['version'] >= 2 and row[1] is None))
        else:
            _need(data['version'] == 3 and row[1] is True and row[2] in ROUTES
                  and type(row[3]) is int and row[0] <= row[3] <= last)
    return data


def _atomic(file, body, lock):
    _need(len(body) <= BOUND)
    fd, path = tempfile.mkstemp(prefix='.new-', dir=file.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(fd, 0o600)
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path, file)
        os.fsync(lock)
    finally:
        Path(path).unlink(missing_ok=True)


def _write(file, data, lock):
    # Never restore either file with a code rollback. A torn pair stops admission.
    body = _encode(data)
    _atomic(file, body, lock)
    checkpoint = hashlib.sha256(body).hexdigest().encode()
    _atomic(file.parent / HEAD, checkpoint, lock)
    return body, checkpoint


def _change(root, token, confirm, route=None):
    _need(route is None or (confirm is True and route in ROUTES))
    key, sent = token
    _need(re.fullmatch('[a-f0-9]{64}', key) and type(sent) is int and (type(confirm) is bool or confirm is None))
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        attrs = os.fstat(lock)
        _need(attrs.st_uid == os.geteuid() and stat.S_IMODE(attrs.st_mode) == 0o700)
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('receipt lock')
                time.sleep(0.01)
        now = int(time.time())
        file = root / FILE
        data = _load(file, now)
        floor = max(data['start'], now - MAX_AGE)
        # A new claim must be recent. A slow completed operation may confirm only
        # its own previously persisted claim, even if the admission window closed.
        _need(data['start'] <= sent <= now)
        if confirm is False:
            _need(floor <= sent)
        rows = data['seen']
        if confirm is not False:
            _need(rows.get(key) == [sent, False])
            # v2 adds exactly one terminal state. JSON null means no translation
            # requested for a different language. It never counts as a receipt.
            if confirm is None:
                data['version'] = max(2, data['version'])
        elif key in rows:
            _need(rows[key][0] == sent)
            if rows[key][1] is None:
                return 'no_target'
            return 'verified' if rows[key][1] else 'unconfirmed'
        if route is None:
            rows[key] = [sent, confirm]
        else:
            data['version'] = 3
            rows[key] = [sent, True, route, now]
        # Expiration may trim old successes only. Keep the just-confirmed record
        # through this write, so its receipt can be read back independently.
        data['seen'] = {k: v for k, v in rows.items()
                        if k == key or v[1] is False or (v[3] if len(v) == 4 else v[0]) >= floor}
        data['last'] = now
        _need(len(data['seen']) <= LIMIT)
        expected, checkpoint = _write(file, data, lock)
        _need(_read(file) == expected and _read(file.parent / HEAD) == checkpoint)
        return 'stored'
    finally:
        os.close(lock)


def _init_if_missing(root):
    if root.exists():
        return
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    now = int(time.time())
    data = {'version': 3, 'start': now, 'last': now, 'seen': {}}
    body = _encode(data)
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        file = root / FILE
        if not file.exists() and not (root / HEAD).exists():
            _atomic(file, body, lock)
            _atomic(root / HEAD, hashlib.sha256(body).hexdigest().encode(), lock)
    finally:
        os.close(lock)


async def begin(message, business, logger):
    try:
        await asyncio.to_thread(_init_if_missing, ROOT)
        token = identity(message, business)
        status = await asyncio.to_thread(_change, ROOT, token, False)
        if status == 'stored':
            return token
        if status == 'verified':
            logger.info('[translate-once] duplicate with earlier reply receipt, skipped')
        elif status == 'no_target':
            logger.info('[translate-once] duplicate with no other target, skipped')
        else:
            logger.error('[translate-once] earlier attempt unconfirmed, review required, no resend')
    except Exception:
        logger.error('[translate-once] input or ledger unverified, no attempt')
    return None


async def verified(token, logger, *, route=None):
    try:
        await asyncio.to_thread(_change, ROOT, token, True, route)
    except Exception:
        logger.error('[translate-once] reply receipt not recorded, review required, no resend')
        return False
    if route is None:
        logger.info('[translate-once] reply receipt recorded')
    else:
        logger.info(f'[translate-once] reply receipt recorded route={route}')
    return True


VALID_LANGS = ('ru', 'id', 'th', 'en')
MEDIA_SKIP_REASONS = ('short_summarize', 'no_audio', 'no_speech', 'ignore_short', 'file_too_big', 'peer_revoked')
PEER_SKIP_REASONS = ('peer_revoked',)


async def no_target(token, detected, requested, report, logger):
    # A missing detection, an unsupported target, or an earlier error stays open.
    # Double-echo responses without API failures close as a no-op skip instead of pending/ERROR.
    rep = report if isinstance(report, dict) else {}
    echo_only = rep.get('all_echo') is True and bool(set(requested or ()) & set(VALID_LANGS))
    if not (isinstance(detected, str) and detected in VALID_LANGS
            and requested and (set(requested) == {detected} or echo_only)
            and not rep.get('reported')):
        if not rep.get('reported'):
            logger.error('[text-translate] no usable target, review required')
        return False
    try:
        await asyncio.to_thread(_change, ROOT, token, None)
    except Exception:
        logger.error('[translate-once] skip not recorded, review required, no resend')
        return False
    logger.info('[translate-once] no other supported target requested')
    return True


async def skip_media(token, logger, reason=''):
    if not (isinstance(reason, str) and reason in MEDIA_SKIP_REASONS):
        logger.error('[translate-once] invalid media skip reason, review required')
        return False
    try:
        await asyncio.to_thread(_change, ROOT, token, None)
    except Exception:
        logger.error('[translate-once] skip not recorded, review required, no resend')
        return False
    logger.info(f'[translate-once] media skipped without reply reason={reason}')
    return True


async def skip_peer(token, logger, reason='peer_revoked'):
    if not (isinstance(reason, str) and reason in PEER_SKIP_REASONS):
        logger.error('[translate-once] invalid peer skip reason, review required')
        return False
    try:
        await asyncio.to_thread(_change, ROOT, token, None)
    except Exception:
        logger.error('[translate-once] skip not recorded, review required, no resend')
        return False
    logger.info(f'[translate-once] peer unavailable, skipped without reply reason={reason}')
    return True
