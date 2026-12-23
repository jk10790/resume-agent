# Resume Agent: Chrome extension

Check fit from any job page, or open the web app with that posting filled in.
It talks to the Resume Agent API on your machine.

## Setup

1. Set up the main app first ([README](../README.md)) and start it with `make ui`.
2. In `chrome://extensions`, turn on **Developer mode**, click **Load unpacked** and
   choose this `chrome_extension` folder.
3. Copy the extension's ID from that page and add it to `.env`, then restart the API:

   ```env
   API_CORS_ORIGINS=http://localhost:3000,http://localhost:5173,chrome-extension://YOUR_EXTENSION_ID
   ```

4. Click the extension icon and choose **Sign in with Google**. If you are already
   signed in to the web app, that session is used.

5. Open **Settings** and paste the Google Doc URL or ID of your resume. If you leave it
   blank, the API uses `RESUME_DOC_ID` from `.env`.

## Use

Open a job posting and click the extension icon.

- **Evaluate fit** shows the score and recommendations in the popup.
- **Tailor resume** opens the web app with the posting's URL filled in.

The API fetches the posting by its URL, so pages that need a login may not work.
For those, paste the text into the web app.

## Other settings

If you changed ports, set the API URL (default `http://localhost:8000`) and web app URL
(default `http://localhost:3000`) under **Settings**.
