# Download exports

Generated CSV/JSON exports are stored under backend-anchored `private/downloads`,
not the public static tree. Download through `/api/download/{filename}` with an
authenticated session or a filename-bound, expiring signed token. Filenames and
the `<expiry>.<hmac>` token format are unchanged.

Use the tool's exact `download_url` in markdown with the export filename as its
label. With separate UI/backend origins, configure `VITE_BACKEND_URL`: the UI's
SPA fallback does not serve `/api/download` or `/api/redirect`. Chat links map
UI-origin download paths to that backend base and unwrap legacy UI-origin
`/api/redirect?url=...` links only for safe CSV/JSON download endpoints on the
configured backend origin, preserving signed query bytes. Other destinations
are not unwrapped. These are ordinary browser links; backend `Content-Disposition`
controls the download, with no new redirect route or authentication bypass.

Configure `DOWNLOAD_TOKEN_SECRET` for token links, especially in Entra-only setups.
`AUTH_PASSWORD` remains the lower-priority compatibility secret. Without either,
signing fails closed and tokens are rejected; authenticated API downloads still
work. Keep the same configured secret across workers; rotation invalidates links.
Never share download URLs publicly: the token is a bearer authorization grant.

Legacy `static/downloads` files remain available only through the same API checks.
Only `static/charts` is mounted publicly. Cleanup visits private and legacy export
directories independent of the current working directory and skips symlinks,
junctions, directories, and paths outside those directories.

Docker build contexts exclude local exports. The runtime image creates a writable
private export directory for its non-root user (UID/GID 65534). When mounting
storage, preserve permissions that allow this user to create exports.

Exports remain replica-local: a link may not resolve on another replica or after
redeployment. Set an appropriate retention/backup policy. This closes the public
static bypass; it does not add per-export ownership enforcement for authenticated
users. Do not treat shared-session authentication as per-user export authorization.
