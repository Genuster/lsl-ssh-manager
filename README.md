# lsl-ssh-manager

Start and stop LSL recording on a remote PC from your PsychoPy experiment over SSH, without touching the recording PC.

## Requirements

- Both PCs on the same network
- OpenSSH Server installed on the recording PC (see setup below)
- [EGI AmpServer](https://github.com/labstreaminglayer/App-EGIAmpServer/releases) on the recording PC
- [LabRecorder](https://github.com/labstreaminglayer/App-LabRecorder/releases) on the recording PC
- Python venv with `mne_lsl` on the recording PC

## Usage in PsychoPy Builder

Install on the stimulus PC (inside your PsychoPy venv):
```
pip install git+https://github.com/Genuster/lsl-ssh-manager.git
```

Add a Code Component to your experiment.

**Before Experiment:**
```python
import atexit
from lsl_ssh_manager import RemoteLSLManager

eeg_pc = RemoteLSLManager(
    remote_ip="192.168.1.100",       # IP of the recording PC
    username="lslrecorder",           # Windows username on the recording PC
    python_exe=r"C:\Users\lslrecorder\lsl\.venv\Scripts\python.exe",
)
atexit.register(eeg_pc.stop_all_remote_apps)  # ensures cleanup runs even if Escape is pressed
eeg_pc.start_ampserver_cli(r"C:\Users\lslrecorder\lsl\EGI\EGIAmpServerCLI.exe", address="10.10.10.53")
eeg_pc.start_labrecorder_gui(r"C:\Users\lslrecorder\lsl\LabRecorder\LabRecorder.exe", r"C:\Users\lslrecorder\lsl\LabRecorder\LabRecorder.cfg")

# Optional: verify the stream is visible before starting the experiment
# if not eeg_pc.validate_remote_stream("EGINetAmp_51"):
#     eeg_pc.stop_all_remote_apps()
#     core.quit()

eeg_pc.select_all()
eeg_pc.set_filename(root_dir=r"D:\data\my_project", template=r"%p_session1.xdf", participant=expInfo['participant'])
eeg_pc.start_recording()
```

**End Experiment:**
```python
eeg_pc.stop_recording()
eeg_pc.stop_all_remote_apps()
```

## One-time setup

### Recording PC

Install OpenSSH Server from Settings / Apps / Optional Features.

Start it permanently (Admin PowerShell):
```
Start-Service sshd
Set-Service -Name sshd -StartupType 'Automatic'
```

If the recording user is an Administrator, comment out the `Match Group administrators` block at the bottom of `C:\ProgramData\ssh\sshd_config` so that `~/.ssh/authorized_keys` is used.

Create a venv and install `mne_lsl`:
```
python -m venv C:\Users\lslrecorder\lsl\.venv
C:\Users\lslrecorder\lsl\.venv\Scripts\pip install mne_lsl
```

### Stimulus PC

Generate an SSH key with no passphrase:
```
ssh-keygen -t ed25519
```

Copy `C:\Users\<YourUser>\.ssh\id_ed25519.pub` into `C:\Users\lslrecorder\.ssh\authorized_keys` on the recording PC (create the `.ssh` folder and `authorized_keys` file if they don't exist).

Accept the fingerprint once by running `ssh lslrecorder@<Recording_IP>` manually before your first experiment.
