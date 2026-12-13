# applemusic — Apple Music (ALAC → FLAC) for OrpheusDL

Local module (not part of the OrpheusDL repo: `modules/` is gitignored).

- Login: **gamdl 5**, installed in the same Python environment, keeps the Apple
  Account login in its own file. No Wrapper. Log in once with `gamdl auth`.
- Metadata: Apple Music API with the tokens of that saved login.
- Audio: `gamdl rip <song url> --song-codec alac` into a private temp folder, then
  `ffmpeg` converts the ALAC to FLAC losslessly. Tags, cover, naming and library
  dedup are done by the Orpheus core, like any other module.
- Songs and albums (`music.apple.com/.../song/<id>`, `.../album/...?i=<id>`,
  `.../album/.../<id>`). No playlists/artists.
- A song without lossless audio is reported as AAC, so `flac_only` skips it.

## Settings (`settings.json` → `modules.applemusic`)

| Key | Meaning |
|---|---|
| `gamdl_path` | gamdl executable (empty = the one next to Orpheus' Python, else `gamdl` on PATH). |
| `apple_auth_path` | gamdl login file (empty = gamdl's default, `~/.gamdl/apple-auth.json`). |
| `storefront` | Catalog storefront, e.g. `us` (empty = the account's own). |
| `download_interval` | Minimum seconds between two downloads on this PC (default 30). |

## abq

`abq` uses it as a probe-only service named `applemusic` (last in `prefer_order`):
it wins only with strictly higher quality, or when no other service has the ISRC.
If there is no Apple login, abq logs it once and continues without Apple.

## Install / update (Windows, from the OrpheusDL folder)

gamdl 5 is not on PyPI yet; `requirements.txt` points at a Windows wheel built
from gamdl's `5.x` branch and attached to a release of this repository.

```powershell
git -C modules\applemusic pull
.\.venv\Scripts\python.exe -m pip install -r modules\applemusic\requirements.txt
.\.venv\Scripts\gamdl.exe auth      # once per PC: Apple Account email + password
```

Only one gamdl runs at a time on a PC: the module waits for its turn.
