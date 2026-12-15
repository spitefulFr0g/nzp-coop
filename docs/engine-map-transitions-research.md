# How does the pinned engine switch maps?

Research done before map voting was built (spec #8). Links into this repository open the current files, but their line numbers are from commit `727a842`; each link's title names that revision, and the lines may have moved since. Upstream links are pinned to exact revisions.

**Prepare the selected map between Matches.** The existing supervisor can launch the dedicated server on a named map and confirm when that map answers. Gathering players can stay in the Dispatch Lobby throughout. A live FTE level change also exists, but it reloads the world for everyone already playing. Keeping the same browser WebSocket through that reload is plausible from source and unverified on this Release. [Supervisor launch][launch] · [Engine transition][notify] · [Lobby lifecycle][tick]

## What the pinned Release does

I checked the SHA-256 of the Linux and Web release archives, the server executable, browser JS and WASM, and both pinned PK3s against the manifest. The stock server bytecode in `progs.pk3` also matched. Its header CRC is 54730, FTE’s QuakeWorld game-code ABI. The image build compiles the server code with the local Game Over patch and checks the resulting bytecode hash. The engine revision below is the manifest’s source reference. The checks establish artifact identity, while the following protocol trace comes from reading source. [Pins][pins] · [Client snapshot][client] · [Header interpretation][crc] · [Game code build][build]

- **Dedicated-server commands.** Both `map <name>` and `changelevel <name>` enter `SV_Map_f`. For a plain BSP name they check for the map, save spawn parameters and spawn the new world in the same process. With QuakeWorld game code, plain `map` preserves spawn parameters too. With level caching compiled in, `changelevel` without a start spot flushes the level cache. NZ:P’s `SetChangeParms` and `SetNewParms` are empty. Neither command promises to carry over positions, points or a Match. The upstream game menu’s `map` runs locally in that engine. The Dispatch launcher supplies `+connect` to the remote server. [Command registration][commands] · [Command differences][parms] · [Lookup and parameter saving][lookup] · [World spawn][spawn] · [NZ:P callbacks][callbacks] · [Game menu][menu] · [Launcher connection][connect]
- **Connected clients.** FTE takes spawned slots back to connected, invalidates prespawn and sends QuakeWorld clients `changing "<map>"`. The NetQuake branch sends `reconnect`. After loading, the server starts sign-on again for eligible connected slots. On the QuakeWorld client, `CL_Changing_f` shows the load screen and sets the connection to `ca_connected`. New server data clears the old client world. This path supports a new sign-on over the existing channel. The browser uses a native WebSocket with the `fteqw` subprotocol. Only a trace from each browser can establish whether its particular socket stayed open, whether it opened another, and whether both players regained control on the target map. [Server notification][notify] · [Sign-on][signon] · [Client command handlers][changing] · [Client world reset][reset] · [Web transport][webnet] · [Browser socket events][webjs]
- **Upstream precedent.** The FTE Game Over sequence calls map rotation. The default mode is 0 and issues `changelevel` on the current map. Other modes pick from a rotation file or the map directory. The bundled in-game vote accepts a proposed map and yes/no votes for 60 seconds, then schedules a successful change 15 seconds later. It operates inside the game among connected players. A seven-second, two-candidate Dispatch ballot has different voters and timing. [End sequence][end] · [Rotation defaults][defaults] · [Rotation commands][rotation] · [In-game vote][vote]

## What the portal controls today

**Owner map choice.** The Owner panel validates a name against the Release catalogue and persists it. With the game stopped it waits for the next Start. With the game active or starting it requests a supervisor restart. The supervisor stops the old process and launches a new one with `+map` and a new invocation ID. Active game sockets lose their server endpoint. The launcher reports disconnection and directs playing users back to the launcher. The auth process owns the in-memory Lobby separately. Gathering members who keep checking in retain their token, order and Host across a game restart. A restart cancels the Countdown and returns waiting Join line members to gathering with Ready kept. A disconnected player or ordinary page reload clears Ready. [Owner action][owner] · [Restart][restart] · [Launch][launch] · [Disconnection UI][disconnect] · [Lobby restart handling][tick] · [Fresh and stale check-ins][reports] · [Tab identity][identity]

**Game Over.** The patch broadcasts stats and a wipe or escape result before the engine’s delayed rotation. A browser reports it with run, release and Match identifiers. The Lobby records the old map on the result card and returns playing members to gathering with Ready cleared. The launcher normally shows the result for four seconds, then stops its engine and closes tracked sockets in place. When released for the next Match, a spent page reloads automatically, resumes with its tab token and starts a fresh engine connection. The existing two-browser scenario exercises this round trip on the same map and has recorded passing runs. It supplies a baseline for preserving place and avoiding a manual rejoin. [Patch][patch] · [Result handling][card] · [Report checks][reports] · [Display duration][duration] · [Engine shutdown and resume][leave] · [Release handling][go] · [Two-browser baseline][s5] · [Recorded results][results]

**When the old Match has drained.** A Game Over report can arrive while the result is still on the other screen. The Lobby discounts the old player list until returning pages check in fresh and a sufficiently recent probe arrives. During that interval its derived server count can be zero even with an old socket still closing. If a restart would cut off the second player’s result, wait for the departures and a fresh empty roster from the existing probe. For a Match ended by the last player leaving, there may be no result card. NZ:P schedules a same-level engine restart when its last player disconnects, another reason to exercise the first entrant and the Join line on the selected map. [Lobby player-list freshness][freshlist] · [Departure timing][quiet] · [Last disconnect][lastleave] · [Reload command][emptyrestart]

**Who can request preparation.** The Host is the longest-standing Lobby member. Host Start now can initiate a Countdown on a ready server. Only the Owner app and root have game start/stop/restart authority on the supervisor control socket. The auth app reads published evidence and cannot read the Owner’s choice file. The game receives closed stdin and the control protocol has no live map command. A Lobby implementation needs a narrow way to ask the supervisor to prepare a Release catalogue entry. Keep the Host decision in the Lobby and the process action in the supervisor. Whether a Lobby choice replaces the Owner’s saved default, and what happens while the Owner has stopped the server, remain product decisions. [Host][host] · [Start authorization][start] · [Control permissions][control] · [Control socket setup][launch] · [Process stdin][proc] · [Lobby map display][display]

**When the next Match can start.** Latch the latest selected map in the Lobby, hold Countdown and Join line release, and prepare while gathering tabs continue checking in. For a restart, require fresh ready evidence for the new invocation **and the selected map**. For an already-current target, fresh matching evidence can avoid an unnecessary start. A saved choice, a start acknowledgement, a map picture or a `map.json` write occurs before this proof. A different BSP may even have been chosen by startup fallback. Associate a superseding selection with its own request and ignore stale completions, including an A → B → A sequence. Surface failure or start-limit refusal while preserving the roster. Today’s Countdown checks general readiness and the Join line handles one entrant at a time. The ballot deadline, server preparation and five-second Countdown therefore need separate gates. Browser file download progress is a fourth, per-player fact. [Map fallback][fallback] · [Start acknowledgement][restart] · [Probe and timeout][probe] · [Web readiness validation][evidence] · [Countdown and Join line][tick] · [Release of Ready players][line] · [Client downloads][downloads]

A raw live switch would leave the current invocation expecting its original map. Old ready evidence could still be shown before the next probe, then a different map would fail the probe and publish starting evidence. Once the process is already active, the startup timeout does not cover that mismatch. Supporting live changes would require updating the expected map, invalidating old evidence and ordering completions within the same invocation. For between-Match preparation the existing restart already supplies an invocation boundary. Retain the supervisor’s one shared limiter of 10 probes per 30 seconds, the 100-second start timeout and the budget of six starts per 300 seconds. All observers can read the published results. [Probe loop][probe] · [Timing][timing] · [Budget enforcement][proc] · [Map comparison][compare] · [ADR-0005][adr]

## Two-browser acceptance on an isolated candidate

These are proposed checks. No server or browser was run for this research. Use the integration lane’s start-budget wait, independent browser profiles and a single pinned Release. Record both pages’ navigations, game WebSocket open/close events, engine output, roster order and supervisor-published invocation/map/readiness. Keep recordings in ignored verification output. The existing s3 and s5 scenarios cover restart and Game Over separately. [Integration lane][lane] · [Restart baseline][s3] · [Game Over baseline][s5]

1. **Establish the boundary.** Join A before B, start on `ndu`, and confirm both can play. Reach Game Over. Verify both see the old-map result and return to gathering without input, remain in order with A as Host, and return unready. Record the intentional closure of their old game sockets. For an Owner restart control, use a separate Match and switch through the Owner panel while both are playing. Record both socket closures and how each gets back to the Lobby.
2. **Prepare a different map.** After Game Over select `nzp_warehouse` through the candidate ballot or Host control. Exercise Ready during preparation. Both pages should show the selected target while remaining responsive. Check that old-map ready evidence, ballot expiry and file download completion never release a browser. Observe fresh ready evidence naming the selected map and new invocation before Countdown or a game connection. Confirm the same two members and Host without sign-in, name entry or manual rejoin.
3. **Play the selected map.** With both Ready, let the Countdown expire. Observe A then B released through the Join line, with one automatic reload per spent page and no one pressing Play or Back to launcher. Confirm both players see the warehouse and can move and see each other there. Record the new socket per player. A readiness publication or a pair of “Playing” badges alone cannot establish this result. [Spawn detection][spawnheuristic] · [Two-player relaunch][s5]
4. **Exercise a superseded or failed choice.** Select B then A before B reports ready. Delay B’s completion in the candidate harness. Neither page may advertise B as ready for the final choice or enter it. Separately exercise a refused or failed preparation. Both tabs should retain membership, show the failure and hold the start gate. Repeat with the server already on the selected map and verify that the chosen reuse policy works.
5. **If live continuity is required**, run a separate instrumented instance with two players actively controlling their characters. Issue one server-side `changelevel` to the other catalogue map from a test-only operator console. Repeat independently with `map`. Watch the original WebSocket identities, sign-on, navigation, actual map and control in each browser. Report same-socket continuation, automatic replacement or manual recovery for each. Compare with the Owner restart control. This experiment addresses the live transport claim independently of the Lobby acceptance path.

[client]: https://github.com/nzp-team/nzp-team.github.io/tree/7f04e06502422630f69295ecacca75072458ab13
[pins]: ../pins/artifacts.json "727a842:pins/artifacts.json"
[crc]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/server/pr_cmds.c#L679-L707
[build]: ../build/build_game_code.py#L63-L93 "727a842:build/build_game_code.py#L63-L93"
[commands]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/server/sv_ccmds.c#L3585-L3594
[parms]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/server/sv_ccmds.c#L827-L841
[lookup]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/server/sv_ccmds.c#L980-L1054
[spawn]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/server/sv_ccmds.c#L1176-L1211
[notify]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/server/sv_ccmds.c#L1127-L1164
[signon]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/server/sv_ccmds.c#L1225-L1243
[changing]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/client/cl_main.c#L3783-L3836
[reset]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/client/cl_parse.c#L3382-L3395
[webnet]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/common/net_wins.c#L9285-L9309
[webjs]: https://github.com/nzp-team/fteqw/blob/f68a2b547d2dc4bf6886b922baa1bff487cc5038/engine/web/ftejslib.js#L1209-L1232
[callbacks]: https://github.com/nzp-team/quakec/blob/7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa/source/server/player/player_core.qc#L1253-L1259
[menu]: https://github.com/nzp-team/quakec/blob/7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa/source/menu/menu_loby.qc#L172-L185
[end]: https://github.com/nzp-team/quakec/blob/7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa/source/server/damage.qc#L53-L95
[defaults]: https://github.com/nzp-team/quakec/blob/7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa/source/server/main.qc#L405-L412
[rotation]: https://github.com/nzp-team/quakec/blob/7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa/source/server/map_rotation.qc#L29-L144
[vote]: https://github.com/nzp-team/quakec/blob/7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa/source/server/plugins/plugin_mapvote.qc#L29-L64
[owner]: ../web/admin.py#L334-L370 "727a842:web/admin.py#L334-L370"
[restart]: ../nzp_supervisor/game.py#L212-L230 "727a842:nzp_supervisor/game.py#L212-L230"
[launch]: ../nzp_supervisor/main.py#L335-L349 "727a842:nzp_supervisor/main.py#L335-L349"
[disconnect]: ../launcher/launcher.js#L386-L392 "727a842:launcher/launcher.js#L386-L392"
[tick]: ../web/lobby.py#L281-L349 "727a842:web/lobby.py#L281-L349"
[identity]: ../launcher/launcher.js#L1014-L1031 "727a842:launcher/launcher.js#L1014-L1031"
[reports]: ../web/lobby.py#L377-L443 "727a842:web/lobby.py#L377-L443"
[patch]: ../game/game-over.patch#L5-L92 "727a842:game/game-over.patch#L5-L92"
[card]: ../web/lobby.py#L175-L225 "727a842:web/lobby.py#L175-L225"
[duration]: ../launcher/launcher.js#L35-L43 "727a842:launcher/launcher.js#L35-L43"
[leave]: ../launcher/launcher.js#L427-L492 "727a842:launcher/launcher.js#L427-L492"
[go]: ../launcher/launcher.js#L635-L664 "727a842:launcher/launcher.js#L635-L664"
[s3]: ../verification/lobby-browsers/s3.mjs#L10-L36 "727a842:verification/lobby-browsers/s3.mjs#L10-L36"
[s5]: ../verification/lobby-browsers/s5.mjs#L73-L124 "727a842:verification/lobby-browsers/s5.mjs#L73-L124"
[host]: ../web/lobby.py#L106-L117 "727a842:web/lobby.py#L106-L117"
[start]: ../web/lobby.py#L480-L501 "727a842:web/lobby.py#L480-L501"
[control]: ../nzp_supervisor/control.py#L81-L114 "727a842:nzp_supervisor/control.py#L81-L114"
[proc]: ../nzp_supervisor/game.py#L232-L265 "727a842:nzp_supervisor/game.py#L232-L265"
[display]: ../web/auth.py#L422-L447 "727a842:web/auth.py#L422-L447"
[fallback]: ../nzp_supervisor/game.py#L67-L89 "727a842:nzp_supervisor/game.py#L67-L89"
[probe]: ../nzp_supervisor/game.py#L282-L311 "727a842:nzp_supervisor/game.py#L282-L311"
[evidence]: ../web/auth.py#L145-L203 "727a842:web/auth.py#L145-L203"
[timing]: ../nzp_supervisor/game.py#L39-L47 "727a842:nzp_supervisor/game.py#L39-L47"
[compare]: ../nzp_supervisor/readiness.py#L54-L72 "727a842:nzp_supervisor/readiness.py#L54-L72"
[adr]: ../docs/adr/0005-health-never-queries-the-game.md#L7-L24 "727a842:docs/adr/0005-health-never-queries-the-game.md#L7-L24"
[lane]: ../docs/verification.md#L268-L296 "727a842:docs/verification.md#L268-L296"
[line]: ../web/lobby.py#L232-L279 "727a842:web/lobby.py#L232-L279"
[downloads]: ../launcher/launcher.js#L329-L349 "727a842:launcher/launcher.js#L329-L349"
[connect]: ../launcher/launcher.js#L587-L603 "727a842:launcher/launcher.js#L587-L603"
[spawnheuristic]: ../launcher/launcher.js#L510-L540 "727a842:launcher/launcher.js#L510-L540"
[freshlist]: ../web/lobby.py#L119-L150 "727a842:web/lobby.py#L119-L150"
[quiet]: ../web/lobby.py#L27-L38 "727a842:web/lobby.py#L27-L38"
[lastleave]: https://github.com/nzp-team/quakec/blob/7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa/source/server/player/player_core.qc#L1213-L1249
[emptyrestart]: https://github.com/nzp-team/quakec/blob/7ab55bf7c4dbd3550921687ab7a002d0d8f7a7aa/source/server/player/player_core.qc#L1190-L1194
[results]: ../docs/verification.md#L85-L89 "727a842:docs/verification.md#L85-L89"
