"""Build the installable bundle from the three public extension files."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parent
target = root / 'AI-Shared-Memory-Claude-1.0.0.mcpb'
with ZipFile(target, 'w', compression=ZIP_DEFLATED) as archive:
    for name in ('manifest.json', 'server/index.js', 'README.md'):
        archive.write(root / name, name)
print(target.name)
