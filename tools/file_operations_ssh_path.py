"""File path and descriptor checks run on the SSH executor."""

import json
import os
import posixpath
from typing import NamedTuple


class SSHPathState(NamedTuple):
    path: str
    kind: str
    metadata: tuple[int, int, int, int, int] | None
    read_denied: bool = False
    secret_file: bool = False


def framed_ssh_file_output(ops, snippet: str, *, stdin_data: str | None = None) -> str:
    command = ops._python_snippet_command(snippet, "python3 -I")
    kwargs = {"stdin_data": stdin_data} if stdin_data is not None else {}
    segments, status, reply = ops._fenced_read(command, **kwargs)
    if reply.exit_code != 0 or status != 0 or not segments:
        raise ValueError("The SSH file operation could not verify the inspected path.")
    return segments[0]


def ssh_file_value(ops, expression: str):
    return json.loads(ops._framed_ssh_file_output(SSH_PATH_STATE + f"\nprint(json.dumps({expression}))\n"))


def inspect_ssh_path(ops, path: str, *, protect_read: bool = False) -> SSHPathState:
    """Resolve and inspect a path in the SSH filesystem before a guarded operation."""
    from agent.file_safety import ssh_read_protected_entries  # health: allow PLC0415 -- avoid tools -> agent import cycle

    if not path.startswith(("/", "~")):
        raise ValueError("Cannot determine the absolute SSH path. Use an absolute executor path.")
    protected = ssh_read_protected_entries() if protect_read else None
    try:
        resolved, kind, info, denied, secret = ops._ssh_file_value(f"inspect_path({path!r}, {protected!r})")
        if not isinstance(resolved, str) or not resolved.startswith("/"):
            raise ValueError
        if type(denied) is not bool or type(secret) is not bool:
            raise ValueError
        if kind == "absent" and info is None:
            return SSHPathState(resolved, kind, None, denied, secret)
        if kind not in ("regular", "directory", "special"):
            raise ValueError
        if not isinstance(info, list) or len(info) != 5 or any(type(value) is not int for value in info):
            raise ValueError
        return SSHPathState(resolved, kind, tuple(info), denied, secret)
    except (TypeError, ValueError):
        raise ValueError(f"Could not inspect SSH file state for {path!r}.") from None


def ssh_directory_names(ops, path: str, limit: int | None = None) -> list[str]:
    try:
        entries = ops._ssh_file_value(f"directory_names({path!r}, {limit!r})")
    except ValueError:
        return []
    if not isinstance(entries, list) or not all(isinstance(name, str) and "/" not in name for name in entries):
        return []
    return entries


def unicode_variant_match(ops, path: str, *, ssh_path: bool = False):
    from tools.builtin.files.models import _strip_terminal_fence_leaks, filename_match_key  # health: allow PLC0415 -- avoid cycle with files package

    path_module = posixpath if ssh_path else os.path
    dir_path = path_module.dirname(path) or "."
    filename = path_module.basename(path)
    if not filename:
        return None
    target = filename_match_key(filename)
    if ssh_path:
        entries = ops._ssh_directory_names(dir_path)
    else:
        ls_result = ops._exec(f"ls -1 -- {ops._escape_shell_arg(dir_path)} 2>/dev/null")
        if ls_result.exit_code != 0 or not ls_result.stdout.strip():
            return None
        entries = _strip_terminal_fence_leaks(ls_result.stdout).splitlines()
    candidates = [e for e in entries if e and e != filename and filename_match_key(e) == target]
    if len(candidates) == 1:
        return path_module.join(dir_path, candidates[0]) if dir_path != "." or "/" in path else candidates[0]
    return None


SSH_PATH_STATE = """\
import base64, hashlib, json, os, stat, sys
from contextlib import contextmanager
from pathlib import Path

def resolve(path):
    missing = []
    while True:
        try:
            resolved = str(Path(path).resolve(strict=True))
        except FileNotFoundError:
            # Refuse a dangling link before classifying a path as missing.
            try:
                os.lstat(path)
            except FileNotFoundError:
                parent, name = os.path.split(path)
                if name in ('', '.', '..') or parent == path:
                    raise
                missing.append(name)
                path = parent
                continue
            raise
        if missing and not stat.S_ISDIR(os.stat(resolved).st_mode):
            raise NotADirectoryError(resolved)
        return os.path.join(resolved, *reversed(missing)), bool(missing)

def metadata(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

@contextmanager
def open_regular(path, expected):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or metadata(opened) != expected:
            raise OSError('file changed before opening')
        yield stream
        if metadata(os.fstat(stream.fileno())) != expected or metadata(os.lstat(path)) != expected:
            raise OSError('file changed while open')

def observe(path):
    try:
        original = os.stat(path)
    except FileNotFoundError:
        original = None
    resolved, missing = resolve(path)
    if missing:
        if original is not None:
            raise OSError('path disappeared during resolution')
        return resolved, 'absent', None
    st = os.lstat(resolved)
    info = metadata(st)
    if original is None or metadata(original) != info:
        raise OSError('path changed during resolution')
    if stat.S_ISDIR(st.st_mode):
        return resolved, 'directory', info
    if stat.S_ISLNK(st.st_mode):
        raise OSError('path changed during resolution')
    if not stat.S_ISREG(st.st_mode):
        return resolved, 'special', info
    return resolved, 'regular', info

def read_page(path, expected, offset, end, clamp):
    hasher = hashlib.sha256()
    sample = b''
    pending = b''
    page = []
    line = 1
    last_byte = b''
    size = 0
    with open_regular(path, expected) as stream:
        for chunk in iter(lambda: stream.read(1048576), b''):
            if not sample:
                sample = chunk[:1000]
            hasher.update(chunk)
            size += len(chunk)
            last_byte = chunk[-1:]
            if line > end:
                line += chunk.count(b'\\n')
                continue
            pieces = chunk.split(b'\\n')
            for head in pieces[:-1]:
                if offset <= line <= end:
                    page.append((pending + head)[:clamp] + b'\\n')
                pending = b''
                line += 1
            if offset <= line <= end:
                pending += pieces[-1][:clamp - len(pending)]
        if last_byte not in (b'', b'\\n') and offset <= line <= end:
            page.append(pending + b'\\n')
    return (base64.b64encode(b''.join(page)).decode('ascii'),
            base64.b64encode(sample).decode('ascii'), line - 1,
            last_byte == b'\\n', size, hasher.hexdigest())

def read_bytes(path, expected, maximum):
    with open_regular(path, expected) as stream:
        return base64.b64encode(stream.read(maximum + 1)).decode('ascii')

def read_reference_window(path, expected, start, end, maximum):
    with open_regular(path, expected) as stream:
        sample = stream.read(4096)
        stream.seek(0)
        if start is None:
            data = stream.read(maximum + 1)
        else:
            line = 1
            while line < start:
                chunk = stream.readline(65536)
                if not chunk:
                    break
                if chunk.endswith(b'\\n'):
                    line += 1
            data = bytearray()
            while start <= line <= end and len(data) <= maximum:
                chunk = stream.readline(maximum + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
                line += 1
    return [base64.b64encode(part).decode('ascii') for part in (sample, data)]

def rg_reference_rows(limit):
    import subprocess
    try:
        result = subprocess.run(['rg', '--files', '-0', '.'], capture_output=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    rows = {}
    for raw in result.stdout.split(b'\\x00'):
        if not raw:
            continue
        path = os.fsdecode(raw)
        if os.path.isabs(path) or '..' in path.split('/'):
            continue
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            continue
        parent = os.path.dirname(path)
        while parent not in ('', '.') and len(rows) < limit:
            rows.setdefault(os.path.relpath(parent), None)
            parent = os.path.dirname(parent)
        if len(rows) >= limit:
            break
        rows[os.path.relpath(path)] = info.st_size
    return sorted(rows.items())

def recursive_reference_rows(limit):
    if (rows := rg_reference_rows(limit)) is not None:
        return rows
    rows = []
    for root, directories, files in os.walk('.'):
        directories[:] = sorted(name for name in directories
                                if not name.startswith('.') and name != '__pycache__'
                                and not os.path.islink(os.path.join(root, name)))
        for name in (*directories, *sorted(files)):
            if name.startswith('.'):
                continue
            path = os.path.join(root, name)
            info = os.lstat(path)
            if stat.S_ISDIR(info.st_mode):
                rows.append((os.path.relpath(path), None))
            elif stat.S_ISREG(info.st_mode):
                rows.append((os.path.relpath(path), info.st_size))
            if len(rows) >= limit:
                return rows
    return rows

def reference_directory(path, expected, limit, recursive=False, prefix='', include_hidden=False):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if metadata(os.fstat(fd)) != expected:
            raise OSError('directory changed before opening')
        if recursive:
            os.fchdir(fd)
            rows = recursive_reference_rows(limit)
        else:
            rows = []
            with os.scandir(fd) as entries:
                for entry in entries:
                    if ((not include_hidden and entry.name.startswith('.')) or entry.is_symlink()
                            or not entry.name.lower().startswith(prefix.lower())):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        rows.append((entry.name, None))
                    elif entry.is_file(follow_symlinks=False):
                        rows.append((entry.name, entry.stat(follow_symlinks=False).st_size))
                    if len(rows) >= limit:
                        break
        if metadata(os.fstat(fd)) != expected or metadata(os.lstat(path)) != expected:
            raise OSError('directory changed while open')
        return sorted(rows)
    finally:
        os.close(fd)

def directory_names(path, limit):
    try:
        return sorted(name for name in os.listdir(path) if not name.startswith('.'))[:limit]
    except (FileNotFoundError, NotADirectoryError):
        return []

def policy_path(path):
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path

def policy_key(path):
    text = str(path)
    return text.casefold() if sys.platform in ('darwin', 'win32') else text

def hermes_homes(targets):
    user_home = Path.home()
    suffix = os.environ.get('HERMES_DATA_DIR_SUFFIX', '')
    homes = {user_home / '.hermes', user_home / ('.hermes' + suffix)}
    configured = os.environ.get('HERMES_HOME', '').strip()
    if configured:
        home = Path(os.path.expandvars(configured)).expanduser().absolute()
        homes.add(home)
        if home.parent.name == 'profiles':
            homes.add(home.parent.parent)
    for base in tuple(homes):
        profiles = base / 'profiles'
        try:
            homes.update(entry for entry in profiles.iterdir() if entry.is_dir())
        except OSError:
            pass
        # An execute-only profiles directory can contain a readable named profile.
        for parent in {profiles, policy_path(profiles)}:
            prefix = policy_key(parent).rstrip(os.sep) + os.sep
            for target in targets:
                if policy_key(target).startswith(prefix):
                    homes.add(Path(*target.parts[:len(parent.parts) + 1]))
    return homes

def read_policy(input_path, resolved, protected):
    if not protected:
        return False, False
    files, directories = protected
    targets = {Path(input_path), Path(resolved)}
    target_keys = {policy_key(target) for target in targets}
    secret = False
    for home in hermes_homes(targets):
        if not home.is_dir():
            continue
        dirs = {home, policy_path(home)}
        for target in targets:
            name = target.name.lower()
            is_config = name == 'config.yaml' or name.startswith(('config.yaml.good.', 'config.yaml.corrupt.'))
            parents = {policy_key(parent) for parent in target.parents}
            if is_config and any(policy_key(folder) in parents for folder in dirs):
                secret = True
        for name in files:
            entry = home / name
            if policy_key(entry) in target_keys or policy_key(policy_path(entry)) in target_keys:
                return True, secret
        for name in directories:
            entry = home / name
            blocked = {policy_key(entry), policy_key(policy_path(entry))}
            if any(target == folder or target.startswith(folder.rstrip(os.sep) + os.sep)
                   for folder in blocked for target in target_keys):
                return True, secret
    return False, secret

def inspect_path(path, protected):
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        raise ValueError('SSH path does not resolve to an absolute path')
    state = observe(path)
    return (*state, *read_policy(path, state[0], protected))

"""


def read_inspected_ssh_file(ops, state, offset: int, limit: int):
    """Read the page and digest from the same executor file descriptor."""
    import base64  # health: allow PLC0415 -- keep module top-level string-only until read runs
    import hashlib  # health: allow PLC0415 -- keep module top-level string-only until read runs
    from tools.builtin.files.operations import describe_binary_file  # health: allow PLC0415 -- avoid cycle with files package
    from tools.builtin.files.models import ReadResult, _strip_terminal_fence_leaks  # health: allow PLC0415 -- avoid cycle with files package
    from tools.results import get_max_line_length  # health: allow PLC0415 -- lazy import matches sibling file_operations methods

    if state.kind == "absent":
        return ops._suggest_similar_files(state.path, ssh_path=True)
    if state.kind != "regular" or state.metadata is None:
        return ops._not_regular_error(state.path)
    file_size = state.metadata[2]
    if ops._is_image(state.path):
        return ops._image_redirect_result(file_size)

    end = offset + limit - 1
    clamp = 4 * get_max_line_length() + 1
    try:
        encoded, encoded_sample, total, newline, observed_size, digest = ops._ssh_file_value(
            f"read_page({state.path!r}, {state.metadata!r}, {offset}, {end}, {clamp})")
        if type(total) is not int or type(newline) is not bool or type(observed_size) is not int:
            raise ValueError
        page_bytes = base64.b64decode(encoded, validate=True)
        page = page_bytes.decode("utf-8", "replace")
        sample = base64.b64decode(encoded_sample, validate=True)
        checksum = bytes.fromhex(digest)
        if len(checksum) != hashlib.sha256().digest_size:
            raise ValueError
    except (TypeError, ValueError):
        return ReadResult(error=f"Could not read the inspected SSH file {state.path!r}. Read it again before editing.")
    if ops._is_likely_binary_bytes(sample):
        text = ops._try_read_utf16(state.path, offset, limit, observed_size, ssh_state=state)
        if text is not None:
            return text
        return ReadResult(is_binary=True, file_size=observed_size,
                          error=f"Cannot read binary file '{state.path}' ({describe_binary_file(sample, observed_size)}).")
    display = _strip_terminal_fence_leaks(page)
    read_result = ops._assemble_read_result(
        display, offset=offset, end_line=end, total_lines=total,
        file_size=observed_size, file_ends_with_newline=newline,
    )
    if observed_size == file_size and display == page and page.encode("utf-8") == page_bytes:
        read_result._snapshot = (*state.metadata, checksum)
    return read_result


def read_inspected_ssh_bytes(ops, state, maximum: int):
    """Supply a document extractor with bytes from the inspected regular file."""
    from tools.builtin.files.models import ReadResult  # health: allow PLC0415 -- avoid cycle with files package

    if state.kind != "regular" or state.metadata is None:
        return ops._not_regular_error(state.path)
    file_size = state.metadata[2]
    if file_size > maximum:
        return ReadResult(error=f"SSH file exceeds the {maximum}-byte read limit.", file_size=file_size)
    try:
        encoded = ops._ssh_file_value(f"read_bytes({state.path!r}, {state.metadata!r}, {maximum})")
        if not isinstance(encoded, str):
            raise ValueError
    except (TypeError, ValueError):
        return ReadResult(error=f"Could not read the inspected SSH file {state.path!r}.")
    return ReadResult(base64_content=encoded, file_size=file_size, is_binary=True)


def read_ssh_utf16_output(ops, path: str, offset: int, limit: int, ssh_state: SSHPathState) -> str | None:
    """Read an inspected SSH UTF-16 file through the descriptor checked during inspection."""
    opener = f"open_regular(p, {ssh_state.metadata!r})"
    snippet = SSH_PATH_STATE + (
        "import sys, json, os\n"
        f"p = {path!r}\n"
        f"offset = {int(offset)}\n"
        f"limit = {int(limit)}\n"
        f"MAX = {ops._UTF16_MAX_BYTES}\n"
        f"SAMPLE = {ops._UTF16_SAMPLE_BYTES}\n"
        "try:\n"
        "    size = os.path.getsize(p)\n"
        "    if size > MAX:\n"
        "        print('HERMES_UTF16:NO'); sys.exit(0)\n"
        f"    with {opener} as f:\n"
        "        data = f.read()\n"
        "    sample = data[:SAMPLE]\n"
        "    enc = None\n"
        "    if sample[:2] == b'\\xfe\\xff':\n"
        "        enc = 'utf-16-be'\n"
        "    elif sample[:2] == b'\\xff\\xfe':\n"
        "        enc = 'utf-16-le'\n"
        "    else:\n"
        "        odd = sum(1 for i in range(1, len(sample), 2) if sample[i] == 0)\n"
        "        even = sum(1 for i in range(0, len(sample), 2) if sample[i] == 0)\n"
        "        if even == 0 and odd >= 2:\n"
        "            enc = 'utf-16-le'\n"
        "        elif odd == 0 and even >= 2:\n"
        "            enc = 'utf-16-be'\n"
        "    if enc is None:\n"
        "        print('HERMES_UTF16:NO'); sys.exit(0)\n"
        "    text = data.decode(enc, 'replace')\n"
        "    if text[:1] == '\\ufeff':\n"
        "        text = text[1:]\n"
        "    text = text.replace('\\r\\n', '\\n')\n"
        "    lines = text.split('\\n')\n"
        "    if len(lines) > 1 and lines[-1] == '':\n"
        "        lines.pop()\n"
        "    total = len(lines)\n"
        "    sel = lines[offset - 1: offset - 1 + limit]\n"
        "    out = {'total_lines': total, 'encoding': enc, 'lines': sel}\n"
        "    print('HERMES_UTF16:OK')\n"
        "    print(json.dumps(out, ensure_ascii=True))\n"
        "except Exception:\n"
        "    print('HERMES_UTF16:NO'); sys.exit(0)\n"
    )
    try:
        return ops._framed_ssh_file_output(snippet)
    except ValueError:
        return None


class SSHFileOpsMixin:
    """SSH file-inspection and read-descriptor methods mixed into ShellFileOperations."""

    def _framed_ssh_file_output(self, snippet: str, *, stdin_data: str | None = None) -> str:
        return framed_ssh_file_output(self, snippet, stdin_data=stdin_data)

    def _ssh_file_value(self, expression: str):
        return ssh_file_value(self, expression)

    def _force_sync_cache_paths(self, *paths: str) -> None:
        sm = getattr(getattr(self, "env", None), "_sync_manager", None)
        if sm is not None and any(isinstance(p, str) and ".hermes/cache" in p for p in paths):
            sm.sync(force=True)

    def inspect_ssh_path(self, path: str, *, protect_read: bool = False) -> SSHPathState:
        if path.startswith(("/", "~")):
            self._force_sync_cache_paths(path)
        return inspect_ssh_path(self, path, protect_read=protect_read)

    def read_inspected_ssh_file(self, state: SSHPathState, offset: int, limit: int):
        return read_inspected_ssh_file(self, state, offset, limit)

    def read_inspected_ssh_bytes(self, state: SSHPathState, maximum: int):
        return read_inspected_ssh_bytes(self, state, maximum)

    def _unicode_variant_match(self, path: str, *, ssh_path: bool = False):
        return unicode_variant_match(self, path, ssh_path=ssh_path)

    def _ssh_directory_names(self, path: str, limit: int | None = None) -> list[str]:
        return ssh_directory_names(self, path, limit)
