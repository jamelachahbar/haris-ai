# Changelog

Haris is a preview and not for production use. Versions follow `0.x`: a new middle number can change behaviour, so
read the notes before you upgrade.

## [Unreleased]

### Changed
- Reviewed Microsoft Learn and ARM cost reads can run without approval. Set `HARIS_REVIEWED_READS=ask` and
  run `azd provision` to require approval for them. Servers with an explicit `never` mode, including built-in
  Microsoft Learn when `HARIS_MCP_EXECUTION=local`, still run without approval; Toolbox rules stay unchanged.
- New custom MCP servers default to requiring approval. Existing servers with `auto` or no mode now ask unless
  the tool is reviewed; explicitly configured `never` continues to run without approval.
- Existing legacy ARM tool names require approval until their behavior is verified.
- Embedded widgets and MCP app views can only send chat messages in response to a user click. Widget
  follow-ups are placed in the message box for you to send instead of being sent automatically.

## [0.1.0] - 2026-12-30

First tagged preview.

### Added
- Preview label with the version in the app, and one version number for the API, UI and infrastructure.
- Changelog and release guide.

### Changed
- The UI image tag `latest` now means the newest release. The development version is `main`.
- MCP server images are pinned.
- The API reports version `0.1.0`. It reported `1.0.0` before, but no version was ever released under that number.
