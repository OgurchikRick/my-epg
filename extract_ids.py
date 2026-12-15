"""Run locally: extract IDs only; never upload your private M3U."""
import argparse
import re
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument('playlist', type=Path)
p.add_argument('--output', type=Path, default=Path('channel_ids.txt'))
a = p.parse_args()
ids = set()
for line in a.playlist.read_text(encoding='utf-8-sig').splitlines():
    if line.startswith('#EXTINF:'):
        match = re.search(r'(?<![\w-])tvg-id\s*=\s*"([^"]*)"', line, re.I)
        if match and match[1].strip():
            ids.add(match[1].strip())
if not ids:
    raise SystemExit('No nonempty tvg-id attributes found; output unchanged')
a.output.write_text('\n'.join(sorted(ids)) + '\n', encoding='utf-8')
print(f'{len(ids)} unique IDs -> {a.output}')
