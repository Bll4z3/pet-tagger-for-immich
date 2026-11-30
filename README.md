# Pet Tagger for Immich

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

Pet Tagger never deletes or changes your photos. It only adds face boxes and people,
plus an optional tag.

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
| `asset.read` | Searching photos (`/search/metadata`, `/search/smart`, `/assets/{id}`) | Required |
| `asset.view` | Downloading preview images to run detection on | Required |
| `person.read` | Listing people, avatars, importing a person | Required |
| `person.create` | Creating a person for each new pet | Required |
| `person.update` | Renaming a pet, setting its avatar | Required |
| `face.read` | Reading existing face boxes when importing | Required |
| `face.create` | Tagging: drawing the box over your pet | Required |
| `person.delete` | "Also delete Immich person" when you delete a pet | Optional |
| `asset.statistics` | Photo totals, so the scan progress bar can show a percentage | Optional |
| `tag.create`, `tag.asset` | Adding the `TAG_NAME` review tag | Optional (only if `TAG_NAME` is set) |

Ticking **all** also works. If a permission is missing, the sidebar names it, for
example *"API key missing permission face.create"*.

---

## Setup on Windows (PowerShell)

**1. Create an API key** in Immich with the permissions above and copy it.

**2. Open PowerShell in this folder and create your `.env`:**

```powershell
Copy-Item .env.example .env
```

```powershell
notepad .env
```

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

**4. Build and start:**

```powershell
docker compose up -d --build
```

The first build downloads PyTorch, which takes a few minutes. On first start the app
downloads the YOLO and CLIP weights (about 650 MB) into the `pet-tagger-data`
volume. Later starts reuse them. To watch progress:

```powershell
docker compose logs -f pet-tagger
```

**5. Open the app:** <http://localhost:2287>

### Updating

```powershell
docker compose up -d --build
```

Your pets, refs and downloaded models live in the `pet-tagger-data` Docker volume
and survive rebuilds.

### NVIDIA GPU (optional)

Set `TORCH_INDEX=cu124` in `.env`, uncomment the `deploy:` block in
`docker-compose.yml`, then run `docker compose up -d --build`.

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

Deleting a pet offers **Delete from tool only** (Immich keeps the person and its
tags) or **Also delete Immich person**. Photos are never deleted.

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

Run the tests inside the container. The contract test downloads Immich's official
OpenAPI spec and checks every request the client makes against it:

```powershell
docker compose run --rm pet-tagger python -m pytest -q
```

To check against another Immich release, set `IMMICH_SPEC_VERSION`:

```powershell
docker compose run --rm -e IMMICH_SPEC_VERSION=v2.5.6 pet-tagger python -m pytest -q tests/test_contract.py
```

Project layout:

```
app/immich.py        the single Immich API client (retries, readable errors, version-aware search)
app/features.py      preview → YOLO boxes → CLIP embeddings (cached in SQLite)
app/ml/              detector, embedder, classifier
app/scanner.py       scanning and tagging
app/suggest.py       Find references / Find candidates / Import from Immich
app/poller.py        background scans of new uploads
app/jobs.py          background worker, progress for /api/status
app/routes.py        HTTP API
static/              UI (plain HTML/CSS/JS)
tests/               contract test against the Immich OpenAPI spec, client and classifier tests
```
