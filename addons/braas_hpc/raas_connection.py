# ##### BEGIN GPL LICENSE BLOCK #####
#
#  This program is free software; you can redistribute it and/or
#  modify it under the terms of the GNU General Public License
#  as published by the Free Software Foundation; either version 3
#  of the License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# ##### END GPL LICENSE BLOCK #####

# (c) IT4Innovations, VSB-TUO

"""SSH connectivity and file transfer for BRaaS-HPC.

This module contains everything the add-on needs to talk to an HPC cluster:

* helpers that compute local / remote job directories,
* ``SSHProcess`` - a small wrapper that keeps a native OpenSSH process alive,
* ``RaasSession`` - a per-scene cache of open SSH connections (Paramiko or
  AsyncSSH), including password / key passphrase / 2FA handling,
* ``ssh_command*`` - run a remote command (optionally through a jump host),
* ``transfer_files*`` - copy job directories to and from the cluster.

Three SSH back-ends are supported and selected per cluster preset
(``preset.raas_ssh_library``):

* ``'PARAMIKO'`` - pure Python, connection kept in ``RaasSession``,
* ``'ASYNCSSH'`` - pure Python (asyncio), connection kept in ``RaasSession``,
* anything else - the system ``ssh`` / ``scp`` executables, relying on the
  user's OpenSSH configuration (``~/.ssh/config``, ssh-agent, ...).
"""

import asyncio
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import warnings
from pathlib import Path

import bpy

from . import raas_pref


#############################################################################
# Quoting of values used in remote shell commands
#############################################################################

def shell_quote(value) -> str:
    """Quote a value as one word for the remote POSIX shell."""
    return shlex.quote(str(value))

def shell_quote_path(path) -> str:
    """Quote a remote path for the POSIX shell, keeping home directory expansion.

    A leading ``~`` / ``~/`` stays unquoted, so the remote shell still expands
    it to the home directory; the rest of the path is quoted.
    """
    p = convert_path_to_linux(path)
    if p == '~':
        return p
    if p.startswith('~/'):
        rest = p[2:]
        return '~/' + shlex.quote(rest) if rest else '~/'
    return shlex.quote(p)

def valid_remote_install_path(path, name):
    """Check a remote install directory: a plain path ('~/...' or absolute) whose
    last component contains ``name`` (e.g. ~/braas-hpc, ~/apps/blender-5.2,
    /path/to/my-blender).

    The install commands delete and recreate this directory, so it must never
    be the home directory or contain shell special characters.
    """
    if not re.fullmatch(r'(~|)(/[A-Za-z0-9_.+-]+)+', path):
        return False
    last = path.rstrip('/').rsplit('/', 1)[-1]
    return name in last.lower() and '..' not in path.split('/')

# Remote paths passed to the system scp ('host:path') cannot be quoted reliably
# (OpenSSH 9+ uses SFTP and takes the path literally, older scp passes it to the
# remote shell), so they are restricted to safe characters instead.
_SAFE_REMOTE_PATH = re.compile(r'^[\w./~+@%-]+$')

def check_safe_remote_path(path) -> str:
    """Return the path if it contains only safe characters, raise ValueError otherwise."""
    p = convert_path_to_linux(path)
    if not _SAFE_REMOTE_PATH.match(p) or '..' in p.split('/'):
        raise ValueError("Unsupported characters in the remote path: %r" % p)
    return p


#############################################################################
# Server host key verification (trust on first use)
#
# Paramiko and AsyncSSH accept the host key of a server on the first
# connection and store it in the add-on known_hosts file (in Blender's config
# directory). Keys from ~/.ssh/known_hosts are trusted as well. Later
# connections are refused if the server presents a different key. The system
# ssh/scp use StrictHostKeyChecking=accept-new with the user's known_hosts.
#############################################################################

def get_known_hosts_file() -> Path:
    """Return the add-on known_hosts file (an empty file is created if missing)."""
    directory = bpy.utils.user_resource('CONFIG', path='braas_hpc', create=True)
    path = Path(directory) / 'known_hosts'
    if not path.exists():
        path.touch()
    return path

def _system_known_hosts_file():
    """Return ~/.ssh/known_hosts if it exists, else None."""
    path = Path('~', '.ssh', 'known_hosts').expanduser()
    return path if path.is_file() else None

def host_key_mismatch_message(host) -> str:
    """Error message for a server whose host key differs from the stored one."""
    return ("Host key verification failed: the host key of '%s' differs from the stored key. "
            "The server may have been reinstalled, or the connection may be intercepted. "
            "If the cluster administrators announced a new host key, remove the lines for '%s' "
            "from %s (or ~/.ssh/known_hosts) and connect again."
            % (host, host, get_known_hosts_file()))

def paramiko_setup_host_keys(client):
    """Set up host key verification of a Paramiko SSHClient (trust on first use).

    An unknown host is accepted and its key is saved to the add-on known_hosts
    file (AutoAddPolicy saves to the file loaded by load_host_keys()); a known
    host with a different key makes connect() raise BadHostKeyException.
    """
    import paramiko

    client.load_system_host_keys()  # ~/.ssh/known_hosts, ignored if missing
    client.load_host_keys(str(get_known_hosts_file()))
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

def _append_known_host(host, port, key):
    """Append an AsyncSSH host key to the add-on known_hosts file."""
    name = host if port in (None, 22) else '[%s]:%d' % (host, port)
    line = name + ' ' + key.export_public_key('openssh').decode().strip()
    known_hosts_file = get_known_hosts_file()
    with open(known_hosts_file, 'a', encoding='utf-8') as f:
        f.write(line + '\n')
    print("BRaaS-HPC: stored the host key of %s (%s) in %s" % (host, key.get_fingerprint(), known_hosts_file))

def asyncssh_host_key_options() -> dict:
    """Return keyword arguments for asyncssh.connect() / connect_ssh() that
    verify the server host key (trust on first use).

    AsyncSSH checks the key against the known hosts; a key that is not trusted
    there is passed to validate_host_public_key(), which accepts and stores it
    only if the host has no stored key yet.
    """
    import asyncssh

    files = [str(get_known_hosts_file())]
    system_file = _system_known_hosts_file()
    if system_file is not None:
        files.insert(0, str(system_file))
    known_hosts = asyncssh.read_known_hosts(files)

    class TofuClient(asyncssh.SSHClient):
        def validate_host_public_key(self, host, addr, port, key):
            host_keys, ca_keys = known_hosts.match(host, addr, port)[:2]
            if host_keys or ca_keys:
                return False  # known host with a different key
            _append_known_host(host, port, key)
            return True

    return {'known_hosts': known_hosts, 'client_factory': TofuClient}

def paramiko_load_private_key(key_file, passphrase=None):
    """Load a private key of any type supported by Paramiko (RSA, ECDSA, Ed25519)."""
    import paramiko

    passphrase = passphrase or None
    if hasattr(paramiko.PKey, 'from_path'):  # Paramiko >= 3.2
        # from_path() needs the passphrase as bytes (a str raises "password must be bytes")
        if isinstance(passphrase, str):
            passphrase = passphrase.encode('utf-8')
        return paramiko.PKey.from_path(key_file, passphrase)

    # Older Paramiko: try the key classes one by one
    last_error = None
    for key_class in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
        try:
            return key_class.from_private_key_file(key_file, passphrase)
        except paramiko.PasswordRequiredException:
            raise
        except Exception as e:
            last_error = e
    raise last_error

def private_key_needs_passphrase(key_file) -> bool:
    """Return True if the private key is encrypted (or cannot be read without a passphrase)."""
    if not key_file:
        return True
    try:
        import paramiko
    except ImportError:
        return True
    try:
        paramiko_load_private_key(key_file, None)
        return False
    except Exception:
        # Encrypted, or unreadable: the dialog / connection reports the problem.
        return True

# Options of the system ssh/scp: accept the key of a new host, refuse a changed key.
SYSTEM_SSH_HOST_KEY_OPTIONS = ['-o', 'StrictHostKeyChecking=accept-new']

# The system ssh runs without a terminal, so it cannot ask for a password or a
# one-time code (2FA, e.g. JUPITER TOTP, Polaris/Aurora MobilePASS+ passcode). With 2FA it
# runs in batch mode: it works over an already open shared connection
# (OpenSSH ControlMaster, Linux/macOS) and fails at once otherwise, instead of
# waiting for input that never comes.
SYSTEM_SSH_2FA_HINT = ("the cluster needs a one-time code (2FA) at login, which the system ssh cannot ask for. "
                       "Select the SSH Library Paramiko or AsyncSSH in the cluster preset, or open a shared "
                       "connection first (OpenSSH ControlMaster/ControlPersist, not available in Windows OpenSSH)")


def _system_ssh_options(use_password_2fa):
    """Extra options of the system ssh: batch mode when the login needs 2FA."""
    return ['-o', 'BatchMode=yes'] if use_password_2fa else []


# Windows OpenSSH fails on the connection to some servers (e.g. JSC JUPITER) with "Corrupted MAC on
# input" before the login, with the default MAC/cipher algorithms. It is not a login problem.
SYSTEM_SSH_MAC_HINT = ("the ssh client failed on the encrypted connection (\"Corrupted MAC on input\", a known "
                       "problem of Windows OpenSSH with some servers, before the login). Select the SSH Library "
                       "Paramiko or AsyncSSH in the cluster preset, or set other algorithms for the host in "
                       "~/.ssh/config, e.g. \"MACs hmac-sha2-512,hmac-sha2-256\" or \"Ciphers aes256-gcm@openssh.com\"")


def _system_ssh_error(message, cmd, options, stderr=b''):
    """Exception for a failed system ssh call (with the 2FA hint in batch mode).

    The last stderr line of ssh (e.g. 'Permission denied (...)') is part of the message.
    """
    reason = ''
    text = stderr.decode(errors='replace') if stderr else ''
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if lines:
        reason = ' (%s)' % lines[-1]
    if 'corrupted mac' in text.lower() or 'message authentication code incorrect' in text.lower():
        return Exception("%s%s: %s" % (message, reason, SYSTEM_SSH_MAC_HINT))
    if 'BatchMode=yes' in options:
        return Exception("%s%s: %s" % (message, reason, SYSTEM_SSH_2FA_HINT))
    return Exception("%s%s: %s" % (message, reason, cmd))


#############################################################################
# Local / remote path helpers
#############################################################################

def is_verbose_debug():
    """Return True when Blender runs with debug value 256 (verbose add-on logging)."""
    return bpy.app.debug_value == 256

def get_ssh_key_file():
    """Return the path of a temporary server key file in the system temp directory."""
    ssh_key_local = Path(tempfile.gettempdir()) / 'server_key'
    return ssh_key_local

def get_cluster_presets():
    """Return cluster presets as items for an ``EnumProperty``."""
    presets = []
    for preset in raas_pref.preferences().cluster_presets:
        presets.append(('%s, %s, %s' % (preset.cluster_name, preset.allocation_name, preset.partition_name), '', ''))
    return presets

def get_pref_storage_dir():
    """Return the local root directory where job data is stored."""
    pref = raas_pref.preferences()
    return pref.raas_job_storage_path

# Local job layout:  <storage>/<job_name>/{in,out,log}

def get_job_local_storage(job_name):
    local_storage = Path(get_pref_storage_dir()) / job_name
    return local_storage

def get_job_local_storage_in(job_name):
    local_storage_in = Path(get_pref_storage_dir()) / job_name / 'in'
    return local_storage_in

def get_job_local_storage_out(job_name):
    local_storage_out = Path(get_pref_storage_dir()) / job_name / 'out'
    return local_storage_out

def get_job_local_storage_log(job_name):
    local_storage_log = Path(get_pref_storage_dir()) / job_name / 'log'
    return local_storage_log

# Remote job layout: paths are relative to the job directory on the cluster,
# so ``job_name`` is not used (kept for a uniform API).

def get_job_remote_storage_in(job_name):
    remote_storage_in = Path('in')
    return remote_storage_in

def get_job_remote_storage(job_name):
    remote_storage_out = Path('.')
    return remote_storage_out

def get_job_remote_storage_out(job_name):
    remote_storage_out = Path('out')
    return remote_storage_out

def get_job_remote_storage_log(job_name):
    remote_storage_log = Path('log')
    return remote_storage_log

def convert_path_to_linux(path) -> str:
    """Convert a (Windows) path to a string with forward slashes."""
    p = str(path)
    return p.replace("\\", "/")

def get_blendfile_fullpath(context):
    """Return the absolute path of the .blend file selected for the new job."""
    path = bpy.path.abspath(context.scene.raas_blender_job_info_new.blendfile_dir) + '/' \
        + context.scene.raas_blender_job_info_new.blendfile
    return path

def get_project_group(context):
    """Return the name of the per-user directory on the cluster.

    Resolution order: ``raas_project_group`` preference, the SSH username of
    the selected cluster preset, the local OS user name. The resolved value
    is stored back into the preference when it was empty.
    """
    pref = raas_pref.preferences()
    project_group = pref.raas_project_group
    if len(project_group) == 0:
        if context.scene.raas_cluster_presets_index > -1 and len(pref.cluster_presets) > 0:
            preset = pref.cluster_presets[context.scene.raas_cluster_presets_index]
            project_group = preset.raas_da_username

    if len(project_group) == 0:
        import getpass
        project_group = getpass.getuser()

    if len(pref.raas_project_group) == 0:
        pref.raas_project_group = project_group

    return project_group

def get_direct_access_remote_storage(context):
    """Return the remote base directory for jobs:
    ``<cluster storage path>/<project group>/<cluster type>``.
    """
    project_group = get_project_group(context)

    # Cluster specific values are provided by the cluster configuration (raas_config)
    pid_name, pid_queue, pid_dir = context.scene.raas_config_functions.call_get_current_pid_info(context, raas_pref.preferences())
    path = context.scene.raas_config_functions.call_get_da_cluster_path(context, pid_dir, pid_name.lower())

    return path + '/' + project_group + '/' + context.scene.raas_blender_job_info_new.cluster_type.lower()

def CmdCreateProjectGroupFolder(context):
    """Return the remote shell command that creates the job base directory."""
    cmd = 'mkdir -p ' + shell_quote_path(get_direct_access_remote_storage(context))
    return cmd


#############################################################################
# Native OpenSSH process wrapper
#############################################################################

class SSHProcess:
    """
    Base class for SSH process management using native OpenSSH.
    Handles process lifecycle, monitoring, and automatic restart.

    Subclasses implement ``_build_cmd()`` (and optionally ``_is_healthy()``).
    A background watcher thread periodically reads the process output and,
    when ``auto_restart`` is enabled, restarts the process if it died.
    """
    def __init__(
        self,
        user_host: str,
        identity_file: str | None = None,
        auto_restart: bool = True,
        check_interval_sec: float = 5.0,
        ssh_path: str | None = None,
        extra_ssh_opts: list[str] | None = None
    ):
        self.user_host = user_host
        self.identity_file = identity_file
        self.auto_restart = auto_restart
        self.check_interval_sec = check_interval_sec
        self.ssh_path = ssh_path or shutil.which("ssh") or "ssh"
        self.extra_ssh_opts = extra_ssh_opts or []

        self._proc: subprocess.Popen | None = None
        self._watcher: threading.Thread | None = None
        self._stop_evt = threading.Event()

        # Output capture for debugging
        self._stdout_buffer = []
        self._stderr_buffer = []
        self._max_buffer_lines = 100  # Keep last 100 lines

        if not shutil.which(self.ssh_path):
            raise RuntimeError(f"OpenSSH client '{self.ssh_path}' was not found in PATH.")

    def _build_cmd(self) -> list[str]:
        """Build SSH command. Override in subclasses."""
        raise NotImplementedError("Subclasses must implement _build_cmd()")

    def _is_healthy(self) -> bool:
        """Check if the SSH process is healthy. Override in subclasses."""
        if self._proc is None:
            return False
        return self._proc.poll() is None

    def _kill_proc(self):
        """Terminate the SSH process (terminate first, kill if it does not exit)."""
        if self._proc is None:
            return
        try:
            # Capture any remaining output before killing
            if self._proc.poll() is None:
                try:
                    out, err = self._proc.communicate(timeout=0.5)
                    if (out or err) and is_verbose_debug():
                        print(f"SSH process output before termination:\nSTDOUT: {out}\nSTDERR: {err}")
                except subprocess.TimeoutExpired:
                    pass

            # attempt graceful shutdown
            self._proc.terminate()
            try:
                out, err = self._proc.communicate(timeout=2.0)
                if (out or err) and is_verbose_debug():
                    print(f"SSH process final output:\nSTDOUT: {out}\nSTDERR: {err}")
            except subprocess.TimeoutExpired:
                self._proc.kill()
                try:
                    out, err = self._proc.communicate(timeout=0.5)
                    if (out or err) and is_verbose_debug():
                        print(f"SSH process output after kill:\nSTDOUT: {out}\nSTDERR: {err}")
                except:
                    pass
        finally:
            self._proc = None

    def _start_process(self):
        """Start the SSH process. Override in subclasses for custom behavior."""
        if self._proc and self._proc.poll() is None:
            return  # already running

        cmd = self._build_cmd()
        # On Windows, hide the terminal window (CREATE_NO_WINDOW)
        creationflags = 0x08000000 if platform.system() == "Windows" else 0

        if is_verbose_debug():
            print(f"Starting SSH process: {' '.join(cmd)}")

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE,
            bufsize=1,  # Line buffered
            creationflags=creationflags,
            text=True,
        )

        if is_verbose_debug():
            print(f"SSH process started with PID: {self._proc.pid}")

    def _log_output(self, stream_name: str, output: str):
        """Print output with timestamp and keep the last lines in a ring buffer."""
        if not output:
            return

        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        prefix = f"[{timestamp}] [{self.__class__.__name__}] [{stream_name}]"

        for line in output.splitlines():
            if line.strip():
                log_msg = f"{prefix}: {line}"
                print(log_msg)

                # Store in buffer
                if stream_name == "STDOUT":
                    self._stdout_buffer.append(line)
                    if len(self._stdout_buffer) > self._max_buffer_lines:
                        self._stdout_buffer.pop(0)
                else:
                    self._stderr_buffer.append(line)
                    if len(self._stderr_buffer) > self._max_buffer_lines:
                        self._stderr_buffer.pop(0)

    def _read_output(self):
        """Read and print any available output from the process."""
        if not self._proc:
            return

        if platform.system() != "Windows":
            # Unix: use select() for a non-blocking readiness check
            import select
            try:
                readable = []
                if self._proc.stdout:
                    readable.append(self._proc.stdout)
                if self._proc.stderr:
                    readable.append(self._proc.stderr)

                if readable:
                    # Check what's readable with 0 timeout (non-blocking)
                    ready, _, _ = select.select(readable, [], [], 0)

                    for stream in ready:
                        try:
                            line = stream.readline()
                            if line:
                                if stream == self._proc.stdout:
                                    self._log_output("STDOUT", line.rstrip())
                                else:
                                    self._log_output("STDERR", line.rstrip())
                        except:
                            pass
            except:
                pass
        else:
            # Windows: pipes cannot be polled reliably, so just try reading
            # (relies on line buffering; readline() blocks until a line arrives)
            if self._proc.stdout:
                try:
                    line = self._proc.stdout.readline()
                    if line:
                        self._log_output("STDOUT", line.rstrip())
                except:
                    pass

            if self._proc.stderr:
                try:
                    line = self._proc.stderr.readline()
                    if line:
                        self._log_output("STDERR", line.rstrip())
                except:
                    pass

    def _watch_loop(self):
        """Monitor the SSH process and restart if needed (runs in the watcher thread)."""
        while not self._stop_evt.wait(self.check_interval_sec):
            # Read any available output
            self._read_output()

            # Check health and restart only if auto_restart is enabled
            if self.auto_restart:
                if not self._is_healthy():
                    self._restart()

    def _restart(self):
        """Restart the SSH process."""
        print(f"[{self.__class__.__name__}] Restarting SSH process...")
        self._kill_proc()
        try:
            self._start_process()
            print(f"[{self.__class__.__name__}] SSH process restarted successfully")
        except Exception as e:
            print(f"[{self.__class__.__name__}] Failed to restart SSH process: {e}")
            # short backoff loop; avoid excessive logging
            time.sleep(max(self.check_interval_sec, 2.0))

    def start(self):
        """Start the SSH process. Override in subclasses for custom initialization."""
        self._start_process()

        # Start watcher thread for output monitoring and optional auto-restart
        self._stop_evt.clear()
        self._watcher = threading.Thread(target=self._watch_loop, daemon=True)
        self._watcher.start()

    def stop(self):
        """Stop the SSH process and cleanup."""
        self._stop_evt.set()
        if self._watcher and self._watcher.is_alive():
            self._watcher.join(timeout=2.0)
        self._watcher = None
        self._kill_proc()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()

    def __del__(self):
        self.stop()

    def get_stdout(self) -> list[str]:
        """Get captured stdout lines."""
        return self._stdout_buffer.copy()

    def get_stderr(self) -> list[str]:
        """Get captured stderr lines."""
        return self._stderr_buffer.copy()

    def print_status(self):
        """Print current process status and recent output."""
        status = "RUNNING" if self._is_healthy() else "STOPPED"
        print(f"[{self.__class__.__name__}] Status: {status}")
        print(f"[{self.__class__.__name__}] User@Host: {self.user_host}")

        if self._stdout_buffer:
            print(f"[{self.__class__.__name__}] Recent STDOUT (last {len(self._stdout_buffer)} lines):")
            for line in self._stdout_buffer[-10:]:  # Last 10 lines
                print(f"  {line}")

        if self._stderr_buffer:
            print(f"[{self.__class__.__name__}] Recent STDERR (last {len(self._stderr_buffer)} lines):")
            for line in self._stderr_buffer[-10:]:  # Last 10 lines
                print(f"  {line}")


#############################################################################
# SSH session cache (Paramiko / AsyncSSH)
#############################################################################

def _with_kbdint(host_key_options, asyncssh, handler):
    """Connection options with a client class that also answers keyboard-interactive (2FA).

    The class extends the host key verifying client of ``asyncssh_host_key_options()``.
    """
    options = dict(host_key_options)
    options['client_factory'] = _asyncssh_kbdint_client(asyncssh, handler, options.get('client_factory', asyncssh.SSHClient))
    return options


def _asyncssh_kbdint_client(asyncssh, handler, base=None):
    """AsyncSSH client class answering keyboard-interactive challenges (2FA).

    AsyncSSH has no keyboard-interactive callback argument: the answers come
    from the SSHClient class of the connection. ``handler(name, instructions,
    prompts)`` returns the responses, one per (prompt, echo) pair. The key or
    password is still tried first, so servers that ask for the code after the
    key (partial success, e.g. JSC "TOTP Verification code") are supported.
    """
    class KbdintClient(base or asyncssh.SSHClient):
        def kbdint_auth_requested(self):
            return ''  # let the server choose the submethods

        def kbdint_challenge_received(self, name, instructions, lang, prompts):
            return handler(name, instructions, prompts)

    return KbdintClient


class RaasSession:
    """Cache of open SSH connections and the credentials used to open them.

    Connections are stored per server hostname, separately for Paramiko and
    AsyncSSH. ``show_dialog()`` (re)opens a connection when needed and, if a
    password / passphrase / 2FA code is missing, opens the password dialog
    (``wm.raas_password_input``) instead.
    """
    def __init__(self):
        self.paramiko_ssh_clients = {}  # Paramiko SSH clients
        self.asyncssh_ssh_clients = {}  # AsyncSSH clients
        self.ssh_client_type = 'PARAMIKO'  # Default to 'PARAMIKO' or 'ASYNCSSH'

        self.server = None
        self.username = None
        self.key_file = None
        self.key_file_password = None
        self.password = None
        self.password_2fa = None
        self.use_password = None

        # Secrets entered in the password dialog, kept in memory only (never
        # saved): (server, username, use_password) -> password / key passphrase.
        # Used to reconnect without asking again (except for 2FA codes).
        self._secrets = {}

    def remember_secret(self, secret):
        """Remember the password / passphrase of the current server for this Blender session.

        A one-time login password (Polaris/Aurora MobilePASS+ passcode) is never
        remembered: it cannot be used for a second login.
        """
        from . import raas_config  # local import: raas_config imports this module

        if raas_config.one_time_password_for_server(self.server) is not None:
            return
        if secret:
            self._secrets[(self.server, self.username, bool(self.use_password))] = secret

    def forget_secrets(self):
        """Forget all remembered secrets."""
        self._secrets.clear()

    def is_alive(self, server=None, client_type=None):
        """Check if SSH connection is alive for a specific server (supports both Paramiko and AsyncSSH)"""
        if server is None:
            server = self.server

        if client_type is None:
            client_type = self.ssh_client_type

        if client_type == 'PARAMIKO':
            if server not in self.paramiko_ssh_clients:
                return False

            ssh_client = self.paramiko_ssh_clients[server]
            if ssh_client is None:
                return False

            transport = ssh_client.get_transport()
            if transport is None:
                return False

            return transport.is_active()
        elif client_type == 'ASYNCSSH':
            if server not in self.asyncssh_ssh_clients:
                return False

            ssh_client = self.asyncssh_ssh_clients[server]
            if ssh_client is None:
                return False

            # AsyncSSH connection check
            return not ssh_client.is_closed()
        else:
            return False

    def paramiko_is_alive(self, server=None):
        """Check if Paramiko SSH connection is alive for a specific server (legacy method)"""
        return self.is_alive(server, client_type='PARAMIKO')

    def close(self, server=None, client_type=None):
        """Close SSH connection for a specific server or all servers (supports both Paramiko and AsyncSSH)"""
        if client_type is None:
            client_type = self.ssh_client_type

        if client_type == 'PARAMIKO':
            if server is None:
                # Close all connections
                for ssh_client in self.paramiko_ssh_clients.values():
                    if ssh_client is not None:
                        ssh_client.close()
                self.paramiko_ssh_clients.clear()
            else:
                # Close specific server connection
                if server in self.paramiko_ssh_clients:
                    ssh_client = self.paramiko_ssh_clients[server]
                    if ssh_client is not None:
                        ssh_client.close()
                    del self.paramiko_ssh_clients[server]
        elif client_type == 'ASYNCSSH':
            if server is None:
                # Close all connections
                for ssh_client in self.asyncssh_ssh_clients.values():
                    if ssh_client is not None:
                        ssh_client.close()
                self.asyncssh_ssh_clients.clear()
            else:
                # Close specific server connection
                if server in self.asyncssh_ssh_clients:
                    ssh_client = self.asyncssh_ssh_clients[server]
                    if ssh_client is not None:
                        ssh_client.close()
                    del self.asyncssh_ssh_clients[server]

    def paramiko_close(self, server=None):
        """Close Paramiko SSH connection for a specific server or all servers (legacy method)"""
        self.close(server, client_type='PARAMIKO')

    def get_ssh(self, server=None, client_type=None):
        """Get SSH client for a specific server (supports both Paramiko and AsyncSSH)"""
        if server is None:
            server = self.server

        if client_type is None:
            client_type = self.ssh_client_type

        if client_type == 'PARAMIKO':
            return self.paramiko_ssh_clients.get(server)
        elif client_type == 'ASYNCSSH':
            return self.asyncssh_ssh_clients.get(server)
        else:
            return None

    def set_ssh(self, ssh, server=None, client_type=None):
        """Set SSH client for a specific server (supports both Paramiko and AsyncSSH)"""
        if server is None:
            server = self.server

        if client_type is None:
            client_type = self.ssh_client_type

        if client_type == 'PARAMIKO':
            self.paramiko_ssh_clients[server] = ssh
        elif client_type == 'ASYNCSSH':
            self.asyncssh_ssh_clients[server] = ssh

    def paramiko_get_ssh(self, server=None):
        """Get Paramiko SSH client for a specific server (legacy method)"""
        return self.get_ssh(server, client_type='PARAMIKO')

    def paramiko_set_ssh(self, ssh, server=None):
        """Set Paramiko SSH client for a specific server (legacy method)"""
        self.set_ssh(ssh, server, client_type='PARAMIKO')

    def check_password(self):
        """Return True if the secret needed for login (password or key passphrase) is known.

        A private key without a passphrase needs no secret.
        """
        if self.use_password:
            return self.password is not None and len(self.password) > 0
        else:
            if self.key_file_password is not None and len(self.key_file_password) > 0:
                return True
            return not private_key_needs_passphrase(self.key_file)

    def paramiko_create_session(self, password, password_2fa=None):
        """Open a Paramiko connection to ``self.server`` and store it in the cache.

        ``password`` is the login password (``use_password``) or the key
        passphrase; ``None`` keeps the already stored value. ``password_2fa``
        is an optional one-time code used for keyboard-interactive auth.
        """
        import paramiko

        class Custom2FASSHClient(paramiko.SSHClient):
            """Custom SSH client that handles 2FA authentication"""

            def __init__(self, password=None, totp_code=None):
                super().__init__()
                self.password = password
                self.totp_code = totp_code

            def _auth(self, username, password, pkey, *args, **kwargs):
                """Override the authentication method to handle 2FA.

                Key login without a TOTP code uses the standard Paramiko
                authentication. Otherwise the first factor (the key, or the
                password) is sent first; when the server then asks for more
                (partial success, e.g. JSC: publickey + "JSC TOTP Verification
                code"), keyboard-interactive authentication follows: password
                prompts get the password, all other prompts (verification code,
                token, unknown) get the TOTP code. Servers that ask for the
                password inside keyboard-interactive (e.g. ALCF Polaris/Aurora:
                "Password:" with the MobilePASS+ passcode) work as well, with a
                clear error when the password / code is rejected.
                """
                if self.totp_code is None and (pkey is not None or password is None):
                    return super()._auth(username, password, pkey, *args, **kwargs)

                transport = self._transport
                if pkey is not None:
                    # Raises AuthenticationException when the key is rejected
                    transport.auth_publickey(username, pkey)
                elif password is not None:
                    try:
                        transport.auth_password(username, password, fallback=False)
                    except paramiko.BadAuthenticationType as e:
                        print("SSH password method not accepted, allowed: %s" % (e.allowed_types,), flush=True)
                        # Password only accepted inside keyboard-interactive
                        if 'keyboard-interactive' not in (e.allowed_types or []):
                            raise
                if transport.is_authenticated():
                    return

                def auth_handler(title, instructions, prompt_list):
                    # The prompts (never the answers) are printed for diagnostics
                    print("SSH keyboard-interactive: title=%r instructions=%r prompts=%r" % (
                        title, instructions, [(p, bool(e)) for p, e in prompt_list]), flush=True)
                    responses = []
                    for prompt_text, echo in prompt_list:
                        prompt_lower = prompt_text.lower()

                        if self.totp_code is None and not echo:
                            # No 2FA code: a hidden prompt can only ask for the password
                            # (e.g. ALCF MobilePASS+ "Passcode:"/"Password:")
                            responses.append(self.password or '')
                        elif any(keyword in prompt_lower for keyword in ['password', 'passphrase']) and not echo:
                            # Password prompt
                            responses.append(self.password or '')
                        else:
                            # 2FA prompt ('verification', 'authenticator', 'token',
                            # 'code', '2fa', 'totp') or unknown prompt
                            responses.append(self.totp_code or '')

                    # Shape of the answers only (length, digits), never their value
                    print("SSH keyboard-interactive answers: %r" % (
                        [(len(r), r.isdigit(), r != r.strip()) for r in responses],), flush=True)
                    return responses

                kind = "2FA" if self.totp_code is not None else "Password"
                print("SSH keyboard-interactive login as %r" % (username,), flush=True)
                try:
                    transport.auth_interactive(username, auth_handler)
                except Exception as auth_ex:
                    print("SSH keyboard-interactive failed: %r" % (auth_ex,), flush=True)
                    raise paramiko.AuthenticationException(
                        f"{kind} authentication failed (wrong or already used code / password?): {auth_ex}")
                if not transport.is_authenticated():
                    raise paramiko.AuthenticationException(f"{kind} authentication failed: the server asks for more")

        if password is not None:
            if self.use_password:
                self.password = password
            else:
                self.key_file_password = password

        if password_2fa is not None and len(password_2fa) > 0:
            self.password_2fa = password_2fa
        else:
            self.password_2fa = None

        ssh = None
        try:
            ssh = Custom2FASSHClient(password=self.password, totp_code=self.password_2fa)
            paramiko_setup_host_keys(ssh)

            if self.use_password:
                # Connect with username + password
                ssh.connect(
                    hostname=self.server,
                    username=self.username,
                    password=self.password,
                    look_for_keys=False,      # don't try ~/.ssh/id_*
                    allow_agent=False         # don't use ssh-agent
                )
            else:
                key = paramiko_load_private_key(self.key_file, self.key_file_password)
                ssh.connect(self.server, username=self.username, pkey=key)

            ssh.get_transport().set_keepalive(30)  # send keepalive every 30s

            # Store the SSH client in the dict with server as key
            self.paramiko_ssh_clients[self.server] = ssh

        except Exception as e:
            self.paramiko_ssh_clients[self.server] = None

            if ssh is not None:
                ssh.close()

            if isinstance(e, paramiko.BadHostKeyException):
                raise Exception(host_key_mismatch_message(self.server))

            raise Exception("paramiko ssh command failed:  %s: %s" % (e.__class__, e))

    async def asyncssh_create_session(self, password, password_2fa=None):
        """Create AsyncSSH session with 2FA support (same arguments as ``paramiko_create_session``)."""
        import asyncssh

        if password is not None:
            if self.use_password:
                self.password = password
            else:
                self.key_file_password = password

        if password_2fa is not None and len(password_2fa) > 0:
            self.password_2fa = password_2fa
        else:
            self.password_2fa = None

        ssh = None
        try:
            # Load client keys if needed (an unencrypted key is passed as a path)
            client_keys = []
            if not self.use_password and self.key_file:
                try:
                    if self.key_file_password is None or len(self.key_file_password) == 0:
                        client_keys = [self.key_file]
                    else:
                        key = asyncssh.read_private_key(self.key_file, passphrase=self.key_file_password)
                        client_keys = [key]
                except Exception as e:
                    raise Exception(f"Failed to load SSH key: {e}")

            # Host key verification (trust on first use)
            host_key_options = asyncssh_host_key_options()

            # Connect to server
            if self.use_password:
                # Handle 2FA with keyboard-interactive auth
                if self.password_2fa:
                    def kbdint_handler(name, instructions, prompts):
                        responses = []
                        for prompt_text, echo in prompts:
                            prompt_lower = prompt_text.lower()
                            if any(keyword in prompt_lower for keyword in ['password', 'passphrase']) and not echo:
                                # Password prompt
                                responses.append(self.password or '')
                            else:
                                # 2FA prompt ('verification', 'authenticator', 'token',
                                # 'code', '2fa', 'totp') or unknown prompt
                                responses.append(self.password_2fa or '')
                        return responses

                    ssh = await asyncssh.connect(
                        self.server,
                        username=self.username,
                        password=self.password,
                        **_with_kbdint(host_key_options, asyncssh, kbdint_handler)
                    )
                else:
                    ssh = await asyncssh.connect(
                        self.server,
                        username=self.username,
                        password=self.password,
                        **host_key_options
                    )
            else:
                # Key-based authentication
                if self.password_2fa:
                    def kbdint_handler(name, instructions, prompts):
                        # Every keyboard-interactive prompt is answered with the 2FA code
                        return [self.password_2fa or '' for _prompt in prompts]

                    ssh = await asyncssh.connect(
                        self.server,
                        username=self.username,
                        client_keys=client_keys,
                        **_with_kbdint(host_key_options, asyncssh, kbdint_handler)
                    )
                else:
                    ssh = await asyncssh.connect(
                        self.server,
                        username=self.username,
                        client_keys=client_keys,
                        **host_key_options
                    )

            # Store the SSH client in the dict with server as key
            self.asyncssh_ssh_clients[self.server] = ssh

        except Exception as e:
            self.asyncssh_ssh_clients[self.server] = None

            if ssh is not None:
                ssh.close()

            if isinstance(e, asyncssh.HostKeyNotVerifiable):
                raise Exception(host_key_mismatch_message(self.server))

            raise Exception("asyncssh ssh command failed:  %s: %s" % (e.__class__, e))

    def _prepare_login(self, server, username, key_file, key_file_password, password, use_password, client_type):
        """Close a dead connection to ``server`` and store the login data for a new one.

        An empty password / passphrase of the preset is replaced by the secret
        remembered from the password dialog (see ``remember_secret``).
        """
        self.close(server, client_type)

        self.server = server
        self.username = username
        self.key_file = key_file
        self.key_file_password = key_file_password
        self.password = password
        self.password_2fa = None
        self.use_password = use_password
        self.ssh_client_type = client_type

        remembered = self._secrets.get((server, username, bool(use_password)))
        if remembered:
            if use_password and not self.password:
                self.password = remembered
            elif not use_password and not self.key_file_password:
                self.key_file_password = remembered

    def _need_dialog(self, use_password_2fa):
        """Return True if the password dialog must be shown before connecting."""
        return use_password_2fa or not self.check_password()

    def _request_password(self):
        """Open the password dialog and abort the current action.

        The dialog creates the session itself; the user then repeats the action.
        """
        bpy.ops.wm.raas_password_input('INVOKE_DEFAULT')
        raise Exception("Password required: enter it in the dialog and repeat the action")

    def show_dialog(self, server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type=None):
        """Ensure an open connection to ``server`` from synchronous code.

        If there is no live connection, the credentials are stored and a new
        session is created. When a secret is missing or 2FA is required, the
        password dialog is opened and an exception is raised (see
        ``_request_password``). Coroutines must use ``ensure_session_async``
        for AsyncSSH instead, so the event loop is never blocked.
        """
        if client_type is None:
            client_type = self.ssh_client_type

        if self.is_alive(server, client_type):
            return

        self._prepare_login(server, username, key_file, key_file_password, password, use_password, client_type)

        if self._need_dialog(use_password_2fa):
            self._request_password()

        if client_type == 'PARAMIKO':
            self.paramiko_create_session(None, None)
        elif client_type == 'ASYNCSSH':
            run_coroutine_sync(lambda: self.asyncssh_create_session(None, None))

    async def ensure_session_async(self, server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='ASYNCSSH'):
        """Async variant of ``show_dialog``: awaits the AsyncSSH connection."""
        if client_type != 'ASYNCSSH':
            self.show_dialog(server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type)
            return

        if self.is_alive(server, client_type):
            return

        self._prepare_login(server, username, key_file, key_file_password, password, use_password, client_type)

        if self._need_dialog(use_password_2fa):
            self._request_password()

        await self.asyncssh_create_session(None, None)


#############################################################################
# Remote command execution
#############################################################################

def _preset_credentials(preset):
    """Return the login data of a cluster preset as a tuple:
    (username, key_file, key_file_password, password, use_password, use_password_2fa).

    Clusters that always require a one-time code (raas_config.Cluster_2fa_prompts,
    e.g. JUPITER) use 2FA even when "Use 2FA" is off. Clusters whose password is a
    one-time passcode (raas_config.Cluster_one_time_passwords, Polaris/Aurora)
    always log in with a password (a stored one is ignored) and are handled like
    2FA, so the password dialog opens at every new connection. The system ssh
    cannot ask for the code (it runs without a terminal): with 2FA it runs in
    batch mode, see ``_system_ssh_options``.
    """
    from . import raas_config  # local import: raas_config imports this module

    one_time = raas_config.one_time_password(preset.cluster_name) is not None
    use_password_2fa = (bool(preset.raas_use_2FA) or one_time
                        or raas_config.two_factor_prompt(preset.cluster_name) is not None)
    return (
        preset.raas_da_username,
        preset.raas_private_key_path,
        preset.raas_private_key_password,
        '' if one_time else preset.raas_da_password,
        bool(preset.raas_da_use_password) or one_time,
        use_password_2fa,
    )

def run_coroutine_sync(make_coro):
    """Run a coroutine to completion from synchronous code and return its result.

    ``make_coro`` is a callable creating the coroutine. The add-on event loop
    (the current loop of the main thread) is used when it is not running, so
    AsyncSSH connections created here stay usable by the add-on's coroutines;
    without a usable loop, a temporary event loop is used.

    Calling this from a running event loop would block it (Blender freezes),
    so it raises RuntimeError instead; coroutines must await the async variant.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("Synchronous SSH call from a running event loop; use the async variant")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None

    if loop is not None and not loop.is_closed():
        return loop.run_until_complete(make_coro())

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(make_coro())
    finally:
        loop.close()

def session_secrets(server, password, key_file_password):
    """Return (password, key passphrase), completed by the secrets the session
    used for ``server`` (e.g. entered in the password dialog)."""
    session = bpy.context.scene.raas_session
    if session.server == server:
        password = password or session.password
        key_file_password = key_file_password or session.key_file_password
    return password, key_file_password

async def _ssh_async(key_file, server, username, command, options=()):
    """Execute a command with the system ``ssh`` executable (async)."""

    if username is None:
        user_server = str(server)
    else:
        user_server = '%s@%s' % (username, server)

    cmd = ['ssh'] + SYSTEM_SSH_HOST_KEY_OPTIONS + list(options)
    if key_file is not None:
        cmd += ['-i', key_file]
    cmd += [user_server, command]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)

    stdout, stderr = await process.communicate()

    if process.returncode != 0:
        if stdout:
            print(f'[stdout]\n{stdout.decode()}')
        if stderr:
            print(f'[stderr]\n{stderr.decode()}')

        raise _system_ssh_error("ssh command failed", cmd, options, stderr)

    return str(stdout.decode())

async def _ssh_async_jump(key_file, server1, server2, username, command, options=()):
    """Execute a command on server2 through the jump host server1 (ProxyJump)
    with the system ``ssh`` executable (async)."""

    if username is None:
        user_server1 = str(server1)
        user_server2 = str(server2)
    else:
        user_server1 = '%s@%s' % (username, server1)
        user_server2 = '%s@%s' % (username, server2)

    cmd = ['ssh'] + list(options)
    if key_file is not None:
        cmd += ['-i', key_file]
    cmd += SYSTEM_SSH_HOST_KEY_OPTIONS + [
        '-J', user_server1,  # ProxyJump through server1
        user_server2,
        command
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    stdout, stderr = await process.communicate()

    if process.returncode != 0:
        if stdout:
            print(f'[stdout]\n{stdout.decode()}')
        if stderr:
            print(f'[stderr]\n{stderr.decode()}')

        raise _system_ssh_error("ssh jump command failed", cmd, options, stderr)

    return str(stdout.decode())

def _ssh_sync(key_file, server, username, command, options=()):
    """Execute a command with the system ``ssh`` executable (blocking)."""

    if username is None:
        user_server = str(server)
    else:
        user_server = '%s@%s' % (username, server)

    cmd = ['ssh'] + list(options)
    if key_file is not None:
        cmd += ['-i', key_file]
    cmd += SYSTEM_SSH_HOST_KEY_OPTIONS + [user_server, command]

    process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, stdout=subprocess.PIPE)
    stdout, stderr = process.communicate()

    if process.returncode != 0:
        if stdout:
            print(str(stdout.decode()))
        if stderr:
            print(str(stderr.decode()))

        raise _system_ssh_error("ssh command failed", cmd, options, stderr)

    return str(stdout.decode())

async def _asyncssh_ssh_async(server, username, key_file, key_file_password, password, use_password, use_password_2fa, command):
    """Execute a command over the cached AsyncSSH connection (async).

    A non-zero exit status is an error only if stderr contains something
    other than a single 'load bsc' line (harmless module-system message on
    some clusters).
    """

    await bpy.context.scene.raas_session.ensure_session_async(server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='ASYNCSSH')

    try:
        # Get the SSH connection from the session
        conn = bpy.context.scene.raas_session.get_ssh(server, client_type='ASYNCSSH')

        if conn is None:
            raise Exception("AsyncSSH connection not available")

        result = await conn.run(command, check=False)

        if result.exit_status != 0 and result.stderr:
            error_lines = result.stderr.strip().split('\n')
            if len(error_lines) > 1 or 'load bsc' not in error_lines[0]:
                raise Exception(result.stderr)

        return result.stdout

    except Exception as e:
        raise Exception("asyncssh ssh command failed: %s: %s" % (e.__class__, e))

def _asyncssh_ssh(server, username, key_file, key_file_password, password, use_password, use_password_2fa, command):
    """Execute a command over the cached AsyncSSH connection (sync wrapper)."""
    return run_coroutine_sync(lambda: _asyncssh_ssh_async(
        server, username, key_file, key_file_password, password, use_password, use_password_2fa, command))

def _paramiko_ssh(server, username, key_file, key_file_password, password, use_password, use_password_2fa, command):
    """Execute a command over the cached Paramiko connection (blocking).

    Any stderr output is an error, except a single 'load bsc' line.
    """

    bpy.context.scene.raas_session.show_dialog(server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='PARAMIKO')

    result = None
    try:
        ssh = bpy.context.scene.raas_session.paramiko_get_ssh(server)
        stdin, stdout, stderr = ssh.exec_command(command)
        result = stdout.readlines()
        error = stderr.readlines()

        if len(error) > 0 and (len(error) > 1 or 'load bsc' not in error[0]):
            raise Exception(str(error))

    except Exception as e:
        raise Exception("paramiko ssh command failed:  %s: %s" % (e.__class__, e))

    return ''.join(result)

async def _asyncssh_ssh_jump_async(server1, server2, username, key_file, key_file_password, password, use_password, use_password_2fa, command):
    """Execute a command on server2 through the jump host server1 with AsyncSSH (async).

    The connection to server1 comes from the session cache; the tunnelled
    connection to server2 is opened for this command only and closed again.
    """
    import asyncssh

    await bpy.context.scene.raas_session.ensure_session_async(server1, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='ASYNCSSH')
    password, key_file_password = session_secrets(server1, password, key_file_password)

    try:
        # Get the SSH connection to the jump host from the session
        jump_conn = bpy.context.scene.raas_session.get_ssh(server1, client_type='ASYNCSSH')

        if jump_conn is None:
            raise Exception("AsyncSSH connection to jump host not available")

        # Load client keys if needed
        client_keys = []
        if not use_password and key_file:
            try:
                if key_file_password:
                    client_keys = [asyncssh.read_private_key(key_file, passphrase=key_file_password)]
                else:
                    client_keys = [asyncssh.read_private_key(key_file)]
            except Exception as e:
                raise Exception(f"Failed to load SSH key: {e}")

        # Connect to target server (server2) through jump host
        if use_password:
            target_conn = await jump_conn.connect_ssh(
                server2,
                username=username,
                password=password,
                **asyncssh_host_key_options()
            )
        else:
            target_conn = await jump_conn.connect_ssh(
                server2,
                username=username,
                client_keys=client_keys,
                **asyncssh_host_key_options()
            )

        # Execute command on target server
        result = await target_conn.run(command, check=False)

        if result.exit_status != 0 and result.stderr:
            error_lines = result.stderr.strip().split('\n')
            if len(error_lines) > 1 or 'load bsc' not in error_lines[0]:
                target_conn.close()
                raise Exception(result.stderr)

        target_conn.close()
        return result.stdout

    except Exception as e:
        if isinstance(e, asyncssh.HostKeyNotVerifiable):
            raise Exception(host_key_mismatch_message(server2))
        raise Exception("asyncssh ssh jump command failed: %s: %s" % (e.__class__, e))

def _asyncssh_ssh_jump(server1, server2, username, key_file, key_file_password, password, use_password, use_password_2fa, command):
    """Execute a command on server2 through the jump host server1 with AsyncSSH (sync wrapper)."""
    return run_coroutine_sync(lambda: _asyncssh_ssh_jump_async(
        server1, server2, username, key_file, key_file_password, password, use_password, use_password_2fa, command))

def _paramiko_ssh_jump(server1, server2, username, key_file, key_file_password, password, use_password, use_password_2fa, command):
    """Execute a command on server2 through the jump host server1 with Paramiko (blocking).

    A ``direct-tcpip`` channel is opened over the cached connection to server1
    and a temporary SSH client to server2 is created on top of it.
    """
    import paramiko

    bpy.context.scene.raas_session.show_dialog(server1, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='PARAMIKO')
    password, key_file_password = session_secrets(server1, password, key_file_password)

    result = None
    ssh_jump = None
    ssh_target = None

    try:
        # Get the SSH connection to the jump host (server1)
        ssh_jump = bpy.context.scene.raas_session.paramiko_get_ssh(server1)

        # Create a transport channel through the jump host to server2
        jump_transport = ssh_jump.get_transport()
        dest_addr = (server2, 22)
        local_addr = ('127.0.0.1', 0)
        jump_channel = jump_transport.open_channel("direct-tcpip", dest_addr, local_addr)

        # Create a new SSH client for the target server (server2)
        ssh_target = paramiko.SSHClient()
        paramiko_setup_host_keys(ssh_target)

        if use_password:
            ssh_target.connect(server2, username=username, password=password, sock=jump_channel)
        else:
            key = paramiko_load_private_key(key_file, key_file_password)
            ssh_target.connect(server2, username=username, pkey=key, sock=jump_channel)

        # Execute the command on server2
        stdin, stdout, stderr = ssh_target.exec_command(command)
        result = stdout.readlines()
        error = stderr.readlines()

        if len(error) > 0 and (len(error) > 1 or 'load bsc' not in error[0]):
            raise Exception(str(error))

        # Close the target connection
        ssh_target.close()

    except Exception as e:
        if ssh_target is not None:
            ssh_target.close()

        if isinstance(e, paramiko.BadHostKeyException):
            raise Exception(host_key_mismatch_message(server2))

        raise Exception("paramiko ssh jump command failed: %s: %s" % (e.__class__, e))

    return ''.join(result)

async def ssh_command(server, command, preset):
    """Run ``command`` on ``server`` with the SSH library selected in ``preset`` (async).

    Returns the command's stdout, or None if ``command`` is None.
    """
    if command is None:
        return None

    username, key_file, key_file_password, password, use_password, use_password_2fa = _preset_credentials(preset)

    if preset.raas_ssh_library == 'ASYNCSSH':
        return await _asyncssh_ssh_async(server, username, key_file, key_file_password, password, use_password, use_password_2fa, command)
    elif preset.raas_ssh_library == 'PARAMIKO':
        return _paramiko_ssh(server, username, key_file, key_file_password, password, use_password, use_password_2fa, command)
    else:
        # System ssh: login data comes from the user's OpenSSH configuration
        return await _ssh_async(None, server, None, command, _system_ssh_options(use_password_2fa))

def ssh_command_sync(server, command, preset):
    """Blocking variant of ``ssh_command``."""
    if command is None:
        return None

    username, key_file, key_file_password, password, use_password, use_password_2fa = _preset_credentials(preset)

    if preset.raas_ssh_library == 'ASYNCSSH':
        return _asyncssh_ssh(server, username, key_file, key_file_password, password, use_password, use_password_2fa, command)
    elif preset.raas_ssh_library == 'PARAMIKO':
        return _paramiko_ssh(server, username, key_file, key_file_password, password, use_password, use_password_2fa, command)
    else:
        return _ssh_sync(None, server, None, command, _system_ssh_options(use_password_2fa))

async def ssh_command_jump(server1, server2, command, preset):
    """Run ``command`` on ``server2`` through the jump host ``server1`` (async)."""
    if command is None:
        return None

    username, key_file, key_file_password, password, use_password, use_password_2fa = _preset_credentials(preset)

    if preset.raas_ssh_library == 'ASYNCSSH':
        return await _asyncssh_ssh_jump_async(server1, server2, username, key_file, key_file_password, password, use_password, use_password_2fa, command)
    elif preset.raas_ssh_library == 'PARAMIKO':
        return _paramiko_ssh_jump(server1, server2, username, key_file, key_file_password, password, use_password, use_password_2fa, command)
    else:
        return await _ssh_async_jump(None, server1, server2, None, command, _system_ssh_options(use_password_2fa))

def ssh_command_sync_jump(server1, server2, command, preset):
    """Blocking variant of ``ssh_command_jump``."""
    if command is None:
        return None

    username, key_file, key_file_password, password, use_password, use_password_2fa = _preset_credentials(preset)

    if preset.raas_ssh_library == 'ASYNCSSH':
        return _asyncssh_ssh_jump(server1, server2, username, key_file, key_file_password, password, use_password, use_password_2fa, command)
    elif preset.raas_ssh_library == 'PARAMIKO':
        return _paramiko_ssh_jump(server1, server2, username, key_file, key_file_password, password, use_password, use_password_2fa, command)
    else:
        return run_coroutine_sync(lambda: _ssh_async_jump(None, server1, server2, None, command, _system_ssh_options(use_password_2fa)))


#############################################################################
# File transfer
#############################################################################

async def _scp_async(key_file, source, destination):
    """Copy files recursively with the system ``scp`` executable (async).

    ``source`` / ``destination`` use scp syntax (``host:path`` for remote).
    """

    cmd = ['scp']
    if key_file is not None:
        cmd += ['-i', key_file]
    cmd += SYSTEM_SSH_HOST_KEY_OPTIONS + [
        '-q',   # quiet
        '-B',   # batch mode (never ask for passwords)
        '-r',   # recursive
        source, destination
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)

    stdout, stderr = await process.communicate()

    if process.returncode != 0:
        if stdout:
            print(f'[stdout]\n{stdout.decode()}')
        if stderr:
            print(f'[stderr]\n{stderr.decode()}')

        if is_verbose_debug():
            raise Exception("scp command failed: %s" % cmd)
        else:
            raise Exception("scp command failed: %s -> %s" % (source, destination))

async def _asyncssh_put_async(server, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination):
    """Upload file(s) recursively over SFTP with AsyncSSH (async)."""

    await bpy.context.scene.raas_session.ensure_session_async(server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='ASYNCSSH')

    try:
        # Get the SSH connection from the session
        conn = bpy.context.scene.raas_session.get_ssh(server, client_type='ASYNCSSH')

        if conn is None:
            raise Exception("AsyncSSH connection not available")

        async with conn.start_sftp_client() as sftp:
            await sftp.put(source, destination, recurse=True, preserve=True)

    except Exception as e:
        raise Exception("asyncssh put command failed: %s: %s" % (e.__class__, e))

def _asyncssh_put(server, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination):
    """Upload file(s) recursively over SFTP with AsyncSSH (sync wrapper)."""
    run_coroutine_sync(lambda: _asyncssh_put_async(
        server, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination))

async def _asyncssh_get_async(server, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination):
    """Download file(s) recursively over SFTP with AsyncSSH (async)."""

    await bpy.context.scene.raas_session.ensure_session_async(server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='ASYNCSSH')

    try:
        # Get the SSH connection from the session
        conn = bpy.context.scene.raas_session.get_ssh(server, client_type='ASYNCSSH')

        if conn is None:
            raise Exception("AsyncSSH connection not available")

        async with conn.start_sftp_client() as sftp:
            await sftp.get(source, destination, recurse=True, preserve=True)

    except Exception as e:
        raise Exception("asyncssh get command failed: %s: %s" % (e.__class__, e))

def _asyncssh_get(server, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination):
    """Download file(s) recursively over SFTP with AsyncSSH (sync wrapper)."""
    run_coroutine_sync(lambda: _asyncssh_get_async(
        server, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination))

def _paramiko_put(server, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination):
    """Upload file(s) recursively with SCP over the cached Paramiko connection (blocking)."""
    from scp import SCPClient

    bpy.context.scene.raas_session.show_dialog(server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='PARAMIKO')

    try:
        ssh = bpy.context.scene.raas_session.paramiko_get_ssh(server)
        scp = SCPClient(ssh.get_transport())
        scp.put(source, recursive=True, remote_path=destination)

    except Exception as e:
        raise Exception("paramiko command failed:  %s: %s" % (e.__class__, e))

def _paramiko_get(server, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination):
    """Download file(s) recursively with SCP over the cached Paramiko connection (blocking)."""
    from scp import SCPClient

    bpy.context.scene.raas_session.show_dialog(server, username, key_file, key_file_password, password, use_password, use_password_2fa, client_type='PARAMIKO')

    try:
        ssh = bpy.context.scene.raas_session.paramiko_get_ssh(server)
        scp = SCPClient(ssh.get_transport())
        scp.get(source, local_path=destination, recursive=True)

    except Exception as e:
        raise Exception("paramiko command failed:  %s: %s" % (e.__class__, e))


async def start_transfer_files(context, job_id: int, token: str) -> None:
    """Start Transfer files (no-op, kept for API compatibility)."""
    return None


async def end_transfer_files(context, fileTransfer, job_id: int, token: str) -> None:
    """End Transfer files (no-op, kept for API compatibility)."""
    return None


async def transfer_files(context, fileTransfer, job_local_dir: str, job_remote_dir: str, job_id: int, token: str, to_cluster) -> None:
    """Copy a job directory between the local storage and the cluster.

    The remote path is ``<direct access remote storage>/<job_remote_dir>``;
    it is created first (``mkdir -p``). ``to_cluster`` selects the direction.
    ``fileTransfer``, ``job_id`` and ``token`` are unused (legacy API).
    """

    prefs = raas_pref.preferences()
    preset = prefs.cluster_presets[bpy.context.scene.raas_cluster_presets_index]

    serverHostname = context.scene.raas_config_functions.call_get_da_server(context)
    cmd = CmdCreateProjectGroupFolder(context)

    await ssh_command(serverHostname, cmd, preset)

    sharedBasepath = get_direct_access_remote_storage(context)

    username, key_file, key_file_password, password, use_password, use_password_2fa = _preset_credentials(preset)

    # Make sure the local target directory exists when downloading
    if not to_cluster:
        job_local_dir_check = Path(job_local_dir)
        job_local_dir_check.mkdir(parents=True, exist_ok=True)

    if preset.raas_ssh_library == 'ASYNCSSH':
        if to_cluster:
            source = job_local_dir
            destination = '%s/%s' % (str(sharedBasepath), job_remote_dir)
            print('copy from %s to server' % (job_local_dir))
            await _asyncssh_put_async(serverHostname, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination)
        else:
            destination = job_local_dir
            source = '%s/%s' % (str(sharedBasepath), job_remote_dir)
            print('copy from server to: %s' % (job_local_dir))
            await _asyncssh_get_async(serverHostname, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination)
    elif preset.raas_ssh_library == 'PARAMIKO':
        # Paramiko/SCP is blocking, run it in a worker thread
        if to_cluster:
            source = job_local_dir
            destination = '%s/%s' % (str(sharedBasepath), job_remote_dir)
            print('copy from %s to server' % (job_local_dir))
            await asyncio.to_thread(_paramiko_put, serverHostname, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination)
        else:
            destination = job_local_dir
            source = '%s/%s' % (str(sharedBasepath), job_remote_dir)
            print('copy from server to: %s' % (job_local_dir))
            await asyncio.to_thread(_paramiko_get, serverHostname, username, key_file, key_file_password, password, use_password, use_password_2fa, source, destination)
    else:
        # System scp: remote paths use the 'host:path' syntax
        remote_path = check_safe_remote_path('%s/%s' % (str(sharedBasepath), job_remote_dir))
        if to_cluster:
            source = job_local_dir
            destination = '%s:%s' % (serverHostname, remote_path)
            print('copy from %s to server' % (job_local_dir))
        else:
            destination = job_local_dir
            source = '%s:%s' % (serverHostname, remote_path)
            print('copy from server to: %s' % (job_local_dir))

        await _scp_async(None, source, destination)


async def transfer_files_to_cluster(context, fileTransfer, job_local_dir: str, job_remote_dir: str, job_id: int, token: str) -> None:
    """Upload a local job directory to the cluster."""

    await transfer_files(context, fileTransfer, job_local_dir, job_remote_dir, job_id, token, True)

async def transfer_files_from_cluster(context, fileTransfer, job_remote_dir: str, job_local_dir: str, job_id: int, token: str) -> None:
    """Download a job directory from the cluster (note the swapped argument order)."""

    await transfer_files(context, fileTransfer, job_local_dir, job_remote_dir, job_id, token, False)
