"""Build a filtered XMLTV guide from ordered sources; standard library only."""
import csv
import gzip
import json
import os
import re
import shutil
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UTC = timezone.utc


def xmltv_time(value):
    if not value:
        return None
    m = re.fullmatch(r'(\d{14}|\d{12}|\d{10}|\d{8})(?:\s*([+-]\d{4}|Z|UTC|GMT))?', value.strip())
    if not m:
        return None
    digits, zone = m.groups()
    try:
        return datetime.strptime(digits + '0' * (14 - len(digits)) + (zone if zone and zone[0] in '+-' else '+0000'), '%Y%m%d%H%M%S%z').astimezone(UTC)
    except ValueError:
        return None


def download(url, path):
    if not url.startswith(('https://', 'http://')):
        raise ValueError('Only HTTP(S) URLs are supported')
    req = urllib.request.Request(url, headers={'User-Agent': 'Personal-XMLTV-Merger/1.0', 'Accept-Encoding': 'identity'})
    with urllib.request.urlopen(req, timeout=90) as response, path.open('wb') as out:
        shutil.copyfileobj(response, out)


def open_xml(path):
    with path.open('rb') as f:
        is_gzip = f.read(2) == b'\x1f\x8b'
    return gzip.open(path, 'rb') if is_gzip else path.open('rb')


def target_id(source, src_id, wanted):
    mapping = source.get('id_map', {})
    target = mapping.get(src_id)
    if target is None and source.get('match_same_ids', False):
        target = src_id
    return target if target in wanted else None


def parse_source(path, source, wanted, occupied, now, end, spool):
    channels, owners, counts, future_counts = {}, {}, {}, {}
    total = 0
    seen = set()
    with open_xml(path) as xml, spool.open('wb') as out:
        events = ET.iterparse(xml, events=('start', 'end'))
        _, root = next(events)
        if root.tag != 'tv':
            raise ValueError('Not XMLTV: root must be <tv>')
        depth = 1
        for event, elem in events:
            if event == 'start':
                depth += 1
                continue
            if depth == 2:
                if elem.tag == 'channel':
                    sid = elem.get('id', '')
                    tid = target_id(source, sid, wanted)
                    if tid and tid not in occupied:
                        if tid in owners and owners[tid] != sid:
                            raise ValueError(f'Multiple source IDs mapped to {tid!r}')
                        owners[tid] = sid
                        elem.set('id', tid)
                        elem.tail = None
                        channels[tid] = ET.tostring(elem, encoding='utf-8')
                elif elem.tag == 'programme':
                    total += 1
                    sid = elem.get('channel', '')
                    tid = target_id(source, sid, wanted)
                    if tid and owners.get(tid) == sid:
                        start = xmltv_time(elem.get('start'))
                        stop = xmltv_time(elem.get('stop'))
                        if start and start < end and (stop > now if stop else start >= now):
                            key = (tid, start, stop, elem.findtext('title', ''))
                            if key not in seen:
                                seen.add(key)
                                elem.set('channel', tid)
                                elem.tail = None
                                out.write(ET.tostring(elem, encoding='utf-8') + b'\n')
                                counts[tid] = counts.get(tid, 0) + 1
                                if start >= now or (stop and stop > now):
                                    future_counts[tid] = future_counts.get(tid, 0) + 1
                root.remove(elem)
            depth -= 1
    if not total:
        raise ValueError('XMLTV contains no programme records')
    # A stale or empty feed must not replace the last good publication.
    if not counts and source.get('required_matches', False):
        raise ValueError('No current programmes matched the required source')
    return channels, counts


def build(config, wanted, output_dir, now=None):
    now = now or datetime.now(UTC)
    end = now + timedelta(days=int(config.get('days_ahead', 7)))
    if end <= now or not wanted:
        raise ValueError('Positive days_ahead and a non-empty ID list required')
    active = [s for s in config['sources'] if s.get('enabled', True)]
    if not active:
        raise ValueError('No enabled sources')
    names = [s['name'] for s in active]
    if len(set(names)) != len(names):
        raise ValueError('Source names must be unique')
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='epg-', dir=output_dir) as temp:
        work = Path(temp)
        chosen, selected, spools = {}, {}, []
        for i, source in enumerate(active):
            urls = [source['url']] + source.get('fallback_urls', [])
            errors = []
            for url_index, url in enumerate(urls):
                try:
                    raw, spool = work / f'{i}.input', work / f'{i}.programmes'
                    download(url, raw)
                    channels, counts = parse_source(raw, source, wanted, chosen, now, end, spool)
                    break
                except Exception as exc:
                    errors.append(type(exc).__name__ + ': ' + str(exc).split('\n')[0])
                    print(f"{source['name']}: attempt failed ({type(exc).__name__}); trying next URL if configured")
            else:
                raise RuntimeError(f"{source['name']}: all URLs failed: {'; '.join(errors)}")
            if url_index > 0:
                print(f"{source['name']}: fallback URL #{url_index} used")
            for tid, count in counts.items():
                chosen[tid] = (source['name'], count)
                selected[tid] = channels[tid]
            spools.append(spool)
            print(f"{source['name']}: {len(counts)} channels, {sum(counts.values())} programmes")
            raw.unlink()
        if not chosen:
            raise ValueError('No current programmes found; existing EPG kept')

        # Validate against the previous report before replacing either published file.
        # Detailed diagnostics help distinguish missing source data from playlist ID changes.
        previous = output_dir / 'coverage.csv'
        if previous.exists():
            with previous.open(encoding='utf-8-sig', newline='') as f:
                previous_rows = list(csv.DictReader(f))

            previous_covered_all = {
                row['tvg-id']
                for row in previous_rows
                if row['status'] == 'covered'
            }
            previous_covered = previous_covered_all & wanted
            removed_from_playlist = previous_covered_all - wanted
            currently_covered_previous = set(chosen) & previous_covered
            missing_previous = previous_covered - set(chosen)

            threshold = float(config.get('min_previous_coverage_ratio', 0.85))
            required_previous = len(previous_covered) * threshold
            retention_ratio = (
                len(currently_covered_previous) / len(previous_covered)
                if previous_covered else None
            )
            current_coverage_ratio = len(chosen) / len(wanted)

            print('\nCOVERAGE VALIDATION')
            print(f'Playlist IDs:                         {len(wanted)}')
            print(
                f'Currently covered IDs:                {len(chosen)}/{len(wanted)} '
                f'({current_coverage_ratio:.1%})'
            )
            print(f'Previously covered IDs (old report):  {len(previous_covered_all)}')
            print(f'Previous IDs still in playlist:       {len(previous_covered)}')
            print(f'Previous IDs removed from playlist:   {len(removed_from_playlist)}')

            if retention_ratio is None:
                print('Previous coverage retention:          n/a (no previous covered IDs remain in playlist)')
            else:
                print(
                    f'Previous coverage retained:           '
                    f'{len(currently_covered_previous)}/{len(previous_covered)} '
                    f'({retention_ratio:.1%})'
                )
            print(
                f'Required retention:                   {threshold:.0%} '
                f'({required_previous:.1f} IDs)'
            )

            if missing_previous:
                sample_limit = 25
                print(f'Previously covered IDs now missing:   {len(missing_previous)}')
                for channel_id in sorted(missing_previous)[:sample_limit]:
                    print(f'  - {channel_id}')
                if len(missing_previous) > sample_limit:
                    print(f'  ... and {len(missing_previous) - sample_limit} more')
            else:
                print('Previously covered IDs now missing:   0')

            if removed_from_playlist:
                sample_limit = 10
                print(f'Old covered IDs no longer in playlist (sample):')
                for channel_id in sorted(removed_from_playlist)[:sample_limit]:
                    print(f'  - {channel_id}')
                if len(removed_from_playlist) > sample_limit:
                    print(f'  ... and {len(removed_from_playlist) - sample_limit} more')

            if previous_covered and len(currently_covered_previous) < required_previous:
                retained = len(currently_covered_previous)
                ratio_text = f'{retention_ratio:.1%}' if retention_ratio is not None else 'n/a'
                raise ValueError(
                    'Coverage dropped sharply; existing EPG kept. '
                    f'Retained {retained}/{len(previous_covered)} previously covered IDs '
                    f'({ratio_text}); required at least {threshold:.0%}. '
                    'See the missing-ID list above; check source feeds, ID mappings, '
                    'playlist changes, or days_ahead.'
                )

        archive = work / 'merged_epg.xml.gz'
        with archive.open('wb') as raw, gzip.GzipFile(fileobj=raw, mode='wb', mtime=0) as out:
            out.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="Personal EPG Merger">\n')
            for tid in sorted(selected):
                out.write(selected[tid] + b'\n')
            for spool in spools:
                with spool.open('rb') as f:
                    shutil.copyfileobj(f, out)
            out.write(b'</tv>\n')
        if archive.stat().st_size >= 95 * 1024 * 1024:
            raise ValueError('Result too large for GitHub; reduce days_ahead or channel list')
        report = work / 'coverage.csv'
        with report.open('w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['tvg-id', 'status', 'source', 'programmes'])
            for tid in sorted(wanted):
                name, count = chosen.get(tid, ('', 0))
                writer.writerow([tid, 'covered' if count else 'missing', name, count])
        os.replace(archive, output_dir / archive.name)
        os.replace(report, output_dir / report.name)
        print(f'Coverage: {len(chosen)}/{len(wanted)} unique IDs')
        return chosen


def main():
    config = json.loads((ROOT / 'sources.json').read_text(encoding='utf-8-sig'))
    wanted = {line.strip() for line in (ROOT / 'channel_ids.txt').read_text(encoding='utf-8-sig').splitlines() if line.strip()}
    build(config, wanted, ROOT / 'data')


if __name__ == '__main__':
    main()
