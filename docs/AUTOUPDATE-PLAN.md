# Full server deployment through GitHub

Scope: publish the current server implementation, public node configuration and
deployment scripts; enable verified automatic deployment on noble, de3 and sgp01.
Credentials, room data, telemetry and local operational evidence stay outside Git.

## Work

- [x] Confirm the repositories, existing credentials and server control channels.
- [x] Consolidate the newer server implementation into the server repository.
- [x] Add complete release packages, node profiles, validation and rollback tests.
- [x] Publish only CI-validated packages through an immutable GitHub release reference.
- [x] Publish the local operations tools in a private GitHub repository.
- [x] Install the update mechanism on all three nodes and verify an automatic update.
- [x] Record deployed revisions and the local edit/commit/push workflow.

## Contracts

- Existing eight-player rooms retain seven guest relay seats.
- Public configuration is managed by the release; secrets and live data are preserved.
- Packages use one source revision, a fixed file allowlist, size limits and SHA-256.
- Download or validation failures keep the current service running.
- Runtime updates wait for idle rooms and relay connections.
- An unhealthy candidate returns to the previous healthy release and is not retried
  continuously. The bootstrap must still recover if an updated runtime cannot start.
- Initial adoption uses the existing guardian on SFTP-only nodes; no SSH is assumed.

The repositories were inspected at lobby commit
`4a8173e96967529a8cb30d482cfa2b8c3145ff8f` and operations commit
`00066bc441fbf2f6883da22a1e8bbae6c17af392`, with changes from this server migration.
Expected added release storage is below 5 MiB per node, including rollback copies;
actual package sizes will be recorded before upload.

## Verification so far

The complete Linux candidate passed all seven server suites: package rejection,
configuration validation, singleton locking, lobby/relay, admin authentication,
telemetry, process recovery and failed-release rollback. The operations repository
passed 31 offline tests. Local Windows checks also passed; Linux-only behavior was
then verified on the isolated Linux candidate, outside the live service directory.

The first publication `eb70f1942e66d61ddd76eb4427bcd0d2da734e28` passed
GitHub Actions run `47837400309` on Python 3.11 and 3.14. All three nodes adopted
that release. The operations tools are published privately in `ruoxinzhi/ifz-ops`;
its first CI run `47837714621` passed. The operations suite now has 34 tests,
including managed-host rename compatibility, failure restoration and permission refusal.

Production inspection found anonymous GitHub API quota failures on the Hong Kong
shared egress. The next publication adds Git HTTPS reference discovery as a bounded
fallback while retaining immutable-commit downloads and complete package validation.
Its regression reproduces a 403 and verifies successful candidate staging; malformed
and wrong-branch advertisements remain rejected. Linux verification also exercised
the real Git HTTPS endpoint before running all seven suites successfully.

## Live acceptance

All three production nodes automatically moved from `eb70f1942e66d61ddd76eb4427bcd0d2da734e28`
to `230763566870a4cb6dbeca996404d741745a4d29`, after successful Actions run
`47845778543`. No manual uploads or restarts were used for that update. The earlier
first installation used backup-and-readback SFTP migration; Singapore additionally
used one controlled restart of its exact existing entry process.

The live relay probe passed on every node with seven simultaneous guests, 4096
binary bytes per direction per guest, overflow rejection, seat cleanup and admin
authentication. The discovery responses are identical across the three endpoints.
Every node retains its local admin token and telemetry directories; live data is
outside the release file allowlist. Failed-release rollback was exercised in the
isolated Linux process suite, not by deliberately breaking production.

The everyday workflow is documented in README: run the tests, commit the intended
server files and push `main`. CI alone publishes `deploy`. Operations tools are in
the separate private repository; their changes do not install a service on the nodes.
Configuration ownership is explicit: managed nodes reject legacy direct config pushes
and direct operators to the server repository. The operations suite has 36 tests.
