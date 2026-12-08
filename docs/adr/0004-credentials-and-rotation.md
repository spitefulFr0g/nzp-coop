# 4. Credentials live in the volume; rotation signs players out at once

Status: accepted

## Context

The player password must survive restarts, be shown to the owner, be rotatable from
the panel, and a rotation must actually remove players: both their browser sessions
and game connections that are already open.

## Decision

- The player password hash and the player session key are stored together in
  `credentials.json`, and a plaintext copy readable only by the owner app (for
  Show/Copy) in `password`. The two files form one *set* in `/data/player/set-<random>/`;
  the `/data/player/current` symlink names the active set, and the apps open both files
  through it.
- A change writes a complete new set, then moves `current` with one rename. The rename
  is the commit: two separate file replacements could leave a new hash active beside
  the old plaintext copy (found in review), a single pointer cannot. At start, leftover
  sets are removed and a set whose copy does not match its hash is replaced.
- The auth app re-reads the credentials when the file behind `current` changes
  (inode, mtime, size), so a rotation invalidates every player session with no app
  restart and no loss of lobby state. It reads them once per request and uses that copy
  both to check a sign-in and to sign its session, so a sign-in overlapping a rotation
  cannot obtain a session under the new key with the old password (found in review).
- The supervisor then stops and restarts a running game, because game connections are
  checked only when they open.
- `NZP_PLAYER_PASSWORD` is applied only when its value differs from the last value
  applied (whose hash is kept), so a rotated password survives restarts while the
  variable is unchanged.

## Consequences

- A rotation ends the current match; the panel says so before confirming.
- A rotation restarts a running game, and that restart counts toward the start limit
  (6 starts in 5 minutes). When the restart is refused, players are still
  disconnected; the panel says the game did not start again and why.
- The plaintext player password is on disk in the volume (root:nzp-admin 0640). It is
  a shared, low-value party password by design; the owner password is never stored in
  plaintext unless it was generated.
