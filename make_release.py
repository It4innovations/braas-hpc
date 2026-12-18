#####################################################################################################################
# Copyright(C) 2011-2026 IT4Innovations National Supercomputing Center, VSB - Technical University of Ostrava
#
# This program is free software : you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
#####################################################################################################################

"""Build the release zip of the add-on.

Writes dist/braas-hpc-v<version>.zip with the folder braas_hpc/ (the add-on sources without caches),
which can be installed in Blender with Edit > Preferences > Add-ons > Install from Disk...
The version is taken from bl_info["version"] in addons/braas_hpc/__init__.py.

Usage:
    python make_release.py [--out dist]
"""

import argparse
import ast
import os
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
ADDON_NAME = "braas_hpc"
ZIP_NAME = "braas-hpc"
ADDON_DIR = os.path.join(ROOT, "addons", ADDON_NAME)


def addon_version():
    """bl_info["version"] of the add-on as "x.y.z"."""
    with open(os.path.join(ADDON_DIR, "__init__.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "bl_info" for t in node.targets):
            return ".".join(str(v) for v in ast.literal_eval(node.value)["version"])
    raise SystemExit("bl_info not found in the add-on")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=os.path.join(ROOT, "dist"), help="output directory of the zip")
    args = parser.parse_args()

    os.makedirs(args.out, exist_ok=True)
    zip_path = os.path.join(args.out, f"{ZIP_NAME}-v{addon_version()}.zip")
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for base, dirs, files in os.walk(ADDON_DIR):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
            for name in sorted(files):
                if name.endswith((".pyc", ".pyo")) or name.startswith("."):
                    continue
                path = os.path.join(base, name)
                z.write(path, os.path.join(ADDON_NAME, os.path.relpath(path, ADDON_DIR)).replace(os.sep, "/"))
                count += 1
    print(f"written {zip_path} ({count} files)")


if __name__ == "__main__":
    main()
