"""Build "A2A Link.exe": this environment's Python with its own name and icon (Windows).

Task Manager labels a process with the description and icon stored in its executable.
The copy lives in <venv>/app, finds the environment through pyvenv.cfg and runs the
server as one process. Run `python -m balancer.windows_app` to print its path.
"""
import os
import shutil
import struct
import sys
from pathlib import Path

NAME = "A2A Link"
ICON = Path(__file__).parent / "static" / "a2a.ico"
RT_ICON, RT_GROUP_ICON, RT_VERSION = 3, 14, 16
ENGLISH = 1033


def _block(key, value=b"", children=(), text=False):
    """One VS_VERSIONINFO node: length, value length, type, key, value, children."""
    def pad(data):
        return data + b"\0" * (-len(data) % 4)
    head = pad(b"\0" * 6 + (key + "\0").encode("utf-16-le"))
    body = head + value
    for child in children:
        body = pad(body) + child
    return struct.pack("<3H", len(body), len(value) // 2 if text else len(value), text) + body[6:]


def _version_info():
    number = tuple(sys.version_info[:3]) + (0,)
    high, low = number[0] << 16 | number[1], number[2] << 16
    fixed = struct.pack("<13I", 0xFEEF04BD, 0x10000, high, low, high, low, 0x3F, 0, 0x40004, 1, 0, 0, 0)
    version = ".".join(map(str, number))
    # .NET readers ignore every string when FileVersion is missing.
    strings = {"FileVersion": version, "ProductVersion": version, "FileDescription": NAME, "ProductName": NAME, "InternalName": NAME,
               "OriginalFilename": f"{NAME}.exe", "Comments": f"Python {sys.version.split()[0]} runtime"}
    table = _block("040904B0", children=[
        _block(k, (v + "\0").encode("utf-16-le"), text=True) for k, v in strings.items()], text=True)
    return _block("VS_VERSION_INFO", fixed, [
        _block("StringFileInfo", children=[table], text=True),
        _block("VarFileInfo", children=[_block("Translation", struct.pack("<2H", ENGLISH, 1200))], text=True)])


def _brand(exe):
    import win32api
    old = []
    module = win32api.LoadLibraryEx(str(exe), 0, 2)  # LOAD_LIBRARY_AS_DATAFILE
    try:
        for kind in (RT_ICON, RT_GROUP_ICON, RT_VERSION):
            for name in win32api.EnumResourceNames(module, kind):
                old += [(kind, name, lang) for lang in win32api.EnumResourceLanguages(module, kind, name)]
    finally:
        win32api.FreeLibrary(module)

    data = ICON.read_bytes()
    count = struct.unpack_from("<H", data, 4)[0]
    group, new = data[:6], {}
    for i in range(count):
        entry = data[6 + 16 * i:22 + 16 * i]
        size, offset = struct.unpack("<2I", entry[8:])
        new[RT_ICON, i + 1, ENGLISH] = data[offset:offset + size]
        group += entry[:12] + struct.pack("<H", i + 1)
    new[RT_GROUP_ICON, 1, ENGLISH] = group
    new[RT_VERSION, 1, ENGLISH] = _version_info()

    update = win32api.BeginUpdateResource(str(exe), False)
    try:
        for kind, name, lang in old:
            if (kind, name, lang) not in new:
                win32api.UpdateResource(update, kind, name, None, lang)
        for (kind, name, lang), content in new.items():
            win32api.UpdateResource(update, kind, name, content, lang)
    except BaseException:
        win32api.EndUpdateResource(update, True)
        raise
    win32api.EndUpdateResource(update, False)


def ensure_app(venv=None):
    """Return the executable, rebuilding it when Python, the icon or this file is newer."""
    if sys.platform != "win32" or sys.prefix == sys.base_prefix:
        raise RuntimeError("The named app needs Windows and a virtual environment")
    base = Path(sys.base_prefix)
    folder = Path(venv or sys.prefix) / "app"
    exe = folder / f"{NAME}.exe"
    sources = [base / "python.exe", ICON, Path(__file__)]
    if exe.is_file() and exe.stat().st_mtime >= max(p.stat().st_mtime for p in sources):
        return exe
    folder.mkdir(parents=True, exist_ok=True)
    for library in [*base.glob("python3*.dll"), *base.glob("vcruntime*.dll")]:
        shutil.copy2(library, folder)
    draft = folder / f"{NAME}.{os.getpid()}.tmp.exe"
    try:
        shutil.copyfile(base / "python.exe", draft)
        _brand(draft)
        os.replace(draft, exe)
    finally:
        draft.unlink(missing_ok=True)
    return exe


if __name__ == "__main__":
    print(ensure_app())
