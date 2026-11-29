# applemusic — Apple Music (ALAC → FLAC) for OrpheusDL

Local module (not part of the OrpheusDL repo: `modules/` is gitignored).

- Metadata: Apple Music API with the tokens of a local **Wrapper-v2** session
  (`GET /session/credentials`, loopback only).
- Audio: `gamdl rip <song url> --song-codec alac` into a private temp folder, then
  `ffmpeg` converts the ALAC to FLAC losslessly. Tags, cover, naming and library
  dedup are done by the Orpheus core, like any other module.
- Songs and albums (`music.apple.com/.../song/<id>`, `.../album/...?i=<id>`,
  `.../album/.../<id>`). No playlists/artists.
- A song without lossless audio is reported as AAC, so `flac_only` skips it.

## Settings (`settings.json` → `modules.applemusic`)

| Key | Meaning |
|---|---|
| `wrapper_url` | Wrapper-v2 address. Keep it on `127.0.0.1`: `/session/credentials` has no auth. |
| `gamdl_path` | gamdl executable (empty = `gamdl` on PATH). |
| `wsl_distro` | If set and the wrapper is down, start this WSL distro hidden and wait (the wrapper runs in Docker inside it). |
| `storefront` | Catalog storefront, e.g. `us` (empty = the account's own). |

## abq

`abq` uses it as a probe-only service named `applemusic` (last in `prefer_order`):
it wins only with strictly higher quality, or when no other service has the ISRC.
If the wrapper is unreachable, abq logs it once and continues without Apple.
