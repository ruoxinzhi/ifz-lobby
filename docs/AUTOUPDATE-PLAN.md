# Full server deployment through GitHub

Scope: publish the current server implementation, public node configuration and
deployment scripts; enable verified automatic deployment on noble, de3 and sgp01.
Credentials, room data, telemetry and local operational evidence stay outside Git.

## Work

- [x] Confirm the repositories, existing credentials and server control channels.
- [x] Consolidate the newer server implementation into the server repository.
- [x] Add complete release packages, node profiles, validation and rollback tests.
- [ ] Publish only CI-validated packages through an immutable GitHub release reference.
- [ ] Publish the local operations tools in a private GitHub repository.
- [ ] Install the update mechanism on all three nodes and verify an automatic update.
- [ ] Record deployed revisions and the local edit/commit/push workflow.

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
