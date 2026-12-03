"""检查 README 与 docs 下 markdown 的相对链接是否都指向存在的文件。

不存在则打印清单并以非 0 退出;用于 CI 防止文档引用悬空。
外部链接(http/https/mailto)与纯锚点(#...)跳过。
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")

broken: list[str] = []
files = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]
for md in files:
    if not md.exists():
        continue
    for m in LINK.finditer(md.read_text(encoding="utf-8")):
        target = m.group(1).split("#", 1)[0]
        if not target or target.startswith(("http://", "https://", "mailto:")):
            continue
        if not (md.parent / target).exists():
            broken.append(f"{md.relative_to(ROOT)} -> {target}")

if broken:
    print("BROKEN LINKS:")
    print("\n".join(broken))
    sys.exit(1)
print(f"OK: {len(files)} markdown files checked, all relative links exist")
