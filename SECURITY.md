# Security

- **The web UI has no login.** The provided `docker-compose.yml` publishes it on
  `127.0.0.1:2287` only, so other devices can't reach it. Don't expose it to your network
  or the internet without an authenticating reverse proxy in front of it.
- Your Immich API key stays inside the container; the browser loads images through Pet
  Tagger's own proxy. Give the key only the permissions listed in the README.
- Pet Tagger never deletes photos or videos from Immich.

## Reporting a vulnerability

Please report security problems privately through GitHub's
[security advisory form](https://github.com/Bll4z3/pet-tagger-for-immich/security/advisories/new)
rather than in a public issue.
