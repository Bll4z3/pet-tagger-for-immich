# Changelog

## 1.1.0 (2026-11-30)

### Added
- **Auto albums.** Each pet gets an Immich album that stays in sync: photos are added as
  they're tagged, and **Sync now** backfills from the pet's Immich person. Also an optional
  combined "All pets" album, rename/delete options, recreation if the album was deleted in
  Immich, batched and de-duplicated additions, and an optional cover from the best photo.
- **History and undo.** Every change in Immich is recorded per batch (scan, auto-scan,
  manual, review, import, album sync). Undo or redo one photo, a whole batch or a date
  range, with a confirmation when more than 25 changes would happen. A 30-second undo
  toast, filters and CSV export. Undone tags can teach the model ("not this pet") and are
  never re-tagged.
- **Video support.** Frames are sampled with ffmpeg, pets are combined across frames
  (`VIDEO_MIN_HITS`), results are cached per checksum, and videos get their own review
  cards with hover frame previews and "Use this frame as ref". A video gets a face box
  when the pet is visible in its preview, otherwise a `Pets/<name>` tag.
- Startup self-check of every endpoint against the connected server's `/api/spec.json`.
- Settings modal (⚙): All pets album, album cover, learn from undos.
- Database migrations with an automatic backup before upgrading.

### Changed
- Requires new API key permissions: `face.delete`, `album.read`, `album.create`,
  `album.update`, `albumAsset.create`, `albumAsset.delete` (optional: `album.delete`,
  `asset.download`).
- Search handles Immich 3.x video durations (milliseconds) and older string durations.
- Static UI files are revalidated by the browser, so an update never shows a stale UI.

### Upgrade notes
- `docker compose up -d --build` with your existing `/data`. The database upgrades in place
  and a backup is written first.
- Pets created in 1.0 have auto album **off**; turn it on per pet.

## 1.0.0
- First release: YOLOv8 + OpenCLIP + per-pet logistic regression, scanning, review queue,
  Find references / candidates, import from Immich, background poller.
