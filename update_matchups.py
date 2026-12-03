"""Verify schedule times and read FOX's weekly featured broadcast assignments."""
import csv
import io
import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
SEASON = 2026
CT = ZoneInfo('America/Chicago')

def fetch(url):
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=25) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code == 404 or attempt == 2:
                raise
        except Exception:
            if attempt == 2:
                raise

def scoreboard(week):
    url = f'https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates={SEASON}&seasontype=2&week={week}&limit=100'
    data = json.loads(fetch(url))
    if data.get('season', {}).get('year') != SEASON or data.get('week', {}).get('number') != week:
        raise ValueError('Score feed returned a different season or week')
    return data.get('events', [])

def team_pair(event):
    competitors = event['competitions'][0]['competitors']
    return tuple(next(c['team'] for c in competitors if c['homeAway'] == side) for side in ('away', 'home'))

def is_fox(event):
    return any('FOX' in b.get('names', []) for b in event['competitions'][0].get('broadcasts', []))

def featured(week, events):
    url = f'https://www.foxsports.com/stories/presspass/fox-nfl-week-{week}-broadcast-assignments'
    try:
        page = fetch(url).decode()
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    # Require the current season in the image URL; FOX reuses story slugs.
    images = sorted(set(re.findall(r'https://statics\.foxsports\.com/[^\s"<>]+\.(?:png|jpg)', page)))
    images = [u for u in images if f'/{SEASON}/' in u and re.search(rf'week[-_]{week}[-_].*announcer', u, re.I)]
    matches = set()
    for image_url in images:
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / 'assignment.png'
            image.write_bytes(fetch(image_url))
            result = subprocess.run(['tesseract', str(image), 'stdout', 'tsv'], capture_output=True, text=True, check=True)
            words = [r for r in csv.DictReader(io.StringIO(result.stdout), delimiter='\t') if r['text'].strip()]
        anchors = [r for r in words if 'BURKHARDT' in r['text'].upper()]
        for anchor in anchors:
            y, h, x = int(anchor['top']), int(anchor['height']), int(anchor['left'])
            band = [r for r in words if abs(int(r['top']) - y) <= max(50, h * 4)]
            if not any('BRADY' in r['text'].upper() for r in band):
                continue
            # Team nicknames are printed to the left of the broadcast crew.
            names = re.sub(r'[^A-Z0-9]', '', ''.join(r['text'].upper() for r in band if int(r['left']) < x))
            for event in events:
                away, home = team_pair(event)
                normalize = lambda s: re.sub(r'[^A-Z0-9]', '', s.upper())
                if is_fox(event) and all(normalize(t['name']) in names for t in (away, home)):
                    matches.add(event['id'])
    selected = [e for e in events if e['id'] in matches]
    if len(selected) > 1:
        raise ValueError('FOX assignment is ambiguous; keeping existing matchup')
    return (selected[0], url) if selected else None

def featured_fallback(week, events):
    """Use the published weekly announcing schedule when FOX's graphic is unavailable."""
    now = datetime.now(CT)
    # Backup source: season-long FOX broadcast crew assignments. The Week N
    # section is isolated to prevent matching another week's featured game.
    blog_url = 'https://tamirmoore.blogspot.com/2026/05/2026-nfl-on-fox-schedule.html'
    try:
        from html import unescape
        blog = unescape(fetch(blog_url).decode('utf-8', errors='replace'))
        blog = re.sub(r'<(script|style)\\b[^>]*>.*?</\\1>', ' ', blog, flags=re.I | re.S)
        blog = re.sub(r'<[^>]+>', ' ', blog)
        blog = re.sub(r'\\s+', ' ', blog)
        headings = list(re.finditer(r'Week\\s+(\\d{1,2})\\s*[—–-]', blog, re.I))
        for i, heading in enumerate(headings):
            if int(heading.group(1)) != week:
                continue
            section = blog[heading.end():headings[i + 1].start() if i + 1 < len(headings) else heading.end() + 1800]
            for event in events:
                if not is_fox(event):
                    continue
                away, home = team_pair(event)
                nicknames = [t['name'].split()[-1] for t in (away, home)]
                for crew in re.finditer(r'Kevin\\s+Burkhardt\\s*[,(/]\\s*Tom\\s+Brady', section, re.I):
                    context = section[max(0, crew.start() - 130):crew.start()]
                    if all(re.search(r'\\b' + re.escape(n) + r'\\b', context, re.I) for n in nicknames):
                        return event, blog_url
    except HTTPError as exc:
        if exc.code != 404:
            raise
    
    url = f'https://awfulannouncing.com/nfl/week-{week}-announcing-schedule-{SEASON}.html'
    try:
        html = fetch(url).decode('utf-8', errors='replace')
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    from html import unescape
    plain = unescape(re.sub(r'<[^>]+>', ' ', re.sub(r'<(script|style)\b[^>]*>.*?</\1>', ' ', html, flags=re.I | re.S)))
    plain = re.sub(r'\s+', ' ', plain)
    if not re.search(r'Kevin\s+Burkhardt', plain, re.I) or not re.search(r'Tom\s+Brady', plain, re.I):
        return None
    matches = []
    for event in events:
        if not is_fox(event):
            continue
        away, home = team_pair(event)
        # Verify both team names and the lead FOX announcers in the same listing.
        nicknames = [t['name'].split()[-1] for t in (away, home)]
        for match in re.finditer(r'Kevin\s+Burkhardt', plain, flags=re.I):
            snippet = plain[max(0, match.start()-450):match.end()+450]
            if re.search(r'Tom\s+Brady', snippet, re.I) and all(re.search(r'\b'+re.escape(n)+r'\b', snippet, re.I) for n in nicknames):
                matches.append(event)
                break
    if len(matches) > 1:
        raise ValueError('Multiple lead FOX matchups found in fallback source')
    return (matches[0], url) if matches else None

def market_featured(week, events):
    """Require confirmation for competing Sunday late FOX broadcasts."""
    candidates = []
    for event in events:
        kickoff = datetime.fromisoformat(event['date'].replace('Z', '+00:00')).astimezone(CT)
        if is_fox(event) and kickoff.weekday() == 6 and 15 <= kickoff.hour < 18:
            candidates.append(event)
    if len(candidates) > 1:
        names = [' at '.join(t['displayName'] for t in team_pair(e)) for e in candidates]
        raise ValueError('Las Vegas FOX market confirmation required: ' + '; '.join(names))
    if len(candidates) == 1:
        return candidates[0], 'ESPN FOX Sunday late window'
    return featured(week, events) or featured_fallback(week, events)

def apply_event(game, event, source=None):
    away, home = team_pair(event)
    kickoff = datetime.fromisoformat(event['date'].replace('Z', '+00:00')).astimezone(CT)
    if kickoff.year not in (SEASON, SEASON + 1):
        raise ValueError('Invalid kickoff year')
    game.update(date=kickoff.strftime('%A, %B ') + str(kickoff.day) + (f', {kickoff.year}' if kickoff.year != SEASON else ''),
                time=kickoff.strftime('%I:%M %p CT').lstrip('0'),
                away=away['displayName'], awayAbbr=away['abbreviation'],
                home=home['displayName'], homeAbbr=home['abbreviation'],
                kickoff=kickoff.isoformat(), announced=True)
    if source:
        game['source'] = source

def main():
    path = ROOT / 'game-of-the-week.json'
    games = json.loads(path.read_text())
    if len(games) != 18 or [g['week'] for g in games] != list(range(1, 19)):
        raise ValueError('Expected the 18 regular season boards')
    now = datetime.now(timezone.utc)
    checked, locked, awaiting, errors = [], [], [], []
    active = []
    for game in games:
        # Saved games are historical once kickoff has passed. FOX removes old
        # assignments, so never fetch or rewrite these boards on later runs.
        if game.get('kickoff'):
            kickoff = datetime.fromisoformat(game['kickoff'].replace('Z', '+00:00'))
        else:
            # Unannounced boards have only a date. Retire them after that day.
            date = game['date']
            if date.count(',') == 1:
                date += f', {SEASON}'
            kickoff = datetime.strptime(date, '%A, %B %d, %Y').replace(hour=23, minute=59, second=59, tzinfo=CT)
        if kickoff.tzinfo is None:
            raise ValueError(f"Week {game['week']}: kickoff must include a timezone")
        if kickoff <= now:
            locked.append(game['week'])
            print(f"Week {game['week']}: preserving historical board")
        elif game.get('manualOverride'):
            print(f"Week {game['week']}: preserving user-confirmed matchup")
        else:
            active.append(game)
    def prepare(week):
        try:
            events = scoreboard(week)
            return events, market_featured(week, events), None
        except Exception as exc:
            return None, None, exc
    with ThreadPoolExecutor(max_workers=4) as pool:
        prepared = list(pool.map(prepare, [g['week'] for g in active]))
    for game, (events, announcement, error) in zip(active, prepared):
        week = game['week']
        try:
            if error:
                raise error
            if announcement:
                apply_event(game, *announcement)
                checked.append(week)
                print(f'Week {week}: verified FOX featured broadcast')
            elif game.get('announced'):
                # Keep the chosen matchup, but follow official flexed kickoff times.
                candidates = [e for e in events if all(t['abbreviation'] == game.get(key) for t, key in zip(team_pair(e), ('awayAbbr', 'homeAbbr'))) and is_fox(e)]
                if len(candidates) > 1:
                    raise ValueError('Existing matchup is ambiguous in the FOX schedule')
                if candidates:
                    apply_event(game, candidates[0])
                    checked.append(week)
                    print(f'Week {week}: verified existing matchup and kickoff')
                else:
                    awaiting.append(week)
                    print(f'Week {week}: awaiting schedule confirmation; preserving saved matchup')
            else:
                awaiting.append(week)
                print(f'Week {week}: awaiting a verified FOX announcement')
        except Exception as exc:
            errors.append({'week': week, 'error': str(exc)})
            print(f'Week {week}: {exc}')
    path.write_text(json.dumps(games, indent=2) + '\n')
    (ROOT / 'matchup-update-status.json').write_text(json.dumps({'checkedAt': now.isoformat(), 'verifiedWeeks': checked, 'lockedWeeks': locked, 'awaitingWeeks': awaiting, 'errors': errors}, indent=2) + '\n')
    if errors:
        raise SystemExit('Some weeks could not be verified; see matchup-update-status.json')

if __name__ == '__main__':
    main()
