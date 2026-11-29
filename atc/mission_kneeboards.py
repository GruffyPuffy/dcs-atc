"""Pack the generated DCS-ATC kneeboard pages into mission archives."""

from __future__ import annotations

import argparse
import os
import stat
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path


MISSION_KNEEBOARD_DIR = "KNEEBOARD/IMAGES"


def _is_generic_kneeboard_image(path: str) -> bool:
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    return (len(parts) == 3
            and parts[0].casefold() == "kneeboard"
            and parts[1].casefold() == "images")


def pack_mission(mission: Path, images: list[Path]) -> bool:
    """Add or replace project JPGs in one .miz; return whether it changed."""
    sources = {image.name.casefold(): (image.name, image.read_bytes())
               for image in images}
    if not sources:
        raise ValueError("no kneeboard images were supplied")

    mission_stat = mission.stat()
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{mission.name}.", suffix=".tmp", dir=mission.parent)
    os.close(fd)
    temp = Path(temp_name)
    changed = False
    try:
        with zipfile.ZipFile(mission, "r") as source:
            with zipfile.ZipFile(temp, "w") as output:
                output.comment = source.comment
                written_sources: set[str] = set()
                for info in source.infolist():
                    basename = Path(info.filename.replace("\\", "/")).name
                    key = basename.casefold()
                    if _is_generic_kneeboard_image(info.filename) \
                            and key in sources:
                        if key in written_sources:
                            changed = True
                            continue
                        _, payload = sources[key]
                        if source.read(info) != payload:
                            changed = True
                        written_sources.add(key)
                        output.writestr(info, payload)
                    else:
                        output.writestr(info, source.read(info))

                for key, (name, payload) in sources.items():
                    if key in written_sources:
                        continue
                    output.writestr(
                        f"{MISSION_KNEEBOARD_DIR}/{name}", payload,
                        compress_type=zipfile.ZIP_DEFLATED)
                    changed = True

        if not changed:
            return False

        with zipfile.ZipFile(temp, "r") as check:
            bad_member = check.testzip()
            if bad_member is not None:
                raise zipfile.BadZipFile(
                    f"rewritten archive failed CRC check at {bad_member}")

        os.chmod(temp, stat.S_IMODE(mission_stat.st_mode))
        os.utime(temp, ns=(mission_stat.st_atime_ns, mission_stat.st_mtime_ns))
        os.replace(temp, mission)
        return True
    finally:
        temp.unlink(missing_ok=True)


def pack_all(missions_dir: Path, image_dir: Path) -> tuple[int, int, int]:
    """Pack every .miz below missions_dir; return updated/unchanged/failed."""
    images = sorted(image_dir.glob("*.jpg"), key=lambda path: path.name.casefold())
    if not images:
        raise FileNotFoundError(f"no JPG kneeboards found in {image_dir}")
    missions = sorted((path for path in missions_dir.rglob("*")
                       if path.is_file() and path.suffix.casefold() == ".miz"),
                      key=lambda path: str(path).casefold())
    if not missions:
        raise FileNotFoundError(f"no .miz missions found under {missions_dir}")

    updated = unchanged = failures = 0
    for mission in missions:
        try:
            if pack_mission(mission, images):
                updated += 1
                print(f"Updated: {mission}")
            else:
                unchanged += 1
                print(f"Already current: {mission}")
        except (OSError, zipfile.BadZipFile, RuntimeError, ValueError,
                NotImplementedError, zlib.error) as error:
            failures += 1
            print(f"Failed: {mission}: {error}", file=sys.stderr)
    if failures:
        print(f"{updated} updated, {unchanged} already current, "
              f"{failures} failed.", file=sys.stderr)
        return updated, unchanged, failures
    print(f"{updated} updated, {unchanged} already current.")
    return updated, unchanged, failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("missions_dir", type=Path)
    parser.add_argument("image_dir", type=Path)
    args = parser.parse_args()
    try:
        _, _, failures = pack_all(args.missions_dir, args.image_dir)
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError,
            NotImplementedError, zlib.error) as error:
        parser.error(str(error))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
