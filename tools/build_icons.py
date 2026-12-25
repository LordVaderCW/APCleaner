"""Render original SVG icons into embedded, DPI-sized Tk images at build time.

Install the optional build tool: python -m pip install --target build/icon-tools resvg-py==0.6.0
The shipped application uses only Tk and the generated Python module.
"""
from pathlib import Path
import base64
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "build" / "icon-tools"))
import resvg_py

PALETTE = {"ink": "#263247", "blue": "#245ce0", "white": "#ffffff", "muted": "#8a93a1"}
SIZES = (16, 20, 24, 28, 32, 40, 48)


def main():
    tree = ET.parse(ROOT / "assets" / "icons.svg")
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    output = ['"""Generated from assets/icons.svg by tools/build_icons.py. Do not edit."""',
              f"SIZES = {SIZES!r}", "IMAGES = {"]
    for symbol in tree.getroot():
        name = symbol.attrib["id"]
        content = "".join(ET.tostring(child, encoding="unicode") for child in symbol)
        for tone, color in PALETTE.items():
            for size in SIZES:
                svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
                       f'viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.7" '
                       'stroke-linecap="round" stroke-linejoin="round">' + content + '</svg>')
                data = resvg_py.svg_to_bytes(svg_string=svg)
                output.append(f"    {(name, tone, size)!r}: {base64.b64encode(data).decode()!r},")
    output.append("}\n")
    (ROOT / "apcleaner" / "icon_data.py").write_text("\n".join(output), encoding="utf-8")
    print(f"Rendered {len(tree.getroot())} SVG icons in {len(SIZES)} sizes and {len(PALETTE)} colors.")


if __name__ == "__main__":
    main()
