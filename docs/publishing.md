# Publishing

The private checkout has no GitHub address and refuses every push, local or
network, before any scan or other hook work. The private-checkout marker is tracked and
never exported. For backups use `git bundle create /absolute/backup.bundle --all`; verify
with `git bundle verify /absolute/backup.bundle`. Do not add a GitHub remote to the private checkout.

The public clone is separate. It contains only files copied from the private checkout by
`tools/publish.py`. Start `public-files.txt` empty. To approve a file, enter its exact path and
SHA-256, separated by one space (one entry per line; no wildcards). Obtain the hash from
`python -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" PATH`
and review the file. A changed file is blocked until its new
hash is approved again. Add `100755` after the hash only for an executable; other files are
`100644`. The publisher refuses missing files, uncommitted changes, forbidden paths, any
`.gitignore`, and the private-checkout marker. It exports generic `public.gitignore` as `.gitignore`.
It scans selected UTF-8 text with the private word list; gitleaks must be installed and pass.
Binary, images, archives, controls and hidden characters are refused. It shows every changed line
against the previous public clone, then stops. The preview digest is not an approval.

On each configured writer, from the private checkout:

```text
git config --local core.hooksPath .githooks
git config --local privacy.name "Your Name"
git config --local privacy.email "12345+handle@users.noreply.github.com"
git config --local privacy.denylist "/absolute/private/path/words.txt"
```

Use your actual GitHub noreply address and the same configured name for author and committer.
The word list is private, UTF-8, one literal per line; it cannot be missing, empty or unreadable.
`ARTHA_PRIVACY_DENYLIST` overrides the Git setting. The fallback is
`config/privacy_denylist.local.txt` or `~/.artha-local/privacy_denylist.txt`.
Never commit the list. The public hook uses the same list through a local Git setting installed
by the publisher. Use Python and Git for Windows; no shell scripts are needed for publishing.

Run `python tools/publish.py --public /absolute/public-clone --export /absolute/empty-folder`.
For approval, rerun with `--approve DIGEST` in an owner terminal and type the displayed digest
when prompted. Both stdin and stdout must be terminals. The publisher creates one commit, with
the configured identity and a UTC date, and stores its exact commit and digest in an external
approval receipt. It installs the public clone's hook, which accepts only that commit on `main`
and refuses amended commits, merges, extra branches, tags and force pushes. It never pushes.
The owner runs the printed `git -C "/absolute/public-clone" push origin main` command.
The receipt defaults to `~/.artha-local/public-approval.json`; `ARTHA_PUBLIC_APPROVAL` or
local Git `privacy.approval` can select another path outside both clones. Keep it private.

Hooks can be bypassed with `--no-verify` or by copying files elsewhere. An agent with shell
access can imitate a terminal; the GitHub login that can write to the public repository must
not be available to agents. The real protection is that the private repository has no GitHub
address and the public clone contains only approved files. Review file contents and
the complete diff yourself: scanners cannot identify unknown personal data, encoded content
or information known only to a person. A public clone must not be reused for daily work.
Git may contact a remote to learn its refs before running pre-push; never add a network
remote to the private checkout. The public clone must start with no commits; later publications
must start at exactly the last approved commit and add one child commit.
