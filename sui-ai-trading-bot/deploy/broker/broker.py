#!/usr/bin/python3
"""Root-owned, no-argument release admission. Never starts a container.

The SSH caller controls only a SHA/operation request and an untrusted archive.
All paths, Docker policy and approval records are administrator-owned.
The administrator-owned policy selects the approval source: a pre-committed
approval file ("file", the default), or the digests of the CI run the
administrator approved in the hosting UI ("ci"). See approval-ci.md.
"""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import selectors
import stat
import subprocess
import sys
import time
import tarfile
import uuid

SHA = re.compile(r"[a-f0-9]{40}\Z")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}\Z")
HEX = re.compile(r"[a-f0-9]{64}\Z")
MAX_ARCHIVE = 2 * 1024**3
POLICY = Path('/etc/suiba-deploy')
STATE = Path('/var/lib/suiba-deploy')
INCOMING = Path('/var/lib/suiba-incoming')
BACKUPS = Path('/opt/suiba/backups')
DATA = 'suiba-vps-data'
REPORTS = 'suiba-vps-reports'
PROJECT = 'suiba-vps'
RUNTIME = '/opt/suiba/shared/runtime.env'
TOKEN = '/opt/suiba/shared/admin-token'
PAPER_STATE = Path('/var/lib/suiba-paper-check')
# Deploy-user-readable mirror of the last deploy outcome. The
# root-owned ledger/receipts stay the record; this file carries
# only whitelisted, non-secret fields (status, failure code,
# release sha) so the read-only SSH check can say WHY a deploy
# stopped without a root shell. Written best-effort: a failure
# here never changes an operation's result.
PUBLIC_RESULT = Path('/opt/suiba/last-deploy.json')
GIT_SHA = re.compile(r"[a-f0-9]{40}\Z")

# The state lock serializes broker invocations. A peer broker
# (a verify, or a controller-driven check) normally holds it for
# seconds at most, so acquisition retries within a bounded budget
# instead of failing the operation on the first contention —
# four deploys were lost to a momentary holder in 2026-11. The
# wait retries the same non-blocking flock, never a blocking one:
# a genuinely stuck holder still surfaces, as the same error,
# once the budget is spent.
STATE_LOCK_WAIT_SECONDS = 60.0
STATE_LOCK_RETRY_SECONDS = 0.25


CODE_SHAPE = re.compile(r"[A-Z][A-Z_]{2,47}\Z")


def public_failure_code(error):
    """The failure code for a rejected operation. The broker's
    rejection codes are its own SCREAMING_CASE constants; only
    a value of exactly that shape is ever mirrored — exception
    text, paths and process output (which might contain
    credentials) can never take this form, so nothing else can
    leak through the public record."""
    if isinstance(error, Rejected):
        return error.args[0] if len(error.args) == 1 and type(error.args[0]) is str and CODE_SHAPE.fullmatch(error.args[0]) else 'UNEXPECTED_REJECTION'
    if isinstance(error, subprocess.TimeoutExpired):
        return 'PROCESS_TIMEOUT'
    if isinstance(error, OSError):
        return 'OS_ERROR'
    return 'UNEXPECTED_EXCEPTION'


PRE_TRANSACTION_STAGES = ('directories', 'lock', 'paper-gate')


@contextlib.contextmanager
def os_stage(stage):
    """Tag an OSError escaping one of execute()'s pre-transaction
    steps with the step's fixed label, so the failure record can
    name WHERE it stopped. Observation only: the error itself,
    and every accept/reject decision, is unchanged."""
    try:
        yield
    except OSError as error:
        with contextlib.suppress(Exception):
            error._broker_os_stage = stage
        raise


def os_error_detail(error):
    """The whitelisted diagnostic for a tagged OSError: only the
    numeric errno and the fixed stage label. Never the exception
    text or attributes — those carry paths. Anything untagged or
    malformed yields None, and the record stays exactly as before."""
    if not isinstance(error, OSError):
        return None
    stage = getattr(error, '_broker_os_stage', None)
    if stage not in PRE_TRANSACTION_STAGES:
        return None
    errno_value = error.errno
    return {'errno': errno_value if type(errno_value) is int else None, 'stage': stage}


def acquire_state_lock(lockfd, budget=None):
    """flock(lockfd, LOCK_EX) with a bounded wait: retry the
    non-blocking flock until the budget (default
    STATE_LOCK_WAIT_SECONDS) is spent, then let the final
    BlockingIOError propagate unchanged — the caller's
    os_stage('lock') tags it exactly like an instant failure.
    Exclusivity is unchanged: the lock is still held for the
    whole transaction; only the acquisition tolerates the
    short contention of a peer broker finishing its own run."""
    if budget is None:
        budget = STATE_LOCK_WAIT_SECONDS
    deadline = time.monotonic() + budget
    while True:
        try:
            fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(STATE_LOCK_RETRY_SECONDS, remaining))


LOCK_HOLDER_FILE = 'lock-holder.json'
LOCK_HOLDER_ROLES = ('broker', 'controller')
LOCK_HOLDER_OPERATIONS = ('deploy', 'rollback', 'verify', 'run', 'prod-run', 'prod-cleanup', 'diagnose')


def process_identity(pid):
    """The (pid, start ticks, boot id) identity triple — the same
    shape the controller records for its own processes, so a
    recorded holder can be checked against the live process table:
    a recycled PID never matches on start ticks."""
    value = Path('/proc/'+str(pid)+'/stat').read_text().split(') ', 1)[1].split()
    return {'pid': pid, 'start': value[19],
            'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def write_lock_holder(state, role, operation, lockfd):
    """Best-effort holder metadata BESIDE the state lock — never in
    the lock file itself, whose inode is the exclusion, and never
    by renaming it. Written only while the caller holds the flock,
    so a reader that finds the named process alive with this
    identity is looking at the current holder. Observation only: a
    failure here changes no decision."""
    with contextlib.suppress(Exception):
        require(role in LOCK_HOLDER_ROLES and operation in LOCK_HOLDER_OPERATIONS, 'LOCK_HOLDER')
        s = os.fstat(lockfd)
        identity = process_identity(os.getpid())
        atomic(Path(state)/LOCK_HOLDER_FILE, {
            'version': 1, 'role': role, 'operation': operation,
            'pid': identity['pid'], 'start': identity['start'], 'boot': identity['boot'],
            'device': s.st_dev, 'inode': s.st_ino, 'at': int(time.time())})


def clear_lock_holder(state):
    """Remove our own holder metadata, if it is still ours, before
    the flock is released. A successor's record is never removed."""
    with contextlib.suppress(Exception):
        path = Path(state)/LOCK_HOLDER_FILE
        value = decode(read_trusted(path, maximum=4096))
        identity = process_identity(os.getpid())
        if (type(value) is dict and value.get('pid') == identity['pid'] and
                value.get('start') == identity['start'] and value.get('boot') == identity['boot']):
            path.unlink()
            with directory(Path(state)) as parent:
                os.fsync(parent)


def lock_holder(state):
    """The plausible current holder of the state lock, or None.
    Plausible means: strict shape, the metadata names THIS lock
    inode, and the named process is still alive with the recorded
    identity (same boot, same start ticks). Anything else — a
    leftover from a dead holder, a recycled PID, a corrupt file —
    is not evidence and yields None."""
    try:
        value = decode(read_trusted(Path(state)/LOCK_HOLDER_FILE, maximum=4096))
        require(type(value) is dict and set(value) ==
                {'version', 'role', 'operation', 'pid', 'start', 'boot', 'device', 'inode', 'at'}, 'LOCK_HOLDER')
        require(value['version'] == 1 and value['role'] in LOCK_HOLDER_ROLES and
                value['operation'] in LOCK_HOLDER_OPERATIONS, 'LOCK_HOLDER')
        require(type(value['pid']) is int and value['pid'] > 1 and
                type(value['start']) is str and value['start'].isdecimal() and
                type(value['boot']) is str and str(uuid.UUID(value['boot'])) == value['boot'], 'LOCK_HOLDER')
        require(type(value['device']) is int and type(value['inode']) is int and
                type(value['at']) is int and 0 < value['at'] <= int(time.time())+60, 'LOCK_HOLDER')
        with regular(Path(state)/'lock') as fd:
            s = os.fstat(fd)
        require((value['device'], value['inode']) == (s.st_dev, s.st_ino), 'LOCK_HOLDER')
        identity = process_identity(value['pid'])
        require(identity['start'] == value['start'] and identity['boot'] == value['boot'], 'LOCK_HOLDER')
        return {'role': value['role'], 'operation': value['operation'],
                'pid': value['pid'], 'at': value['at']}
    except Exception:
        return None


def valid_lock_holder(value):
    """Shape gate for the holder summary inside a failure detail:
    the fixed summary dict, or the literal 'unknown' when no
    plausible metadata existed. The controller's diagnosis applies
    the same gate to the records it surfaces."""
    if value == 'unknown':
        return True
    return (type(value) is dict and set(value) == {'role', 'operation', 'pid', 'at'} and
            value['role'] in LOCK_HOLDER_ROLES and value['operation'] in LOCK_HOLDER_OPERATIONS and
            type(value['pid']) is int and value['pid'] > 1 and
            type(value['at']) is int and value['at'] > 0)


def publish_public_result(status, code, sha):
    try:
        if status not in ('prepared_stopped', 'failed'):
            return
        value = {
            'version': 1,
            'status': status,
            'code': code if type(code) is str and CODE_SHAPE.fullmatch(code) else None,
            'sha': sha if type(sha) is str and GIT_SHA.fullmatch(sha) else None,
            'at': int(time.time()),
        }
        payload = (json.dumps(value) + '\n').encode()
        tmp = PUBLIC_RESULT.with_name(f'.last-deploy.{os.getpid()}.tmp')
        with open(tmp, 'wb') as handle:
            handle.write(payload)
        os.chmod(tmp, 0o644)
        os.replace(tmp, PUBLIC_RESULT)
    except BaseException:
        pass


class Rejected(Exception):
    pass


FAILURE_STAGES = (
    'consume-approval', 'maintenance', 'stop-containers', 'verify-stopped',
    'verify-databases', 'create-backup-volume', 'backup', 'persist-backup',
    'create-container', 'verify-created', 'complete',
)
FAILURE_CODES = (
    'DOCKER_TIMEOUT', 'DOCKER_OUTPUT_TOO_LARGE', 'DOCKER_OPERATION_FAILED',
    'HELPER_STALE',
    'UNCLEAN_CONTAINER_STOP', 'CONTAINER_IDENTITY', 'STOP_UNCONFIRMED',
    'BACKUP_EMPTY', 'CREATED_CONTAINER_MISSING', 'CREATED_CONTAINER_RUNNING',
    'INTERRUPTED', 'INPUT_TIMEOUT', 'DIRECTORY_OWNER_MODE', 'FILE_OWNER_MODE',
    'TRUSTED_FILE_TOO_LARGE', 'UNEXPECTED_REJECTION', 'OS_ERROR',
    'PROCESS_TIMEOUT', 'UNEXPECTED_EXCEPTION',
)
STDERR_TAIL_LIMIT = 4096
FAILURE_DETAIL_LIMIT = 256
FAILURE_DETAIL = re.compile(r'\b(VPS_[A-Z_]+|UNSAFE_[A-Z_]+|BACKUP_[A-Z_]+)(:[A-Za-z0-9._-]+)?')


def valid_failure_detail(detail):
    return (type(detail) is str and len(detail) <= FAILURE_DETAIL_LIMIT and
            FAILURE_DETAIL.fullmatch(detail) is not None)


def validate_failure_diagnostic(value):
    require(isinstance(value, dict) and set(value) - {'detail'} == {'version', 'stage', 'code', 'process'},
            'FAILURE_DIAGNOSTIC_SCHEMA')
    require('detail' not in value or valid_failure_detail(value['detail']), 'FAILURE_DETAIL')
    require(type(value['version']) is int and value['version'] == 1 and
            value['stage'] in FAILURE_STAGES and value['code'] in FAILURE_CODES,
            'FAILURE_DIAGNOSTIC_VALUE')
    process = value['process']
    if process is not None:
        require(isinstance(process, dict) and set(process) ==
                {'phase', 'exit_code', 'stdout_bytes', 'stderr_bytes'}, 'FAILURE_PROCESS_SCHEMA')
        require(process['phase'] in ('drain', 'wait'), 'FAILURE_PROCESS_PHASE')
        require(process['exit_code'] is None or type(process['exit_code']) is int and
                -255 <= process['exit_code'] <= 255, 'FAILURE_PROCESS_EXIT')
        for key, limit in (('stdout_bytes', 8*1024**3+65536), ('stderr_bytes', 1024**2+65536)):
            require(type(process[key]) is int and 0 <= process[key] <= limit,
                    'FAILURE_PROCESS_SIZE')
    return value


def failure_diagnostic(error, stage):
    # Never serialize str(error), argv, paths, stdout/stderr, or arbitrary attributes.
    code = 'UNEXPECTED_EXCEPTION'
    if isinstance(error, Rejected):
        code = error.args[0] if len(error.args) == 1 and type(error.args[0]) is str and error.args[0] in FAILURE_CODES else 'UNEXPECTED_REJECTION'
    elif isinstance(error, subprocess.TimeoutExpired):
        code = 'PROCESS_TIMEOUT'
    elif isinstance(error, OSError):
        code = 'OS_ERROR'
    process = getattr(error, '_broker_process_diagnostic', None)
    value = {'version': 1, 'stage': stage, 'code': code, 'process': process}
    detail = getattr(error, '_broker_failure_detail', None)
    if valid_failure_detail(detail):
        value['detail'] = detail
    try:
        return validate_failure_diagnostic(value)
    except Exception:
        # An invalid attribute cannot inject text or prevent emergency cleanup.
        value['process'] = None
        return validate_failure_diagnostic(value)


def archive_identity(path, approved, sha):
    """Hash archive objects without extracting or executing candidate content."""
    objects, small, total = {}, {}, 0
    with tarfile.open(path, 'r:*') as archive:
        for index, member in enumerate(archive):
            require(index < 4096, 'ARCHIVE_ENTRY_LIMIT')
            name = member.name
            require(name not in objects and not name.startswith('/') and
                    '..' not in name.split('/') and '\\' not in name, 'ARCHIVE_PATH')
            if member.isdir():
                continue
            require(member.isfile(), 'ARCHIVE_LINK_OR_SPECIAL')
            total += member.size
            require(total <= 4*1024**3, 'ARCHIVE_EXPANDED_LIMIT')
            h, data = hashlib.sha256(), bytearray()
            with archive.extractfile(member) as source:
                for block in iter(lambda: source.read(1024**2), b''):
                    h.update(block)
                    if member.size <= 1024**2:
                        data.extend(block)
            objects[name] = (h.hexdigest(), member.size)
            if member.size <= 1024**2:
                small[name] = bytes(data)
            if name.startswith('blobs/sha256/'):
                require(name == 'blobs/sha256/'+h.hexdigest(), 'BLOB_DIGEST')
    saved = decode(small['manifest.json'])
    require(isinstance(saved, list) and len(saved) == 1, 'ARCHIVE_SINGLE_IMAGE')
    saved = saved[0]
    config_path = saved['Config']
    config_raw = small[config_path]
    config_id = 'sha256:'+objects[config_path][0]
    config = decode(config_raw)
    require(config['os'] == 'linux' and config['architecture'] == 'amd64' and
            config['config']['User'] in ('node', '1000', '1000:1000') and
            config['config'].get('Labels', {}).get('org.opencontainers.image.revision') == sha and
            [v for v in config['config']['Env'] if v.startswith('MODE=')] == ['MODE=PAPER'], 'ARCHIVE_CONFIG')
    manifests = {}
    if 'oci-layout' in small:
        require(decode(small['oci-layout']) == {'imageLayoutVersion': '1.0.0'}, 'OCI_LAYOUT')
        index = decode(small['index.json'])
        require(index['schemaVersion'] == 2, 'OCI_INDEX_SCHEMA')
        descriptors = index['manifests']
        require(len(descriptors) == 1, 'OCI_SINGLE_MANIFEST')
        descriptor = descriptors[0]
        require(descriptor['mediaType'] == 'application/vnd.oci.image.manifest.v1+json', 'OCI_MEDIA_TYPE')
        digest = descriptor['digest']
        require(DIGEST.fullmatch(digest), 'MANIFEST_DIGEST')
        name = 'blobs/sha256/'+digest[7:]
        require(objects[name] == (digest[7:], descriptor['size']), 'MANIFEST_DESCRIPTOR')
        manifest = decode(small[name])
        require(manifest['schemaVersion'] == 2 and manifest['mediaType'] == descriptor['mediaType'], 'MANIFEST_SCHEMA')
        require(manifest['config']['mediaType'] == 'application/vnd.oci.image.config.v1+json' and
                manifest['config']['digest'] == config_id and manifest['config']['size'] == len(config_raw), 'MANIFEST_CONFIG')
        layers = manifest['layers']
        require(len(layers) == len(saved['Layers']) == len(config['rootfs']['diff_ids']), 'MANIFEST_LAYERS')
        for layer, layer_path in zip(layers, saved['Layers']):
            require(layer['mediaType'] in ('application/vnd.oci.image.layer.v1.tar', 'application/vnd.oci.image.layer.v1.tar+gzip', 'application/vnd.oci.image.layer.v1.tar+zstd') and
                    DIGEST.fullmatch(layer['digest']) and layer_path == 'blobs/sha256/'+layer['digest'][7:] and
                    objects[layer_path] == (layer['digest'][7:], layer['size']), 'LAYER_DESCRIPTOR')
        manifests[digest] = descriptor
    else:
        require(config_path == config_id[7:]+'.json', 'CLASSIC_CONFIG_NAME')
        require(['sha256:'+objects[n][0] for n in saved['Layers']] == config['rootfs']['diff_ids'], 'CLASSIC_LAYERS')
    require(approved == config_id or approved in manifests, 'APPROVED_IMAGE_NOT_IN_ARCHIVE')
    return config_id, manifests


def loaded_identity(identity, config_id, manifests, sha):
    runtime = identity['Id']
    if runtime != config_id:
        require(runtime in manifests and identity.get('Descriptor') == manifests[runtime], 'DOCKER_MANIFEST_IDENTITY')
    require(identity['Os'] == 'linux' and identity['Architecture'] == 'amd64' and
            identity['Config']['User'] in ('node', '1000', '1000:1000') and
            identity['Config'].get('Labels', {}).get('org.opencontainers.image.revision') == sha and
            [v for v in identity['Config']['Env'] if v.startswith('MODE=')] == ['MODE=PAPER'], 'IMAGE_IDENTITY')
    return runtime


def require(condition, code):
    if not condition:
        raise Rejected(code)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'DUPLICATE_KEY')
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def request(raw):
    require(len(raw) <= 512, 'REQUEST_TOO_LARGE')
    value = decode(raw)
    require(isinstance(value, dict), 'REQUEST_SCHEMA')
    if set(value) == {'operation'} and value['operation'] == 'verify':
        # Read-only pre-diagnosis: no sha, no digests, nothing to
        # approve or consume. execute() routes it to verify(),
        # which writes nothing and only inspects through Docker.
        return value
    require({'operation', 'sha'} <= set(value) <= {'operation', 'sha', 'archive_sha256', 'image_id', 'ci_run'},
            'REQUEST_SCHEMA')
    require(value['operation'] in ('deploy', 'rollback'), 'OPERATION')
    require(isinstance(value['sha'], str) and SHA.fullmatch(value['sha']), 'SHA')
    if len(value) > 2:
        # CI-carried approval fields. Their formats are validated here;
        # whether they may be used at all is the administrator-owned
        # policy's approval_source decision, enforced in transaction().
        require(set(value) == {'operation', 'sha', 'archive_sha256', 'image_id', 'ci_run'}, 'REQUEST_SCHEMA')
        require(isinstance(value['archive_sha256'], str) and HEX.fullmatch(value['archive_sha256']), 'APPROVAL_DIGEST')
        require(isinstance(value['image_id'], str) and DIGEST.fullmatch(value['image_id']), 'APPROVAL_DIGEST')
        require(type(value['ci_run']) is int and value['ci_run'] > 0, 'APPROVAL_EXPIRY_SEQUENCE')
    return value


@contextlib.contextmanager
def directory(path, owner=0):
    """Walk every ancestor with openat/O_NOFOLLOW, not realpath then reopen."""
    path = Path(path)
    require(path.is_absolute() and '..' not in path.parts, 'PATH')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for index, part in enumerate(path.parts[1:]):
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
            s = os.fstat(fd)
            expected = owner if index == len(path.parts) - 2 else 0
            require(s.st_uid == expected and not (s.st_mode & 0o022), 'DIRECTORY_OWNER_MODE')
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def regular(path, owner=0):
    with directory(Path(path).parent) as parent:
        fd = os.open(Path(path).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        s = os.fstat(fd)
        require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == owner and not (s.st_mode & 0o022), 'FILE_OWNER_MODE')
        yield fd
    finally:
        os.close(fd)


def read_trusted(path, maximum=65536):
    with regular(path) as fd:
        raw = os.read(fd, maximum + 1)
        require(len(raw) <= maximum, 'TRUSTED_FILE_TOO_LARGE')
        return raw


def read_required(path, code):
    """read_trusted, except that a missing file rejects with the
    given code instead of collapsing into a bare OS_ERROR. An
    absent record is an operational state with a known meaning
    (a permit never issued, an approval never written), and the
    operator needs its name, not an errno."""
    try:
        return read_trusted(path)
    except FileNotFoundError:
        raise Rejected(code)


def atomic(path, value):
    # Parent was verified and is never writable by the SSH caller.
    raw = json.dumps(value, sort_keys=True).encode() + b'\n'
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        with directory(path.parent) as parent:
            os.fsync(parent)
    finally:
        if temp.exists():
            temp.unlink()


class Docker:
    def __init__(self, state):
        self.state = state

    def call(self, args, image='', output=None, timeout=180):
        # No inherited DOCKER/COMPOSE/NODE/LD/PYTHON variables or user plugins.
        env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': str(self.state),
               'DOCKER_CONFIG': '/etc/suiba-deploy/docker',
               'DOCKER_HOST': 'unix:///var/run/docker.sock', 'SUIBA_IMAGE': image}
        raw = bounded_process(['/usr/bin/docker', *args], env, output, timeout)
        return '' if output else raw.decode().strip()


def bounded_process(argv, env, output=None, timeout=180):
    """Drain both pipes concurrently; kill/reap the process group on any failure.

    Backup stdout is intentionally larger, but still capped at 8GiB. Disk quota
    and free-space planning remain mandatory; this is not a storage reservation.
    """
    limits = {'stdout': 8*1024**3 if output else 1024**2, 'stderr': 1024**2}
    counts = dict.fromkeys(limits, 0)
    captured = bytearray()
    stderr_tail = b''
    deadline = time.monotonic()+timeout
    child = subprocess.Popen(argv, env=env, cwd='/', stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)
    phase = 'drain'
    try:
        with selectors.DefaultSelector() as selector:
            for name in limits:
                pipe = getattr(child, name)
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, name)
            while selector.get_map():
                remaining = deadline-time.monotonic()
                require(remaining > 0, 'DOCKER_TIMEOUT')
                for key, _ in selector.select(min(remaining, 0.2)):
                    block = os.read(key.fd, 65536)
                    if not block:
                        selector.unregister(key.fileobj)
                        continue
                    name = key.data
                    counts[name] += len(block)
                    if name == 'stderr':
                        tail = block[-STDERR_TAIL_LIMIT:]
                        stderr_tail = stderr_tail[max(0, len(stderr_tail) + len(tail) - STDERR_TAIL_LIMIT):] + tail
                    require(counts[name] <= limits[name], 'DOCKER_OUTPUT_TOO_LARGE')
                    if name == 'stdout':
                        if output:
                            output.write(block)
                        else:
                            captured.extend(block)
            remaining = deadline-time.monotonic()
            require(remaining > 0, 'DOCKER_TIMEOUT')
            phase = 'wait'
            require(child.wait(timeout=remaining) == 0, 'DOCKER_OPERATION_FAILED')
        return bytes(captured)
    except BaseException as error:
        # Capture observations before cleanup kills/reaps the CLI.
        # A null exit code means the CLI had not been observed exiting yet.
        with contextlib.suppress(Exception):
            error._broker_process_diagnostic = {
                'phase': phase, 'exit_code': child.returncode,
                'stdout_bytes': counts['stdout'], 'stderr_bytes': counts['stderr'],
            }
            match = FAILURE_DETAIL.search(stderr_tail.decode(errors='replace'))
            if match and valid_failure_detail(match[0]):
                error._broker_failure_detail = match[0]
        raise
    finally:
        # Also terminate descendants holding inherited pipe descriptors.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()
        child.stdout.close()
        child.stderr.close()


def paper_database_suffixes(source):
    declaration = re.search(
        r'^\s*export\s+const\s+paperDatabaseSuffixes\s*=\s*\[([^\]]*)\]\s+as\s+const\b',
        source, re.MULTILINE)
    if declaration is None:
        return None
    literal = r"""(?:"[A-Za-z0-9._-]*"|'[A-Za-z0-9._-]*')"""
    # Accept only a literal list. Partial matches could make a helper look stale.
    if not re.fullmatch(rf'\s*(?:{literal}(?:\s*,\s*{literal})*\s*,?)?\s*', declaration[1]):
        return None
    return {quoted[1:-1] for quoted in re.findall(literal, declaration[1])}


def successful_release_images(state):
    """Broker-recorded successful releases, newest sequence first."""
    releases = []
    for receipt in Path(state).glob('*/receipt.json'):
        value = decode(read_trusted(receipt, maximum=16384))
        require(type(value) is dict and type(value.get('status')) is str,
                'RELEASE_RECEIPT')
        if value['status'] != 'prepared_stopped':
            continue
        require(type(value.get('sequence')) is int and value['sequence'] > 0 and
                type(value.get('image_id')) is str and DIGEST.fullmatch(value['image_id']),
                'RELEASE_RECEIPT')
        releases.append((value['sequence'], value['image_id']))
    return sorted(set(releases), reverse=True)


def cleanup_release_images(docker, state):
    """Best-effort removal of broker-recorded releases older than two generations."""
    result = {'status': 'completed', 'deleted': 0}
    try:
        releases = successful_release_images(state)
        protected = {image for _, image in releases[:2]}
        candidates = {image for _, image in releases[2:]} - protected
        container_ids = docker.call(['ps', '-aq', '--no-trunc']).split()
        referenced = {docker.call(['inspect', '--format', '{{.Image}}', cid]).strip()
                      for cid in container_ids}
        for image in sorted(candidates - referenced):
            try:
                docker.call(['image', 'rm', image])  # No --force: Docker rechecks references.
                result['deleted'] += 1
            except Exception:
                result['status'] = 'partial'
        return result
    except Exception:
        return {'status': 'failed', 'deleted': result['deleted']}


def validate_model(model, image):
    """Fixed project/service, volumes, secret and every executable privilege."""
    require(set(model.get('services', {})) == {'bot'} and model.get('name') == PROJECT, 'COMPOSE_PROJECT')
    bot = model['services']['bot']
    allowed = {'image', 'pull_policy', 'environment', 'ports', 'volumes', 'init', 'restart',
               'stop_signal', 'stop_grace_period', 'mem_limit', 'mem_reservation', 'memswap_limit',
               'cpus', 'pids_limit', 'read_only', 'tmpfs', 'cap_drop', 'security_opt', 'healthcheck',
               'logging', 'secrets', 'networks', 'command', 'entrypoint'}
    require(set(bot) <= allowed, 'COMPOSE_UNKNOWN_SERVICE_FIELD')
    # Compose versions can materialize these omitted defaults as JSON null.
    require(bot.get('command') is None and bot.get('entrypoint') is None, 'COMPOSE_EXECUTABLE_OVERRIDE')
    require(bot['image'] == image and bot.get('pull_policy') == 'never', 'COMPOSE_IMAGE')
    env = bot.get('environment', {})
    for key, expected in {'MODE': 'PAPER', 'HOST': '0.0.0.0', 'PORT': '3100',
                          'DATABASE_PATH': '/app/data/bot.sqlite', 'REQUIRE_EXISTING_DATABASE': '1',
                          'ADMIN_TOKEN': '', 'ADMIN_TOKEN_FILE': '/run/secrets/admin-token',
                          'NODE_OPTIONS': '--max-old-space-size=640', 'VALIDATION_REPORT_DIR': '/app/reports'}.items():
        require(env.get(key) == expected, 'COMPOSE_ENVIRONMENT')
    require(bot.get('read_only') is True and bot.get('init') is True, 'COMPOSE_ISOLATION')
    require(bot.get('cap_drop') == ['ALL'] and bot.get('security_opt') == ['no-new-privileges:true'], 'COMPOSE_PRIVILEGES')
    require(int(bot['mem_limit']) == 1024**3 and int(bot['memswap_limit']) == 1024**3 and
            int(bot['mem_reservation']) == 512*1024**2 and float(bot['cpus']) == 1 and bot['pids_limit'] == 128, 'COMPOSE_RESOURCES')
    require(bot.get('stop_signal') == 'SIGTERM' and bot.get('stop_grace_period') == '40s', 'COMPOSE_STOP')
    ports = bot.get('ports', [])
    require(len(ports) == 1 and ports[0].get('host_ip') == '127.0.0.1' and str(ports[0].get('published')) == '3100' and ports[0].get('target') == 3100, 'COMPOSE_PORT')
    mounts = bot.get('volumes', [])
    require(len(mounts) == 2 and {(m.get('source'), m.get('target'), m.get('type')) for m in mounts} ==
            {('vps-data', '/app/data', 'volume'), ('vps-reports', '/app/reports', 'volume')}, 'COMPOSE_MOUNTS')
    require(model.get('volumes') == {'vps-data': {'name': DATA, 'external': True}, 'vps-reports': {'name': REPORTS, 'external': True}}, 'COMPOSE_VOLUMES')
    require(model.get('secrets') == {'admin-token': {'name': PROJECT+'_admin-token', 'file': TOKEN}}, 'COMPOSE_SECRET')
    require(bot.get('secrets') == [{'source': 'admin-token', 'target': '/run/secrets/admin-token'}] or
            bot.get('secrets') == [{'source': 'admin-token', 'target': 'admin-token'}], 'COMPOSE_SECRET_MOUNT')
    # Hash pinning below covers the rest (tmpfs, network, logs, health command).


class Broker:
    def __init__(self, policy=POLICY, state=STATE, incoming=INCOMING, backups=BACKUPS, docker=None):
        # Alternative paths/transport exist for imported test code only, not CLI/env.
        self.policy, self.state, self.incoming, self.backups = map(Path, (policy, state, incoming, backups))
        self.docker = docker or Docker(self.state)
        self.model = None

    def compose(self, args):
        return self.docker.call(['compose', '-p', PROJECT, '-f', str(self.model), *args])

    def stopped(self, emergency=False):
        ids = self.docker.call(['ps', '-aq', '--filter', 'label=com.docker.compose.project='+PROJECT,
                               '--filter', 'label=com.docker.compose.service=bot']).split()
        require((emergency or len(ids) <= 1) and all(re.fullmatch('[a-f0-9]{12,64}', cid) for cid in ids), 'CONTAINER_IDENTITY')
        return ids

    def emergency_stop(self):
        # Best effort, without candidate Compose or environment. Never start/reset.
        confirmed = True
        try:
            for cid in self.stopped(emergency=True):
                try:
                    self.docker.call(['update', '--restart=no', cid])
                except Exception:
                    confirmed = False
                try:
                    try:
                        self.docker.call(['stop', '--timeout', '40', cid], timeout=60)
                    except Exception:
                        self.docker.call(['kill', cid])
                    require(self.docker.call(['inspect', '--format', '{{.State.Running}}', cid]) == 'false', 'STOP_UNCONFIRMED')
                except Exception:
                    confirmed = False
            return confirmed
        except Exception:
            return False

    def helper(self, helper, command, scratch=None, output=None):
        require(command in ('maintenance', 'verify', 'backup'), 'HELPER_COMMAND')
        name = 'suiba-broker-'+self.transaction_id+'-'+command
        args = ['run', '--rm', '--name', name, '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges', '--user', '1000:1000',
                '--memory', '512m', '--memory-swap', '512m', '--pids-limit', '64',
                '--tmpfs', '/tmp:rw,noexec,nosuid,size=64m,uid=1000,gid=1000', '-v', DATA+':/app/data']
        if scratch:
            args += ['-v', scratch+':/app/reports']
        # The administrator-pinned helper ID, not the newly submitted image.
        try:
            return self.docker.call([*args, helper, 'node', '--import', 'tsx', 'docker/vps-data.mjs', command], output=output)
        except BaseException:
            # A timed-out Docker CLI does not prove its container stopped.
            try:
                self.docker.call(['rm', '-f', name])
            except Exception:
                self.helper_unknown = True
            raise

    def image_database_suffixes(self, image, role):
        name = 'suiba-broker-'+self.transaction_id+'-inventory-'+role
        args = ['run', '--rm', '--name', name, '--pull', 'never', '--network', 'none',
                '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                '--user', '1000:1000', '--memory', '512m', '--memory-swap', '512m',
                '--pids-limit', '64', '--entrypoint', 'cat', image,
                '/app/apps/worker/src/paper-database-inventory.ts']
        try:
            return paper_database_suffixes(self.docker.call(args, timeout=15))
        except (Rejected, OSError, UnicodeError, subprocess.TimeoutExpired):
            with contextlib.suppress(Exception):
                self.docker.call(['rm', '-f', name], timeout=15)
            return None

    def check_helper_freshness(self, helper, candidate):
        helper_suffixes = self.image_database_suffixes(helper, 'helper')
        if helper_suffixes is None:
            return
        candidate_suffixes = self.image_database_suffixes(candidate, 'candidate')
        if candidate_suffixes is None:
            return
        missing = candidate_suffixes - helper_suffixes
        if missing:
            error = Rejected('HELPER_STALE')
            error._broker_missing_suffixes = ','.join(sorted(missing))
            raise error

    def snapshot(self, sha, uid, expected, target):
        with directory(self.incoming, uid) as base:
            try:
                d = os.open(sha, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base)
            except FileNotFoundError:
                raise Rejected('ARCHIVE_MISSING')
            try:
                s = os.fstat(d)
                require(s.st_uid == uid and not (s.st_mode & 0o022), 'INCOMING_DIRECTORY')
                try:
                    fd = os.open('image.tar.gz', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d)
                except FileNotFoundError:
                    raise Rejected('ARCHIVE_MISSING')
            finally:
                os.close(d)
        try:
            s = os.fstat(fd)
            require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == uid and 0 < s.st_size <= MAX_ARCHIVE, 'ARCHIVE_FILE')
            h, total = hashlib.sha256(), 0
            with open(target, 'xb') as out:
                os.chmod(target, 0o600)
                while True:
                    chunk = os.read(fd, 1024**2)
                    if not chunk:
                        break
                    total += len(chunk)
                    require(total <= MAX_ARCHIVE, 'ARCHIVE_LIMIT')
                    h.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            require(h.hexdigest() == expected, 'ARCHIVE_DIGEST')
        finally:
            os.close(fd)

    def execute(self, req, uid):
        require(os.geteuid() == 0, 'ROOT_REQUIRED')
        self.failure_recorded = False
        try:
            with os_stage('directories'):
                for path in (self.policy, self.state, self.backups, self.policy/'docker', self.policy/'approvals'):
                    with directory(path):
                        pass
            lockfd = os.open(self.state/'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                with os_stage('lock'):
                    s = os.fstat(lockfd)
                    require(s.st_uid == 0 and s.st_nlink == 1 and stat.S_ISREG(s.st_mode) and not (s.st_mode & 0o077), 'LOCK_FILE')
                    acquire_state_lock(lockfd)
                write_lock_holder(self.state, 'broker', req.get('operation'), lockfd)
                # Revalidate imported callers too; CLI never accepts a path/image/config.
                request(json.dumps(req).encode())
                if req['operation'] == 'verify':
                    return self.verify()
                with contextlib.ExitStack() as locks:
                    try:
                        with os_stage('paper-gate'):
                            permit = self.check_paper_session(req)
                            if permit is not None:
                                for name in ('stop', 'mutation'):
                                    fd = locks.enter_context(regular(PAPER_STATE/(name+'.lock')))
                                    fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
                                permit = self.check_paper_session(req)
                                self.consume_paper_deploy(permit)
                        return self.transaction(req, uid)
                    except BaseException as error:
                        if not self.failure_recorded:
                            self.record_failure(req, error)
                        raise
                    finally:
                        # Only the root-created snapshot file, never incoming/DB/backup.
                        if getattr(self, 'archive', None):
                            self.archive.unlink(missing_ok=True)

            finally:
                clear_lock_holder(self.state)
                os.close(lockfd)
        except BaseException as error:
            # The steps above run before the inner handler exists:
            # record those failures too, or a deploy refused there
            # leaves no state-side record at all. Verify writes
            # nothing, by design — its failures stay unrecorded.
            if req['operation'] != 'verify' and not self.failure_recorded:
                self.record_failure(req, error)
            raise

    def check_paper_session(self, req=None):
        require(not os.path.lexists(self.state/'paper-check-failed.json'), 'PAPER_CHECK_RECONCILIATION_REQUIRED')
        marker = self.state/'paper-check.json'
        if os.path.lexists(marker):
            value = decode(read_required(marker, 'PAPER_DEPLOY_STATE_MISSING'))
            if value == {'status': 'completed'}:
                return
            require(value == {'status': 'in_progress'} and req is not None and req['operation'] == 'deploy',
                    'PAPER_CHECK_RECONCILIATION_REQUIRED')
            path = self.state/('paper-deploy-'+req['sha']+'.json')
            require(not os.path.lexists(path.with_suffix('.consumed.json')), 'PAPER_DEPLOY_ALREADY_CONSUMED')
            permit = decode(read_required(path, 'PAPER_DEPLOY_PERMIT_MISSING'))
            require(set(permit) == {'id', 'sha', 'approval_sha256', 'run_sha256', 'stop_sha256'} and
                    permit['sha'] == req['sha'] and isinstance(permit['id'], str) and
                    re.fullmatch(r'[a-f0-9]{32}', permit['id']), 'PAPER_DEPLOY_PERMIT')
            run = PAPER_STATE/'run.json'
            folder = PAPER_STATE/permit['id']
            for target, digest in ((run, permit['run_sha256']), (folder/'stop.json', permit['stop_sha256']),
                                   (self.policy/'approvals'/(req['sha']+'.json'), permit['approval_sha256'])):
                require(isinstance(digest, str) and HEX.fullmatch(digest) and
                        hashlib.sha256(read_required(target, 'PAPER_DEPLOY_STATE_MISSING')).hexdigest() == digest, 'PAPER_DEPLOY_STATE_CHANGED')
            record = decode(read_required(run, 'PAPER_DEPLOY_STATE_MISSING'))
            stop = decode(read_required(folder/'stop.json', 'PAPER_DEPLOY_STATE_MISSING'))
            approval = decode(read_required(self.policy/'approvals'/(req['sha']+'.json'), 'PAPER_DEPLOY_STATE_MISSING'))
            require(record['id'] == permit['id'] and record['status'] == 'failed_requires_review' and
                    stop['id'] == permit['id'] and stop['status'] == 'clean_stopped' and stop['errors'] == [],
                    'PAPER_DEPLOY_NOT_CLEAN')
            require(not os.path.lexists(PAPER_STATE/'abort-inhibit.json') and
                    not os.path.lexists(folder/'retry-approved.json') and not any(folder.glob('fault-*.json')),
                    'PAPER_DEPLOY_FAULT')
            require(approval['sha'] == req['sha'] and approval['operation'] == 'deploy' and
                    type(approval['expires']) is int and approval['expires'] > time.time(), 'PAPER_DEPLOY_EXPIRED')
            return path

    def consume_paper_deploy(self, permit):
        consumed = permit.with_suffix('.consumed.json')
        # Link creation is exclusive. If interrupted, the retained consumed record blocks replay.
        try:
            os.link(permit, consumed, follow_symlinks=False)
        except FileExistsError:
            raise Rejected('PAPER_DEPLOY_ALREADY_CONSUMED')
        except FileNotFoundError:
            raise Rejected('PAPER_DEPLOY_PERMIT_MISSING')
        os.unlink(permit)
        with directory(self.state) as parent:
            os.fsync(parent)

    def record_failure(self, req, error):
        # Best-effort state-side record for a deploy rejected
        # before transaction() could write its own receipt (the
        # paper-session gate, a missing approval or archive):
        # such a failure used to leave no record in the state
        # area at all, only the public mirror — which the next
        # deploy overwrites. Same public code as last-deploy.json;
        # no decision ever reads this file, and a write failure
        # here changes nothing about the rejection itself.
        with contextlib.suppress(BaseException):
            value = {
                'version': 1, 'at': int(time.time()),
                'operation': req['operation'], 'sha': req['sha'],
                'code': public_failure_code(error)}
            detail = os_error_detail(error)
            if detail is not None:
                # errno + fixed stage label only. The public mirror
                # (last-deploy.json) keeps its exact shape — its
                # reader validates the key set strictly — so this
                # detail lives only in this root-owned record.
                if detail['stage'] == 'lock' and detail['errno'] == 11:
                    # Name who holds the state lock, when the holder
                    # metadata beside it is plausible; 'unknown' when
                    # it is not. A contention record without a holder
                    # was the blind spot that hid a running
                    # supervisor behind a bare OS_ERROR.
                    detail['holder'] = lock_holder(self.state) or 'unknown'
                value['detail'] = detail
            elif value['code'] == 'HELPER_STALE':
                value['detail'] = error._broker_missing_suffixes
            else:
                detail = getattr(error, '_broker_failure_detail', None)
                if detail is None and value['code'] in ('DOCKER_INSPECT_FAILED', 'DOCKER_IMAGE_MISSING'):
                    detail = getattr(error.__cause__, '_broker_failure_detail', None)
                if valid_failure_detail(detail):
                    value['detail'] = detail
            atomic(self.state/'last-failure.json', value)
        # An attempted record is the record: execute()'s outer
        # handler must not write a second one for the same failure.
        self.failure_recorded = True


    def verify(self):
        """Read-only pre-diagnosis: the host-side checks a deploy
        hits before its first mutation, and nothing else. No
        approval file is read, nothing is consumed, no ledger or
        attempt record is written, and Docker is only asked to
        inspect — so a verify can never deploy, block a later
        deploy, or stand in for one. The first failing check
        rejects with that check's own code, exactly as the deploy
        would; on success the result carries one flag per check.
        File contents are never returned."""
        checks = {}
        policy = decode(read_trusted(self.policy/'policy.json'))
        require({'helper_image', 'compose_sha256'} <= set(policy) <= {'helper_image', 'compose_sha256', 'approval_source'} and DIGEST.fullmatch(policy['helper_image']) and HEX.fullmatch(policy['compose_sha256']), 'POLICY_SCHEMA')
        require(policy.get('approval_source', 'file') in ('file', 'ci'), 'POLICY_SCHEMA')
        checks['policy'] = True
        compose = read_trusted(self.policy/'compose.yaml')
        require(hashlib.sha256(compose).hexdigest() == policy['compose_sha256'], 'COMPOSE_DIGEST')
        checks['compose_digest'] = True
        # RUNTIME and TOKEN are fixed production paths, not caller
        # or instance input. transaction() touches them only on
        # the production policy path; verify() always checks the
        # real files — diagnosing them is its purpose.
        read_trusted(RUNTIME)
        checks['runtime_env'] = True
        with regular(TOKEN, 1000) as token:
            require(os.fstat(token).st_size >= 32 and not (os.fstat(token).st_mode & 0o077), 'SECRET_MODE')
        checks['admin_token'] = True
        self.docker.call(['volume', 'inspect', DATA, REPORTS])  # Never auto-create a ledger.
        checks['volumes'] = True
        self.docker.call(['image', 'inspect', policy['helper_image']])
        checks['helper_image'] = True
        return {'status': 'verified', 'operation': 'verify', 'checks': checks}

    def transaction(self, req, uid):
        sha, operation = req['sha'], req['operation']
        policy = decode(read_trusted(self.policy/'policy.json'))
        require({'helper_image', 'compose_sha256'} <= set(policy) <= {'helper_image', 'compose_sha256', 'approval_source'} and DIGEST.fullmatch(policy['helper_image']) and HEX.fullmatch(policy['compose_sha256']), 'POLICY_SCHEMA')
        approval_source = policy.get('approval_source', 'file')
        require(approval_source in ('file', 'ci'), 'POLICY_SCHEMA')
        compose = read_trusted(self.policy/'compose.yaml')
        require(hashlib.sha256(compose).hexdigest() == policy['compose_sha256'], 'COMPOSE_DIGEST')
        read_trusted(RUNTIME) if self.policy == POLICY else None
        if self.policy == POLICY:
            with regular(TOKEN, 1000) as token:
                require(os.fstat(token).st_size >= 32 and not (os.fstat(token).st_mode & 0o077), 'SECRET_MODE')
        ledger = self.state/'ledger.json'
        previous = decode(read_trusted(ledger)) if os.path.lexists(ledger) else {'sequence': 0}
        require(previous.get('status') not in ('in_progress', 'failed_state_unknown'), 'ADMIN_RECONCILIATION_REQUIRED')
        if approval_source == 'ci':
            # The approval is the CI run the administrator approved in the
            # hosting UI; the request carries that run's digests. Every
            # host-verifiable fact is still re-derived below (the archive
            # hash in snapshot(), the image identity in archive_identity()
            # and loaded_identity()); the sequence comes from this
            # broker's own ledger, never from the caller, and the run id
            # must strictly increase, so a consumed request cannot be
            # replayed and an older run can never displace a newer one.
            require(set(req) == {'operation', 'sha', 'archive_sha256', 'image_id', 'ci_run'}, 'CI_APPROVAL_REQUIRED')
            require(req['ci_run'] > previous.get('ci_run', 0), 'REPLAY_OR_OLD_RELEASE')
            approval = {'sha': sha, 'operation': operation, 'archive_sha256': req['archive_sha256'],
                        'image_id': req['image_id'], 'sequence': previous['sequence'] + 1,
                        'ci_run': req['ci_run']}
        else:
            require(set(req) == {'operation', 'sha'}, 'REQUEST_SCHEMA')
            approval = decode(read_required(self.policy/'approvals'/f'{sha}.json', 'APPROVAL_FILE_MISSING'))
            require(set(approval) == {'sha', 'operation', 'archive_sha256', 'image_id', 'sequence', 'expires', 'repository', 'ref', 'ci_run'}, 'APPROVAL_SCHEMA')
            require(approval['sha'] == sha and approval['operation'] == operation and approval['repository'] == 'tajumaru/SuiBa' and approval['ref'] == 'refs/heads/main', 'APPROVAL_IDENTITY')
            require(HEX.fullmatch(approval['archive_sha256']) and DIGEST.fullmatch(approval['image_id']), 'APPROVAL_DIGEST')
            require(type(approval['sequence']) is int and approval['sequence'] > 0 and type(approval['expires']) is int and approval['expires'] > time.time() and type(approval['ci_run']) is int and approval['ci_run'] > 0, 'APPROVAL_EXPIRY_SEQUENCE')
            require(approval['sequence'] > previous['sequence'], 'REPLAY_OR_OLD_RELEASE')
        attempt = self.state/'attempt.json'
        if os.path.lexists(attempt):
            require(time.time() - decode(read_trusted(attempt))['at'] >= 30, 'RATE_LIMIT')
        atomic(attempt, {'at': int(time.time())})
        transaction = self.state/uuid.uuid4().hex
        self.transaction_id = transaction.name
        self.helper_unknown = False
        transaction.mkdir(mode=0o700)
        archive = transaction/'image.tar.gz'
        self.archive = archive
        self.snapshot(sha, uid, approval['archive_sha256'], archive)
        config_id, manifests = archive_identity(archive, approval['image_id'], sha)
        # Freeze and validate the root-owned model. Never read uploaded Compose/scripts.
        image = approval['image_id']
        model = decode(self.docker.call(['compose', '-p', PROJECT, '-f', str(self.policy/'compose.yaml'), 'config', '--format', 'json'], image=image))
        validate_model(model, image)
        model['services']['bot']['restart'] = 'no'  # A prepared release must stay stopped.
        model['services']['bot']['user'] = '1000:1000'
        model['services']['bot']['entrypoint'] = ['/usr/local/bin/node', '--import', './scripts/enforce-node-version.mjs', '--import', 'tsx', 'apps/worker/src/index.ts']
        model['services']['bot']['command'] = []
        model['services']['bot']['environment']['PATH'] = '/usr/local/bin:/usr/bin:/bin'
        self.model = transaction/'compose.json'
        atomic(self.model, model)
        self.docker.call(['volume', 'inspect', DATA, REPORTS])  # Never auto-create a ledger.
        self.docker.call(['image', 'inspect', policy['helper_image']])
        self.docker.call(['load', '-i', str(archive)])
        inspect_error = None
        for reference in dict.fromkeys([image, *manifests]):
            try:
                identity = decode(self.docker.call(['image', 'inspect', '--format', '{{json .}}', reference]))
                break
            except Rejected as error:
                if str(error) != 'DOCKER_OPERATION_FAILED':
                    raise Rejected('DOCKER_INSPECT_FAILED') from error
                inspect_error = error
        else:
            raise Rejected('DOCKER_IMAGE_MISSING') from inspect_error
        require(identity is not None, 'DOCKER_IMAGE_MISSING')
        runtime = loaded_identity(identity, config_id, manifests, sha)
        self.check_helper_freshness(policy['helper_image'], runtime)
        model['services']['bot']['image'] = runtime
        atomic(self.model, model)
        # Consume approval before mutation. Failure/retry requires a NEW admin sequence.
        record = {'sequence': approval['sequence'], 'sha': sha, 'image_id': image, 'operation': operation, 'status': 'in_progress', 'transaction': transaction.name}
        if approval_source == 'ci':
            record['ci_run'] = approval['ci_run']
        scratch = 'suiba-vps-broker-'+transaction.name
        scratch_created = False
        if approval_source == 'ci':
            # The state lock is held for the whole transaction, so the
            # ledger cannot have advanced since the replay check above;
            # re-assert it rather than trusting that reasoning alone.
            require(req['ci_run'] > previous.get('ci_run', 0), 'REPLAY_OR_OLD_RELEASE')
        else:
            require(approval['expires'] > time.time(), 'APPROVAL_EXPIRED_BEFORE_MUTATION')
        stage = 'consume-approval'
        try:
            atomic(ledger, record)
            stage = 'maintenance'
            self.helper(policy['helper_image'], 'maintenance')
            stage = 'stop-containers'
            self.compose(['stop', '--timeout', '40', 'bot'])
            stage = 'verify-stopped'
            for cid in self.stopped():
                status = decode(self.docker.call(['inspect', '--format', '{{json .State}}', cid]))
                require(not status['Running'] and not status['OOMKilled'] and status['ExitCode'] == 0, 'UNCLEAN_CONTAINER_STOP')
            stage = 'verify-databases'
            self.helper(policy['helper_image'], 'verify')
            stage = 'create-backup-volume'
            self.docker.call(['volume', 'create', scratch])
            scratch_created = True
            backup = self.backups/(transaction.name+'.tar')
            partial = backup.with_suffix('.partial')
            stage = 'backup'
            with open(partial, 'xb') as stream:
                os.chmod(partial, 0o600)
                self.helper(policy['helper_image'], 'backup', scratch, stream)
                stream.flush()
                os.fsync(stream.fileno())
            require(partial.stat().st_size > 0, 'BACKUP_EMPTY')
            stage = 'persist-backup'
            os.rename(partial, backup)
            with directory(self.backups) as parent:
                os.fsync(parent)
            h = hashlib.sha256()
            with open(backup, 'rb') as stream:
                for block in iter(lambda: stream.read(1024**2), b''):
                    h.update(block)
            atomic(transaction/'backup.json', {'file': backup.name, 'sha256': h.hexdigest()})
            # No up/start/restart. Runtime health acceptance is a separately approved task.
            stage = 'create-container'
            self.compose(['create', '--no-build', '--force-recreate', 'bot'])
            stage = 'verify-created'
            ids = self.stopped()
            require(len(ids) == 1, 'CREATED_CONTAINER_MISSING')
            status = decode(self.docker.call(['inspect', '--format', '{{json .State}}', ids[0]]))
            require(status['Status'] == 'created' and not status['Running'], 'CREATED_CONTAINER_RUNNING')
            record['status'] = 'prepared_stopped'
            record['backup'] = backup.name
            stage = 'complete'
            atomic(ledger, record)
            atomic(transaction/'receipt.json', record)
            # A durable successful receipt exists before cleanup. Cleanup and its
            # result persistence can never turn this deployment into a failure.
            record['image_cleanup'] = cleanup_release_images(self.docker, self.state)
            with contextlib.suppress(BaseException):
                atomic(ledger, record)
            with contextlib.suppress(BaseException):
                atomic(transaction/'receipt.json', record)
            return record
        except BaseException as error:
            evidence = failure_diagnostic(error, stage)
            # Preserve the original failure before emergency cleanup can itself fail.
            # A logging failure must NEVER bypass that cleanup or grant success.
            with contextlib.suppress(BaseException):
                atomic(transaction/'failure.json', evidence)
            # execute() adds no second record for this failure now.
            self.failure_recorded = True
            record['status'] = 'failed_stopped' if self.emergency_stop() and not self.helper_unknown else 'failed_state_unknown'
            record['failure'] = evidence
            atomic(ledger, record)
            atomic(transaction/'receipt.json', record)
            raise
        finally:
            if scratch_created:
                with contextlib.suppress(Exception):
                    self.docker.call(['volume', 'rm', scratch])


def main():
    os.umask(0o077)
    try:
        require(len(sys.argv) == 1 and os.geteuid() == 0, 'ENTRYPOINT')
        account = pwd.getpwnam('suiba-deploy')
        require(os.environ.get('SUDO_USER') == 'suiba-deploy' and os.environ.get('SUDO_UID') == str(account.pw_uid) and account.pw_uid != 0, 'CALLER')
        # Same 64 KiB default trap as the controller's self-read:
        # the explicit maximum keeps a future size increase from
        # refusing every broker operation on the host.
        read_trusted(Path(__file__), maximum=262144)
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(sig, lambda *_: (_ for _ in ()).throw(Rejected('INTERRUPTED')))
        signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(Rejected('INPUT_TIMEOUT')))
        signal.alarm(5)
        req = request(sys.stdin.buffer.read(513))
        signal.alarm(0)
        result = Broker().execute(req, account.pw_uid)
        if isinstance(result, dict) and result.get('operation') == 'deploy':
            publish_public_result('prepared_stopped', None, result.get('sha'))
        if isinstance(result, dict) and result.get('operation') == 'verify':
            # The whole result is the point of a diagnosis: check
            # flags only, never file contents. Verify outcomes are
            # NOT mirrored to last-deploy.json — that file records
            # deploy outcomes, and a diagnosis must not overwrite
            # one. A failed check rejects above instead, and the
            # except path below publishes nothing for verify.
            print(json.dumps(result))
        else:
            output = {'status': result['status'], 'sha': result['sha']}
            if 'image_cleanup' in result:
                output['image_cleanup'] = result['image_cleanup']
            print(json.dumps(output))
    except BaseException as error:
        if 'req' in locals() and isinstance(req, dict) and req.get('operation') == 'deploy':
            publish_public_result('failed', public_failure_code(error), req.get('sha'))
        # No exception text: Docker/paths/environment might contain credentials.
        print('SUIBA_BROKER_REJECTED_OR_FAILED; administrator must inspect root-owned receipt', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
