# SimpleYTDLP

SimpleYTDLP is a lightweight Windows GUI for `yt-dlp`. It is designed for people who want the basics without learning downloader flags:

- paste one or more links
- choose **Video file (MP4)** or **Audio file (MP3)**
- choose **Best quality** or **Smaller file**
- click **Start Download**
- open the completed file or the Downloads folder

The app intentionally hides advanced `yt-dlp` options such as format codes, cookies, proxies, SponsorBlock, archive files, and metadata flags.

## Features

- Three numbered steps, with the Start button and progress always on screen
- Large text, high-contrast light and dark themes, and sharp text on scaled displays
- Multi-link download queue
- Defaults to the user's Downloads folder
- Plain-English messages shown inside the window instead of pop-ups
- Progress bar with time remaining, and one list of current and earlier downloads
- Clipboard link detection
- Cancel active download
- Prevents accidental closing while a download is running
- **Menu** button for dark mode, updates and technical details
- App update check that opens the latest GitHub Release
- Optional technical details panel for troubleshooting
- `Update the downloader` menu item for the bundled downloader

## Install or update the GUI

Install Python 3.11 or newer on Windows, then run these two scripts from the repository root:

```powershell
.\scripts\get_dependencies.ps1
.\scripts\install_gui.ps1
```

`get_dependencies.ps1` prepares the Python build environment, downloads `yt-dlp.exe`, Deno, FFmpeg, and FFprobe, and makes sure Inno Setup 6 is available.

`install_gui.ps1` builds the GUI setup file and launches it. The setup file is created here:

```text
installer\output\SimpleYTDLP_Setup_1.3.0.exe
```

The installer supports normal Windows install, upgrade, and uninstall behavior, including Add/Remove Programs, Start Menu shortcuts, an optional desktop shortcut, and launching the app after setup.

See [BUILD_INSTALLER.md](BUILD_INSTALLER.md) for the packaging checklist and troubleshooting notes for the two-script flow.

## Project layout

```text
SimpleYTDLP/
|-- simple_ytdlp/
|   |-- app.py
|   |-- theme.py
|   `-- __main__.py
|-- assets/
|   `-- app.ico
|-- installer/
|   `-- SimpleYTDLP.iss
|-- scripts/
|   |-- get_dependencies.ps1
|   `-- install_gui.ps1
|-- vendor/
|   `-- .gitkeep
|-- run.py
|-- requirements.txt
|-- THIRD_PARTY_NOTICES.md
`-- README.md
```

`installer\SimpleYTDLP.iss` is the installer definition used by `.\scripts\install_gui.ps1`.

## Release notes

### 1.3.0

- New design: three numbered steps, with the Start button and progress always on screen.
- Shows the video title and time remaining while downloading.
- Current and earlier downloads share one list, with readable names and **Open** and **Show in Folder** buttons.
- Results and errors appear inside the window in plain English instead of pop-ups.
- Finished links are cleared automatically, and failed links stay ready to retry.
- Sharper text on scaled displays, and better contrast in light and dark mode.
- Dark mode, updates and technical details are now in the **Menu** button.
- Links separated by commas are recognised, and a damaged history file no longer stops the app opening.

### 1.2.2

- Cancelling a download, or closing the app, now actually stops it.
- Failed downloads are shown as errors instead of "Download complete".
- Downloading a link as audio no longer deletes a video already saved from it. Audio files now have `(audio)` in their name.
- "Smaller file" now downloads a separate file, marked `(smaller)`, when the best version is already saved.
- Checks that the save folder can be written to and explains permission problems ("Errno 13") in plain English.
- A saved download is no longer reported as failed when the history file cannot be updated.
- "Open Last File" and recent downloads work with accented folder names.
- Uses the newest available copy of the downloader after an app upgrade.

### 1.2.1

- Bundles and explicitly configures the Deno JavaScript runtime required for reliable YouTube extraction.
- Removes yt-dlp's "No supported JavaScript runtime" warning.

### 1.2

- Automatically updates and retries when an outdated downloader receives an HTTP 403 response.
- Stores downloader updates in the user's LocalAppData folder so updates work without administrator privileges.
- Shows the underlying downloader error when a file cannot be saved.
- Isolates downloads from unrelated system-wide `yt-dlp` configuration.

If you distribute `yt-dlp.exe`, `deno.exe`, `ffmpeg.exe`, or `ffprobe.exe` with the app, include the required third-party licences and notices with the release. Start with [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Legal reminder

SimpleYTDLP is only a simplified interface for a downloader engine. It should only be used to download content that the user owns, has permission to download, or is legally allowed to save.
