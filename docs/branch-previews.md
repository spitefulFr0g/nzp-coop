# Disposable branch previews

Run an isolated, loopback-only NZP Co-op preview for the current checkout
without touching other containers, volumes or passwords.

## Commands

```sh
# Build or reuse the current checkout's image and start a preview (1-8 players, default 8)
python3 verification/preview.py start [--max-players 8]

# List running or stopped previews (matched by the nzp.preview.id Docker label)
python3 verification/preview.py list

# Stop and remove one preview (or all previews), its volume and its secrets
python3 verification/preview.py stop <preview_id>
python3 verification/preview.py stop --all
```

`start` prints the preview ID, loopback player and owner URLs (`http://127.0.0.1:<port>`),
paths to the generated password files (never their contents) and the stop command.
Open the owner URL, sign in with the owner password file and press **Start**, then
join from the player URL with the player password file.

## Isolation and cleanup

- **Own container, volume and label:** each preview runs as `nzp-preview-run-<id>`
  with its own `/data` volume of the same name and label `nzp.preview.id=<id>`,
  separate from ordinary deployments and `nzp-candidate-*` verification runs.
- **Loopback only:** both ports bind to `127.0.0.1` on free ephemeral ports.
- **Local secrets only:** generated passwords and logs live under
  `verification/out/previews/<id>/`, which is git-ignored and excluded from
  Docker build contexts.
- **Safe removal:** `stop` validates the preview ID, verifies the container's
  `nzp.preview.id` label before removing anything, and deletes the preview's
  container, volume and secrets directory. Failed starts clean up automatically.
