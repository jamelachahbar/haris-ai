# Download Exports

When Haris creates a CSV or JSON file, it adds a download link to the chat. You can open it while you're signed in. Links
with a token also work without signing in, until they expire.

> [!WARNING]
> **Don't share download links.** Anyone with a link that contains a token can open the file. Haris also doesn't check
> which signed-in user created a file: any signed-in user who knows its name can download it.

## Set it up

- **Signing:** set `DOWNLOAD_TOKEN_SECRET`, especially with Entra-only sign-in. Without it, Haris uses `AUTH_PASSWORD`. If
  neither is set, links with a token don't work, but signed-in downloads do. Use the same value for every copy of the app.
  Changing it makes old links stop working. See
  [how to set it in Azure](deployment-settings.md#settings-the-template-doesnt-pass).
- **Separate addresses:** if the UI and the backend have different addresses, set `VITE_BACKEND_URL` for the UI.

## Where files are kept

- Files are in `private/downloads` on the copy of the app that made them. They can disappear after a restart or
  deployment, and other copies can't see them. Download what you want to keep.
- Only chart images in `static/charts` are public.
- If you mount your own storage, the app's user (UID and GID 65534) needs write access.
