# Backup & Restore

Artha uses a **Grandfather-Father-Son (GFS)** rotating backup strategy. After successful encryption, `vault.py encrypt` attempts to publish an archive of every registered file. It keeps one archive per date and tier. A managed retry with an identical revision defers; a changed revision replaces the existing archive only after the new archive passes validation. Unmanaged retries, including `vault.py encrypt`, defer when a same-day archive exists.

---

## What Gets Backed Up

The backup registry is declared in `config/user_profile.yaml → backup`. By default:

| Type | Count | Example |
|---|---|---|
| Encrypted state (`*.md.age`) | 9 files | finance, health, immigration… |
| Plain state (`*.md`) | 22 files | goals, home, kids, open_items… |
| Config files | 4 files | user_profile.yaml, routing.yaml… |

Plain state and config files are encrypted on-the-fly before being stored, so all backups are encrypted at rest.

---

## Backup Tiers

| Tier | When | Retention |
|---|---|---|
| **daily** | Days with no higher-priority tier | 7 |
| **weekly** | Sunday | 4 |
| **monthly** | Last day of the month | 12 |
| **quarterly** | Mar 31, Jun 30, Sep 30 | 4 |
| **yearly** | Dec 31 | 3 |

Higher tiers take precedence. Once the new archive passes verification and is cataloged, Artha retires the oldest excess archives in that tier. The GFS catalog and its off-repo mirror each retain up to 30 dated archives under normal rotation. Legacy excess is retired as each tier gets a replacement. Separate off-repo State File snapshots retain the newest 30.

A managed same-day replacement requires the current run ID. It decrypts and verifies all members and pinned revisions before replacement; an unavailable key or failed validation refuses replacement. A durable intent and `.prev` copy protect interrupted publication. Snapshot, validation and mirror reconcile interrupted revisions under the shared source publication lock before proceeding. The mirror takes that lock before its destination lock and holds it through replacement, using one catalog generation to verify source digests and ZIP integrity. It reports new and revised counts separately. A revision does not add another archive for that date or change tier limits.

Catch-up `finish` runs GFS, off-repo snapshot, restore drill and mirror in that order.
The snapshot and drill are blocking; GFS and mirror failures remain visible warnings
until fixed. The drill omits only `state/.handoff.json`; all other members must
match byte for byte. An unchanged same-day snapshot is accepted; a bad one never
counts. The handoff seal is last, after protection.

---

## Windows Directory Privacy and Named Streams

An existing Artha backup directory can inherit an ACL from its parent. If it is owned by
the current user and grants access only to that user (or owner rights), SYSTEM and optionally
Administrators through inherited plain allow ACEs, backup protects that directory with a
nonpropagating owner/SYSTEM DACL. Configurable directories require an Artha checkout ownership
marker before repair. Other principals, CREATOR OWNER, deny entries, inherit-only entries,
null DACLs and malformed permissions are refused, not repaired.
Reparse points are refused as directories; offline or cloud attributes without a reparse point
are not themselves a rejection.

GFS and State File snapshots preserve user named streams byte-exact, including `Zone.Identifier`.
The OS-managed security stream is excluded from capture, restore and drill
verification; other names, including similar names, remain subject to normal verification.
GFS publication refuses if captured stream names or bytes differ from the pinned inventory;
same-day retries also refuse archives with missing or corrupt user streams. Combined State
File restore and drill compare stream bytes against the snapshot.

---

## Storage Layout

Each GFS backup is a single ZIP containing all registered files for that day.

```
backups/
  daily/
    2042-03-14.zip        ← one ZIP per day, all registered files inside
    2042-03-13.zip
  weekly/
    2042-03-08.zip
  monthly/
    2042-02-28.zip
  quarterly/
    2042-03-31.zip
  yearly/
    2041-12-31.zip
  manifest.json           ← outer catalog: ZIP keys → sha256, tier, date, file_count
```

Inside each ZIP:
```
manifest.json                 ← internal: sha256 + restore_path per file
state/immigration.md.age      ← encrypted state: copied as-is
state/goals.md.age            ← plain state: encrypted on-the-fly
config/user_profile.yaml.age  ← config: encrypted on-the-fly
```

---

## CLI Commands

```bash
# Create a backup now (also runs automatically on every vault.py encrypt)
python scripts/backup.py snapshot

# Show ZIP catalog, tier counts, and last validation date
python scripts/backup.py status

# Validate the newest backup ZIP (decrypt all files + 5 integrity checks each)
python scripts/backup.py validate

# Validate a single domain or specific date
python scripts/backup.py validate --domain finance
python scripts/backup.py validate --date 2042-02-28

# Preview a full restore without writing anything
python scripts/backup.py restore --dry-run

# Restore all files from a snapshot
python scripts/backup.py restore --date 2042-03-14 --confirm

# Restore a single domain only
python scripts/backup.py restore --domain finance --confirm

# Restore state files only, skip config (safe on an already-configured system)
python scripts/backup.py restore --data-only --confirm

# Cold-start install on a new machine from a ZIP
python scripts/backup.py install /path/to/2042-03-14.zip --confirm
python scripts/backup.py install /path/to/2042-03-14.zip --data-only --confirm
```

> `vault.py` forwards backup commands for backward compatibility: `python scripts/vault.py backup-status` → runs `backup.py status`.

---

## Fresh-Install Rebuild (Cold-Start)

A backup ZIP is fully self-sufficient to rebuild Artha from scratch:

1. Clone or copy the Artha directory to the new machine
2. Install `age`: `brew install age` (macOS) or `winget install FiloSottile.age` (Windows)
3. Create the venv: `python scripts/preflight.py` (auto-creates on first run)
4. Import your private key:
   ```bash
   python scripts/backup.py import-key
   # Paste your AGE-SECRET-KEY-... and press Ctrl-D
   ```
5. Check readiness: `python scripts/backup.py preflight`
6. Restore: `python scripts/backup.py install /path/to/YYYY-MM-DD.zip --confirm`

---

## Key Backup — Do This Now

Your age private key is the **single point of failure**. Without it, every backup ZIP is unrecoverable.

```bash
python scripts/backup.py export-key
```

Store the output in your password manager (1Password, Bitwarden, etc.) or a printed copy in a safe. **Not** in email, cloud notes, or any synced file.

---

## Validation Checks

When `validate-backup` runs, each file in the ZIP is verified:

1. **SHA-256 integrity** — matches checksum in the internal manifest
2. **`age` decrypt succeeds** — key is accessible, ciphertext intact
3. **Non-empty output** — decrypted content is not blank
4. **YAML frontmatter** — file begins with `---` (state files; config files exempt)
5. **Word count ≥ 30** — file contains meaningful content (state files only)

Failures are logged to `state/audit.md` with `BACKUP_VALIDATE_FAIL`.

Plain Work State Files are checked for byte integrity, not Markdown shape. An empty Work Career file is named and left out of new backups. Restore never replaces a non-empty live file with an empty member. It reports `Restore incomplete` and exits 1 for selected files it cannot restore. Private inventory and unregistered ciphertext are listed separately as held for owner review. They do not fail a full restore, but requesting only an unregistered member with `--domain` exits 1. A checksum, pinned revision or decryption failure still blocks the restore.

To recover `state/work/work-career.md.age`, run `age --decrypt --identity - state/work/work-career.md.age` in your own terminal from the checkout, then enter its original age identity and send EOF.

---

## Health Monitoring

`vault.py health` warns if:
- No backups exist yet
- No validation has ever been run
- Last validation was more than 35 days ago

**Recommended**: run `backup.py validate` monthly, or after any significant state update. Auto-validation inside `backup.py snapshot` covers weekly checks automatically.
