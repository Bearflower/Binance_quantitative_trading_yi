"""Host-only, stdlib primitives for the reviewed HRS protocol publisher.

Inventory is an observation, never evidence that historical producers were absent.
Raw Docker inspect/environment and database diagnostics must not escape this module.
"""
import csv
# 默认 131072 字节的 field_size_limit 对超长 jsonb 载荷（如大 profile）不够用。
# 无参数：一次性读取文件时不生效，但单次 csv.reader 调用会生效。
# 显式提高到 10MB，避免超长行被误判为非法而 fail-closed。
csv.field_size_limit(10 * 1024 * 1024)
from contextlib import contextmanager
from decimal import Decimal
from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import queue
import re
import subprocess
import threading
import time
from uuid import UUID, uuid4


_SOURCE_PHASES = frozenset({'unknown', 'host_epoch', 'inventory_list', 'inventory_inspect',
    'inventory_decode', 'runtime_classification', 'runtime_metadata', 'runtime_hashes'})
_SOURCE_CODES = frozenset({'adapter_error', 'command_failed', 'command_timeout',
    'command_unavailable', 'epoch_unavailable', 'profile_mismatch', 'inventory_unavailable', 'unexpected_error',
    'retired_command_drift', 'unknown_live_producer', 'duplicate_retired_producer',
    'never_started_identity_drift', 'unknown_retired_lifecycle', 'retired_not_closed'})
_SOURCE_ERROR_CLASSES = frozenset({'HostAdapterError', 'command_exit', 'TimeoutExpired',
    'OSError', 'unexpected_error'})


class HostAdapterError(RuntimeError):
    """A fail-closed failure with optional fixed, non-payload diagnostics."""
    def __init__(self, message, *, phase='unknown', code='adapter_error',
                 error_class='HostAdapterError', returncode=None, runtime_id=None):
        super().__init__(message)
        self.phase, self.code = phase, code
        self.error_class, self.returncode = error_class, returncode
        self.runtime_id = runtime_id


class CopyLimitError(HostAdapterError):
    """证据输入超过预算，当前快照不可用于证明。"""


# 输入预算包含 CSV 转义、元数据和换行，不代表 Python 进程 RSS 上限。
_MAX_COPY_BYTES = 256 * 1024 * 1024
_MAX_COPY_ROWS = 500_000
# 保留原 CSV 字段的 10 Mi 字符容量，按 UTF-8 最多四字节及标记列预留。
_MAX_LINE_BYTES = 40 * 1024 * 1024 + 1024
_LARGE_LINE_BYTES = 1024 * 1024


def source_failure_diagnostic(error):
    """Never serialize exception names/messages, commands or captured output."""
    result = dict(event='hrs_host_source_denied', phase='unknown', code='unexpected_error',
                  error_class='unexpected_error', returncode=None)
    if isinstance(error, HostAdapterError):
        for key, choices in (('phase', _SOURCE_PHASES), ('code', _SOURCE_CODES),
                             ('error_class', _SOURCE_ERROR_CLASSES)):
            value = getattr(error, key)
            if type(value) is str and value in choices:
                result[key] = value
        value = error.returncode
        if type(value) is int and -255 <= value <= 255:
            result['returncode'] = value
        value = error.runtime_id
        if type(value) is str and re.fullmatch('[a-f0-9]{64}', value):
            result['runtime_id'] = value
    return result


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _run(runner, argv):
    phase = {('docker', 'info'): 'host_epoch', ('pgrep', '-x'): 'host_epoch',
             ('docker', 'ps'): 'inventory_list', ('docker', 'inspect'): 'inventory_inspect',
             ('docker', 'exec'): 'runtime_hashes'}.get(tuple(argv[:2]), 'unknown')
    try:
        result = runner(argv, capture_output=True, text=True, timeout=20, check=False)
        if result.returncode:
            raise HostAdapterError('host command failed', phase=phase, code='command_failed',
                                   error_class='command_exit', returncode=result.returncode)
        return result.stdout
    except HostAdapterError:
        raise
    except subprocess.TimeoutExpired:
        raise HostAdapterError('host command unavailable', phase=phase, code='command_timeout',
                               error_class='TimeoutExpired') from None
    except OSError:
        raise HostAdapterError('host command unavailable', phase=phase, code='command_unavailable',
                               error_class='OSError') from None
    except Exception:
        raise HostAdapterError('host command unavailable', phase=phase, code='command_unavailable',
                               error_class='unexpected_error') from None


def host_epoch(*, runner=subprocess.run, read_text=None):
    """Bind a Linux host boot and local Docker daemon process incarnation."""
    read_text = read_text or (lambda name: Path(name).read_text())
    try:
        boot = str(UUID(read_text('/proc/sys/kernel/random/boot_id').strip()))
        daemon = _run(runner, ['docker', 'info', '--format', '{{.ID}}']).strip()
        pids = _run(runner, ['pgrep', '-x', 'dockerd']).split()
        if not daemon or len(pids) != 1 or not pids[0].isdigit():
            raise ValueError()
        pid = pids[0]
        if read_text('/proc/' + pid + '/comm').strip() != 'dockerd':
            raise ValueError()
        # /proc stat's comm can contain spaces and parentheses; fields follow its final ).
        fields = read_text('/proc/' + pid + '/stat').rsplit(')', 1)[1].split()
        started = fields[19]  # field 22; fields[0] is field 3 (state).
        if not started.isdigit():
            raise ValueError()
        return dict(host_boot_id=boot, daemon_epoch=_hash(json.dumps([boot, daemon, pid, started])))
    except HostAdapterError:
        raise
    except Exception:
        raise HostAdapterError('cannot establish host/daemon epoch', phase='host_epoch', code='epoch_unavailable') from None


def configured_account_mode(environ):
    """Stdlib mirror of shared.binance_account_mode.configured_pm's triad."""
    try:
        modes = set()
        for key, choices in (
            ('BINANCE_ACCOUNT_MODE', {'pm': True, 'classic': False}),
            ('BINANCE_USE_PM', {'true': True, 'false': False}),
            ('USE_UNIFIED_ACCOUNT', {'true': True, 'false': False}),
        ):
            value = environ.get(key, '').strip().lower()
            if value:
                if value not in choices:
                    raise ValueError()
                modes.add(choices[value])
        if len(modes) > 1:
            raise ValueError()
        pm = modes.pop() if modes else True
        return 'portfolio_margin' if pm else 'classic_um'
    except Exception:
        raise HostAdapterError('invalid or inconsistent account mode') from None


def inspect_runtime(raw, profile, *, observed_at, source_hashes=None, epoch=None):
    """Return only allowlisted metadata; stopped source is deliberately unobserved."""
    try:
        config, state = raw['Config'], raw['State']
        command = profile.get('command', ['python', '-m', 'strategies.hrs.main'])
        if command not in (['python', '-m', 'strategies.hrs.main'], ['python3', '-m', 'strategies.hrs.main']):
            raise ValueError()
        if config['Cmd'] != command or config.get('Entrypoint') != profile.get('entrypoint'):
            raise ValueError()
        root = profile.get('working_dir', '/app')
        if root != '/app' or config.get('WorkingDir') != root:
            raise ValueError()
        env = {}
        for item in config.get('Env', []):
            key, sep, value = item.partition('=')
            if not sep or key in env:
                raise ValueError()
            env[key] = value
        account_mode = configured_account_mode(env)
        if ((profile.get('source_version') == 'hrs_entry_transport_v2' and 'account_mode' not in profile)
            or profile.get('account_mode', 'portfolio_margin') not in ('classic_um', 'portfolio_margin')
            or profile.get('account_mode', 'portfolio_margin') != account_mode):
            raise ValueError()
        # Python startup/import overrides can change the submitted execution namespace.
        if profile.get('pythonpath', '') not in ('', '/app') or env.get('PYTHONPATH', '') != profile.get('pythonpath', ''):
            raise ValueError()
        if any(env.get(k) for k in ('PYTHONHOME', 'PYTHONSTARTUP', 'LD_PRELOAD', 'LD_LIBRARY_PATH')):
            raise ValueError()
        slot = env['HRS_ENTRY_PROTOCOL_SLOT']
        if str(UUID(slot)) != slot:
            raise ValueError()
        account = env.get('TRADE_ACCOUNT_ID', 'default')
        fingerprint = _hash(env['BINANCE_API_KEY'].strip())
        if not env['BINANCE_API_KEY'].strip() or account != profile['account_id'] or fingerprint != profile['credential_fingerprint']:
            raise ValueError()
        source_paths = [PurePosixPath(root + '/' + name) for name in profile['guard_files']]
        protected = source_paths + [PurePosixPath('/app/strategies'), PurePosixPath('/app/shared'), PurePosixPath('/usr'), PurePosixPath('/bin'), PurePosixPath('/lib'), PurePosixPath('/lib64'), PurePosixPath('/etc/ld.so.preload')]
        for mount in raw.get('Mounts', []):
            path = PurePosixPath(mount['Destination'])
            if '..' in path.parts or not path.is_absolute():
                raise ValueError()
            # These fixed mounts are data-only: config_loader/decision_context read
            # YAML with safe_load and version.yaml; neither imports from this folder.
            if str(path) in ('/app/strategies/hrs/config.yaml', '/app/strategies/hrs/tuning_overrides'):
                if (mount.get('Type') != 'bind' or mount.get('RW') is not False
                    or any(path == p or path in p.parents or p in path.parents for p in source_paths)):
                    raise ValueError()
                continue
            if any(path == p or path in p.parents or p in path.parents for p in protected):
                raise ValueError()
        running = state['Running']
        if type(running) is not bool:
            raise ValueError()
        if running and source_hashes != profile['guard_files']:
            raise ValueError()
        identity = raw['Id']
        if not re.fullmatch('[a-f0-9]{64}', identity):
            raise ValueError()
        result = dict(container_id=identity, created_at=raw['Created'], started_at=state['StartedAt'],
            finished_at=state.get('FinishedAt'), running=running,
            healthy=state.get('Health', {}).get('Status', 'none') in ('none', 'healthy'),
            restart_count=raw['RestartCount'], restart_disabled=raw['HostConfig']['RestartPolicy']['Name'] in ('no', ''),
            name=raw.get('Name', '').lstrip('/'), slot_id=slot, account_id=account, account_mode=account_mode,
            credential_fingerprint=fingerprint, image_id=raw['Image'],
            guard_files=source_hashes if running else None, observed_at=observed_at)
        if epoch:
            result.update(host_boot_id=epoch['host_boot_id'], daemon_epoch=epoch['daemon_epoch'])
        return result
    except Exception:
        raise HostAdapterError('runtime does not match reviewed execution profile', phase='runtime_metadata', code='profile_mismatch') from None


def never_started_retirement(raw, *, installed_at):
    """Validate an explicitly selected, permanently disabled created standby."""
    try:
        state, config = raw['State'], raw['Config']
        created = datetime.fromisoformat(raw['Created'].replace('Z', '+00:00'))
        installed = datetime.fromisoformat(installed_at.replace('Z', '+00:00'))
        zero = r'0001-01-01T00:00:00(?:\.0{1,9})?Z'
        if (not re.fullmatch('[a-f0-9]{64}', raw['Id'])
            or config['Cmd'] not in (['python', '-m', 'strategies.hrs.main'], ['python3', '-m', 'strategies.hrs.main'])
            or config.get('Entrypoint') not in (None, []) or config.get('WorkingDir') != '/app'
            or state['Status'] != 'created' or state['Running'] is not False
            or type(raw['RestartCount']) is not int or raw['RestartCount'] != 0
            or raw['HostConfig']['RestartPolicy']['Name'] != 'no'
            or not re.fullmatch(zero, state['StartedAt']) or not re.fullmatch(zero, state['FinishedAt'])
            or created.tzinfo is None or installed.tzinfo is None or created > installed):
            raise ValueError()
        return dict(container_id=raw['Id'], lifecycle='never_started', created_at=raw['Created'],
                    started_at=state['StartedAt'], finished_at=state['FinishedAt'])
    except Exception:
        raise HostAdapterError('never-started retirement unverified', phase='runtime_classification', code='never_started_identity_drift', runtime_id=raw.get('Id') if isinstance(raw, dict) else None) from None


class DockerHost:
    def __init__(self, *, runner=subprocess.run, read_text=None):
        self.runner, self.read_text = runner, read_text

    def inspect_runtimes(self, profile, *, observed_at):
        epoch = host_epoch(runner=self.runner, read_text=self.read_text)
        phase = 'inventory_decode'
        try:
            ids = _run(self.runner, ['docker', 'ps', '-aq', '--no-trunc']).split()
            if not ids:
                return []
            rows = json.loads(_run(self.runner, ['docker', 'inspect', *ids]))
            results = []
            for raw in rows:
                phase = 'runtime_classification'
                config = raw.get('Config', {})
                command = config.get('Cmd')
                entrypoint = config.get('Entrypoint')
                readonly = ((entrypoint in (None, []) and command == ['python', '-m', 'strategies.hrs.acceptance_report', '--interval', '900'])
                    or (entrypoint == ['python'] and command == ['-m', 'strategies.hrs.research_liquidity', '--dsn-env', 'DATABASE_URL', '--sqlite', '/observations/receipts.sqlite']))
                retired = [r for r in profile.get('retired_predecessors', []) if r['container_id'] == raw['Id']]
                if retired and command not in (['python', '-m', 'strategies.hrs.main'], ['python3', '-m', 'strategies.hrs.main']):
                    raise HostAdapterError('retired producer command drift', phase='runtime_classification', code='retired_command_drift', runtime_id=raw.get('Id') if isinstance(raw, dict) else None)
                if readonly:
                    continue
                canonical = command in (['python', '-m', 'strategies.hrs.main'], ['python3', '-m', 'strategies.hrs.main'])
                hrs_looking = 'hrs' in raw.get('Name', '').lower() or 'strategies.hrs' in json.dumps(command)
                if not canonical:
                    if hrs_looking and raw.get('State', {}).get('Running'):
                        raise HostAdapterError('unknown live HRS producer', phase='runtime_classification', code='unknown_live_producer', runtime_id=raw.get('Id') if isinstance(raw, dict) else None)
                    continue
                if retired:
                    if len(retired) != 1:
                        raise HostAdapterError('duplicate retired producer', phase='runtime_classification', code='duplicate_retired_producer', runtime_id=raw.get('Id') if isinstance(raw, dict) else None)
                    lifecycle = retired[0].get('lifecycle', 'stopped')
                    if lifecycle == 'never_started':
                        if retired[0] != never_started_retirement(raw, installed_at=profile['installed_at']):
                            raise HostAdapterError('never-started producer identity drift', phase='runtime_classification', code='never_started_identity_drift', runtime_id=raw.get('Id') if isinstance(raw, dict) else None)
                        continue
                    if lifecycle != 'stopped':
                        raise HostAdapterError('unknown retired lifecycle', phase='runtime_classification', code='unknown_retired_lifecycle', runtime_id=raw.get('Id') if isinstance(raw, dict) else None)
                    def stamp(value):
                        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
                        if result.tzinfo is None:
                            raise ValueError()
                        return result
                    state = raw['State']
                    if (len(retired) != 1 or entrypoint not in (None, []) or state['Running'] is not False
                        or raw['HostConfig']['RestartPolicy']['Name'] != 'no'
                        or stamp(state['FinishedAt']) != stamp(retired[0]['finished_at'])
                        or not stamp(raw['Created']) <= stamp(state['FinishedAt']) <= stamp(profile['installed_at'])):
                        raise HostAdapterError('retired producer no longer closed', phase='runtime_classification', code='retired_not_closed', runtime_id=raw.get('Id') if isinstance(raw, dict) else None)
                    continue
                # Reject unsafe launch metadata before executing the hash collector.
                inspect_runtime(raw, profile, observed_at=observed_at,
                    source_hashes=profile['guard_files'], epoch=epoch)
                hashes = None
                if raw['State']['Running']:
                    # Fixed interpreter program, paths are JSON data; no shell and no user code imports.
                    code = ('import hashlib,json; from pathlib import Path; '
                        'names=json.loads(' + repr(json.dumps(list(profile['guard_files']))) + '); '
                        'print(json.dumps({n:hashlib.sha256((Path("/app")/n).read_bytes()).hexdigest() for n in names}))')
                    phase = 'runtime_hashes'
                    hashes = json.loads(_run(self.runner, ['docker', 'exec', raw['Id'], command[0], '-I', '-S', '-B', '-c', code]))
                results.append(inspect_runtime(raw, profile, observed_at=observed_at, source_hashes=hashes, epoch=epoch))
            return results
        except HostAdapterError as error:
            if error.phase == 'unknown':
                error.phase = phase
            raise
        except Exception:
            raise HostAdapterError('runtime inventory unavailable', phase=phase, code='inventory_unavailable') from None


def quote(value):
    """A PostgreSQL escape string literal; never interpolate it in a shell."""
    if not isinstance(value, str) or '\x00' in value:
        raise HostAdapterError('invalid SQL literal')
    return "E'" + value.replace('\\', '\\\\').replace("'", "''") + "'"


def json_literal(value):
    return quote(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)) + '::jsonb'


def _copy_row_fields(line):
    """解析 COPY TO STDOUT FORMAT csv 的单行 → (marker, payload)。

    CSV 格式恰好 2 字段，首字段非空。任何格式异常都 fail-closed，
    由调用方负责 close() 并向上抛出 HostAdapterError。
    """
    # Python 3.11 的 csv 接受 NUL，PostgreSQL 文本输出不允许该字符。
    if '\x00' in line:
        raise HostAdapterError('copy stream malformed row')
    try:
        fields = next(csv.reader([line], strict=True))
    except Exception as exc:
        raise HostAdapterError('copy stream malformed row') from exc
    if len(fields) != 2 or not fields[0]:
        raise HostAdapterError('copy stream malformed row')
    return fields[0], fields[1]


def _prepare_copy_sql(sql):
    """校验 COPY 必须以 TO STDOUT 结尾，追加 WITH (FORMAT csv)。"""
    statement = sql.strip().rstrip(';').rstrip()
    if not re.search(r'\bto\s+stdout\b\s*$', statement, re.IGNORECASE):
        raise HostAdapterError('copy_sql 必须以 TO STDOUT 结尾')
    return statement + ' WITH (FORMAT csv);'


def _copy_json_payload(payload):
    """解析 COPY 单行 JSONB 载荷，保留 Decimal 精度。"""
    try:
        return json.loads(payload, parse_float=Decimal)
    except Exception as exc:
        raise HostAdapterError('copy stream JSON invalid') from exc


class PsqlSession:
    """Persistent local admin connection; transaction assumes append-only reviewer ACLs.

    SQL arguments are trusted fixed templates. Values must use quote/json_literal.
    stderr is discarded because server diagnostics can contain complete input SQL.
    """
    def __init__(self, *, admin='trading_migration_admin', database='trading_platform', container='trading_system-postgres', timeout=20, popen=subprocess.Popen):
        self.timeout, self._in_transaction = timeout, False
        self._lines = queue.Queue(maxsize=64)
        self._stop = threading.Event()
        self._large_consumed = threading.Event()
        self._process = None
        try:
            self._process = popen(['docker', 'exec', '-i', container, 'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', '-U', admin, '-d', database], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1)
            self._reader = threading.Thread(target=self._read_output, daemon=True)
            self._reader.start()
        except Exception:
            self.close()
            raise HostAdapterError('database session unavailable') from None

    def _enqueue(self, item):
        while not self._stop.is_set():
            try:
                self._lines.put(item, timeout=0.05)
                return
            except queue.Full:
                continue

    def _read_output(self):
        try:
            # stdin 仍按文本写入；stdout 直接限长读取原始字节，避免先分配无界字符串。
            stdout = self._process.stdout
            source = getattr(stdout, 'buffer', stdout)
            while not self._stop.is_set():
                raw = source.readline(_MAX_LINE_BYTES + 1)
                if len(raw) > _MAX_LINE_BYTES:
                    self._enqueue(CopyLimitError('database line limit exceeded'))
                    return
                if not raw.endswith(b'\n'):
                    self._enqueue(HostAdapterError('database session ended'))
                    return
                # 大行交给消费者后再读下一行，避免 64 个接近单行上限的对象同时驻留。
                if len(raw) >= _LARGE_LINE_BYTES:
                    self._large_consumed.clear()
                    self._enqueue(raw)
                    while not self._stop.is_set() and not self._large_consumed.wait(0.05):
                        continue
                else:
                    self._enqueue(raw)
        except Exception:
            self._enqueue(HostAdapterError('database reader failed'))

    def _next_output(self, deadline):
        # 即使队列一直非空（包括结束标记），也不能越过绝对期限。
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HostAdapterError('database output timeout')
        try:
            raw = self._lines.get(timeout=remaining)
        except queue.Empty:
            raise HostAdapterError('database output timeout') from None
        if time.monotonic() >= deadline:
            raise HostAdapterError('database output timeout')
        if isinstance(raw, HostAdapterError):
            raise raw
        if len(raw) >= _LARGE_LINE_BYTES:
            self._large_consumed.set()
        return raw

    def execute(self, sql):
        token = 'hrs_' + uuid4().hex
        begin, end = token + '_begin', token + '_end'
        try:
            self._process.stdin.write('\\echo ' + begin + '\n' + sql.rstrip().rstrip(';') + ';\n\\echo ' + end + '\n')
            self._process.stdin.flush()
            deadline, active, lines = time.monotonic() + self.timeout, False, []
            while True:
                line = self._next_output(deadline).decode('utf-8').rstrip('\r\n')
                if line == begin:
                    active = True
                elif line == end and active:
                    return '\n'.join(lines)
                elif active:
                    lines.append(line)
        except Exception:
            self.close()  # disconnect also rolls back any open transaction
            raise HostAdapterError('database statement failed') from None

    def query_json(self, sql):
        try:
            result = json.loads(self.execute(sql), parse_float=Decimal)
            if not isinstance(result, (dict, list)):
                raise ValueError()
            return result
        except Exception:
            self.close()
            raise HostAdapterError('database JSON result invalid') from None

    def copy_json_stream(self, sql):
        """逐行流式执行 COPY (SELECT marker, to_jsonb(t) ...) TO STDOUT WITH (FORMAT csv)。

        wire format 由本方法统一负责：传入 SQL 规范化后必须以 TO STDOUT 结尾，
        然后追加 WITH (FORMAT csv) 选项。Python 侧用 csv.reader 逐行解析，
        恰好 2 个字段（marker、jsonb 文本）。jsonb 输出不含真实换行，
        故一物理行即一行数据，csv.reader 安全往返。

        CSV 格式（默认逗号分隔、QUOTE_MINIMAL）不会对反斜杠二次转义，
        与 COPY text 格式的反斜杠转义行为不兼容。任何异常/断连均 close()
        并向上抛出，由 publish() 的 fail-closed 兜底。
        """
        token = 'hrs_' + uuid4().hex
        begin, end = token + '_begin', token + '_end'
        try:
            deadline = time.monotonic() + self.timeout
            statement = _prepare_copy_sql(sql)
            self._process.stdin.write('\\echo ' + begin + '\n'
                + statement + '\n'
                + '\\echo ' + end + '\n')
            self._process.stdin.flush()
            begin, end = begin.encode(), end.encode()
            active = False
            total_bytes = total_rows = 0
            while True:
                raw = self._next_output(deadline)
                line = raw.rstrip(b'\r\n')
                if line == begin:
                    active = True
                    continue
                if line == end:
                    if not active:
                        raise HostAdapterError('copy stream never started')
                    return
                if not active:
                    if line:
                        raise HostAdapterError('unexpected output before copy')
                    continue
                total_bytes += len(raw)
                total_rows += 1
                if total_bytes > _MAX_COPY_BYTES:
                    raise CopyLimitError('copy bytes limit exceeded')
                if total_rows > _MAX_COPY_ROWS:
                    raise CopyLimitError('copy rows limit exceeded')
                if not line:
                    continue
                marker, payload = _copy_row_fields(line.decode('utf-8'))
                row = _copy_json_payload(payload)
                if time.monotonic() >= deadline:
                    raise HostAdapterError('database output timeout')
                yield marker, row
        except GeneratorExit:
            # 消费方提前 close() 生成器（仅消费部分行）——必须关闭 psql 进程后重新抛出。
            # 正常迭代完毕（for循环自然耗尽）不会进入此分支，不会误关可复用会话。
            self.close()
            raise
        except HostAdapterError:
            self.close()
            raise
        except Exception:
            self.close()
            raise HostAdapterError('database copy stream failed') from None

    @contextmanager
    def transaction(self, account, *, try_lock=False):
        if self._in_transaction:
            raise HostAdapterError('nested transaction forbidden')
        self._in_transaction = True
        entered = False
        try:
            self.execute('BEGIN ISOLATION LEVEL READ COMMITTED')
            self.execute('SET LOCAL ROLE entry_protocol_reviewer')
            self.execute("SET LOCAL lock_timeout='5s'")
            self.execute("SET LOCAL statement_timeout='15s'")
            # Never combine snapshot reads with this statement: lock acquisition may wait.
            fence = 'SELECT %s(hashtextextended(%s,7183))' % (
                'pg_try_advisory_xact_lock' if try_lock else 'pg_advisory_xact_lock', quote(account))
            acquired = self.execute(fence)
            if try_lock and acquired.strip() not in ('t', 'true'):
                # HRS 权益刷新会在自己的事务/会话内持有同一把账户锁；忙时安静退让，
                # 由下一轮定时任务重试，不制造 PostgreSQL ERROR 日志。
                self.execute('ROLLBACK')
                yield False
                return
            entered = True
            yield self
            self.execute('COMMIT')
        except BaseException:
            if entered:
                try:
                    self.execute('ROLLBACK')
                except Exception:
                    self.close()
            raise
        finally:
            self._in_transaction = False

    def close(self):
        process = getattr(self, '_process', None)
        if process is not None:
            self._stop.set()
            self._large_consumed.set()
            try:
                process.stdin.close()
                process.terminate()
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except Exception:
                    pass
            reader = getattr(self, '_reader', None)
            if reader is not None and reader.is_alive():
                reader.join(timeout=0.5)
            self._process = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
