"""Assemble the operator distribution from application files and pinned Windows wheels."""
import argparse
from email.parser import BytesParser
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile


def build(wheel_dir, destination):
    project = Path(__file__).resolve().parents[1]
    release = project / "tools" / "windows_release"
    runtime = project / "refind"
    assets = sorted(p for p in (runtime / "static").iterdir()
                    if p.suffix in {".html", ".js", ".css", ".svg", ".png", ".webmanifest"})
    wheels = sorted(wheel_dir.glob("*.whl"))
    if not wheels:
        raise ValueError("Supply the resolved Windows x64 CPython 3.12 wheel directory")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    lock = []
    with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
        for source in [*sorted(runtime.glob("*.py")), *assets, runtime / "demo-earbuds.jpg", project / "config.example.toml"]:
            archive.write(source, source.relative_to(project).as_posix())
        archive.write(release / "使用说明.md", "使用说明.md")
        launch = (release / "Launch.cmd").read_text(encoding="ascii")
        archive.writestr("Launch.cmd", launch.replace("\n", "\r\n").encode("ascii"))
        for wheel in wheels:
            with ZipFile(wheel) as dep:
                metadata, = (n for n in dep.namelist() if n.endswith(".dist-info/METADATA"))
                info = BytesParser().parsebytes(dep.read(metadata), headersonly=True)
            lock.append(f"{info['Name']}=={info['Version']} --hash=sha256:{sha256(wheel.read_bytes()).hexdigest()}")
            archive.write(wheel, "wheels/" + wheel.name, compress_type=ZIP_STORED)
        archive.writestr("requirements-win.lock", "\n".join(sorted(lock, key=str.lower)) + "\n")
    temporary.replace(destination)
    print(f"{destination.name}  {sha256(destination.read_bytes()).hexdigest()}  ({len(wheels)} wheels)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel_dir", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    build(args.wheel_dir, args.destination)
