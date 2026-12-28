"""Shared bubblewrap policy, independent of controller and toolkits."""
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

def _existing_system_paths() -> list[str]:
    # Deliberately do not bind /home, /root, /mnt, /media, /run or the host cwd.
    candidates = ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"]
    return [path for path in candidates if os.path.exists(path)]


def _nvidia_compute_devices(gpu_uuid: str | None = None) -> list[Path]:
    """Only compute nodes, freshly discovered; never mount the host /dev directory."""
    gpus = sorted(path for path in Path("/dev").glob("nvidia[0-9]*")
                  if path.name[6:].isascii() and path.name[6:].isdigit())
    if gpu_uuid is not None:
        if not re.fullmatch(r'GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', gpu_uuid):
            raise ValueError('gpu_uuid must be a full NVIDIA GPU UUID')
        try:
            result = subprocess.run(['nvidia-smi', '-q', '-x', '-i', gpu_uuid],
                                    capture_output=True, text=True, check=True, timeout=10)
            parsed = ET.fromstring(result.stdout)
            matches = [node for node in parsed.findall('gpu')
                       if (node.findtext('uuid') or '').strip().lower() == gpu_uuid.lower()]
            minor = (matches[0].findtext('minor_number') or '').strip() if len(matches) == 1 else ''
            if not minor.isascii() or not minor.isdigit():
                raise ValueError('configured GPU UUID was not found uniquely')
            selected = Path('/dev/nvidia' + minor)
            gpus = [path for path in gpus if path == selected]
        except (OSError, subprocess.SubprocessError, ET.ParseError) as exc:
            raise OSError(f'cannot resolve configured GPU UUID: {exc}') from exc
    if not gpus:
        raise OSError("GPU access requested but no numbered NVIDIA device nodes are present")
    devices = [Path("/dev/nvidiactl"), Path("/dev/nvidia-uvm"), *gpus]
    for path in devices:
        if path.is_symlink() or not path.is_char_device():
            raise OSError(f"GPU access requires a host NVIDIA character device: {path}")
    return devices


def build_bwrap_command(
    workdir: Path,
    shell_command: str | None,
    *,
    network: bool,
    helper: Path = Path(__file__).with_name("workspace_tools.py"),
    gpu: bool = False,
    kvm: bool = False,
    gpu_uuid: str | None = None,
    folder_plan=None,
) -> list[str]:
    if gpu_uuid is not None and not gpu:
        raise ValueError('gpu_uuid requires GPU access')
    # Both launchers use start_new_session=True. A second setsid inside
    # bwrap would detach the command from our cleanup process group.
    args = [
        "bwrap",
        "--die-with-parent",
        "--unshare-all",
    ]
    if network:
        args.append("--share-net")

    for path in _existing_system_paths():
        args += ["--ro-bind", path, path]

    if network:
        # /etc is read-only, but resolv.conf may point outside it into omitted /run.
        # Share-net includes host loopback, so its stub resolver remains reachable.
        # Bind only the resolved regular file, freshly resolved for each command;
        # never expose the host /run directory or its service sockets.
        resolver = Path("/etc/resolv.conf")
        target = resolver.resolve(strict=True)
        if not target.is_file():
            raise OSError("host /etc/resolv.conf does not resolve to a regular file")
        if target != resolver:
            args += ["--ro-bind", str(target), str(target)]

    args += [
        "--dir", "/opt/pavlusha/bin",
        "--ro-bind", str(helper),
        "/opt/pavlusha/bin/pavlusha-tools",
        "--proc", "/proc",
        "--dev", "/dev",
    ]
    if gpu:
        for path in _nvidia_compute_devices(gpu_uuid):
            args += ["--dev-bind", str(path), str(path)]
    if kvm:
        device = Path('/dev/kvm')
        if device.is_symlink() or not device.is_char_device() or not os.access(device, os.R_OK | os.W_OK):
            raise OSError('KVM access requires a readable and writable host character device: /dev/kvm')
        args += ['--dev-bind', '/dev/kvm', '/dev/kvm']
    args += ["--tmpfs", "/tmp"]
    if folder_plan is None:
        args += ["--bind", str(workdir), "/work"]
    else:
        from .folders import BoundFolderPlan

        if type(folder_plan) is not BoundFolderPlan or Path(folder_plan.root) != workdir:
            raise ValueError("Folder plan does not match workspace")
        if any(workdir.is_relative_to(path) or Path(path).is_relative_to(workdir)
               for path in _existing_system_paths()):
            raise ValueError("Workspace overlaps a shared system directory")
        launcher = str(Path(__file__).with_name("folders.py"))
        args = ["/usr/bin/python3", "-ISB", launcher, folder_plan.to_json(), *args,
                "@pavlusha-folders"]
    args += [
        "--chdir", "/work",
        "--clearenv",
        "--setenv", "HOME", "/work",
        "--setenv", "USER", "worker",
        "--setenv", "LOGNAME", "worker",
        "--setenv", "PATH", "/opt/pavlusha/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "--setenv", "TMPDIR", "/tmp",
        "--setenv", "XDG_CACHE_HOME", "/work/.cache",
        "--setenv", "PIP_CACHE_DIR", "/work/.cache/pip",
        "--setenv", "NPM_CONFIG_CACHE", "/work/.cache/npm",
        "--setenv", "DEBIAN_FRONTEND", "noninteractive",
    ]
    if gpu_uuid is not None:
        args += ['--setenv', 'CUDA_VISIBLE_DEVICES', gpu_uuid]
    if shell_command is None:
        return args
    args += ['/bin/bash', '--noprofile', '--norc', '-o', 'pipefail', '-lc', shell_command]
    return args
