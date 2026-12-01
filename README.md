# Pet Tagger for Immich

[![Tests](https://github.com/Bll4z3/pet-tagger-for-immich/actions/workflows/tests.yml/badge.svg)](https://github.com/Bll4z3/pet-tagger-for-immich/actions/workflows/tests.yml)
[![Docker image](https://github.com/Bll4z3/pet-tagger-for-immich/actions/workflows/docker.yml/badge.svg)](https://github.com/Bll4z3/pet-tagger-for-immich/pkgs/container/pet-tagger-for-immich)
[![License: MIT](https://img.shields.io/badge/license-MIT-7c6cf0.svg)](LICENSE)

Pet Tagger is a self-hosted app that recognises **your individual pets** in your
[Immich](https://immich.app) library and tags them. Each pet becomes an Immich
**person**, so your pets show up in Immich's **People** section next to the humans.

How it works:

1. **YOLOv8** (COCO) finds every animal in a photo and crops it.
2. **OpenCLIP ViT-B-16** turns each crop into an embedding.
3. A **one-vs-rest logistic regression** per pet is trained on your reference
   photos ("refs") and on animals that aren't yours ("Not my pets").
4. When a crop scores at or above `THRESHOLD`, Pet Tagger draws an Immich face box
   over the animal and assigns it to that pet's person. Scores between
   `LOW_CONF_THRESHOLD` and `THRESHOLD` go to a review queue.

Version 1.1 adds **auto albums** (one Immich album per pet), a full **history with
undo/redo** of every change, and **video support**.

Pet Tagger never deletes or changes your photos or videos. It only adds face boxes,
people, albums and optional tags, and every one of those changes can be undone.

---

## Quick start

You need Immich running in Docker, and an Immich API key with the
[permissions below](#immich-api-key-permissions). You don't need to clone this repo:
the app ships as a ready-made Docker image.

**Windows (PowerShell):**

```powershell
mkdir pet-tagger; cd pet-tagger
Invoke-WebRequest https://raw.githubusercontent.com/Bll4z3/pet-tagger-for-immich/main/docker-compose.yml -OutFile docker-compose.yml
Invoke-WebRequest https://raw.githubusercontent.com/Bll4z3/pet-tagger-for-immich/main/.env.example -OutFile .env
notepad .env
docker compose up -d
```

**Linux / macOS:**

```bash
mkdir pet-tagger && cd pet-tagger
curl -fsSLO https://raw.githubusercontent.com/Bll4z3/pet-tagger-for-immich/main/docker-compose.yml
curl -fsSL -o .env https://raw.githubusercontent.com/Bll4z3/pet-tagger-for-immich/main/.env.example
nano .env
docker compose up -d
```

In `.env`, set at least:
- `IMMICH_API_KEY`
- `IMMICH_EXTERNAL_URL`
- `IMMICH_NETWORK`, if Immich's Docker network isn't called `immich_default`

Then open <http://localhost:2287>. The detailed steps are below.

---

## Requirements

- Windows with **Docker Desktop** (WSL 2 backend), or any Docker host
- Immich running in Docker on the same machine. The client is tested against the
  official Immich **v3.4.2** API spec and supports older v1.x/v2.x servers.
- About 3 GB of disk for the image and models. CPU works fine; an NVIDIA GPU is optional.
- **Smart search** turned on in Immich (it is on by default). *Find references* and
  *Find candidates* use it. Without it they fall back to your most recent photos.

---

## Immich API key permissions

In Immich, go to **Account Settings → API Keys → New API Key** and tick these permissions:

| Permission | Used for | Needed? |
|---|---|---|
| `user.read` | Checking that the key works | Required |
| `asset.read` | Searching photos and videos (`/search/metadata`, `/search/smart`, `/assets/{id}`), album contents | Required |
| `asset.view` | Preview images, and the video playback stream for frame sampling | Required |
| `person.read` | Listing people, avatars, importing a person | Required |
| `person.create` | Creating a person for each new pet | Required |
| `person.update` | Renaming a pet, setting its avatar | Required |
| `face.read` | Reading face boxes (importing, and finding the box a tag created) | Required |
| `face.create` | Tagging: drawing the box over your pet | Required |
| `face.delete` | **Undo**: removing a box Pet Tagger created | Required |
| `album.read`, `album.create`, `album.update` | **Auto albums**: finding, creating and renaming albums, setting the cover | Required |
| `albumAsset.create`, `albumAsset.delete` | **Auto albums**: adding photos, and removing them again on undo | Required |
| `tag.create`, `tag.asset` | The `TAG_NAME` review tag, and `Pets/<name>` tags on **videos** whose preview doesn't show the pet | Optional, recommended for videos |
| `person.delete` | "Also delete Immich person" when you delete a pet | Optional |
| `album.delete` | "Delete album" when you delete a pet (never deletes its photos) | Optional |
| `asset.statistics` | Photo totals, so the scan progress bar can show a percentage | Optional |
| `asset.download` | Fallback if a video's playback stream can't be read | Optional |

Ticking **all** also works. If a permission is missing, the sidebar names it, for
example *"API key missing permission face.delete"*.

**Self-check against your server:** every Immich server publishes its own API spec at
`/api/spec.json`. When Pet Tagger connects, it compares every endpoint it uses (path,
method and required permission) with that spec, and shows any mismatch in the sidebar.
So if an Immich upgrade changes an endpoint, you'll see it straight away.

---

## Setup on Windows (PowerShell)

**1. Create an API key** in Immich with the permissions above and copy it.

**2. Download the two files you need into a new folder and open `.env`:**

```powershell
mkdir pet-tagger; cd pet-tagger
```

```powershell
Invoke-WebRequest https://raw.githubusercontent.com/Bll4z3/pet-tagger-for-immich/main/docker-compose.yml -OutFile docker-compose.yml
```

```powershell
Invoke-WebRequest https://raw.githubusercontent.com/Bll4z3/pet-tagger-for-immich/main/.env.example -OutFile .env
```

```powershell
notepad .env
```

(If you cloned the repo instead, run `Copy-Item .env.example .env` in its folder.)

Paste your key after `IMMICH_API_KEY=`. Set `IMMICH_EXTERNAL_URL` to the address
you use for Immich in your browser, for example `http://localhost:2283`.

**3. Find Immich's Docker network:**

```powershell
docker network ls
```

Look for a network ending in `_default` that belongs to Immich. It's usually
`immich_default`, named after the folder holding Immich's `docker-compose.yml`.
If yours is different, set `IMMICH_NETWORK=` in `.env`. To check that
`immich_server` is on it:

```powershell
docker network inspect immich_default --format "{{range .Containers}}{{.Name}} {{end}}"
```

**4. Start it:**

```powershell
docker compose up -d
```

This pulls the ready-made image from GitHub Container Registry (about 2 GB, once). To
build it yourself instead, see [Building from source](#building-from-source).

On first start the app
downloads the YOLO and CLIP weights (about 650 MB) into the `pet-tagger-data`
volume. Later starts reuse them. To watch progress:

```powershell
docker compose logs -f pet-tagger
```

**5. Open the app:** <http://localhost:2287>

### Updating

```powershell
docker compose pull
```

```powershell
docker compose up -d
```

Your pets, refs, history and downloaded models live in the `pet-tagger-data` Docker
volume and survive updates. To stay on one version, set `PET_TAGGER_VERSION=1.1.0` in
`.env` (the default is `latest`).

### Building from source

Clone the repo and build the image locally with the build override:

```powershell
git clone https://github.com/Bll4z3/pet-tagger-for-immich.git
```

```powershell
cd pet-tagger-for-immich; Copy-Item .env.example .env; notepad .env
```

```powershell
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

### NVIDIA GPU (optional)

The published image is CPU-only (that works fine). For a GPU build:
1. Set `TORCH_INDEX=cu124` in `.env`.
2. Uncomment the `deploy:` block in `docker-compose.yml`.
3. Build from source as shown above.

---

## Using it

1. **Add a pet** (*+ Add pet*, for example name "Chewbacca", description "black cat"),
   or **↓ Import from Immich** to turn an existing Immich person into a pet. An
   import pulls up to 20 evenly spread single-subject photos as refs.
2. Select the pet and click **Find references**. The middle panel shows photos the
   pet may be missing, each with a confidence %. Select the good ones and click
   **Add as refs**. 10–20 varied refs (angles, lighting, ages) work best.
3. Click **Find candidates** and add other people's animals to **Not my pets**. This
   matters most when you have several look-alike pets or the neighbour's cat
   visits often.
4. Pick a **Scan from** date and click **Scan**. Confident matches are tagged in
   Immich. Uncertain ones go to **Review N low confidence**, where you choose the
   right pet or "Not a pet". Every answer also becomes training data.
5. After that, the background poller scans new uploads every `POLL_INTERVAL`
   seconds. It saves a cursor so it never re-scans the same photos.

**Scan result** counts animal detections:

- **Tagged**: new face boxes created
- **Low conf.**: sent to the review queue
- **Other**: animals that matched none of your pets
- **Out of range**: new uploads whose photo date is before *Scan from*
- **Already tagged**: the photo already has that pet
- **Videos**: videos checked · videos tagged

Deleting a pet offers **Delete from tool only** (Immich keeps the person and its
tags) or **Also delete Immich person**. Photos are never deleted.

---

## Auto albums

Each pet can have an Immich album that keeps itself up to date:

- **On by default for new pets.** Pets created with 1.0 start with it off, so upgrading
  never creates albums you didn't ask for. Turn it on with the toggle in the album row
  under the pet's name.
- The album is named from `ALBUM_NAME_TEMPLATE` (default `{name} 🐾`). To rename it, click
  ✎ in the album row. Albums are linked by id, so renaming one in Immich works too.
- When a photo or video is tagged (by a scan, a manual tag or a review), it's added to
  the pet's album, and to the optional **All pets** album (Settings ⚙).
- Additions are checked against what's already in the album and sent in batches of
  `ALBUM_BATCH_SIZE`.
- **Sync now** fills the album with everything currently assigned to the pet's Immich
  person, then reports "added N, already there M".
- If you delete the album in Immich, Pet Tagger creates it again the next time it needs it.
- Renaming a pet offers to rename its album. Deleting a pet lets you keep or delete the
  album. Deleting an album never deletes its photos.
- Optional album cover: the pet's highest-confidence photo (Settings ⚙).

**Photos you add yourself are safe.** Pet Tagger records exactly which photos *it* added,
and undo only removes those.

---

## History and undo

Every change Pet Tagger makes is recorded: face boxes, tags, album additions, new
people, refs and "not my pet" examples. Each scan, auto-scan, manual bulk action, review
or album sync is one **batch**, so undoing a whole scan takes one click.

Open **↺ History** in the sidebar (or **Recent changes** under a pet's name) to:

- see every batch, newest first, with a summary such as *"Scan · 32 tagged · 4 pets"*
- expand a batch to see each affected photo, and undo just one with its ×
- filter by pet, source, date range or "only undone"
- undo everything between two dates with **Undo date range…**
- **Redo** anything you undid
- **Export CSV** of the whole log

After a scan or bulk action, a toast offers **Undo** for 30 seconds.

How undo works:

1. Order: remove from album, then remove the tag, then delete the face box.
2. Pet Tagger only ever deletes boxes it created itself. It never touches faces or people
   it didn't create, and undo never deletes a person.
3. Undoing a single tag also removes that photo from the albums it was added to.
4. Anything you already removed by hand in Immich counts as done.
5. If a step fails, the rest carry on and you see *"Undid 47 of 50, 3 failed (Retry)"*.
   Running undo again is safe.
6. Undoing more than 25 changes, or a date range, first shows exactly what will change,
   for example *"Remove 120 photos from Chewbacca"*, and asks you to confirm.
7. **Learn from undos** (on by default, Settings ⚙): an undone photo becomes a
   *"not this pet"* example for that pet only, and later scans won't tag it as that pet
   again. Redo removes the example.

History is kept forever by default. If `AUDIT_RETENTION_DAYS` is set, only *undone*
entries older than that are deleted.

---

## Videos

With `INCLUDE_VIDEOS=true` (the default), scans check videos **after** photos, because
videos are slower:

1. The video is streamed from Immich into `/data/tmp`. Immich's playback stream is the
   transcoded file if Immich made one, otherwise the original.
2. ffmpeg pulls out `VIDEO_FRAMES` frames (default 8), spread evenly through the video
   and skipping the first and last 5%. **The video file is then deleted right away.** Only
   small JPEG frames are kept, for review cards and previews.
3. Each frame goes through the same detector and classifier. For each pet, Pet Tagger
   counts how many frames it was found in and keeps the best frame.
4. The video is **tagged** when the pet is in at least `VIDEO_MIN_HITS` frames (default
   2) and the best frame reaches `THRESHOLD`. If it only reaches `LOW_CONF_THRESHOLD`, it
   goes to the same review queue as photos.
5. Results are cached per video id + checksum, so no video is processed twice.

A few limits: videos longer than `VIDEO_MAX_DURATION_MIN` only use Immich's preview
thumbnail, downloads are capped at `VIDEO_MAX_MB`, and `VIDEO_WORKERS` sets how many
videos are downloaded and sampled at once.

Video cards show ▶ with the duration, and *"found in 5/8 frames"*. Hovering cycles
through the sampled frames and highlights the frame where the pet was found. **Use this
frame as ref** turns a frame into a reference photo.

### Video limitations

- **Face boxes:** Immich accepts face boxes on videos. `POST /api/faces` doesn't check
  the asset type, and Immich itself finds faces on a video's preview frame. But the box's
  position is measured on the video's **preview thumbnail**, so Pet Tagger only draws a
  box when the pet is visible in that thumbnail.
- **If the pet isn't in the preview,** the video gets the tag **`Pets/<name>`** instead
  (needs `tag.create` and `tag.asset`), and goes into the pet's album. It won't appear
  under the pet in Immich's People view; find it through the tag or the album.
- Only some frames are checked, so a pet that appears briefly between them can be missed.
  Raise `VIDEO_FRAMES` if that matters to you.
- **Find references** and **Find candidates** include videos. They use a video's sampled
  frames only if a scan has already processed it; otherwise they use its preview
  thumbnail, to stay fast.

---

## Upgrading from 1.0

Update as usual (`docker compose pull` then `docker compose up -d`, or rebuild if you
build from source). You never need to delete `/data`:

- On start, the database (`/data/pet_tagger.db`) is upgraded in place, one numbered step
  at a time.
- A backup copy is saved next to it first (`pet_tagger.db.bak-v0-<time>`).
- Tags made with 1.0 appear in History as *"Tags from before history existed"*, and can be
  undone like any others.
- Add the new API key permissions listed above (at least `face.delete` and the album
  permissions).

---

## Configuration (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `IMMICH_URL` | `http://immich-server:2283` | How the container reaches Immich over the Docker network |
| `IMMICH_EXTERNAL_URL` | *(IMMICH_URL)* | How your browser reaches Immich (used for "open in Immich" links) |
| `IMMICH_API_KEY` | | API key (see permissions above) |
| `IMMICH_NETWORK` | `immich_default` | Immich's Docker network |
| `POLL_INTERVAL` | `3600` | Seconds between automatic scans of new uploads; `0` turns polling off |
| `THRESHOLD` | `0.8` | Tag automatically at or above this score |
| `LOW_CONF_THRESHOLD` | `0.5` | Scores from here up to `THRESHOLD` go to review |
| `YOLO_CONF` | `0.25` | Animal detection confidence |
| `TAG_NAME` | *(empty)* | If set, every photo Pet Tagger tags also gets this Immich tag |
| `YOLO_MODEL` | `yolov8s.pt` | `yolov8n.pt` is faster, `yolov8m.pt` is more accurate |
| `TORCH_INDEX` | `cpu` | Build-time choice of PyTorch wheels (`cpu`, `cu124`, …) |
| `DEVICE` | `auto` | `auto`, `cpu` or `cuda` |
| `ALBUM_NAME_TEMPLATE` | `{name} 🐾` | Name for new pet albums |
| `ALL_PETS_ALBUM` | `false` | Also keep one combined album (also in Settings ⚙) |
| `ALL_PETS_ALBUM_NAME` | `All Pets 🐾` | Name of the combined album |
| `ALBUM_COVER` | `false` | Set each album's cover to the pet's best photo |
| `ALBUM_BATCH_SIZE` | `500` | Assets per "add to album" request |
| `AUDIT_RETENTION_DAYS` | `0` | `0` keeps history forever; otherwise prunes *undone* entries older than this |
| `UNDO_ADDS_NEGATIVE` | `true` | Undone tags become "not this pet" examples (also in Settings ⚙) |
| `INCLUDE_VIDEOS` | `true` | Scan videos too |
| `VIDEO_FRAMES` | `8` | Frames sampled per video |
| `VIDEO_MAX_DURATION_MIN` | `30` | Longer videos only use the preview thumbnail |
| `VIDEO_MIN_HITS` | `2` | Frames a pet must appear in to be tagged |
| `VIDEO_WORKERS` | `1` | Videos downloaded and sampled in parallel |
| `VIDEO_MAX_MB` | `4096` | Skip video streams larger than this |

---

## Security

The UI has **no login**. `docker-compose.yml` publishes it on `127.0.0.1:2287` only,
so other devices on your network can't reach it. Don't change this to `0.0.0.0`
unless you put an authenticating reverse proxy in front of it. Your Immich API key
stays inside the container: the browser loads images through Pet Tagger's own proxy.

---

## Troubleshooting

| Message | Fix |
|---|---|
| `Can't reach Immich at http://immich-server:2283` | The container isn't on Immich's network. Check `IMMICH_NETWORK` with `docker network ls`, then run `docker compose up -d` again. |
| `Immich rejected the API key (401)` | The key is wrong or was deleted. Create a new one. |
| `API key missing permission X` | Edit the key in Immich and tick `X`. |
| Find references shows recent photos only | Immich smart search is off or still indexing (Administration → Jobs → Smart Search). |
| A pet doesn't appear in People | Check the person isn't hidden (People → Show & hide people). The avatar is set from the first tagged photo. |

---

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) to run the tests without Docker. They also run
automatically on every push and pull request.

You can also run the tests inside the container. The contract test downloads Immich's
official OpenAPI spec and checks every request the client makes against it:

```powershell
docker compose run --rm pet-tagger python -m pytest -q
```

To check against another Immich release, set `IMMICH_SPEC_VERSION`:

```powershell
docker compose run --rm -e IMMICH_SPEC_VERSION=v2.5.6 pet-tagger python -m pytest -q tests/test_contract.py
```

Project layout:

```
app/immich.py        the single Immich API client (retries, readable errors, version-aware search,
                     self-check against the server's /api/spec.json)
app/migrations.py    numbered in-place database migrations (backup first)
app/audit.py         history: batches and actions
app/undo.py          undo / redo rules
app/albums.py        auto albums
app/video.py         frame sampling (ffmpeg) and per-pet video results
app/features.py      image or video frame → YOLO boxes → CLIP embeddings (cached in SQLite)
app/ml/              detector, embedder, classifier
app/scanner.py       scanning and tagging
app/suggest.py       Find references / Find candidates / Import from Immich
app/poller.py        background scans of new uploads
app/jobs.py          background worker, progress for /api/status
app/routes.py        HTTP API
static/              UI (plain HTML/CSS/JS)
tests/               contract test against the Immich OpenAPI spec, client and classifier tests
```
