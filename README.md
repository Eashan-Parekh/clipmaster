# ClipMaster

Turns a long video into captioned vertical clips with titles and hashtags, then
helps you post them. It runs on your Mac and costs nothing to use.

> Scores are an estimate from the sound and the words. They are not a promise that
> a clip will do well.

## Install (first time, macOS)

1. Install [Homebrew](https://brew.sh) if you don't have it.
2. Install the tools:

   ```bash
   brew install git gh python@3.13 node ffmpeg ollama
   ```

3. Start Ollama and download the title-writing model (about 2 GB):

   ```bash
   brew services start ollama
   ```

   ```bash
   ollama pull llama3.2:3b
   ```

4. Download ClipMaster. The repository is private, so sign in to GitHub first:

   ```bash
   gh auth login
   ```

   ```bash
   gh repo clone Eashan-Parekh/clipmaster
   ```

5. Start it:

   ```bash
   cd clipmaster && ./start.sh
   ```

6. Open <http://localhost:8100>.

The first run installs the Python and web packages. The speech-to-text model
(Whisper small, about 480 MB) and the face detector (230 KB) download during your
first project. Port 8100 can be changed with `PORT=8200 ./start.sh`.

To stop Ollama running in the background later: `brew services stop ollama`.

## Make clips

1. On **Projects**, drop a video on the page, click **Choose a video**, or paste the
   file's path. A pasted path uses the file where it is; the other two copy it into
   `media/jobs/`, which takes disk space.
2. Under **Brief and settings**, paste the campaign's details. Every `#hashtag` and
   `@account` written there is added to every post. Text reference files (.txt, .md,
   .json, .csv) are read along with the brief.
3. Choose how often you want a clip (default: at least one every 2½ minutes),
   shortest and longest length, where to post, and whether to post automatically
   (off unless you turn it on).
4. Click **Make clips**. An hour of video takes roughly 8 to 10 minutes on an
   M-series Mac. You can leave the page.

Then, on the project:

- The **timeline** shows the whole video, with each clip where it was cut from.
  Taller means a stronger moment. Click one to open it.
- Click a clip to watch it full screen. Edit its title, headline, caption and
  hashtags, post it, download it, or skip it. Arrow keys move between clips.
- **Captions file** downloads every clip's text, for posting by hand.

Any video works: talk, gameplay, music, vlogs, screen recordings, wide or
vertical, with or without sound (MP4, MOV, MKV, WebM, AVI, TS, FLV, WMV, MPEG or
3GP). Use only footage you have the right to use.

## What happens to the video

- **Transcript.** Whisper times every word, on the Apple graphics chip where it can
  (`CLIPMASTER_WHISPER_DEVICE=cpu` forces the processor).
- **Coverage.** The video is split into equal stretches, none longer than the gap you
  chose (165 seconds at most), and each gets one clip, so two clips never start more
  than 3 minutes apart. A video shorter than the longest clip length becomes one clip.
- **Moments.** Runs of whole sentences are scored on laughter, loudness, reactions,
  pace, the brief's topics, the opening line and the ending. The local AI model then
  rates the best two in each stretch.
- **No speech.** The part with the most movement and the loudest sound is used. Those
  clips have no captions and a plain title, so rename them.
- **Framing.** 1080×1920. It follows the largest face, or shows the whole frame over
  a blurred background when there isn't one.
- **Captions and titles.** Word-by-word captions and a headline are burned in. Ollama
  writes the title, caption and hashtags; simple rules do it if Ollama isn't running.
- **Output.** H.264 with AAC at 48 kHz, loudness-normalised to -14 LUFS.

Because every stretch gets a clip, some will be weak, and the small local model
sometimes writes awkward titles. Check clips before posting.

Making clips again reuses the transcript. Deleting a project removes ClipMaster's
files; a video chosen by path is never deleted.

## Posting

| Platform | How |
|---|---|
| YouTube | Uploaded through the YouTube Data API. See below. |
| Instagram | Posted as a public Reel by the API, after the setup below. |
| TikTok | TikTok posts only privately from unaudited apps, so download the clip, copy its caption, post from your phone, then click **Mark posted**. |

Copy the example settings file once, then add your keys to `.env` in a text editor:

```bash
cp .env.example .env
```

Keys stay in `.env`, which git ignores. They are never sent to the browser.

## YouTube

### Connect it (once)

1. At <https://console.cloud.google.com>, create a project.
2. **APIs & Services → Library**: enable **YouTube Data API v3**.
3. **Google Auth Platform**: choose **External**, fill in the app name and your
   email, and add your Google account under **Audience → Test users**.
4. **Clients → Create client → Desktop app**. Put the Client ID and Client secret
   in `.env` as `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET`, then restart
   ClipMaster. Don't save Google's downloaded JSON file inside the project.
5. Open **Uploads → Connect YouTube** and sign in on Google's page. Google warns that
   the app isn't verified, because it's your own app in testing; choose **Continue**
   and allow both permissions (upload videos, and view your channel).

While the Google app is in testing, Google ends the connection after 7 days; connect
again and the waiting uploads carry on.

### Uploading

- **By hand:** open a clip and click **Post** beside YouTube, or **Post all** on a project.
- **Automatically:** turn on **Post automatically** in a project's settings, or
  **Upload automatically** under **Uploads → Defaults** to cover every project.
  Uploads are added when processing finishes. Both are off to begin with.
- **Titles, descriptions and tags** come from each clip (title, caption, mentions and
  hashtags), plus your footer and extra tags, trimmed to YouTube's limits. Edit any
  upload before it starts.
- **Privacy** is **private** unless you choose otherwise, as the default for new
  uploads or per upload. Category, "made for kids" and subscriber notifications are
  set the same way.
- **Spacing** follows the project's "Minutes between posts". **Upload now** skips the wait.
- **Records:** each upload's video ID, link, visibility, channel and time are saved in
  `data/clipmaster.sqlite3`, and stay there if the project is deleted.

### Nothing goes public without your yes

A public upload waits under **Waiting for your approval** and nothing is sent. You
tick the videos, see their titles and the channel, and confirm. The approval covers
exactly that video, text, settings and channel: if any of them changes, it asks again.
Automatic uploads follow the same rule. "Upload as private instead" sends them
without publishing.

### When something goes wrong

Uploads go up in pieces (4 MB by default). A dropped connection or a YouTube server
error is retried with growing pauses, continuing from the last byte YouTube received,
also after ClipMaster restarts. After 8 failures in a row it stops and shows why.
When the daily limit is used up (about 100 uploads), the queue waits for the reset at
midnight Pacific time. If YouTube's final confirmation is lost and can't be recovered,
ClipMaster asks you to check YouTube Studio rather than risk a duplicate.

### Secrets

- The client ID and secret are read from `.env`.
- The refresh token is kept in the macOS Keychain (item "ClipMaster YouTube"). If the
  Keychain can't be used, it goes in `data/.youtube_token.json`, readable only by you.
  Access tokens are only held in memory.
- None of these, nor upload session addresses, are sent to the browser or written to
  the log. `.env`, `data/`, databases and token or client-secret files are ignored by git.
- **Disconnect** deletes the token and asks Google to revoke it.

## Instagram

Meta's API can only upload a file from your computer through Facebook Login, so
the Instagram account must be linked to a Facebook Page. Meta renames these
screens often.

1. In the Instagram app, switch to a **professional account** (Creator or Business).
2. Create or reuse a Facebook Page and link the Instagram account to it.
3. At <https://developers.facebook.com/apps>, create an app for managing Instagram
   content with **Facebook Login for Business**.
4. In the [Graph API Explorer](https://developers.facebook.com/tools/explorer),
   choose your app and **User Token**, add `instagram_basic`,
   `instagram_content_publish`, `pages_show_list`, `pages_read_engagement` and
   `business_management`, and generate the token.
5. Extend it in the [Access Token Debugger](https://developers.facebook.com/tools/debug/accesstoken)
   (it then lasts about 60 days).
6. Paste it after `INSTAGRAM_ACCESS_TOKEN=` in `.env` and restart. **Setup** should
   show your account name.

## Troubleshooting

| Problem | Fix |
|---|---|
| "Not enough free disk space" | An hour of clips needs about 1 GB, plus the video if it was copied in. |
| Titles look generic | Ollama isn't running: `brew services start ollama`. |
| Clips show the whole frame | No faces were found, or the face model couldn't download (needs internet once). |
| Instagram: no professional account linked | Redo Instagram steps 1 and 2, then make a new token. |
| YouTube: access expired | Connect again on **Uploads**. |
| A public upload isn't starting | It's waiting for your approval on **Uploads**. |

## Development

```text
backend/app/pipeline/   transcription, moments, framing, captions, writing, posting
backend/app/youtube/    sign-in, token storage, resumable uploads, upload database
backend/app/api.py      the REST API (reference at /docs)
frontend/src/           React and TypeScript, plain CSS, view transitions
media/                  projects, footage and models (ignored by git)
```

Run the backend tests:

```bash
cd backend && .venv/bin/python -m pytest -q
```

For live-reloading interface work, keep `./start.sh` running and, in `frontend/`,
run `npm run dev` (it opens on port 5174).

The server listens only on your own machine and has no sign-in, so don't expose it
to a network.
