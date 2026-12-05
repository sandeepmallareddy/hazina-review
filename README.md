# hazina-review

hazina-review measures how much substantial engineering work your repositories hold. It runs
on your computer, uses your own AI account (Claude or Codex) to read the code, and gives you
one zip to send to Hazina Labs.

Nothing leaves your computer until you send the zip yourself.

Questions: **[partners@hazinalabs.com](mailto:partners@hazinalabs.com)**

## 1. What you need

- Python 3.11 or newer, `git` and `pipx`
- **One** AI tool, installed and signed in: **Claude Code** or **Codex**

Claude Code is used by default. To use Codex, add `--provider codex` to the commands below.
hazina-review is tested on macOS and Linux.

Already have everything? Skip to [Install](#2-install). Otherwise, open the steps you need:

<details>
<summary><b>Python, git and pipx</b></summary>

Check what you have:

```bash
python3 --version      # needs 3.11 or newer
git --version
pipx --version
```

Install what is missing:

| | macOS ([Homebrew](https://brew.sh)) | Ubuntu / Debian |
|---|---|---|
| Python | `brew install python` | `sudo apt install python3` |
| git | `brew install git` | `sudo apt install git` |
| pipx | `brew install pipx` | `sudo apt install pipx` |

Then run `pipx ensurepath` once and open a new terminal.

</details>

<details>
<summary><b>Claude Code</b> (install and sign in)</summary>

Install:

```bash
curl -fsSL https://claude.ai/install.sh | bash      # macOS or Linux
brew install --cask claude-code                     # or, on macOS with Homebrew
```

On Windows (PowerShell): `irm https://claude.ai/install.ps1 | iex`

Sign in:

```bash
claude auth login
```

A browser window opens. Log in with a Claude Pro, Max, Team or Enterprise account, or with
your Claude Console account. Check it worked:

```bash
claude auth status      # should say "loggedIn": true
```

Using an API key instead? Set `ANTHROPIC_API_KEY` in your terminal before you run the tool.

</details>

<details>
<summary><b>Codex</b> (install and sign in)</summary>

Install:

```bash
curl -fsSL https://chatgpt.com/codex/install.sh | sh     # macOS or Linux
brew install --cask codex                                # or, on macOS with Homebrew
npm install -g @openai/codex                             # or, with npm
```

Sign in:

```bash
codex login
```

Choose **Sign in with ChatGPT** and use a Plus, Pro, Business, Edu or Enterprise account.
Check it worked:

```bash
codex login status      # should say you are logged in
```

Using an API key instead? `printenv OPENAI_API_KEY | codex login --with-api-key`

On Ubuntu 23.10 and later, Codex also needs a one-time setup by an administrator. The check in
step 3 prints the exact commands.

</details>

The AI tool's use is billed to that account: a subscription's usage limits, or API charges.

## 2. Install

```bash
pipx install git+https://github.com/sandeepmallareddy/hazina-review.git@v0.2.1
```

Or download the `.whl` file from the
[latest release](https://github.com/sandeepmallareddy/hazina-review/releases/latest) and run
`pipx install ./hazina_review-0.2.1-py3-none-any.whl`.

Already have an earlier version? Replace it:

```bash
pipx install --force git+https://github.com/sandeepmallareddy/hazina-review.git@v0.2.1
hazina-review --version      # should print 0.2.1
```

## 3. Check your computer

```bash
hazina-review --check --skip-model-check
```

This is free and takes a few seconds. If a line starts with `✗`, it tells you what to fix.

## 4. Run

Use a **fresh, full clone** of each repository, not the folder you work in. The tool runs the
project's own install, build and tests, and that changes files.

```bash
git clone <your-repository-url> ~/hazina/my-repo
hazina-review ~/hazina/my-repo
```

Several repositories, one after another:

```bash
hazina-review ~/hazina/api ~/hazina/web ~/hazina/mobile
```

Many repositories: clone them all into one folder, then review every repository in it:

```bash
hazina-review --all ~/hazina
```

- It usually takes 15 to 60 minutes per repository. It prints a line every minute so you
  know it is still working. Keep the computer awake and plugged in.
- The AI part is billed to your Claude or Codex account. The build and tests cost nothing
  extra.

## 5. Send

At the end it prints the zip to send:

```text
Zip to send: /home/you/hazina-review-out.zip
```

Then email the zip to **[partners@hazinalabs.com](mailto:partners@hazinalabs.com)**.

## If it stops

The last lines always say what happened and what to type next.

| What you see | What to do |
|---|---|
| Your account reached its usage limit | When the limit resets, run `hazina-review --resume hazina-review-out`. Finished repositories are kept. |
| Not signed in | Run `claude auth login` (or `codex login`), then `hazina-review --resume hazina-review-out`. |
| A `✗` in the check | Fix what that line says, then run the same command again. Nothing was billed. |
| You pressed Ctrl-C, closed the terminal, or the computer restarted | Run `hazina-review --resume hazina-review-out`. Closing the terminal is treated like Ctrl-C: progress is saved. |
| The disk is full | Free some space, then run the `--resume` command it prints. |
| The computer ran out of memory | Close other programs, or run that repository on its own with `--build discover`, then resume. |
| The last run stopped without finishing a repository, "possibly killed by the system" | Resume. The tool tries that repository once more. If two tries stop the same way, it skips it: run it alone with `--build discover`. |
| Another hazina-review run is using this folder | Wait for it to finish, or give this run its own folder with `--out`. A lock left by a run that stopped is taken over by itself. If you are sure no other run is going, delete the lock file the message names. |
| Git is older than 2.22 | Update git. The run did not start. |
| An `!` line about a network host that did not answer | Check your connection. The run still goes ahead; the PR count and public check will be empty; pass `--no-remote-probe` to skip them. |
| An `!` line about a missing build tool (Node, Java, Python's venv module and so on) | Install it to get build results for that repository, or carry on without them. The run still goes ahead. |
| An `!` line saying the build check does not build Flutter (or Dart) projects | Nothing to do. Its build results will be empty. |
| Any other `!` line | It names its fix. The run still goes ahead. |
| The progress file could not be read | Start fresh: `hazina-review <the same repositories> --out <a new folder>`. |
| The build or tests fail | Nothing to do. Whether it builds is part of the result. |
| Anything else | Email `hazina-review-out/hazina-review-log.txt` to [partners@hazinalabs.com](mailto:partners@hazinalabs.com). It holds versions, timings and errors, never your code or sign-in details. |

`--resume` only redoes what did not finish, with the same settings as before.

If the computer goes to sleep, the log notes it ("the computer seems to have slept for N
min"). Timings for that repository then include the sleep. Nothing is lost.

When a repository finishes, the screen lists what was left empty and why. The log holds every
one.

If the tool itself fails, it says so and writes a short record of the fault to the log, or to
`hazina-review-crash.txt` if no log was open yet. The record holds no code and no paths.
Email that file to us.

**Exit codes** (for scripts): `0` every repository done; `1` the run reached the end but some
repository did not complete (what could be measured is written); `2` refused or stopped before
it began, a check failed, another run is using the folder, or the run stopped early and can be
resumed; `3` the tool itself crashed.

## Good to know

- **Some results can be empty.** Empty means "not measured", never zero, and each one says
  why. The common reasons:
  - **Pull request count:** it is read with your own git login (`git ls-remote`). If that
    command would ask for a password or an SSH passphrase, the tool does not ask; the count is
    left empty. Running `ssh-add` first, or a credential helper, avoids that.
  - **Build and tests:** the tool uses the tools already on your computer (Node, Python,
    Java, Flutter and so on). A project that needs a tool you do not have is reported as
    "this machine could not build it". That is not a fault.
  - **Vulnerable dependencies:** checked after a full build with the project's own package
    manager. For Python projects it needs `pip-audit` (`pipx install pip-audit`) and a
    `requirements.txt` with every version pinned (`name==1.2.3`).
  - **History-based counts:** a shallow clone (`git clone --depth ...`) leaves them empty or
    low. Clone the full history.
- **Secrets in history:** the tool counts likely secrets (keys, tokens) across the whole
  history of the checked-out branch. Only the count goes in the zip, never the secret or where it is.
- **Windows** is not tested. Use macOS, Linux, or WSL on Windows. On WSL, install the AI tool
  inside WSL; if `which -a claude.exe` finds a Windows copy, the tool may pick that one and
  fail. Run it with the Windows folders taken off `PATH` for that session.

## If you sent results from an earlier version

They stay valid; there is no need to run them again. Versions 0.2.0 and later measure more, and
every file they write names the repository (earlier versions named it in `measurement.json`
only). If you run a newer version on a repository you already sent, we keep both: the newer result is shown, the
older one stays in that repository's history. Results from different versions can be sent in
the same email.

## Options

| Option | What it does |
|---|---|
| `--all DIR` | Review every git repository directly inside `DIR`. |
| `--out DIR` | Where to put the results (default `./hazina-review-out`). |
| `--build discover` | Install and build, list the tests but do not run them. Faster than the default (`full`). |
| `--no-build` | Skip the install, build and tests. Fastest, but those results are left empty. |
| `--no-remote-probe` | Make no network calls of its own: no `git ls-remote`, no GitHub lookup, no dependency audit. Use it for a repository you do not trust. |
| `--provider codex` | Use Codex instead of Claude. |
| `--model ID` | Use a different model. Defaults: `claude-opus-5` for Claude, `gpt-6-sol` for Codex. |
| `--resume DIR` | Carry on with a run that stopped. |
| `--check` | Only check your computer. Add `--skip-model-check` to make it free. |
| `--version` | Print the version. |

`hazina-review --help` lists every option.

## Privacy

- The AI reads a temporary copy of your committed files and history, which is deleted
  afterwards. Password-like files (`.env`, keys, credentials) are left out of the copy.
- The zip holds numbers and short sentences describing the kind of work, never your code.
  It also names each repository (`owner/repo` from its git remote, or the folder name) and
  the company it belongs to.
- Three read-only network calls are made from your machine: `git ls-remote` on the remote,
  one anonymous GitHub lookup (GitHub remotes only) and, after a full build, the package
  manager's audit. `--no-remote-probe` turns all three off.
- With Claude, the AI can read only that copy. With Codex, its sandbox blocks writes but it
  can read other files your account can read.

Full details: [SECURITY.md](SECURITY.md).

## If you want us to run it

**Not recommended:** this sends us your full source code and history. If your policy does not
allow that, run the tool yourself as above.

If it does, give us the code in one of two ways.

**Git bundles.** Make one bundle per repository (a single file holding all its branches,
tags and history):

```bash
cd ~/hazina/my-repo
git bundle create ../my-repo.bundle --all
git bundle verify ../my-repo.bundle      # should say "is okay"
```

Then email the `.bundle` files to
**[partners@hazinalabs.com](mailto:partners@hazinalabs.com)**. A bundle holds only committed
work. If a bundle is too large to attach, upload it to a file-sharing service
and email us the link.

**GitHub access.** In each repository, open **Settings → Collaborators** (or **Collaborators
and teams**), click **Add people** and enter
[`sandeepmallareddy`](https://github.com/sandeepmallareddy). In an organization
repository, choose the **Read** role. A repository on a personal account cannot be shared
read-only: GitHub always gives collaborators write access there. If that is a concern, move
the repository to an organization first, or send a bundle instead. Then email
**[partners@hazinalabs.com](mailto:partners@hazinalabs.com)** to tell us which repositories
you shared. You can remove the access once we are done.

---

**Hazina Labs** · [hazinalabs.com](https://hazinalabs.com) ·
[partners@hazinalabs.com](mailto:partners@hazinalabs.com)
