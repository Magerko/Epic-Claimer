<h1 align="center">Epic-Claimer</h1>

<p align="center">
  <b>English</b> ·
  <a href="README.ru.md">Русский</a> ·
  <a href="README.uk.md">Українська</a>
</p>

<p align="center">
  <b>Free games from the Epic Games Store land in your library on their own.</b><br>
  A real browser signs in, a neural network gets through the captcha, the giveaway is claimed. Twice a day, without you.
</p>

<p align="center">
  <a href="https://github.com/Magerko/Epic-Claimer/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/Magerko/Epic-Claimer?style=for-the-badge&amp;labelColor=1f2430&amp;label=Stars&amp;logo=github&amp;color=f5b301"></a>
  <a href="https://github.com/Magerko/Epic-Claimer/releases"><img alt="Downloads" src="https://img.shields.io/github/downloads/Magerko/Epic-Claimer/total?style=for-the-badge&amp;labelColor=1f2430&amp;label=Downloads&amp;color=2ea44f"></a>
  <a href="https://github.com/Magerko/Epic-Claimer/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/Magerko/Epic-Claimer?style=for-the-badge&amp;labelColor=1f2430&amp;label=Release&amp;color=3b82f6"></a>
  <a href="https://t.me/magerdev1"><img alt="Telegram" src="https://img.shields.io/badge/Telegram-%40magerdev1-26A5E4?style=for-the-badge&amp;labelColor=1f2430&amp;logo=telegram&amp;logoColor=white"></a>
  <br>
  <a href="https://github.com/Magerko/Epic-Claimer/forks"><img alt="Forks" src="https://img.shields.io/github/forks/Magerko/Epic-Claimer?style=for-the-badge&amp;labelColor=1f2430&amp;label=Forks&amp;color=8b5cf6"></a>
  <a href="https://github.com/Magerko/Epic-Claimer/commits/main"><img alt="Last commit" src="https://img.shields.io/github/last-commit/Magerko/Epic-Claimer/main?style=for-the-badge&amp;labelColor=1f2430&amp;label=Last%20commit&amp;color=0ea5e9"></a>
  <a href="https://github.com/Magerko/Epic-Claimer/releases/latest"><img alt="Platform" src="https://img.shields.io/badge/Platform-Windows%20%7C%20Linux%20%7C%20macOS%20%7C%20Docker-64748b?style=for-the-badge&amp;labelColor=1f2430"></a>
  <a href="https://github.com/Magerko/Epic-Claimer/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/github/license/Magerko/Epic-Claimer?style=for-the-badge&amp;labelColor=1f2430&amp;label=License&amp;color=64748b"></a>
</p>

<p align="center">
  <a href="https://github.com/Magerko/Epic-Claimer/releases/latest/download/Epic-Claimer.zip"><b>⬇ Download</b></a> ·
  <a href="#option-1-in-the-github-cloud">Run in the cloud</a> ·
  <a href="#option-2-on-your-own-computer">Run on your computer</a> ·
  <a href="#if-something-went-wrong">Troubleshooting</a>
</p>

<p align="center">
  <img src="docs/captcha.gif" alt="A neural network solving Epic's captcha: it marks the right items and drags a piece into place" width="420">
</p>

<p align="center"><sub>A recording of real runs: Gemini gets through Epic's security check. It does not solve every task on the first try; see <a href="#risks">Risks</a>.</sub></p>

Every week the Epic Games Store gives away free games, and you have to remember to click "Get". I made a program that does it for you. It opens a real browser, signs in to your Epic account, gets through the captcha with the help of Google's Gemini neural network, and claims the giveaway. It runs on its own, on a schedule, twice a day.

- it claims every free game Epic is giving away right now;
- it keeps you signed in, so the captcha mostly appears only on the first sign-in;
- it can handle Epic's two-factor protection (a code from a Gmail email or from an authenticator app);
- it sends you a summary in Telegram, if you want;
- it works in the GitHub cloud, on your computer (Windows, Linux, macOS) or on a server in Docker;
- it supports several accounts and proxies.

The program's own messages are in Russian for now. This guide quotes them exactly as they appear on screen, with a translation in parentheses next to each one. Yes/no questions accept `y` and `n`.

News and updates are in my Telegram channel, [@magerdev1](https://t.me/magerdev1).

## Contents

- [What you need](#what-you-need)
- [Choose a way to run it](#choose-a-way-to-run-it)
- [Step 0. Gemini key](#step-0-gemini-key)
- [Option 1. In the GitHub cloud](#option-1-in-the-github-cloud)
- [Option 2. On your own computer](#option-2-on-your-own-computer)
- [Option 3. On a server with Docker](#option-3-on-a-server-with-docker)
- [If your account has two-factor protection](#if-your-account-has-two-factor-protection)
- [Telegram notifications](#telegram-notifications)
- [If something went wrong](#if-something-went-wrong)
- [Several accounts and a proxy](#several-accounts-and-a-proxy)
- [All settings](#all-settings)
- [Risks](#risks)
- [Credits and license](#credits-and-license)

## What you need

1. **An Epic Games account**: the one that will receive the games. It is better not to use your main one; the reason is in [Risks](#risks).
2. **A Gemini key**: a password the program uses to talk to Google's neural network. It is free and takes a minute to get ([Step 0](#step-0-gemini-key)).
3. **A GitHub account**: only if you choose to run it in the cloud. Signing up is free: https://github.com/signup.

A word of honesty about the key. The Gemini API is not available in every country. Russia and Belarus, for example, are not on the list of supported regions ([the list](https://aistudio.google.com/docs/available-regions)), so from there you cannot get a key without a VPN. You need the VPN only at the moment you get the key. If you run the program on your own computer from such a country, the requests to Gemini also go from your computer, so you will need the VPN all the time. In the GitHub cloud the requests go from GitHub's servers, so once you have the key you no longer need a VPN. This is my understanding of the regional rules, not a verified fact, so keep a VPN at hand just in case.

## Choose a way to run it

| Way | What it is | Who it is for |
|---|---|---|
| **In the GitHub cloud** | The program runs on GitHub's servers, so you can turn your computer off. Free | Beginners and anyone who does not want to keep a computer on. **I recommend starting here** |
| **On your own computer** | Windows, Linux or macOS, started with a double click | People whose computer is on most of the time anyway, and people who find it easier to sign in to Epic by hand once |
| **On a server (Docker)** | A container that runs all the time | People who have their own server and know what Docker is |

## Step 0. Gemini key

You need this whichever way you choose.

1. Open https://aistudio.google.com/apikey and sign in to your Google account.
2. Click "Create API key" and pick a project (if the site offers to create a new one, agree).
3. Copy the key that appears. It is long and starts with `AIza` or `AQ.`.
4. Do not show it to anyone and do not publish it.

How to tell it worked: the key is listed on the page, and you have copied all of it.

The key is spent mostly on the first sign-in to Epic. After that the session is saved and the captcha does not appear when signing in, so the limits of a free key are enough.

## Option 1. In the GitHub cloud

Two words you need to know here. A **repository** is a folder with a project's files on the GitHub site. A **secret** is a setting whose value GitHub stores encrypted and does not show to anyone, not even you, after you save it. Passwords and keys go there.

The idea: you make your own copy of the repository, put your secrets into it, and GitHub runs the program on its own server.

### 1. Make your own copy

1. Sign in at https://github.com. If you do not have an account, sign up.
2. Open the project page: https://github.com/Magerko/Epic-Claimer.
3. Click the green "Use this template" button, then "Create a new repository".
4. In the "Repository name" field type any name, for example `my-epic-claimer`.
5. **Be sure to choose "Private".** This is a closed copy that only you can see. The program will not run in a public copy: the job is deliberately skipped there. That is the right behavior, because in a public copy strangers could see the run history and your saved Epic sign-in.
6. Click "Create repository".

How to tell it worked: the page of your copy opens, and "Private" is written next to its name.

<details>
<summary>If there is no "Use this template" button</summary>

1. On GitHub click "+" in the top right corner → "New repository", choose "Private" and create an empty repository.
2. On the project page open the file `.github/workflows/epic-claimer.yml`, click "Raw" and copy all of the text.
3. In your empty repository click "creating a new file" (or "Add file" → "Create new file"). In the name field type `.github/workflows/epic-claimer.yml` (the slashes create the folders) and paste the text you copied.
4. Click "Commit changes" and confirm.

The remaining steps are the same.
</details>

### 2. Add the secrets

1. In your copy open the "Settings" tab (in the top row of tabs, on the right).
2. In the left menu click "Secrets and variables", then "Actions".
3. Click "New repository secret".
4. In the "Name" field type the secret's name, in the "Secret" field its value, and click "Add secret".
5. Repeat for each secret in the tables. Type the names exactly, in capital letters.

**Required:**

| Name | What to enter |
|---|---|
| `EPIC_EMAIL` | the email of your Epic account |
| `EPIC_PASSWORD` | the password of your Epic account |
| `GEMINI_API_KEY` | the key from [Step 0](#step-0-gemini-key) |

**Optional:**

| Name | When you need it |
|---|---|
| `MAIL_APP_PASSWORD` | your account uses a code sent to Gmail: [instructions](#if-your-account-has-two-factor-protection) |
| `MAIL_USER` | the code goes not to the Epic account's email but to another Gmail mailbox |
| `MAIL_IMAP_HOST` | your email is not Gmail (default `imap.gmail.com`) |
| `EPIC_TOTP_SECRET` | your account uses an authenticator app: [instructions](#if-your-account-has-two-factor-protection) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | notifications: [how to get them](#telegram-notifications) |
| `EPIC_ACCOUNTS`, `EPIC_PROXY` | several accounts and a proxy: [description](#several-accounts-and-a-proxy) |
| `GEMINI_MODEL` | to change the Gemini model if the default one does not respond |

How to tell it worked: on the "Actions secrets and variables" page the names of your secrets are listed under "Repository secrets". You will not see the values; that is by design.

### 3. Run it by hand the first time

1. Open the "Actions" tab in your copy.
2. In the list on the left choose "Epic-Claimer".
3. On the right click the grey "Run workflow" button, and in the small window that opens click the green "Run workflow" once more.
4. After a few seconds refresh the page (F5): a new row with a yellow circle appears in the list. Click it.

The first run is the longest and the hardest, usually 5 to 10 minutes. It downloads the browser (after that it is kept in GitHub's cache), and the program signs in to Epic from scratch. When signing in from GitHub's servers for the first time, Epic shows a captcha with pictures up to three times: after the email, after the password, and after the two-factor code. The neural network solves it by itself, but not every task on the first try. Wait until the circle turns green or red. **If the first run is red and the reason mentions the captcha, just run it again:** for me the sign-in from GitHub's servers did not succeed on the first run either. After that the sign-in is saved, and a normal run takes about two minutes, with no captcha and no emails with codes.

### 4. Look at the result

1. On the run's page click "Summary" on the left.
2. At the very bottom of the page is the report «Epic-Claimer — итог прогона» (Epic-Claimer — run summary). For each game it says what was done with it: «забрана» (claimed), «уже в библиотеке» (already in the library), «пропущена» (skipped), «не удалось забрать» (could not be claimed). If there are no new games, there is a line «Новых бесплатных игр нет.» (There are no new free games.). Above the report you can see which version of the program ran.
3. For details click the job «Забрать игры (только в приватном репозитории)» (Claim games (private repository only)) in the left column: there are logs for each step. The step «Проверить настройки» (Check settings), which runs only on a manual run, shows a list of what is set up and what is not, and sends a test message to Telegram if it is connected.

How to tell it worked: the run is green, and in the report your account is marked with ✅. Look in your Epic library: the new games should be there.

### What happens next

From now on everything runs on its own, on a schedule, twice a day: at 16:23 and 04:23 UTC. Epic changes the giveaway at 16:00 UTC (in summer at 15:00 UTC), so the main run happens soon after the change, and the morning one is a backup. GitHub sometimes starts jobs late; that is normal.

- **A red run** means a failure: the sign-in failed, or at least one game could not be claimed. GitHub will email you; look for the cause in "Summary" and in the [error table](#if-something-went-wrong).
- **Updates arrive on their own.** Each run takes the latest released version of the program from https://github.com/Magerko/Epic-Claimer, so there is nothing to download or update. If the project has no release yet, the `main` branch is used.
- **The sign-in is saved** between runs in the service branch `data-persistence` of your copy, as one encrypted file. The encryption key is made from your Epic password and your Gemini key: if you change either of them, the next run signs in again from scratch. That is not an error.
- You can turn off the schedule: delete or comment out the two `cron` lines in the file `.github/workflows/epic-claimer.yml`.
- **If you ran an old version in the cloud** (before December 2026): the sign-in was then stored in the `data-persistence` branch without encryption. The new version replaces it with an encrypted file by itself, but GitHub keeps old copies for a while. After the first run of the new version, go to "Password & Security" on the Epic site and sign out of your account on all devices: the old saved sign-in will stop working, and the program will sign in again on the next run.

## Option 2. On your own computer

The program installs everything it needs by itself; you do not have to install anything. You start it with a double click on a file. I tested this on Windows 11 and Ubuntu 24.04. I did not test it on macOS.

### Download and unpack

1. Download the archive: **[Epic-Claimer.zip](https://github.com/Magerko/Epic-Claimer/releases/latest/download/Epic-Claimer.zip)**. This link always points to the latest version.
2. Unpack the archive: on Windows right-click the file → "Extract All…", on macOS double-click it. Put the folder somewhere permanent, for example in "Documents": autostart will later refer to this path.

### Windows

1. Open the unpacked folder and double-click `start.bat`.
2. A black window opens. This is the **terminal**: a window where the program writes what it is doing and you answer with the keyboard. Do not close it until it says it has finished.
3. If Windows shows a blue window "Windows protected your PC", click "More info", then "Run anyway". The file is not signed with a certificate, so the system reacts like this to any unfamiliar program.

### Linux

1. Open the folder in your file manager, right-click an empty spot → "Open in Terminal".
2. Type `bash start.sh` and press Enter.

You need `curl` or `wget`: the uv package manager is downloaded with one of them. Most systems already have one.

### macOS

1. Double-click `start.command`.
2. If macOS blocks the file (it "can't be opened because the developer cannot be verified"): right-click the file → "Open" → "Open" once more.
3. If the file does not open because of permissions, open Terminal (Cmd+Space, type "Terminal"), type `cd ` with a space at the end, drag the program's folder into the window, press Enter, then type `bash start.command` and press Enter again.

### What happens on the first run

1. **Installing uv.** If you do not have the uv manager (it installs Python and the libraries), `start.bat` and `start.sh` download it from https://astral.sh/uv. This happens once.
2. **Downloading the browser.** The program warns you: «нужно скачать браузер для работы с Epic (Camoufox)» (a browser is needed to work with Epic (Camoufox) and must be downloaded). This is a one-time download: about 1.3 GB to download, and about 2.5 GB on disk after unpacking. It can take a few minutes. Do not close the window.
3. **The setup wizard.** It asks questions one by one; Enter keeps the current value:
   - the email of your Epic account;
   - the password of your Epic account;
   - the Gemini key ([Step 0](#step-0-gemini-key));
   - which two-factor protection is on your account: `1` is off, `2` is an authenticator app, `3` is a code sent to Gmail. If you do not know, go to "Password & Security" on the Epic site and look. Details are in the section on [two-factor protection](#if-your-account-has-two-factor-protection);
   - the token and chat number for Telegram, if you want them ([how to get them](#telegram-notifications)).

   Passwords and keys are entered **hidden**: nothing appears on the screen while you type. That is normal. Just paste the value (right-click in the window, or Ctrl+V) and press Enter. The program answers «Принято» (Accepted).
4. **Checking the settings and the first claim.** The program writes «Проверяю настройки...» (Checking the settings...), then «Запускаю забор игр. Это займёт несколько минут, окно браузера не появится.» (Starting to claim games. This will take a few minutes, no browser window will appear.)
5. **Autostart.** If everything worked («Всё в порядке.» (All good.)), it asks «Включить автозапуск? [Д/н]» (Turn on autostart? [Y/n]). Type `y` and press Enter (`yes`, `д` and `да` work too).

How to tell it worked: at the end you see «Всё в порядке.» (All good.), and the new games are in your Epic library.

### Autostart

Autostart is a task that the system runs by itself on a schedule, with no windows: twice a day, at 16:10 and 04:10 UTC (the program converts the time to your local time and shows it to you). It does not need administrator rights. The computer has to be on at that time; Windows and systemd on Linux run a missed launch at the next opportunity, cron does not.

Commands are run the same way as the launch: on Windows `start.bat command`, on Linux and macOS `bash start.sh command`.

| Command | What it does |
|---|---|
| `autostart on` | turn autostart on |
| `autostart off` | turn it off |
| `autostart status` | show whether it is on and when the next run is |
| `setup` | go through the setup wizard again |
| `check` | check the settings: Gemini, Telegram, email, the list of Epic giveaways |
| `login` | sign in to Epic by hand in a browser window (see [If something went wrong](#if-something-went-wrong)) |

To enter a command on Windows: open the program's folder, click the File Explorer address bar, type `cmd`, press Enter, and in the black window type, for example, `start.bat autostart status`.

### Where the settings and the session are stored

Everything is stored **outside the program's folder**, so you can delete the folder and download it again.

| System | Data folder |
|---|---|
| Windows | `%LOCALAPPDATA%\Epic-Claimer` (paste this into the File Explorer address bar) |
| macOS | `~/Library/Application Support/Epic-Claimer` |
| Linux | `~/.local/share/epic-claimer` |

Inside: `.env` holds your settings (including the password in plain text, so do not send it to anyone), `volumes/user_data` is the saved Epic session, `volumes/logs` holds the logs (`autostart.log` is the scheduled runs), `browser` is the downloaded browser, and `venv` is a service folder with Python and the libraries.

**How to update:** download the archive again from [the same link](https://github.com/Magerko/Epic-Claimer/releases/latest/download/Epic-Claimer.zip), unpack it and run it as the first time. The settings and the session are picked up from the data folder. **You have to turn autostart on again after updating** (`autostart on`): it remembers the path of the folder it was turned on from, and the new command replaces the old task.

**How to remove it:** run `autostart off`, then delete the program's folder and the data folder from the table above.

## Option 3. On a server with Docker

For people who know what Docker and Docker Compose are. The image is built from the source code and needs a few gigabytes on disk: the browser layer alone weighs about 2.5 GB.

```sh
git clone https://github.com/Magerko/Epic-Claimer.git
cd Epic-Claimer/docker
cp .env.example .env
```

Open `docker/.env` and fill in three lines: `EPIC_EMAIL`, `EPIC_PASSWORD`, `GEMINI_API_KEY`. Everything else is optional; those lines are commented out and described in detail in the file. Then:

```sh
docker compose up -d --build
docker compose logs -f
```

`./start.sh` in the `docker` folder does the same thing with one command.

- The container is named `epic-claimer`, restarts by itself (`restart: unless-stopped`) and is limited to 4 GB of memory.
- After it starts, the first run happens right away, and then the program works on a schedule (`CRON_SCHEDULE`, by default 04:10 and 16:10 in the time zone `SCHEDULE_TIMEZONE`, which is UTC by default). If the previous run finished less than an hour ago, the immediate run is skipped: this protects against a restart loop.
- The session and the logs are in `docker/volumes/` (the logs in `docker/volumes/logs`), and they survive the container being recreated.
- To check the settings: `docker compose exec epic-claimer uv run app/deploy.py --check`.
- To update: `git pull`, then `docker compose up -d --build` in the `docker` folder. `.env` and `volumes/` stay where they are.
- To stop: `docker compose down`.

A server has no screen, so the manual sign-in (`--login`) cannot open there. If you need a manual sign-in, do it on a computer with a desktop, and if your account has two-factor protection, it is better to set up automatic codes: [here is how](#if-your-account-has-two-factor-protection).

## If your account has two-factor protection

Two-factor protection (2FA) means that after the password Epic asks for one more one-time code. If it is off, you do not need to do anything; skip this section. To check: on the Epic site open your account → "Password & Security".

The program can get the code in two ways. Pick the one that is turned on in your Epic account.

### Variant A. The code is sent to Gmail

The program signs in to your mailbox over the IMAP protocol, finds the email from Epic and takes the code. It only reads emails: it deletes nothing and marks nothing as read. You need an **app password**: a separate password that Google gives the program instead of your main one. Your regular mailbox password will not work.

1. Turn on 2-Step Verification in your Google account: https://myaccount.google.com/security.
2. Open https://myaccount.google.com/apppasswords, think of a name (for example `Epic-Claimer`) and click "Create".
3. Copy the 16 letters Google shows. You can keep or remove the spaces; it does not matter.

Where to put it:

- **GitHub cloud:** the secret `MAIL_APP_PASSWORD`. If the code goes not to the Epic account's email but to another Gmail mailbox, also add the secret `MAIL_USER` with that mailbox's address.
- **Your own computer:** in the wizard choose option `3` and paste the app password. If the Epic account's email is not Gmail, the wizard also asks for the Gmail address where the codes arrive.
- **Docker:** in `docker/.env` uncomment and fill in `MAIL_APP_PASSWORD`, and `MAIL_USER` if needed.

Other email services: the IMAP server address is set by the variable `MAIL_IMAP_HOST` (`.env.example` lists examples for Yandex, Mail.ru and Outlook). I have tested only Gmail.

### Variant B. An authenticator app (experimental)

This variant is built, but it has not been tested much yet. If it does not work, switch to variant A or to the manual sign-in.

You need a **secret key**: a set of letters and digits from which the app calculates the codes. Epic shows it when you connect the app, next to the QR code, under the link for entering the key manually. Any app will do, for example Google Authenticator.

**If the app is already connected,** you cannot view the key. You will have to disconnect the authenticator in "Password & Security" and connect it again, this time copying the key. Do not forget to connect your own app as well afterwards, so you do not lose the codes.

Where to put it:

- **GitHub cloud:** the secret `EPIC_TOTP_SECRET`.
- **Your own computer:** in the wizard choose option `2` and paste the key. The wizard accepts only the letters A–Z and the digits 2–7; spaces and letter case do not matter.
- **Docker:** in `docker/.env` uncomment `EPIC_TOTP_SECRET`.

How to tell it worked: in `check` (on a computer) or in the step «Проверить настройки» (Check settings) (in the cloud) a line «TOTP-секрет корректен» (TOTP secret is valid) or «Почта … вход по IMAP выполнен» (Mailbox … IMAP sign-in done) appears for the account, and the sign-in itself goes through without a 2FA error.

## Telegram notifications

The program can message you in Telegram about what it claimed and what broke. A message arrives only if something was claimed or something went wrong; if there are no new games, it stays silent.

1. In Telegram find **@BotFather** and send him `/newbot`. He asks for a name and a username for the bot; at the end he sends you a **token** that looks like `123456:ABC-DEF...`. Copy it.
2. Find your new bot in search and send it `/start`. Without this the bot cannot write to you first.
3. Find **@userinfobot** and send it any message: it replies with your numeric identifier (`Id`). That is the chat id.

Where to put it:

- **GitHub cloud:** the secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
- **Your own computer:** in the wizard at the last step («Токен бота» (Bot token), «Номер чата» (Chat number)) or with the `setup` command.
- **Docker:** in `docker/.env` uncomment `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

You need both values at once, otherwise notifications will not turn on.

How to tell it worked: the settings check (`check` on a computer, the step «Проверить настройки» (Check settings) on a manual run in the cloud) sends a test message «Epic-Claimer: проверка настроек — уведомления работают» (Epic-Claimer: settings check — notifications work). It arrives on every check.

## If something went wrong

First look at the cause: in the cloud it is the run's "Summary", on a computer it is the text in the window or the file `volumes/logs/autostart.log` in the [data folder](#where-the-settings-and-the-session-are-stored), in Docker it is `docker compose logs`. Then find your text in the table.

| What you see | What to do |
|---|---|
| «неверный email или пароль Epic» (wrong Epic email or password) | Check the email and password: sign in on the Epic site in an ordinary browser with the same login. Fix `EPIC_EMAIL` and `EPIC_PASSWORD` (in the cloud these are secrets, on a computer use the `setup` command). If the password has unusual characters, type it again carefully |
| «капча не решена…» (captcha not solved…), «Epic не принял решённую капчу…» (Epic did not accept the solved captcha…) | The neural network made a mistake, or Epic asked for the check again. The program refreshes the page and retries by itself, but the number of attempts is limited. Just run it again. If it keeps happening many times in a row, check the Gemini key with the `check` command or sign in by hand with the `login` command |
| «Epic показал проверку Cloudflare («Verify you are human») — страница игры не открылась» (Epic showed a Cloudflare check ("Verify you are human"), the game page did not open) | Epic sometimes puts a Cloudflare check in front of the game page, more often for datacenter addresses (the cloud, a server). The program waits, clicks the checkbox once and reloads the page. If that did not help, run it again later |
| «Вход не удержался: магазин снова показывает гостя» (The sign-in did not hold: the store shows a guest again) or «Магазин показывает гостя, а повторный вход не удался: …» (The store shows a guest, and signing in again failed: …) | A sign-in to the Epic store lasts a few hours. The program signs in again by itself and retries the game; this message means the new sign-in did not help. The sign-in reason is written after the colon: find it in this table. Then run it again |
| «Не появилась кнопка подтверждения заказа» (The order confirmation button did not appear), «Epic не подтвердил заказ» (Epic did not confirm the order), «Заказ отправлен, но игра не появилась в библиотеке» (The order was sent, but the game did not appear in the library), «На странице нет кнопки «Get»» (There is no "Get" button on the page) | The Epic page did not behave as usual. The program retries such a failure once in the same run by itself (the text then includes «повторная попытка в этом прогоне тоже не удалась», "the second attempt in this run failed too"). Run it again; if it keeps happening for several days in a row, write in Issues |
| «Не обработана: закончилось время на аккаунт (TASK_TIMEOUT_SECONDS)» (Not processed: the time for the account ran out (TASK_TIMEOUT_SECONDS)) | The time allowed for the account was spent on earlier steps, usually on the captcha. The game will be processed on the next run. If it keeps happening, increase `TASK_TIMEOUT_SECONDS` (default 900) |
| «ключ GEMINI_API_KEY отклонён — проверьте его» (the GEMINI_API_KEY key was rejected, check it) | The key was not copied completely or has been deleted. Create a new one at https://aistudio.google.com/apikey and replace it |
| «исчерпана квота Gemini (429 RESOURCE_EXHAUSTED)…» (Gemini quota exhausted (429 RESOURCE_EXHAUSTED)…) | The key's free quota has run out. Wait a day, change the model (`GEMINI_MODEL`) or sign in by hand with the `login` command |
| «модель … недоступна — смените GEMINI_MODEL» (model … is unavailable, change GEMINI_MODEL) | Google has switched the model off. Delete `GEMINI_MODEL` or enter another working one |
| «Epic запросил код двухэтапной проверки (2FA), но способ его получения не настроен…» (Epic asked for a two-step verification (2FA) code, but no way to get it is set up…) | 2FA is on for the account. Set up [one of the two variants](#if-your-account-has-two-factor-protection) or sign in by hand with the `login` command |
| «письмо с кодом от Epic не пришло … за 120 с» (the email with the code from Epic did not arrive … within 120 s) | Check the "Spam" folder and that the code goes to exactly the mailbox you specified. Make sure IMAP is turned on in Gmail |
| «вход по IMAP отклонён — проверьте MAIL_USER и MAIL_APP_PASSWORD…» (IMAP sign-in was rejected, check MAIL_USER and MAIL_APP_PASSWORD…) | You need a Google app password, not your regular password |
| «Недоступна в вашем регионе» (Not available in your region) | This game is not available to an account from your country (in particular, some giveaways are not available to accounts from Russia). The program skips it; this is not a program error. You can use a [proxy](#several-accounts-and-a-proxy) from another country, but read [Risks](#risks) |
| «Раздача ещё не началась (кнопка «Coming Soon»)» (The giveaway has not started yet (the "Coming Soon" button)) | You do not need to do anything; the program will come back to it on the next run |
| «Это дополнение: сначала нужна основная игра» (This is an add-on: you need the base game first) | Get the base game and run again |
| «Нужен PIN родительского контроля — заберите игру вручную» (A parental control PIN is needed, claim the game by hand) | Turn off parental controls on the account or claim the game yourself |
| «превышено время обработки аккаунта» (account processing time exceeded) | Slow internet or proxy. Increase `TASK_TIMEOUT_SECONDS` (default 900) |
| «браузер не запустился…» (the browser did not start…) or «файлы браузера Camoufox повреждены…» (the Camoufox browser files are damaged…) | Run the program again; if that did not help, delete the `browser` folder in the [data folder](#where-the-settings-and-the-session-are-stored): the browser will be downloaded again. On a server: `uv run app/deploy.py --fetch-browser` |
| «прокси недоступен или указан неверно» (the proxy is unavailable or set incorrectly) | Check `EPIC_PROXY` (format `http://login:password@host:port`) |
| «не задан ни один аккаунт Epic» (no Epic account is set) or «не задан GEMINI_API_KEY» (GEMINI_API_KEY is not set) | The required settings are not filled in. On a computer run `setup`; in the cloud check the secret names: they are case-sensitive |

**Manual sign-in is the fallback.** If the automatic sign-in does not work (the captcha will not give in, 2FA cannot be set up), sign in to Epic yourself. On a computer run `start.bat login` (on Linux and macOS `bash start.sh login`): a browser window opens, sign in to Epic as usual, the window closes by itself and the session is saved. After that the program works with this session automatically. It waits for up to 10 minutes. Manual sign-in works only on a computer with a screen: there is none in the cloud or on a server, and you cannot move the session from your computer there, so for the cloud set up automatic 2FA codes.

**If that did not help.** Write in Issues: https://github.com/Magerko/Epic-Claimer/issues. Attach the error text and the last lines of the log (in the cloud, the output of the step that turned red). The program hides passwords and keys in its logs by itself, but read the text through once more before sending. **Never send** your password, Gemini key, bot token or the `.env` file. Look through the screenshots from `volumes/screenshots` too: your email may be visible in them.

## Several accounts and a proxy

<details>
<summary>How to set it up</summary>

**Several accounts.** Instead of the pair `EPIC_EMAIL` and `EPIC_PASSWORD`, set one variable `EPIC_ACCOUNTS`: a list of accounts in JSON format, **on one line**:

```json
[{"email":"a@example.com","password":"pass1"},{"email":"b@example.com","password":"pass2","proxy":"socks5://user:pass@host:1080"}]
```

Each account must have `email` and `password`. The optional fields are `proxy`, `totp_secret`, `mail_user`, `mail_app_password`, `mail_imap_host`. Any other field name gives the error «неизвестное поле (опечатка в названии?)» (unknown field (typo in the name?)). The shared `MAIL_*` values are applied to accounts that have none of their own; `EPIC_TOTP_SECRET` applies only to the account from `EPIC_EMAIL`, so when you use `EPIC_ACCOUNTS`, set `totp_secret` inside the list.

Where to set it: in the cloud, the secret `EPIC_ACCOUNTS` (the value is this whole JSON); on a computer, the line `EPIC_ACCOUNTS=...` in the `.env` file in the [data folder](#where-the-settings-and-the-session-are-stored) (the wizard does not ask for this variable); in Docker, `docker/.env`. Accounts are processed one after another, and a failure of one does not stop the others.

**Proxy.** The shared proxy for all accounts is `EPIC_PROXY`, in the format `http://login:password@host:port` or `socks5://…`. The `proxy` field of an account takes priority over the shared one. When a proxy is set, the browser's time zone, language and geolocation adjust to its IP. The proxy applies to the browser that visits the Epic site.
</details>

## All settings

<details>
<summary>Table of variables</summary>

Variables are read from `.env` files and from environment variables. On a computer the main file is `.env` in the [data folder](#where-the-settings-and-the-session-are-stored), in Docker it is `docker/.env`, in the cloud they are secrets. If you leave a value empty, the default applies.

| Variable | Default | What it does |
|---|---|---|
| `EPIC_EMAIL` | — | The email of the Epic account (required if there is no `EPIC_ACCOUNTS`) |
| `EPIC_PASSWORD` | — | The password of the Epic account (required if there is no `EPIC_ACCOUNTS`) |
| `EPIC_ACCOUNTS` | — | Several accounts, a JSON list on one line. If set, `EPIC_EMAIL` and `EPIC_PASSWORD` are not needed |
| `GEMINI_API_KEY` | — | The Gemini key for solving the captcha (required) |
| `EPIC_TOTP_SECRET` | — | The authenticator app's secret key for the account from `EPIC_EMAIL` |
| `MAIL_APP_PASSWORD` | — | The mailbox app password, for reading 2FA codes from emails |
| `MAIL_USER` | the Epic account's email | The mailbox that receives the Epic codes |
| `MAIL_IMAP_HOST` | `imap.gmail.com` | The mailbox's IMAP server |
| `MAIL_IMAP_PORT` | `993` | The IMAP server's port |
| `EPIC_PROXY` | — | The shared proxy for accounts that have none of their own |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | The Gemini model for all the captcha solver's tasks at once. The program ignores the old `gemini-2.5-flash` and `gemini-2.5-pro`: Google has switched them off |
| `CHALLENGE_CLASSIFIER_MODEL`, `IMAGE_CLASSIFIER_MODEL`, `SPATIAL_POINT_REASONER_MODEL`, `SPATIAL_PATH_REASONER_MODEL` | the value of `GEMINI_MODEL` | Models for the solver's individual tasks. You usually do not need to change them |
| `HEADLESS` | `true` | Hide the browser window. `false` shows it (handy for seeing what is happening) |
| `ENABLE_APSCHEDULER` | `true` | `true`: after the first run the program keeps working and starts on a schedule (this is how it works in Docker); `false`: one run and exit. On a computer and in the cloud it is started with the `--once` flag, and the schedule is set by the system and by GitHub |
| `CRON_SCHEDULE` | `10 4,16 * * *` | The schedule inside the program (Docker): five fields, "minutes hours day month day_of_week" |
| `SCHEDULE_TIMEZONE` | `UTC` | The time zone of the schedule and of the times in the logs, for example `Europe/Berlin` |
| `TELEGRAM_BOT_TOKEN` | — | The Telegram bot token |
| `TELEGRAM_CHAT_ID` | — | The Telegram chat number |
| `TASK_TIMEOUT_SECONDS` | `900` | The limit for processing one account, in seconds (at least 60) |
| `RECORD_VIDEO` | `false` | Record video of the browser pages to `volumes/record/<date-time>/`. Your email and account name end up in the frame: do not publish a recording without looking through it. In the cloud it is turned on with the repository variable `RECORD_VIDEO` set to `true` (the "Variables" tab), and the recording goes into the run's artifacts |
| `DEBUG_SNAPSHOTS` | `false` | Save full, uncleaned snapshots of the pages at every claiming step. They contain the account name, email and purchase tokens: for debugging only, do not send them to anyone |
| `LOG_LEVEL` | `DEBUG` for a run, `WARNING` for `check` and `login` | How detailed the console log is: `DEBUG`, `INFO`, `WARNING` |
| `DISABLE_BEZIER_TRAJECTORY` | `true` | Turns off the solver's own mouse trajectory: Camoufox makes the movements |
| `EXECUTION_TIMEOUT` | `120` | The limit for solving a captcha, in seconds (the value from `.env.example`) |
| `RESPONSE_TIMEOUT` | `30` | The limit for the captcha's response, in seconds (the value from `.env.example`) |
| `RETRY_ON_FAILURE` | `true` | Retry the captcha on failure (the value from `.env.example`) |
| `WAIT_FOR_CHALLENGE_VIEW_TO_RENDER_MS` | `1500` | A pause for the captcha to render, in milliseconds (the value from `.env.example`) |
| `EPIC_CLAIMER_HOME` | see the [data folder](#where-the-settings-and-the-session-are-stored) | The folder with the settings and the session. The `start.*` launchers set it themselves |
| `EPIC_CLAIMER_TASK_NAME` | `Epic-Claimer` | The name of the autostart task in the Windows Task Scheduler |
| `EPIC_CLAIMER_REF` | — | This is not a secret but a repository **variable** ("Settings" → "Secrets and variables" → "Actions" → the "Variables" tab). It pins the program's version in the cloud: instead of the latest release, the given tag, branch or full commit SHA is run |

**Arguments and exit codes.** To run it directly: `uv run app/deploy.py` with one of the arguments: `--once` (one run and exit), `--check` (a check without the browser), `--login` (manual sign-in; you can give the account's email), `--fetch-browser` (download the verified browser build). Exit codes: `0` means all is well, `1` means there were problems (did not sign in or did not claim a game), `2` means a settings error.
</details>

## Risks

- **Epic's rules forbid automation.** Your account may be restricted. It is better not to use your main account, the one holding a library you paid for. The responsibility for this is yours; I cannot give a guarantee.
- **Some giveaways are not available to accounts from Russia.** The program skips such games ([«Недоступна в вашем регионе»](#if-something-went-wrong) (Not available in your region)). A proxy from another country may break Epic's rules even more.
- **Where your password and keys are stored.** In the cloud, in the secrets of your private copy on GitHub; the saved sign-in lies in its service branch in encrypted form. On a computer, in the `.env` file in the data folder, in plain text, so do not send this file to anyone. In Docker, in `docker/.env`.
- **The captcha is not always solved on the first try.** At home Epic never showed it to me, while in the GitHub cloud it shows it up to three times on the first sign-in. In my tests in December 2026 the neural network solved the drag-and-drop tasks and some of the picture-selection tasks, and got some wrong; in such cases the program refreshes the page and tries again. If it did not work, run it again or use the [manual sign-in](#if-something-went-wrong) on your own computer.
- The program works with the real Epic site: if Epic changes its pages, something may stop working until an update. In the cloud the update arrives by itself; on a computer and a server you have to download it.

## Credits and license

The captcha is solved by [QIN2DIM/hcaptcha-challenger](https://github.com/QIN2DIM/hcaptcha-challenger). The browser is [Camoufox](https://github.com/daijro/camoufox).

License: GPL-3.0, the text is in the file [LICENSE](LICENSE).
