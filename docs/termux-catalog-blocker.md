# Termux catalog lock blocker

Status: fail-closed; no catalog or lock values were changed by this stage.

Observed UTC: 2026-11-29T18:30:11Z, with a second signed-index consistency probe at 2026-11-29T18:31:02Z.

Locked source in `toolchain/termux-catalog.lock.json`:

- InRelease URL: `https://packages.termux.dev/apt/termux-main/dists/stable/InRelease`
- Locked InRelease SHA-256: `d8493ce8d4d7212718dbbfffecd9069561397a9f804245fdecd2f75961df5198`
- Locked InRelease size: `14016`
- Packages.gz URL: `https://packages.termux.dev/apt/termux-main/dists/stable/main/binary-aarch64/Packages.gz`
- Locked Packages.gz SHA-256: `b4aaef0793c95ceec55c043495e4f4fcf25a8aaa86ddd2cef6a8bf8eaba70c42`
- Locked Packages.gz size: `735432`

Fresh HTTP evidence:

- InRelease returned HTTP 200, size `14016`, SHA-256 `247649f73196b1f0bb842fedd6fa13d237bfe86da3f5bb4cb0be3fe2b96d23d5`.
- Packages.gz returned HTTP 200, size `735120`, SHA-256 `3d9d65ff899fd25a670af6eb2e2f3819450483eebf11b240e8864379c4f41198`.
- In a later same-session pair, InRelease signed Packages.gz SHA-256 `5c0ee61348962d6fcb62140e8fee05d06340deeb35a64f3f539564bf364bed2e`, size `735301`, and the immediately fetched Packages.gz matched that pair. This demonstrates that the live endpoint is rotating during the investigation rather than providing the locked immutable snapshot.
- Earlier same-session evidence also observed InRelease SHA-256 `0907046024d141460c02f938577aa57ba17f90f50ecac51f5b04485c0114d01a` and Packages.gz SHA-256 `c20daf4ba2ca300cf0e44b476d549de81c73d2558d72e38a755abc3a20263748`; those values were not promoted into the lock because the endpoint continued changing.

Required artifact URLs currently return HTTP 404:

- `https://packages.termux.dev/apt/termux-main/pool/main/libf/libffi/libffi_3.8.1_aarch64.deb`
- `https://packages.termux.dev/apt/termux-main/pool/main/g/game-music-emu/game-music-emu_0.6.5_aarch64.deb`

The current live Packages index advertises newer rows instead:

- `libffi` 3.8.2, filename `libffi_3.8.2_aarch64.deb`, SHA-256 `24e32ef321a2c8969cece066422d94928b1062f8fb4ed44b2e3d55bd85903863`, size `36100`.
- `game-music-emu` 0.6.6, filename `game-music-emu_0.6.6_aarch64.deb`, SHA-256 `0a416079ce676e4ea5f2a96893f7c3831c59dbb315637ea57542ffd503188adf`, size `132344`.

Those newer versions were not silently substituted: doing so would require a new verified source snapshot, regenerated dependency closure/catalog, and artifact checks for the entire closure. Until an immutable official snapshot or equivalent reviewed source is available, catalog generation must fail closed before catalog output.
