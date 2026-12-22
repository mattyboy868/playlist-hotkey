# Playlist Hotkey

Press one key anywhere in Windows and the song playing on Spotify is added to the playlist you picked.

## Features

- **Global hotkey:** works while you're in a game, a browser or anything else.
- **Keyboard or mouse:** use a key, a combination like `Ctrl + Alt + S`, or the middle and side mouse buttons.
- **Quick picks:** set Mouse 4, Mouse 5, Middle Click, F8 or F9 with one click.
- **Any playlist you can edit:** search and choose from playlists you own or that are collaborative.
- **On-screen confirmation:** a small card shows the cover, song and artist. It doesn't take focus, and clicks pass through it.
- **Duplicate check:** tells you if the song is already in the playlist instead of adding it twice. You can turn this off.
- **Light on resources:** runs at below-normal priority and stops checking the current song while minimized.

## Requirements

- Windows
- [Python](https://www.python.org/downloads/) 3.9 or newer
- A Spotify account and a free Spotify developer app (setup is below). Spotify may require Premium to create one.

## Install

1. Click **Code > Download ZIP** on this page and unzip it, or clone the repo.
2. Double-click **Start Playlist Hotkey.bat**.

The first run takes about a minute. It creates a `.venv` folder next to the app and installs [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) and [Pillow](https://python-pillow.org/) into it.

## Connect Spotify

You only do this once, and the app shows the same steps.

1. Open the [Spotify developer dashboard](https://developer.spotify.com/dashboard) and choose **Create app**. Any name and description will do. Tick **Web API**.
2. Add this redirect URI, then save:

   ```
   http://127.0.0.1:8888/callback
   ```

3. Copy the app's **Client ID**, paste it into Playlist Hotkey and press **Connect**.
4. Approve the sign-in in your browser.

You don't need the client secret.

## Use

1. Click the playlist you want songs added to.
2. Pick a hotkey from the quick picks, or press **Change** and then the key or mouse button you want. The default is `Ctrl + Alt + S`.
3. Play something on Spotify and press your hotkey.

You can minimize the window, but closing it turns the hotkey off.

## Good to know

- Mouse buttons keep their normal job too, so Mouse 4 still goes back a page in a browser.
- Letters and numbers need Ctrl, Alt or Win, so you can still type them. F12 can't be used alone because Windows reserves it.
- Exclusive full-screen games can hide the card. Use borderless or windowed mode to see it. The sound still plays.
- Local files can't be added, because Spotify doesn't let apps add them.
- The duplicate check matches the exact Spotify track, so a single and its album version count as different songs.

## Troubleshooting

| Problem | Fix |
|---|---|
| "Python 3.9 or newer is needed" | Install Python from python.org, then run the `.bat` again. |
| Hotkey "is taken by another program" | Press **Change** and choose a different one. |
| "Spotify refused that" | Check that the playlist is yours, and that your account is allowed to use your app in the developer dashboard. |
| Setup didn't finish | Check your internet connection and run the `.bat` again. |

## Privacy

The app talks directly to Spotify and has no server of its own. You sign in on Spotify's website, so it never sees your password.

Your Client ID, sign-in token and settings are saved unencrypted in `%APPDATA%\PlaylistHotkey\config.json`. **Don't share or upload that file.** Pressing **Sign out** removes the token.

## Disclaimer

This is an unofficial project. It isn't made or endorsed by Spotify.
