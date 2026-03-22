"""Remote manager for LSL recording infrastructure on a Windows PC."""

import base64
import logging
import socket
import subprocess
import textwrap
import time
from typing import Optional

logger = logging.getLogger(__name__)
if not logger.handlers:
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
    logger.propagate = False

AMP_START_DELAY = 2
LABRECORDER_START_DELAY = 3


class RemoteLSLManager:
    """All-in-one manager for LSL applications on a remote Windows PC.

    Handles starting/stopping AmpServer and LabRecorder via SSH,
    and controlling recordings via LabRecorder's TCP Remote Control Socket.

    Can be used as a context manager::

        with RemoteLSLManager(...) as eeg_pc:
            eeg_pc.start_labrecorder_gui(...)
            eeg_pc.start_recording()
    """

    def __init__(
        self,
        remote_ip: str = "172.17.213.191",
        username: str = "lslrecorder",
        python_exe: str = "python",
        timeout: float = 30.0,
    ) -> None:
        self.remote_ip = remote_ip
        self.username = username
        self.tcp_port: int = 22345
        self.python_exe = python_exe
        self.timeout = timeout
        self._ssh_prefix = ["ssh", f"{self.username}@{self.remote_ip}"]
        self._sock: Optional[socket.socket] = None
        self._amp_started = False
        self._labrecorder_started = False
        self._recording = False

    def __enter__(self) -> "RemoteLSLManager":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop_all_remote_apps()

    # --- Private Helpers ---

    def _run_ssh(
        self, command: str, capture: bool = False, check: bool = False
    ) -> subprocess.CompletedProcess:
        """Executes a command on the remote PC via SSH (through PowerShell)."""
        return subprocess.run(
            self._ssh_prefix + ["powershell", "-Command", command],
            capture_output=capture,
            text=capture,
            check=check,
            timeout=self.timeout,
        )

    def _run_remote_python(
        self, script: str, capture: bool = True
    ) -> subprocess.CompletedProcess:
        """Runs a Python script on the remote PC via SSH.

        Encodes the script as UTF-16LE Base64 and passes it via PowerShell's
        -EncodedCommand to avoid quote mangling through SSH.
        """
        ps_command = f'& "{self.python_exe}" -c "{script}"'
        encoded = base64.b64encode(ps_command.encode("utf-16-le")).decode("ascii")
        return subprocess.run(
            self._ssh_prefix + ["powershell", "-EncodedCommand", encoded],
            capture_output=capture,
            text=capture,
            timeout=self.timeout,
        )

    def _schtask_launch(self, exe_path: str, args_str: str = "") -> bool:
        """Launches an app on the remote interactive desktop via a one-shot scheduled task."""
        ps = f"""
$name = "LSL_$(Get-Random)"
try {{
    Register-ScheduledTask -TaskName $name -Force `
        -Action (New-ScheduledTaskAction -Execute '{exe_path}' -Argument '{args_str}') `
        -Trigger (New-ScheduledTaskTrigger -Once -At (Get-Date)) `
        -Principal (New-ScheduledTaskPrincipal -UserId '{self.username}') | Out-Null
    Start-ScheduledTask -TaskName $name
    Start-Sleep -Milliseconds 500
    Unregister-ScheduledTask -TaskName $name -Confirm:$false | Out-Null
    Write-Output "launched"
}} catch {{
    Write-Error $_.Exception.Message
}}
"""
        encoded = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
        result = subprocess.run(
            self._ssh_prefix + ["powershell", "-EncodedCommand", encoded],
            capture_output=True,
            text=True,
            timeout=self.timeout,
        )
        if "launched" in result.stdout:
            return True
        logger.warning(
            f"Failed to launch via schtask: {(result.stderr or result.stdout).strip()}"
        )
        return False

    # --- SSH Application Launching ---

    def start_ampserver_cli(
        self,
        exe_path: str,
        address: str = "10.10.10.53",
        align_timestamps: bool = True,
        fast_recovery: bool = False,
        start_delay: float = AMP_START_DELAY,
    ) -> None:
        """Starts EGIAmpServerCLI on the remote PC (visible on the remote monitor)."""
        args_str = f"--address {address}"
        if align_timestamps:
            args_str += " --align-timestamps"
        if fast_recovery:
            args_str += " --fast-recovery"

        logger.info(f"Starting remote AmpServer on {self.remote_ip}")
        self._amp_started = self._schtask_launch(exe_path, args_str)
        time.sleep(start_delay)

    def start_labrecorder_gui(
        self,
        exe_path: str,
        config_path: Optional[str] = None,
        start_delay: float = LABRECORDER_START_DELAY,
    ) -> None:
        """Starts the LabRecorder GUI on the remote PC (requires RCSEnabled=1 in config)."""
        logger.info(f"Starting remote LabRecorder GUI on {self.remote_ip}")

        check_path = config_path
        if config_path is None:
            result = self._run_ssh(
                f"Split-Path -Path '{exe_path}'", capture=True, check=True
            )
            check_path = f"{result.stdout.strip()}\\LabRecorder.cfg"

        self._validate_remote_config(check_path)

        args_str = f'-c "{config_path}"' if config_path is not None else ""
        self._labrecorder_started = self._schtask_launch(exe_path, args_str)
        time.sleep(start_delay)

        logger.info("LabRecorder started. Checking remote network for streams")
        self.log_remote_streams()

    def _validate_remote_config(self, config_path: str) -> None:
        """Validates RCSEnabled=1 and auto-detects RCSPort from the remote config."""
        logger.info(f"Validating remote config at {config_path}")

        read_cmd = f"if (Test-Path '{config_path}') {{ Get-Content '{config_path}' }} else {{ exit 2 }}"
        result = self._run_ssh(read_cmd, capture=True)

        if result.returncode == 2:
            raise FileNotFoundError(f"Remote config not found: {config_path}")

        config_text = result.stdout
        if "RCSEnabled=1" not in config_text:
            raise ValueError(
                f"{config_path} does not contain 'RCSEnabled=1' — TCP Remote Control will not work"
            )

        for line in config_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("RCSPort="):
                try:
                    self.tcp_port = int(stripped.split("=", 1)[1])
                    logger.info(f"Auto-detected RCSPort={self.tcp_port}")
                except ValueError:
                    logger.warning(
                        f"Could not parse RCSPort from '{stripped}', using default {self.tcp_port}"
                    )
                break

    # --- Remote Stream Discovery ---

    def log_remote_streams(self, timeout: float = 3.0) -> None:
        """Logs all active LSL streams visible on the remote network."""
        script = textwrap.dedent(
            f"""\
            import sys
            try:
                from mne_lsl.lsl import resolve_streams
                streams = resolve_streams(timeout={timeout})
                print()
                print('=== Detected Remote LSL Streams ===')
                if not streams:
                    print('    (None found on remote network)')
                else:
                    for s in streams:
                        print(f'  - {{s.name}} (Type: {{s.stype}})')
                print('===================================')
                print()
            except ImportError:
                print('WARNING: mne_lsl is not installed on the remote PC. Cannot list streams.')
        """
        )
        result = self._run_remote_python(script)
        if result.stdout:
            for line in result.stdout.splitlines():
                logger.info(line)
        if result.stderr:
            logger.debug(f"Stream check stderr: {result.stderr.strip()}")

    def validate_remote_stream(self, stream_name: str, timeout: float = 5.0) -> bool:
        """Returns True if the named LSL stream is visible on the remote network, False otherwise.

        Requires `mne_lsl` in the `python_exe` environment. Returns False (with a warning)
        if mne_lsl is missing or the remote Python is unreachable.
        """
        logger.info(f"Validating LSL stream '{stream_name}' on {self.remote_ip}")

        script = textwrap.dedent(
            f"""\
            import sys
            try:
                from mne_lsl.lsl import resolve_streams
                streams = resolve_streams(timeout={timeout})
                for s in streams:
                    if s.name == {repr(stream_name)}:
                        sys.exit(0)
                sys.exit(1)
            except ImportError:
                sys.exit(2)
        """
        )
        result = self._run_remote_python(script)

        if result.returncode == 0:
            logger.info(f"Stream '{stream_name}' found")
            return True
        elif result.returncode == 1:
            logger.warning(
                f"Stream '{stream_name}' not found within {timeout}s on {self.remote_ip}"
            )
            return False
        else:
            logger.warning(
                f"Could not validate stream: {result.stderr.strip() or 'mne_lsl missing or Python not found on remote PC'}"
            )
            return False

    # --- SSH Application Shutdown ---

    def _send_remote_ctrl_c(self, process_name: str) -> bool:
        """Sends Ctrl+C to a console app on the remote PC.

        Deploys a Python helper script that uses AttachConsole +
        GenerateConsoleCtrlEvent, then runs it via schtasks in the
        interactive session (required — console signals cannot cross
        session boundaries from Session 0).
        """
        logger.info(f"Sending Ctrl+C to '{process_name}'")

        helper_code = """import ctypes, sys, subprocess
name = sys.argv[1]
r = subprocess.run(["powershell", "-Command", f"(Get-Process -Name '{name}' -ErrorAction SilentlyContinue).Id"], capture_output=True, text=True)
pid_str = r.stdout.strip()
if not pid_str:
    sys.exit(1)
pid = int(pid_str.splitlines()[0])
k = ctypes.windll.kernel32
k.FreeConsole()
if k.AttachConsole(pid):
    k.SetConsoleCtrlHandler(None, True)
    k.GenerateConsoleCtrlEvent(0, 0)
    k.FreeConsole()
else:
    sys.exit(1)
"""
        content_b64 = base64.b64encode(helper_code.encode("utf-8")).decode("ascii")

        ps_deploy = f"""
$pythonExe = "{self.python_exe}"
$scriptDir = Split-Path $pythonExe -Parent
$helperPath = Join-Path $scriptDir "send_ctrl_c.py"
$bytes = [System.Convert]::FromBase64String("{content_b64}")
$content = [System.Text.Encoding]::UTF8.GetString($bytes)
[System.IO.File]::WriteAllText($helperPath, $content)
Write-Output $helperPath
"""
        ps_encoded = base64.b64encode(ps_deploy.encode("utf-16-le")).decode("ascii")
        deploy_result = self._run_ssh(
            f"powershell -EncodedCommand {ps_encoded}", capture=True
        )
        helper_path = deploy_result.stdout.strip()

        if not helper_path or "send_ctrl_c.py" not in helper_path:
            logger.warning(
                f"Failed to deploy Ctrl+C helper: {deploy_result.stderr.strip()}"
            )
            return False

        ok = self._schtask_launch(self.python_exe, f'"{helper_path}" "{process_name}"')
        if not ok:
            logger.warning("Ctrl+C helper failed")
        return ok

    def stop_all_remote_apps(self, ctrl_c_wait: float = 5.0) -> None:
        """Stops AmpServer and LabRecorder on the remote PC.

        Sends Ctrl+C to AmpServer for a clean hardware shutdown, waits for it
        to finalize, then force-kills both apps and closes the TCP socket.
        """
        if not self._amp_started and not self._labrecorder_started:
            logger.info("No apps were started by this manager; nothing to stop")
            return

        if self._recording:
            logger.info("Recording still active, stopping before shutdown")
            self.stop_recording()

        if self._amp_started:
            self._send_remote_ctrl_c("EGIAmpServerCLI")
            logger.info("Waiting for AmpServer to exit")
            deadline = time.monotonic() + ctrl_c_wait
            while time.monotonic() < deadline:
                result = self._run_ssh(
                    "Get-Process -Name 'EGIAmpServerCLI' -ErrorAction SilentlyContinue",
                    capture=True,
                )
                if not result.stdout.strip():
                    logger.info("AmpServer exited cleanly")
                    break
                time.sleep(0.5)
            else:
                logger.warning(f"AmpServer did not exit within {ctrl_c_wait}s")

        if self._labrecorder_started:
            result = self._run_ssh("taskkill /F /IM LabRecorder.exe", capture=True)
            if result.returncode == 0:
                logger.info("Killed LabRecorder")
            else:
                logger.info("LabRecorder already exited")

        if self._amp_started:
            kill_cmd = (
                "$p = Get-Process -Name 'EGIAmpServerCLI' -ErrorAction SilentlyContinue; "
                "if ($p) { Stop-Process -Name 'EGIAmpServerCLI' -Force; echo 'killed' }"
            )
            result = self._run_ssh(kill_cmd, capture=True)
            if "killed" in result.stdout.strip():
                logger.info(f"Force-killed EGIAmpServerCLI on {self.remote_ip}")

        self.disconnect_tcp()
        self._amp_started = False
        self._labrecorder_started = False

    # --- TCP/IP Recording Controls ---

    def _connect_tcp(self) -> None:
        if not self._sock:
            self._sock = socket.create_connection(
                (self.remote_ip, self.tcp_port), timeout=self.timeout
            )

    def _send_cmd(self, cmd: str) -> None:
        self._connect_tcp()
        self._sock.sendall(f"{cmd}\n".encode("utf-8"))

    def update_streams(self) -> None:
        """Refreshes the available streams list in LabRecorder."""
        self._send_cmd("update")

    def select_all(self) -> None:
        """Selects all available streams for recording."""
        self._send_cmd("select all")

    def set_filename(
        self, root_dir: str, template: str, task: str = "", participant: str = ""
    ) -> None:
        """Sets the recording filename. Creates root_dir on the remote PC if it doesn't exist."""
        self._run_ssh(
            f"New-Item -ItemType Directory -Force -Path '{root_dir}'",
            capture=False,
            check=True,
        )

        cmd_parts = [f"filename {{root:{root_dir}}} {{template:{template}}}"]
        if task:
            cmd_parts.append(f"{{task:{task}}}")
        if participant:
            cmd_parts.append(f"{{participant:{participant}}}")

        self._send_cmd(" ".join(cmd_parts))

    def start_recording(self) -> None:
        """Starts recording in LabRecorder."""
        self._send_cmd("start")
        self._recording = True

    def stop_recording(self, finalize_delay: float = 2.0) -> None:
        """Stops recording and waits for LabRecorder to write the XDF footer."""
        self._send_cmd("stop")
        self._recording = False
        time.sleep(finalize_delay)

    def disconnect_tcp(self) -> None:
        """Closes the TCP socket connection to LabRecorder."""
        if self._sock:
            self._sock.close()
            self._sock = None
