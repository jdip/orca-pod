#!/usr/bin/env python3
"""Apply Orca app settings while Orca is quit (macOS); see docs/install.md.

The installer launches this helper as a one-shot launchd job in the user's GUI domain, outside Orca's
process tree, so quitting Orca does not end it; the job removes itself and its plist when the helper
exits. The installer waits on the --result file, and a later installer run reports it when the
installer did not survive the restart. The helper quits Orca.app gracefully, saves the previous
`settings` document (payload, content_hash, revision, updated_at) to a new private --backup file,
patches that document, relaunches Orca, waits for the runtime, verifies the patch survived and writes
a JSON result. When every patched value survived in the store but the runtime was not ready in time (Orca may
be waiting on a startup dialog only a human can answer), it keeps the patch, leaves Orca running and finishes ok
with `waiting_on_startup`; the installer's next preflight rechecks the values. On any other failure after the
write it restores the saved document before Orca starts, quitting Orca again first when the failure is found
after the relaunch, and reports whether the restore was verified. Orca is never force-killed.

Two read-only gates run at preflight while Orca runs and again after the quit, before any write; a mismatch is
refused with nothing changed. The store format gate (gate()) recognizes the profile store Orca 1.4.285 uses, all
database reads in one read transaction: user_version 3 and a clean quick_check; profile_state_meta and
profile_state_documents with exactly their columns (name, declared type, NOT NULL, primary key); exactly one
'profile_id' meta row, equal to the name of the database's profile directory; the store revision as the
decimal-text value of the 'revision' meta row; a settings row with domain_version 1, a content_hash that is the
SHA-256 of its payload, a strict JSON object payload (no NaN or Infinity, which Orca's JSON.parse rejects) and a
revision no greater than the store revision; no settings
rows in the document parts tables; a `.authority` file reading exactly `sqlite` and a newline; and no
orca-data.json beside the database. The settings schema gate is the settings schema, not the app version: an
unsupported settings domain_version, or a target key that is missing or has an unexpected type or value, is
refused; the app version is only recorded.

The write follows Orca's own writer (write_settings()): one BEGIN IMMEDIATE transaction sets the settings row's
compact JSON payload (only the patched keys changed, key order kept), revision (the store revision + 1),
updated_at (integer milliseconds) and content_hash (lowercase hex SHA-256 of the payload's UTF-8), and sets the
'revision' meta row to the same revision. Each update is guarded by the values the gate read (the settings row's
revision and content_hash, the store revision text) and must change exactly one row, or the transaction rolls back. The helper then reads back both revisions, the payload and the hash, and
runs integrity_check. A restore uses the same protocol at a new revision, and only while the settings row still
has the revision and content_hash of the helper's own write; otherwise it keeps the newer document and reports
the restore as not done, naming the retained backup. The database path is a parameter of these functions so they
can run on a scratch copy.

Terminal agent sessions run under Orca's terminal host, so they survive the restart; an Orca native chat session
runs inside the app and is interrupted, while this job completes the patch.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

APP = '/Applications/Orca.app'
BUNDLE_ID = 'com.stablyai.orca'
ORCA_CLI = APP + '/Contents/Resources/bin/orca'
DB = Path('~/Library/Application Support/orca/profiles/local-default/profile-state.db').expanduser()
SUPPORTED_DOMAIN_VERSIONS = {1}  # Settings document versions verified in jdip/orca-pod#6 and #38.
# The settings keys the helper may set, with the type and, where Orca defines a closed set, the values Orca accepts
# (verified against Orca 1.4.240 and 1.4.241). The current and new values must both fit.
SETTINGS_SHAPE = {'branchPrefix': (str, {'git-username', 'custom', 'none'}),
                  'branchPrefixCustom': (str, None),
                  'agentPermissionDefault': (str, {'own', 'ask', 'accept-edits', 'auto', 'full-access'})}
MANUAL = 'set them by hand in Orca Settings instead'
FIELDS = ('domain_version', 'revision', 'payload', 'content_hash', 'updated_at')
# The profile store format Orca 1.4.285 reads and writes (jdip/orca-pod#219); any other format is refused.
STORE_USER_VERSION = 3
STORE_AUTHORITY = b'sqlite\n'
STORE_TABLES = {  # PRAGMA table_info (name, declared type, NOT NULL, primary key), in column order.
    'profile_state_meta': (('key', 'TEXT', 1, 1), ('value', 'TEXT', 1, 0)),
    'profile_state_documents': (('domain', 'TEXT', 1, 1), ('payload', 'TEXT', 1, 0),
                                ('domain_version', 'INTEGER', 1, 0), ('revision', 'INTEGER', 1, 0),
                                ('updated_at', 'INTEGER', 1, 0), ('content_hash', 'TEXT', 1, 0))}


def app_version():
    out = subprocess.run(['defaults', 'read', APP + '/Contents/Info.plist', 'CFBundleShortVersionString'],
                         capture_output=True, text=True)
    return out.stdout.strip()


def orca_running():
    """Whether the Orca app itself is running, by its bundle registration with LaunchServices.

    Orca's background daemon and per-session supervisors outlive the app and carry its executable path in their
    arguments, so a process-path match never sees Orca quit; they are not registered as the app. Reading `running`
    neither launches Orca nor sends it an Apple event. A check that cannot answer counts as running, so the helper
    never writes the store while Orca might be up.
    """
    out = subprocess.run(['osascript', '-e', f'application id "{BUNDLE_ID}" is running'],
                         capture_output=True, text=True)
    return out.returncode != 0 or out.stdout.strip() != 'false'


def connect(db, readonly):
    """A connection to db in autocommit mode, so transactions are explicit; read-only opens with SQLite mode=ro."""
    return sqlite3.connect(f'{Path(db).absolute().as_uri()}?mode={"ro" if readonly else "rw"}', uri=True,
                           isolation_level=None)


def read_settings(conn):
    """The settings document row as {field: value}."""
    row = conn.execute(f"select {', '.join(FIELDS)} from profile_state_documents where domain='settings'").fetchone()
    if row is None:
        raise RuntimeError('the profile store has no settings document')
    return dict(zip(FIELDS, row))


def store_revision(conn):
    """The store revision: the decimal-text value of the 'revision' profile_state_meta row, as (text, int)."""
    rows = conn.execute("select value from profile_state_meta where key='revision'").fetchall()
    if len(rows) != 1 or type(rows[0][0]) is not str or not re.fullmatch('[0-9]+', rows[0][0]):
        raise RuntimeError(f'the store revision is not one decimal-text row: {rows!r}')
    return rows[0][0], int(rows[0][0])


def strict_json(text):
    """Parse text as JSON the way Orca's JSON.parse does, refusing the NaN, Infinity and -Infinity Python accepts."""
    def refuse(name):
        raise ValueError(f'non-standard JSON constant {name}')
    return json.loads(text, parse_constant=refuse)


def digest(payload):
    """Orca's content_hash: lowercase hex SHA-256 of the payload's UTF-8 bytes."""
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def gate(db=DB):
    """The store format gate: return (settings document, store revision text) when db is in the store format Orca
    1.4.285 uses, or raise RuntimeError naming the first mismatch. The expected profile_id is the name of db's
    directory (local-default for the live store). All database reads share one read transaction on a read-only
    connection, so a concurrent Orca write cannot produce a false mismatch; nothing is written."""
    db = Path(db)
    authority = Path(f'{db}.authority')
    if not authority.is_file() or authority.read_bytes() != STORE_AUTHORITY:
        raise RuntimeError(f'{authority.name} does not read exactly {STORE_AUTHORITY!r}')
    if os.path.lexists(db.parent / 'orca-data.json'):
        raise RuntimeError(f'an orca-data.json sits beside {db.name}')
    conn = connect(db, readonly=True)
    try:
        conn.execute('begin')
        version = conn.execute('pragma user_version').fetchone()[0]
        if version != STORE_USER_VERSION:
            raise RuntimeError(f'SQLite user_version is {version}, not {STORE_USER_VERSION}')
        check = [row[0] for row in conn.execute('pragma quick_check')]
        if check != ['ok']:
            raise RuntimeError(f'quick_check reports {check[:3]}')
        for table, columns in STORE_TABLES.items():
            found = tuple((name, kind, notnull, pk)
                          for _, name, kind, notnull, _, pk in conn.execute(f'pragma table_info({table})'))
            if found != columns:
                raise RuntimeError(f'{table} has columns {found}, not {columns}')
        profile = conn.execute("select value from profile_state_meta where key='profile_id'").fetchall()
        if profile != [(db.parent.name,)]:
            raise RuntimeError(f'the profile_id rows are {profile!r}, not exactly one {db.parent.name!r}')
        text, revision = store_revision(conn)
        doc = read_settings(conn)
        for table in ('profile_state_document_parts', 'profile_state_document_parts_meta'):
            if conn.execute(f"select count(*) from {table} where domain='settings'").fetchone()[0]:
                raise RuntimeError(f'settings has rows in {table}')
        conn.execute('commit')
    finally:
        conn.close()
    if type(doc['domain_version']) is not int or doc['domain_version'] != 1:
        raise RuntimeError(f'the settings domain_version is {doc["domain_version"]!r}, not 1')
    if type(doc['payload']) is not str or type(doc['content_hash']) is not str or digest(doc['payload']) != doc[
            'content_hash']:
        raise RuntimeError('the settings content_hash does not match its payload')
    try:
        if not isinstance(strict_json(doc['payload']), dict):
            raise ValueError
    except ValueError:
        raise RuntimeError('the settings payload is not a strict JSON object') from None
    if type(doc['revision']) is not int or not 0 <= doc['revision'] <= revision:
        raise RuntimeError(f'the settings revision {doc["revision"]!r} is not within the store revision {revision}')
    return doc, text


def patched(payload, patch):
    """The compact JSON payload with only the patched top-level keys changed and key order kept. Refuse a payload
    that compact re-serialization would change, since that would rewrite keys the patch does not own, and never
    write NaN or Infinity."""
    def dumps(value):
        return json.dumps(value, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    try:
        cur = strict_json(payload)
        if dumps(cur) != payload:
            raise ValueError
        cur.update(patch)
        return dumps(cur)
    except ValueError:
        raise RuntimeError('the settings payload is not strict compact JSON that re-serializes unchanged') from None


def write_settings(doc, store_text, payload, db=DB):
    """Write payload as the settings document the way Orca's own writer does, in one BEGIN IMMEDIATE transaction: the
    settings row and the 'revision' meta row both take the store revision + 1, each update guarded by the values read
    in the gate (doc's revision and content_hash, store_text) and required to change exactly one row, or the
    transaction rolls back with nothing written. Return the committed {revision, payload, content_hash, updated_at}."""
    written = {'revision': int(store_text) + 1, 'payload': payload, 'content_hash': digest(payload),
               'updated_at': time.time_ns() // 1_000_000}
    conn = connect(db, readonly=False)
    try:
        conn.execute('begin immediate')
        try:
            documents = conn.execute(
                'update profile_state_documents set payload=?, revision=?, updated_at=?, content_hash=? '
                "where domain='settings' and revision=? and content_hash=?",
                (payload, written['revision'], written['updated_at'], written['content_hash'],
                 doc['revision'], doc['content_hash'])).rowcount
            meta = conn.execute("update profile_state_meta set value=? where key='revision' and value=?",
                                (str(written['revision']), store_text)).rowcount
            if (documents, meta) != (1, 1):
                raise RuntimeError(f'the store changed since the gate read it ({documents} settings and {meta} '
                                   'revision rows matched); nothing was written')
            conn.execute('commit')
        except BaseException:
            conn.execute('rollback')
            raise
    finally:
        conn.close()
    return written


def readback(written, db=DB):
    """After a committed write, why the store does not read back as written: both revisions, the payload, the hash
    and integrity_check. None when it does."""
    conn = connect(db, readonly=True)
    try:
        conn.execute('begin')
        doc = read_settings(conn)
        text, _ = store_revision(conn)
        check = [row[0] for row in conn.execute('pragma integrity_check')]
        conn.execute('commit')
    finally:
        conn.close()
    want = str(written['revision'])
    if (str(doc['revision']), text) != (want, want):
        return f'the settings and store revisions read back as {doc["revision"]} and {text}, not {want}'
    if (doc['payload'], doc['content_hash']) != (written['payload'], written['content_hash']):
        return 'the settings payload or content_hash did not read back as written'
    if check != ['ok']:
        return f'integrity_check reports {check[:3]}'
    return None


def restore(saved, written, db=DB):
    """Write the saved settings payload back with the same protocol, at a new revision, while Orca is quit; return
    None when it reads back intact, otherwise why it was not restored. Only a settings document the helper still owns
    is restored: one whose row keeps the revision and content_hash of the helper's own committed write, which the
    write's guard rechecks inside its transaction. A newer document, written by Orca or a person since, is kept. Other domains advancing the store revision do not block
    a restore."""
    try:
        doc, store_text = gate(db)
        if (doc['revision'], doc['content_hash']) != (written['revision'], written['content_hash']):
            return 'the settings document changed after the helper wrote it, so the newer document was kept'
        return readback(write_settings(doc, store_text, saved['payload'], db), db)
    except (sqlite3.Error, RuntimeError) as e:
        return f'the restore failed: {e}'


def schema_error(domain_version, current, patch):
    """Why the settings document does not have the verified shape for patch, or None when it does."""
    if domain_version not in SUPPORTED_DOMAIN_VERSIONS:
        return f'unsupported settings domain_version {domain_version}'
    unknown = [k for k in patch if k not in SETTINGS_SHAPE or k not in current]
    if unknown:
        return f'refusing unknown settings keys {unknown}'
    for key, value in patch.items():
        kind, allowed = SETTINGS_SHAPE[key]
        for label, v in (('current', current[key]), ('new', value)):
            if type(v) is not kind or (allowed is not None and v not in allowed):
                return f'unexpected {label} value {json.dumps(v)} for settings key {key!r}'
    return None


def preflight(patch, db=DB):
    """Read-only gate: return {ok, error?, app_version, domain_version, revision, store_revision, before, changes}."""
    info = {'ok': False, 'app_version': app_version() if Path(APP).exists() else None}
    if info['app_version'] is None:
        return {**info, 'error': f'{APP} is not installed'}
    if not Path(db).exists():
        return {**info, 'error': f'no Orca profile store at {db}; launch Orca once first'}
    try:
        doc, store_text = gate(db)
    except (sqlite3.Error, RuntimeError) as e:
        return {**info, 'error': f'unrecognized Orca profile store format: {e} (Orca {info["app_version"]}); {MANUAL}'}
    cur = json.loads(doc['payload'])
    dv = doc['domain_version']
    info.update(domain_version=dv, revision=doc['revision'], store_revision=int(store_text),
                before={k: cur.get(k) for k in patch})
    error = schema_error(dv, cur, patch)
    if not error:
        try:
            patched(doc['payload'], patch)
        except RuntimeError as e:
            error = str(e)
    if error:
        return {**info, 'error': f'{error} (Orca {info["app_version"]}); {MANUAL}'}
    info['changes'] = {k: v for k, v in patch.items() if cur.get(k) != v}
    return {**info, 'ok': True}


def wait(pred, timeout, step=1.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def runtime_ready():
    out = subprocess.run([ORCA_CLI, 'status', '--json'], capture_output=True, text=True)
    try:
        return json.loads(out.stdout)['result']['runtime']['state'] == 'ready'
    except (ValueError, KeyError, TypeError):
        return False


def quit_orca():
    """Quit gracefully and wait; never force-kill."""
    subprocess.run(['osascript', '-e', 'tell application "Orca" to quit'], capture_output=True)
    if not wait(lambda: not orca_running(), 90):
        return False
    time.sleep(2)  # Let the store settle after Orca's final flush.
    return True


def write_private(path, text):
    """Create path exclusively as an owner-only file; never follow or replace an existing name."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with open(fd, 'w', encoding='utf-8') as handle:
        handle.write(text)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--patch', required=True, help='JSON object of top-level settings keys to set')
    ap.add_argument('--result', required=True, type=Path, help='JSON result file the caller waits on')
    ap.add_argument('--backup', required=True, type=Path,
                    help='new file, created owner-only, that receives the previous settings document')
    ap.add_argument('--dry-run', action='store_true', help='run the read-only preflight only')
    a = ap.parse_args()
    patch = json.loads(a.patch)
    res = {'started': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'patch': patch, 'written': False, 'steps': []}

    def save():
        fd, temp = tempfile.mkstemp(dir=a.result.parent, prefix=f'.{a.result.name}.', suffix='.tmp')
        with open(fd, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(res, indent=2) + '\n')
        os.replace(temp, a.result)

    def step(name, **kw):
        res['steps'].append({'t': round(time.monotonic(), 1), 'step': name, **kw})
        save()

    def finish(ok, **kw):
        res.update(ok=ok, finished=time.strftime('%Y-%m-%dT%H:%M:%S%z'), **kw)
        save()
        sys.exit(0 if ok else 1)

    pre = preflight(patch)
    res['before'] = pre.get('before')
    if not pre['ok']:
        finish(False, error=pre['error'])
    step('preflight', app_version=pre['app_version'], domain_version=pre['domain_version'],
         revision=pre['revision'], store_revision=pre['store_revision'])
    if not pre['changes']:
        finish(True, unchanged=True)
    if a.dry_run:
        finish(True, dry_run=True)

    # 1. Quit gracefully; never force-kill.
    if not quit_orca():
        finish(False, error='Orca did not quit within 90s; nothing was changed')
    step('quit')

    def undo(saved, written):
        """Restore the saved document while Orca is quit; record whether it was restored, and when it was not, why
        and where the previous document is kept."""
        problem = restore(saved, written)
        step('restored', verified=problem is None, **({'problem': problem} if problem else {}))
        if problem:
            res['not_restored'] = f'{problem}; the previous settings document is kept in {a.backup}'
        return problem is None

    saved = written = None
    try:
        # 2. Recheck the store format, save only the settings document privately, then write it with Orca's
        # store protocol.
        saved, store_text = gate()
        error = schema_error(saved['domain_version'], json.loads(saved['payload']), patch)
        if error:
            raise RuntimeError(f'the settings document no longer fits the verified shape: {error}')
        payload = patched(saved['payload'], patch)
        write_private(a.backup, json.dumps(saved) + '\n')
        step('backup', path=str(a.backup))
        written = write_settings(saved, store_text, payload)
        res['written'] = True
        problem = readback(written)
        step('write', new_revision=written['revision'], store_revision_before=int(store_text),
             content_hash=written['content_hash'], verified=problem is None)
        if problem:
            raise RuntimeError(problem)
    except Exception as e:  # Restore before Orca starts.
        verified = undo(saved, written) if res['written'] else None
        subprocess.run(['open', APP])
        finish(False, error=f'write failed: {e}', restore_verified=verified)

    # 3. Relaunch and wait for the runtime.
    subprocess.run(['open', APP])
    ready = wait(runtime_ready, 180, 2)
    step('relaunch', runtime_ready=ready)
    time.sleep(5)

    # 4. Verify the patch survived Orca's startup.
    conn = connect(DB, readonly=True)
    try:
        doc = read_settings(conn)
    finally:
        conn.close()
    after = json.loads(doc['payload'])
    res['after'] = {k: after.get(k) for k in patch}
    survived = all(after.get(k) == v for k, v in patch.items())
    if ready and survived:
        finish(True, runtime_ready=ready, survived=survived, revision_after=doc['revision'])
    if survived:  # The store kept the patch, so a startup Orca has not finished is no reason to undo it.
        finish(True, runtime_ready=ready, survived=survived, revision_after=doc['revision'], waiting_on_startup=True)

    # 5. Roll back the patch that did not survive: quit Orca again, restore the saved document before it starts,
    # then relaunch.
    if orca_running() and not quit_orca():
        res['not_restored'] = f'Orca did not quit; the previous settings document is kept in {a.backup}'
        finish(False, error='the patch was not verified and Orca did not quit for the restore',
               runtime_ready=ready, survived=survived, restore_verified=False)
    verified = undo(saved, written)
    subprocess.run(['open', APP])
    finish(False, error='the patch was not verified after the relaunch; the previous settings were restored'
           if verified else 'the patch was not verified and the previous settings were not restored',
           runtime_ready=ready, survived=survived, restore_verified=verified)


if __name__ == '__main__':
    main()
