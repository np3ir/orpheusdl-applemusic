"""Apple Music module (ALAC -> FLAC) for OrpheusDL.

Audio comes from gamdl 5 (https://github.com/glomatico/gamdl), installed in the
same Python environment. gamdl keeps the Apple Account login in its own file
(`gamdl auth` once, default ~/.gamdl/apple-auth.json); no Wrapper is needed. This module:
  * reads catalog metadata straight from the Apple Music API with the tokens
    gamdl's saved login yields (never prompts: no saved login is an error);
  * runs `gamdl rip` for the audio and converts the ALAC .m4a to FLAC with
    ffmpeg (lossless, bit-exact), so flac_only libraries stay all-FLAC;
  * leaves naming, tagging, cover and library dedup to the Orpheus core.

gamdl locks its login file while it runs (a second user fails at once), so every
use of it here goes through one lock shared by all processes on this PC.

Settings (settings.json -> modules.applemusic):
  gamdl_path   gamdl executable (empty = the one next to this Python, else PATH).
  apple_auth_path  gamdl login file (empty = gamdl's default).
  storefront   Catalog storefront, e.g. "us" (empty = the account's own).
  download_interval  Minimum seconds between the start of two downloads (default 30),
               shared by every process on this PC, so the account is not hammered.
"""
import asyncio
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse, parse_qs

import requests

from utils.exceptions import AuthenticationError
from utils.models import *
from utils.utils import create_temp_filename


module_information = ModuleInformation(
    service_name='Apple Music',
    module_supported_modes=ModuleModes.download | ModuleModes.covers,
    session_settings={'gamdl_path': '', 'apple_auth_path': '', 'storefront': '',
                      'download_interval': 30},
    netlocation_constant='music.apple',
    url_decoding=ManualEnum.manual,
    login_behaviour=ManualEnum.manual,
    test_url='https://music.apple.com/us/song/1624945512',
)

AMP = 'https://amp-api.music.apple.com/v1'
GET_BACKOFF = (2, 5, 10)  # seconds between retries of a 5xx / network error
ISRC_BATCH = 25          # filter[isrc] accepts a comma list; 25 is the documented page size
_ALAC_GROUP = re.compile(r'GROUP-ID="audio-alac-stereo-(\d+)-(\d+)"')
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
# When the last download started; a file so separate abq / tidmon batches share the pace.
_PACE_FILE = os.path.join(tempfile.gettempdir(), 'orpheus-applemusic-last-download')
# One gamdl user at a time across processes (gamdl itself fails instead of waiting).
_LOCK_PATH = os.path.join(tempfile.gettempdir(), 'orpheus-applemusic-gamdl.lock')
_lock = None


def _gamdl_lock(error):
    """The shared lock (filelock comes with gamdl; imported late so a missing
    gamdl only breaks Apple Music, not the whole Orpheus start)."""
    global _lock
    if _lock is None:
        try:
            from filelock import FileLock
        except ImportError:
            raise error('Apple Music: gamdl 5 is not installed in this Python environment '
                        '(pip install -r modules/applemusic/requirements.txt)')
        _lock = FileLock(_LOCK_PATH, timeout=1800)
    return _lock


async def _saved_login_tokens(auth_path):
    """(developer token, media user token) from gamdl's saved Apple Account login."""
    from gamdl.api import AppleMusicApi as GamdlApi
    api = await GamdlApi.from_apple_auth(auth_path or None)
    try:
        return api.credentials.developer_token, api.credentials.media_user_token
    finally:
        await api.aclose()


def _names(item):
    """Artist names from an included `artists` relationship, main artist first."""
    rel = ((item.get('relationships') or {}).get('artists') or {}).get('data') or []
    return [n for n in ((r.get('attributes') or {}).get('name') for r in rel) if n]


def _pace(interval):
    """Wait until `interval` seconds have passed since the last download started."""
    try:
        with open(_PACE_FILE, encoding='ascii') as f:
            last = float(f.read().strip() or 0)
    except (OSError, ValueError):
        last = 0.0
    wait = last + interval - time.time()
    if 0 < wait <= interval:
        time.sleep(wait)
    try:
        with open(_PACE_FILE, 'w', encoding='ascii') as f:
            f.write(str(time.time()))
    except OSError:
        pass


class AppleMusicApi:
    """Apple Music catalog client using the tokens of gamdl's saved login."""

    def __init__(self, auth_path='', storefront='', error=Exception):
        self.auth_path = auth_path
        self.error = error
        self.http = requests.Session()
        self._storefront = storefront
        self._headers = None
        self._login_error = None  # a refused login stays refused for the rest of the run

    # ---- tokens ----------------------------------------------------------- #
    def headers(self, refresh=False):
        if self._login_error is not None:
            raise self._login_error
        if self._headers is None or refresh:
            lock = _gamdl_lock(self.error)
            try:
                with lock:
                    dev, mut = asyncio.run(_saved_login_tokens(self.auth_path))
            except ImportError:
                raise self.error('Apple Music: gamdl 5 is not installed in this Python environment')
            except Exception as e:
                dev, mut, why = None, None, str(e)
            else:
                why = 'no saved login'
            if not mut:
                # An auth error: Orpheus does not retry it, and later tracks fail at once.
                self._login_error = AuthenticationError(
                    f'Apple Music: the Apple Account login is not usable ({why}); '
                    'run "gamdl auth --sign-in-again"')
                raise self._login_error
            self._headers = {'Authorization': f'Bearer {dev}',
                             'Media-User-Token': mut,
                             'Origin': 'https://music.apple.com'}
        return self._headers

    def get(self, path, params=None):
        refreshed = False
        for attempt in range(4):
            try:
                r = self.http.get(f'{AMP}{path}', params=params,
                                  headers=self.headers(refresh=refreshed), timeout=20)
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 3:
                    raise
                time.sleep(GET_BACKOFF[attempt])
                continue
            if r.status_code == 401 and not refreshed:
                refreshed = True
                continue  # tokens expired -> get fresh ones from the saved login once
            if r.status_code >= 500 and attempt < 3:
                time.sleep(GET_BACKOFF[attempt])  # Apple's catalog returns transient 500s
                continue
            if r.status_code == 404:
                raise self.error(f'Apple Music: status code 404 Resource Not Found ({path})')
            r.raise_for_status()
            return r.json()

    @property
    def storefront(self):
        if not self._storefront:
            data = self.get('/me/storefront').get('data') or []
            self._storefront = data[0]['id'] if data else 'us'
        return self._storefront

    # ---- catalog ---------------------------------------------------------- #
    def song(self, song_id):
        data = self.get(f'/catalog/{self.storefront}/songs/{song_id}',
                        {'include': 'albums,artists', 'extend': 'extendedAssetUrls'}).get('data') or []
        if not data:
            raise self.error(f'Apple Music: status code 404 Resource Not Found (song {song_id})')
        return data[0]

    def album(self, album_id):
        data = self.get(f'/catalog/{self.storefront}/albums/{album_id}').get('data') or []
        if not data:
            raise self.error(f'Apple Music: status code 404 Resource Not Found (album {album_id})')
        return data[0]

    def artist(self, artist_id):
        data = self.get(f'/catalog/{self.storefront}/artists/{artist_id}').get('data') or []
        if not data:
            raise self.error(f'Apple Music: status code 404 Resource Not Found (artist {artist_id})')
        return data[0]

    def artist_albums(self, artist_id):
        """Every album of an artist's discography (albums, EPs, singles, compilations,
        and releases it appears on), each with its credited artists."""
        path = f'/catalog/{self.storefront}/artists/{artist_id}/albums'
        params, albums = {'limit': 100, 'include': 'artists'}, []
        while path:
            page = self.get(path, params)
            albums += page.get('data') or []
            nxt = page.get('next')
            path = nxt.replace('/v1', '', 1) if nxt else None
        return [a for a in albums if a.get('type') == 'albums']

    def album_songs(self, album_id):
        """Every song of an album, with extendedAssetUrls (for alac_quality) and each
        song's artists (relationships.artists, with names)."""
        params = {'extend': 'extendedAssetUrls', 'include[songs]': 'artists'}
        data = self.get(f'/catalog/{self.storefront}/albums/{album_id}', params).get('data') or []
        if not data:
            raise self.error(f'Apple Music: status code 404 Resource Not Found (album {album_id})')
        rel = (data[0].get('relationships') or {}).get('tracks') or {}
        songs = list(rel.get('data') or [])
        nxt = rel.get('next')
        while nxt:  # albums over one page (300 tracks)
            page = self.get(nxt.replace('/v1', '', 1), params)
            songs += page.get('data') or []
            nxt = page.get('next')
        return [s for s in songs if s.get('type') == 'songs']

    def songs_by_isrc(self, isrcs):
        """{ISRC: [song, ...]} for every ISRC Apple has (several editions possible).
        A batch that still fails after retries is left out and its ISRCs are put in
        self.isrc_failed, so one bad request does not lose the whole lookup."""
        out = {}
        self.isrc_failed = set()
        isrcs = sorted({i.strip().upper() for i in isrcs if i})
        for i in range(0, len(isrcs), ISRC_BATCH):
            chunk = isrcs[i:i + ISRC_BATCH]
            try:
                res = self.get(f'/catalog/{self.storefront}/songs',
                               {'filter[isrc]': ','.join(chunk), 'extend': 'extendedAssetUrls'})
            except requests.RequestException:
                self.isrc_failed.update(chunk)
                continue
            for s in res.get('data') or []:
                isrc = ((s.get('attributes') or {}).get('isrc') or '').upper()
                if isrc:
                    out.setdefault(isrc, []).append(s)
        return out

    def alac_quality(self, song):
        """(bit_depth, sample_rate_kHz) of the best ALAC stream, or None if the song
        has no lossless audio. Read from the public HLS master playlist."""
        attrs = song.get('attributes') or {}
        if 'lossless' not in (attrs.get('audioTraits') or []):
            return None
        hls = (attrs.get('extendedAssetUrls') or {}).get('enhancedHls')
        if not hls:
            return None
        try:
            text = self.http.get(hls, timeout=15).text
        except Exception:
            return None
        best = None
        for sr, bd in _ALAC_GROUP.findall(text):
            q = (int(bd), int(sr) / 1000.0)
            if best is None or q > best:
                best = q
        return best


def _parse_apple_url(link):
    """(media type, id) for music.apple.com song / album(?i=) / album / artist URLs."""
    url = urlparse(link)
    parts = [p for p in url.path.split('/') if p]
    track = parse_qs(url.query).get('i', [None])[0]
    kind = next((p for p in parts if p in ('song', 'album', 'playlist', 'artist')), None)
    last = parts[-1] if parts else ''
    if track and track.isdigit():
        return DownloadTypeEnum.track, track
    if kind == 'song' and last.isdigit():
        return DownloadTypeEnum.track, last
    if kind == 'album' and last.isdigit():
        return DownloadTypeEnum.album, last
    if kind == 'artist' and last.isdigit():
        return DownloadTypeEnum.artist, last
    return None, None


class ModuleInterface:
    def __init__(self, module_controller: ModuleController):
        s = module_controller.module_settings
        self.exception = module_controller.module_error
        self.cover_options = module_controller.orpheus_options.default_cover_options
        beside = os.path.join(os.path.dirname(sys.executable), 'gamdl.exe' if os.name == 'nt' else 'gamdl')
        self.gamdl = ((s.get('gamdl_path') or '').strip()
                      or (beside if os.path.isfile(beside) else 'gamdl'))
        self.auth_path = (s.get('apple_auth_path') or '').strip()
        try:
            self.download_interval = max(0.0, float(s.get('download_interval', 30)))
        except (TypeError, ValueError):
            self.download_interval = 30.0
        self.session = AppleMusicApi(self.auth_path, (s.get('storefront') or '').strip(),
                                     self.exception)

    def custom_url_parse(self, link):
        mtype, mid = _parse_apple_url(link)
        if not mtype:
            raise self.exception(f'Apple Music: unsupported URL (songs, albums and artists only): {link}')
        return MediaIdentification(media_type=mtype, media_id=mid)

    # ---- metadata --------------------------------------------------------- #
    def _cover_url(self, artwork, size=None):
        tpl = (artwork or {}).get('url') or ''
        if not tpl:
            return ''
        px = size or getattr(self.cover_options, 'resolution', 1400) or 1400
        return tpl.replace('{w}', str(px)).replace('{h}', str(px)).replace('{f}', 'jpg')

    def get_track_info(self, track_id: str, quality_tier: QualityEnum, codec_options: CodecOptions,
                       data={}) -> TrackInfo:
        song = data.get(track_id) if data else None
        song = song or self.session.song(track_id)
        a = song.get('attributes') or {}
        albums = ((song.get('relationships') or {}).get('albums') or {}).get('data') or []
        alb = (albums[0].get('attributes') or {}) if albums else {}
        # Apple joins every credited artist into one artistName ("A, B & C"); the folder
        # must use only the album's main artist, like the other services do.
        song_artists = _names(song) or [a.get('artistName') or '']
        joined = alb.get('artistName') or a.get('artistName') or ''
        album_artist = next((n for n in song_artists if n and joined.startswith(n)), None) or joined
        quality = self.session.alac_quality(song)
        # Album date first: a song's own releaseDate is its original year, which would
        # split one album into one folder per year when tracks are saved one by one.
        date = alb.get('releaseDate') or a.get('releaseDate') or ''
        year = int(date[:4]) if date[:4].isdigit() else 0
        tags = Tags(
            album_artist=album_artist,
            composer=a.get('composerName'),
            track_number=a.get('trackNumber'),
            total_tracks=alb.get('trackCount'),
            copyright=alb.get('copyright'),
            isrc=a.get('isrc'),
            upc=alb.get('upc'),
            disc_number=a.get('discNumber'),
            genres=[g for g in (a.get('genreNames') or []) if g != 'Music'],
            release_date=date or None,
            label=alb.get('recordLabel'),
            track_url=a.get('url'),
        )
        return TrackInfo(
            duration=(a.get('durationInMillis') or 0) // 1000 or None,
            name=a.get('name') or '',
            album_id=albums[0]['id'] if albums else '',
            album=a.get('albumName') or alb.get('name') or '',
            artists=song_artists,
            tags=tags,
            # No lossless stream -> report AAC so flac_only libraries skip it cleanly.
            codec=CodecEnum.FLAC if quality else CodecEnum.AAC,
            cover_url=self._cover_url(a.get('artwork')),
            release_year=year,
            explicit=a.get('contentRating') == 'explicit',
            bit_depth=quality[0] if quality else None,
            sample_rate=quality[1] if quality else None,
            download_extra_kwargs={'song_url': a.get('url') or
                                   f'https://music.apple.com/{self.session.storefront}/song/{track_id}',
                                   'hires': quality_tier is not QualityEnum.LOSSLESS},
            cover_extra_kwargs={'data': {track_id: song}},
        )

    def get_track_cover(self, track_id: str, cover_options: CoverOptions, data={}) -> CoverInfo:
        song = (data or {}).get(track_id) or self.session.song(track_id)
        art = (song.get('attributes') or {}).get('artwork')
        return CoverInfo(url=self._cover_url(art, cover_options.resolution), file_type=ImageFileTypeEnum.jpg)

    def get_album_info(self, album_id: str, data={}) -> Optional[AlbumInfo]:
        album = self.session.album(album_id)
        a = album.get('attributes') or {}
        tracks = ((album.get('relationships') or {}).get('tracks') or {}).get('data') or []
        date = a.get('releaseDate') or ''
        return AlbumInfo(
            name=a.get('name') or '',
            artist=a.get('artistName') or '',
            tracks=[t['id'] for t in tracks if t.get('type') == 'songs'],
            release_year=date[:4],
            explicit=a.get('contentRating') == 'explicit',
            cover_url=self._cover_url(a.get('artwork')),
            upc=a.get('upc'),
        )

    def get_artist_info(self, artist_id: str, get_credited_albums: bool = False, **kwargs) -> ArtistInfo:
        name = (self.session.artist(artist_id).get('attributes') or {}).get('name') or ''
        return ArtistInfo(name=name, artist_id=str(artist_id),
                          albums=[a['id'] for a in self.session.artist_albums(artist_id)])

    def search(self, query_type: DownloadTypeEnum, query: str, track_info: TrackInfo = None, limit: int = 10):
        if query_type is not DownloadTypeEnum.track:
            return []
        isrc = (track_info.tags.isrc if track_info and track_info.tags else '') or ''
        songs = self.session.songs_by_isrc([isrc]).get(isrc.upper(), []) if isrc else []
        if not songs:
            res = self.session.get(f'/catalog/{self.session.storefront}/search',
                                   {'term': query, 'types': 'songs', 'limit': min(limit, 25)})
            songs = ((res.get('results') or {}).get('songs') or {}).get('data') or []
        return [SearchResult(result_id=s['id'], name=(s.get('attributes') or {}).get('name'),
                             artists=[(s.get('attributes') or {}).get('artistName')],
                             explicit=(s.get('attributes') or {}).get('contentRating') == 'explicit',
                             extra_kwargs={'data': {s['id']: s}})
                for s in songs[:limit]]

    # ---- audio ------------------------------------------------------------ #
    def _rip(self, song_url, hires, work):
        """One gamdl run -> (process, [m4a files])."""
        cmd = [self.gamdl, '--no-config', 'rip', song_url,
               *(['--apple-auth-path', self.auth_path] if self.auth_path else []),
               '--song-codec', 'alac' if hires else 'alac-lossless',
               '--output-dir', work, '--temp-path', work,
               '--no-database', '--no-lyrics-file', '--no-save-cover', '--no-save-playlist',
               '--no-progress', '--no-tracebacks', '--no-overwrite']
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=900, env=env,
                           creationflags=_NO_WINDOW)
        return p, glob.glob(os.path.join(work, '**', '*.m4a'), recursive=True)

    def get_track_download(self, song_url, hires=True):
        """Download the ALAC with gamdl into a private temp dir, convert it to FLAC."""
        work = tempfile.mkdtemp(prefix='orpheus-apple-')
        try:
            with _gamdl_lock(self.exception):
                _pace(self.download_interval)
                p, m4a = self._rip(song_url, hires, work)
                if p.returncode != 0 or len(m4a) != 1:
                    # Transient Store / network errors happen: try once more.
                    shutil.rmtree(work, ignore_errors=True)
                    os.makedirs(work, exist_ok=True)
                    time.sleep(10)
                    p, m4a = self._rip(song_url, hires, work)
            if p.returncode != 0 or len(m4a) != 1:
                tail = ' | '.join((p.stdout + p.stderr).strip().splitlines()[-4:])
                raise self.exception(f'Apple Music: gamdl failed (exit {p.returncode}): {tail}')
            flac = create_temp_filename() + '.flac'
            # Lossless ALAC -> FLAC; audio only (the core writes tags and cover itself).
            c = subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', m4a[0],
                                '-map', '0:a:0', '-map_metadata', '-1', '-c:a', 'flac', flac],
                               capture_output=True, text=True, timeout=600, creationflags=_NO_WINDOW)
            if c.returncode != 0 or not os.path.getsize(flac):
                raise self.exception(f'Apple Music: ffmpeg ALAC->FLAC failed: {c.stderr.strip()[-300:]}')
            return TrackDownloadInfo(download_type=DownloadEnum.TEMP_FILE_PATH, temp_file_path=flac)
        finally:
            shutil.rmtree(work, ignore_errors=True)
